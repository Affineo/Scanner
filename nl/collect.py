"""The reader: RSS feeds + Google News RSS -> SQLite.

Lookback rule, per feed and per Google News query:
    cutoff = later of (last successful read - overlap_hours) and (now - max_days_back)
    first read ever: now - first_run_days (still capped by max_days_back)
A failed read does not move last_success forward, so the next run reaches back
over the gap (up to the cap).

RSS feeds only list their latest N items. When a feed's oldest item is still newer
than the cutoff, the reader asks for older pages (?paged=2, 3, ... which every
WordPress site supports) until it passes the cutoff or hits rss.max_pages. Feeds that
ignore paging are detected (page 2 repeats page 1) and the possible gap is noted.
"""
from __future__ import annotations

import math
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Callable
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import feedparser

from .config import Config, Source, compile_terms
from .normalize import (
    canonical_url,
    entry_datetime,
    entry_text,
    first_words,
    host_of,
    iso,
    norm_title,
    parse_iso,
    split_gnews_title,
)


# ---------------------------------------------------------------- HTTP

@dataclass
class Response:
    status: int
    content: bytes = b""
    etag: str | None = None
    modified: str | None = None


class HttpFetcher:
    def __init__(self, user_agent: str, timeout: float):
        import requests

        self._s = requests.Session()
        self._s.headers["User-Agent"] = user_agent
        self._s.headers["Accept"] = "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.8"
        self._timeout = timeout

    def get(self, url: str, etag: str | None = None, modified: str | None = None) -> Response:
        h = {}
        if etag:
            h["If-None-Match"] = etag
        if modified:
            h["If-Modified-Since"] = modified
        r = self._s.get(url, headers=h, timeout=self._timeout)
        return Response(r.status_code, r.content, r.headers.get("ETag"), r.headers.get("Last-Modified"))


def with_param(url: str, key: str, value) -> str:
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k != key]
    q.append((key, str(value)))
    return urlunparse(p._replace(query=urlencode(q)))


# ---------------------------------------------------------------- results

@dataclass
class FeedResult:
    key: str
    label: str
    kind: str
    status: str = "ok"          # ok | not_modified | error
    items: int = 0              # entries read across all pages
    new: int = 0
    duplicates: int = 0
    older: int = 0              # skipped: before cutoff
    filtered: int = 0           # skipped: failed keyword filter
    known: int = 0              # skipped: URL already stored
    pages: int = 0
    cutoff: str | None = None
    note: str | None = None
    error: str | None = None


@dataclass
class RunSummary:
    run_id: int
    started_at: str
    results: list[FeedResult] = field(default_factory=list)
    capped: bool = False

    @property
    def new(self) -> int:
        return sum(r.new for r in self.results)

    @property
    def duplicates(self) -> int:
        return sum(r.duplicates for r in self.results)

    @property
    def errors(self) -> int:
        return sum(1 for r in self.results if r.status == "error")


# ---------------------------------------------------------------- collector

