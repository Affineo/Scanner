"""Offline tests: a fake HTTP layer serves generated feeds."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
import yaml

from nl import db
from nl.collect import Collector, Response
from nl.config import load_config
from nl.normalize import canonical_url
from nl.report import write_report

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)


def rss(items, title="Feed"):
    body = "".join(
        f"<item><title>{t}</title><link>{l}</link><guid>{l}</guid>"
        f"<pubDate>{format_datetime(d)}</pubDate><description>{desc}</description>{src}</item>"
        for t, l, d, desc, src in items
    )
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>{title}</title>{body}</channel></rss>'.encode()


def item(title, link, hours_ago, desc="", src=""):
    return (title, link, NOW - timedelta(hours=hours_ago), desc or f"{title} body text about Filipino nurses.", src)


class FakeFetcher:
    """routes: url-prefix -> callable(url) -> Response"""

    def __init__(self, routes):
        self.routes = routes
        self.calls: list[str] = []

    def get(self, url, etag=None, modified=None):
        self.calls.append(url)
        for prefix, fn in self.routes.items():
            if url.startswith(prefix):
                return fn(url)
        return Response(404)


def wordpress_feed(all_items, per_page=3):
    """Serves ?paged=N like WordPress; 404 past the end."""
    def fn(url):
        page = int(parse_qs(urlparse(url).query).get("paged", ["1"])[0])
        chunk = all_items[(page - 1) * per_page: page * per_page]
        return Response(200, rss(chunk)) if chunk else Response(404)
    return fn


def static_feed(items):
    return lambda url: Response(200, rss(items))


@pytest.fixture
def cfg(tmp_path):
    d = tmp_path / "config"
    d.mkdir()
    (d / "settings.yaml").write_text(yaml.safe_dump({
        "lookback": {"max_days_back": 14, "first_run_days": 7, "overlap_hours": 6},
        "rss": {"max_pages": 5, "pause_seconds": 0},
        "google_news": {"enabled": True, "pause_seconds": 0},
        "limits": {"max_new_stories_per_run": 1000},
        "dedupe": {"window_days": 7, "title_similarity": 0.88},
        "text": {"summary_words": 50},
    }))
    (d / "sources.yaml").write_text(yaml.safe_dump({"sources": [
        {"name": "WP Outlet", "tier": 1, "feeds": ["https://wp.example/feed/"], "fallback_site": "wp.example"},
        {"name": "Static Outlet", "tier": 2, "feeds": ["https://static.example/rss"], "fallback_site": "static.example"},
        {"name": "General Outlet", "tier": 1, "feeds": ["https://general.example/feed"], "keyword_filter": True},
        {"name": "No Feed Outlet", "tier": 3, "feeds": [], "fallback_site": "nofeed.example"},
    ]}))
    (d / "keywords.yaml").write_text(yaml.safe_dump({
        "query_groups": {"community": ['"Filipino American"']},
        "filter_terms": ["Filipino", "Philippines", "Pinoy"],
    }))
    return load_config(d)


def make(cfg, tmp_path, routes, now=NOW, **kw):
    conn = db.connect(tmp_path / "t.db")
    f = FakeFetcher(routes)
    return Collector(cfg, conn, fetcher=f, now=now, sleep=lambda s: None, log=lambda m: None, **kw), conn, f


# 9 WordPress items, one every 20 hours: 0h .. 160h ago (≈6.7 days)
HEADLINES = [
    "Remittances to Manila rise ahead of holidays",
    "Daly City council honors Filipino veterans",
    "Nurses union in New Jersey reaches contract deal",
    "Consulate announces mobile passport service in Las Vegas",
    "Simbang Gabi schedules released across Southern California",
    "Balikbayan box shipping delays expected in December",
    "Fil-Am filmmaker wins festival award in Honolulu",
    "Visa bulletin shows movement for Philippine family petitions",
    "Seafood City opens new store in Texas",
]
WP = [item(h, f"https://wp.example/story-{i}/", 20 * i) for i, h in enumerate(HEADLINES)]


def test_first_run_pages_back_to_first_run_days(cfg, tmp_path):
    routes = {"https://wp.example/": wordpress_feed(WP), "https://news.google.com": static_feed([])}
    c, conn, f = make(cfg, tmp_path, routes)
    s = c.run(only="rss", source_filter="WP")
    r = s.results[0]
    # all 9 items are within 7 days, so it pages 1..3 then gets 404 on page 4
    assert r.new == 9 and r.pages == 3
    assert any("paged=3" in u for u in f.calls)
    assert r.note is None  # page 4 is a 404: the whole feed was read, so nothing is missing


def test_second_run_reads_only_since_last_run(cfg, tmp_path):
    routes = {"https://wp.example/": wordpress_feed(WP)}
    c, conn, f = make(cfg, tmp_path, routes)
    c.run(only="rss", source_filter="WP")
    # 30 hours later, one new item on top
    later = NOW + timedelta(hours=30)
    newer = [("Brand new Filipino story", "https://wp.example/new/", later - timedelta(hours=1), "Filipino", "")]
    routes2 = {"https://wp.example/": wordpress_feed(newer + WP)}
    c2 = Collector(cfg, conn, fetcher=FakeFetcher(routes2), now=later, sleep=lambda s: None, log=lambda m: None)
    r = c2.run(only="rss", source_filter="WP").results[0]
    assert r.new == 1
    assert r.pages == 1  # page 1 already reaches past (last run - 6h overlap), no need to page
    assert r.cutoff == "2026-12-12T06:00:00Z"


def test_max_days_caps_lookback(cfg, tmp_path):
    routes = {"https://wp.example/": wordpress_feed(WP)}
    c, conn, f = make(cfg, tmp_path, routes, max_days_back=2)
    r = c.run(only="rss", source_filter="WP").results[0]
    assert r.new == 3  # 0h, 20h, 40h ago; 60h is past 2 days
    assert r.older >= 1
    assert r.pages == 2  # page 1 (0-40h) is all inside 2 days, so it reads page 2 to find the cutoff


def test_max_days_reads_until_cutoff(cfg, tmp_path):
    routes = {"https://wp.example/": wordpress_feed(WP)}
    c, conn, f = make(cfg, tmp_path, routes, max_days_back=2)
    c.run(only="rss", source_filter="WP")
    assert any("paged=2" in u for u in f.calls)
    assert not any("paged=3" in u for u in f.calls)


def test_feed_that_ignores_paging(cfg, tmp_path):
    items = [item(["Senate passes budget bill", "Typhoon nears Bicol region", "Peso weakens against dollar"][i], f"https://static.example/a{i}", 10 * i) for i in range(3)]
    routes = {"https://static.example/": static_feed(items)}
    c, conn, f = make(cfg, tmp_path, routes)
    r = c.run(only="rss", source_filter="Static").results[0]
    assert r.new == 3 and r.pages == 1
    assert "only reaches back to" in r.note


def test_keyword_filter_on_general_outlet(cfg, tmp_path):
    items = [
        item("Pinoy chef opens restaurant in Seattle", "https://general.example/1", 1, desc="food"),
        item("Korean drama tops charts", "https://general.example/2", 2, desc="kdrama news"),
    ]
    routes = {"https://general.example/": static_feed(items)}
    c, conn, f = make(cfg, tmp_path, routes)
    r = c.run(only="rss", source_filter="General").results[0]
    assert r.new == 1 and r.filtered == 1


def test_google_news_dedupes_against_rss_and_uses_lookback(cfg, tmp_path):
    gn_items = [
        item("Daly City council honors Filipino veterans - WP Outlet", "https://news.google.com/rss/articles/abc", 20,
             src='<source url="https://wp.example">WP Outlet</source>'),
        item("Totally different Filipino American festival - Some Paper", "https://news.google.com/rss/articles/def", 5,
             src='<source url="https://somepaper.com">Some Paper</source>'),
        item("Old story - Some Paper", "https://news.google.com/rss/articles/old", 24 * 9,
             src='<source url="https://somepaper.com">Some Paper</source>'),
    ]
    routes = {"https://wp.example/": wordpress_feed(WP), "https://news.google.com/": static_feed(gn_items)}
    c, conn, f = make(cfg, tmp_path, routes)
    s = c.run()
    gn = [r for r in s.results if r.kind == "google_news"]
    assert {r.label for r in gn} == {"kw:community", "site:No Feed Outlet"}
    first = gn[0]
    assert first.duplicates == 1 and first.new == 1 and first.older == 1
    assert "when%3A7d" in f.calls[-2] or "when:7d" in f.calls[-2]
    row = conn.execute("SELECT * FROM stories WHERE title LIKE 'Totally%'").fetchone()
    assert row["outlet"] == "Some Paper" and row["tier"] is None
    dup = conn.execute("SELECT * FROM stories WHERE url LIKE '%abc'").fetchone()
    assert dup["duplicate_of"] is not None
    assert dup["tier"] == 1  # matched wp.example to WP Outlet


def test_error_does_not_advance_last_success(cfg, tmp_path):
    routes = {"https://wp.example/": lambda u: Response(500)}
    c, conn, f = make(cfg, tmp_path, routes)
    s = c.run(only="rss", source_filter="WP")
    assert s.errors == 1
    st = conn.execute("SELECT * FROM fetch_state WHERE key='https://wp.example/feed/'").fetchone()
    assert st["last_success_at"] is None and "500" in st["last_error"]


def test_known_urls_not_reinserted(cfg, tmp_path):
    routes = {"https://wp.example/": wordpress_feed(WP)}
    c, conn, f = make(cfg, tmp_path, routes)
    c.run(only="rss", source_filter="WP")
    c2 = Collector(cfg, conn, fetcher=FakeFetcher(routes), now=NOW + timedelta(minutes=5),
                   sleep=lambda s: None, log=lambda m: None)
    r = c2.run(only="rss", source_filter="WP").results[0]
    assert r.new == 0 and r.known >= 1
    assert conn.execute("SELECT COUNT(*) FROM stories").fetchone()[0] == 9


def test_canonical_url():
    assert canonical_url("https://www.Example.com/a/b/?utm_source=x&id=2#frag") == "https://example.com/a/b?id=2"
    assert canonical_url("https://example.com/story/amp/") == "https://example.com/story"


def test_report(cfg, tmp_path):
    routes = {"https://wp.example/": wordpress_feed(WP), "https://news.google.com/": static_feed([])}
    c, conn, f = make(cfg, tmp_path, routes)
    c.run()
    md, csv_path = write_report(conn, tmp_path / "reports", days=14, now=NOW)
    text = md.read_text()
    assert "9 unique stories" in text and "WP Outlet" in text
    assert csv_path.read_text().count("\n") == 10
