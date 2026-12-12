"""URL, title, date and text clean-up shared by every channel."""
from __future__ import annotations

import calendar
import html
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

_TRACKING = re.compile(r"^(utm_|fbclid$|gclid$|mc_cid$|mc_eid$|ref$|ref_src$|cmpid$|ocid$|sr_share$)", re.I)


def canonical_url(url: str) -> str:
    """Strip tracking params, fragments, www., AMP suffixes and trailing slashes."""
    p = urlparse(url.strip())
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host.startswith("amp."):
        host = host[4:]
    path = re.sub(r"/amp/?$", "", p.path or "/")
    path = path.rstrip("/") or "/"
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=False) if not _TRACKING.match(k)]
    q.sort()
    return urlunparse(("https", host, path, "", urlencode(q), ""))


def host_of(url: str) -> str:
    h = (urlparse(url).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def norm_title(title: str) -> str:
    t = html.unescape(title or "").lower()
    t = re.sub(r"[‘’“”'\"`]", "", t)
    t = re.sub(r"[^\w\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def split_gnews_title(title: str, outlet: str | None) -> str:
    """Google News titles end with ' - Outlet'. Remove it."""
    if outlet and title.endswith(" - " + outlet):
        return title[: -len(outlet) - 3].strip()
    m = re.match(r"^(.*) - [^-]{2,60}$", title)
    return m.group(1).strip() if m else title


def entry_datetime(entry) -> datetime | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        st = entry.get(key)
        if st:
            try:
                return datetime.fromtimestamp(calendar.timegm(st), tz=timezone.utc)
            except (OverflowError, ValueError):
                continue
    return None


class _Stripper(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in ("p", "br", "div", "li", "h1", "h2", "h3", "h4"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def strip_html(s: str) -> str:
    if not s:
        return ""
    p = _Stripper()
    try:
        p.feed(s)
        p.close()
        text = "".join(p.parts)
    except Exception:
        text = re.sub(r"<[^>]+>", " ", s)
    text = re.sub(r"The post .{0,200} appeared first on .{0,100}\.?\s*$", "", text.strip())
    return re.sub(r"\s+", " ", text).strip()


def first_words(text: str, n: int) -> str:
    words = text.split()
    return " ".join(words[:n]) + (" …" if len(words) > n else "")


def entry_text(entry) -> str:
    """Longest text the feed offers: full content if present, else summary."""
    best = ""
    for c in entry.get("content") or []:
        v = c.get("value") or ""
        if len(v) > len(best):
            best = v
    s = entry.get("summary") or ""
    if len(s) > len(best):
        best = s
    return strip_html(best)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