class Collector:
    def __init__(
        self,
        cfg: Config,
        conn: sqlite3.Connection,
        fetcher=None,
        now: datetime | None = None,
        max_days_back: int | None = None,
        sleep: Callable[[float], None] = time.sleep,
        log: Callable[[str], None] = print,
    ):
        self.cfg = cfg
        self.conn = conn
        s = cfg.settings
        self.fetcher = fetcher or HttpFetcher(
            s.get("http", {}).get("user_agent", "FilAmNewsletterReader/0.1"),
            s.get("rss", {}).get("timeout_seconds", 20),
        )
        self.now = now or datetime.now(timezone.utc)
        lb = cfg.lookback
        self.max_days = int(max_days_back or lb.get("max_days_back", 14))
        self.first_days = min(int(lb.get("first_run_days", 7)), self.max_days)
        self.overlap = timedelta(hours=float(lb.get("overlap_hours", 6)))
        self.max_pages = int(s.get("rss", {}).get("max_pages", 5))
        self.rss_pause = float(s.get("rss", {}).get("pause_seconds", 0.5))
        self.gn = s.get("google_news", {})
        self.cap = int(s.get("limits", {}).get("max_new_stories_per_run", 1500))
        dd = s.get("dedupe", {})
        self.dup_window = timedelta(days=float(dd.get("window_days", 7)))
        self.dup_threshold = float(dd.get("title_similarity", 0.88))
        self.summary_words = int(s.get("text", {}).get("summary_words", 500))
        self.terms = compile_terms(cfg.filter_terms)
        self.sleep = sleep
        self.log = log
        self._recent: list[tuple[int, str]] = []
        self._stored = 0
        self.capped = False
        self.run_id: int | None = None

    # ---- lookback

    def cutoff_for(self, key: str) -> datetime:
        floor = self.now - timedelta(days=self.max_days)
        row = self.conn.execute("SELECT last_success_at FROM fetch_state WHERE key=?", (key,)).fetchone()
        last = parse_iso(row["last_success_at"]) if row else None
        if last is None:
            return max(floor, self.now - timedelta(days=self.first_days))
        return max(floor, last - self.overlap)

    # ---- run

    def run(self, only: str | None = None, source_filter: str | None = None) -> RunSummary:
        started = iso(self.now)
        cur = self.conn.execute(
            "INSERT INTO runs(started_at, max_days_back) VALUES (?, ?)", (started, self.max_days)
        )
        self.run_id = cur.lastrowid
        summary = RunSummary(self.run_id, started)
        self._load_recent()

        if only in (None, "rss"):
            for src in self.cfg.sources:
                if source_filter and source_filter.lower() not in src.name.lower():
                    continue
                for url in src.feeds:
                    if self.capped:
                        break
                    summary.results.append(self._guard(self.collect_feed, src, url))

        if only in (None, "gnews") and self.gn.get("enabled", True):
            for i, (label, q) in enumerate(self.cfg.google_news_queries()):
                if source_filter and source_filter.lower() not in label.lower():
                    continue
                if self.capped:
                    break
                if i:
                    self.sleep(float(self.gn.get("pause_seconds", 2)))
                summary.results.append(self._guard(self.collect_gnews, label, q))

        summary.capped = self.capped
        self.conn.execute(
            "UPDATE runs SET finished_at=?, new_stories=?, duplicates=?, errors=? WHERE id=?",
            (iso(datetime.now(timezone.utc)), summary.new, summary.duplicates, summary.errors, self.run_id),
        )
        self.conn.commit()
        return summary

    def _guard(self, fn, *args) -> FeedResult:
        try:
            return fn(*args)
        except Exception as e:  # one bad feed must not stop the run
            key = args[1] if fn == self.collect_feed else "gnews:" + args[1]
            label = args[0].name if fn == self.collect_feed else args[0]
            kind = "rss" if fn == self.collect_feed else "google_news"
            r = FeedResult(key, label, kind, status="error", error=f"{type(e).__name__}: {e}")
            self._save_state(r, success=False)
            self.log(f"  ! {label}: {r.error}")
            return r

    # ---- RSS

    def collect_feed(self, src: Source, url: str) -> FeedResult:
        cutoff = self.cutoff_for(url)
        r = FeedResult(url, src.name, "rss", cutoff=iso(cutoff))
        state = self.conn.execute("SELECT etag, modified FROM fetch_state WHERE key=?", (url,)).fetchone()
        seen_ids: set[str] = set()
        etag = modified = None
        reached_cutoff = False
        oldest: datetime | None = None

        for page in range(1, self.max_pages + 1):
            page_url = url if page == 1 else with_param(url, "paged", page)
            if page > 1:
                self.sleep(self.rss_pause)
            resp = self.fetcher.get(
                page_url,
                etag=state["etag"] if (state and page == 1) else None,
                modified=state["modified"] if (state and page == 1) else None,
            )
            if page == 1 and resp.status == 304:
                r.status = "not_modified"
                r.note = "no change since last read"
                break
            if resp.status >= 400:
                if page == 1:
                    raise RuntimeError(f"HTTP {resp.status}")
                break  # past the last page
            if page == 1:
                etag, modified = resp.etag, resp.modified
            parsed = feedparser.parse(resp.content)
            entries = parsed.entries
            if page == 1 and not entries:
                raise RuntimeError("no items (not a feed, or feed is empty)")
            fresh = [e for e in entries if _entry_id(e) not in seen_ids]
            if not fresh:
                if page > 1:
                    r.note = "feed ignores paging"
                break
            r.pages = page
            for e in fresh:
                seen_ids.add(_entry_id(e))
                r.items += 1
                dt = entry_datetime(e)
                if dt and (oldest is None or dt < oldest):
                    oldest = dt
                outcome = self._store_entry(src, url, e, dt, cutoff)
                _tally(r, outcome)
            page_dates = [d for d in (entry_datetime(e) for e in fresh) if d]
            if not page_dates or min(page_dates) < cutoff:
                reached_cutoff = True
                break
            if self.capped:
                break

        if r.status == "ok" and not reached_cutoff and not self.capped:
            span = f"back to {oldest:%b %d}" if oldest else "with no dates"
            if r.note == "feed ignores paging" or r.pages == 1:
                r.note = f"feed only reaches {span}; items between cutoff and then may be missing"
            elif r.pages >= self.max_pages:
                r.note = f"stopped at max_pages ({self.max_pages}) {span}; raise rss.max_pages to go deeper"
        self._save_state(r, success=True, etag=etag, modified=modified)
        self._report(r)
        return r

    def _store_entry(self, src: Source, feed_url: str, e, dt, cutoff) -> str:
        link = e.get("link") or ""
        title = (e.get("title") or "").strip()
        if not link or not title:
            return "skip"
        if dt and dt < cutoff:
            return "older"
        text = entry_text(e)
        hits = self._hits(title + " " + text)
        if src.keyword_filter and not hits:
            return "filtered"
        return self._insert(
            url=link,
            title=title,
            outlet=src.name,
            source_name=src.name,
            tier=src.tier,
            channel="rss",
            query=feed_url,
            dt=dt,
            author=e.get("author"),
            summary=first_words(text, self.summary_words),
            hits=hits,
        )

    # ---- Google News

    def _gnews_url(self, query: str, days: int) -> str:
        base = self.gn.get("base", "https://news.google.com/rss/search")
        params = dict(self.gn.get("params") or {"hl": "en-US", "gl": "US", "ceid": "US:en"})
        params["q"] = f"{query} when:{days}d"
        return base + "?" + urlencode(params)

    def collect_gnews(self, label: str, query: str) -> FeedResult:
        key = "gnews:" + query
        cutoff = self.cutoff_for(key)
        days = max(1, math.ceil((self.now - cutoff).total_seconds() / 86400))
        url = self._gnews_url(query, days)
        r = FeedResult(key, label, "google_news", cutoff=iso(cutoff), pages=1)
        resp = self.fetcher.get(url)
        if resp.status >= 400:
            raise RuntimeError(f"HTTP {resp.status}")
        parsed = feedparser.parse(resp.content)
        for e in parsed.entries:
            r.items += 1
            src_el = e.get("source") or {}
            outlet = src_el.get("title")
            outlet_host = host_of(src_el.get("href") or "")
            dt = entry_datetime(e)
            if dt and dt < cutoff:
                _tally(r, "older")
                continue
            title = split_gnews_title((e.get("title") or "").strip(), outlet)
            text = entry_text(e)
            # Google News summaries are just the headline + outlet; don't count them as text.
            if norm_title(text).startswith(norm_title(title)[:40]):
                text = ""
            src_name, tier = self.cfg.tier_for_host(outlet_host) if outlet_host else (None, None)
            outcome = self._insert(
                url=e.get("link") or "",
                title=title,
                outlet=outlet or outlet_host or "unknown",
                source_name=src_name,
                tier=tier,
                channel="google_news",
                query=query,
                dt=dt,
                author=None,
                summary=first_words(text, self.summary_words) if text else None,
                hits=self._hits(title + " " + text),
            )
            _tally(r, outcome)
            if self.capped:
                break
        if r.items >= 100:
            r.note = "hit Google News' 100-item limit; narrow this query or run more often"
        self._save_state(r, success=True)
        self._report(r)
        return r

    # ---- storage + dedupe

    def _hits(self, text: str) -> list[str]:
        return [t for t, rx in self.terms if rx.search(text)]

    def _load_recent(self):
        since = iso(self.now - self.dup_window - timedelta(days=self.max_days))
        rows = self.conn.execute(
            "SELECT id, norm_title FROM stories WHERE duplicate_of IS NULL "
            "AND COALESCE(published_at, first_seen_at) >= ?",
            (since,),
        ).fetchall()
        self._recent = [(row["id"], row["norm_title"]) for row in rows]

    def _find_dup(self, nt: str) -> int | None:
        if len(nt) < 12:
            return None
        for sid, other in self._recent:
            if other == nt:
                return sid
            sm = SequenceMatcher(None, nt, other)
            if sm.real_quick_ratio() >= self.dup_threshold and sm.quick_ratio() >= self.dup_threshold:
                if sm.ratio() >= self.dup_threshold:
                    return sid
        return None

    def _insert(self, *, url, title, outlet, source_name, tier, channel, query, dt, author, summary, hits) -> str:
        if not url or not title:
            return "skip"
        if self._stored >= self.cap:
            self.capped = True
            return "capped"
        cu = canonical_url(url)
        if self.conn.execute("SELECT 1 FROM stories WHERE canonical_url=?", (cu,)).fetchone():
            return "known"
        nt = norm_title(title)
        dup = self._find_dup(nt)
        cur = self.conn.execute(
            "INSERT INTO stories(canonical_url, url, title, norm_title, outlet, source_name, tier, channel, query,"
            " published_at, first_seen_at, author, summary, keyword_hits, duplicate_of, run_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (cu, url, title, nt, outlet, source_name, tier, channel, query, iso(dt), iso(self.now),
             author, summary, ",".join(hits) or None, dup, self.run_id),
        )
        self._stored += 1
        if dup:
            return "duplicate"
        self._recent.append((cur.lastrowid, nt))
        return "new"

    def _save_state(self, r: FeedResult, success: bool, etag=None, modified=None):
        now = iso(self.now)
        self.conn.execute(
            """INSERT INTO fetch_state(key, kind, label, last_success_at, last_attempt_at, etag, modified,
                   last_status, last_error, last_items, last_new, last_pages, last_note)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET
                   kind=excluded.kind, label=excluded.label,
                   last_success_at=COALESCE(excluded.last_success_at, fetch_state.last_success_at),
                   last_attempt_at=excluded.last_attempt_at,
                   etag=COALESCE(excluded.etag, fetch_state.etag),
                   modified=COALESCE(excluded.modified, fetch_state.modified),
                   last_status=excluded.last_status, last_error=excluded.last_error,
                   last_items=excluded.last_items, last_new=excluded.last_new,
                   last_pages=excluded.last_pages, last_note=excluded.last_note""",
            (r.key, r.kind, r.label, now if success else None, now, etag, modified, r.status, r.error,
             r.items, r.new, r.pages, r.note),
        )
        self.conn.commit()

    def _report(self, r: FeedResult):
        extra = f" — {r.note}" if r.note else ""
        self.log(
            f"  {r.label[:40]:<40} {r.status:<12} read {r.items:>3}  new {r.new:>3}  dup {r.duplicates:>3}"
            f"  older {r.older:>3}  pages {r.pages}{extra}"
        )


def _entry_id(e) -> str:
    return e.get("id") or e.get("link") or e.get("title") or repr(e)[:200]


def _tally(r: FeedResult, outcome: str):
    if outcome == "new":
        r.new += 1
    elif outcome == "duplicate":
        r.duplicates += 1
    elif outcome == "older":
        r.older += 1
    elif outcome == "filtered":
        r.filtered += 1
    elif outcome == "known":
        r.known += 1
