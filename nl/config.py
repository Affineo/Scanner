"""Loads the YAML/Markdown config that every stage reads."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import yaml

DEFAULTS_DIR = Path(__file__).resolve().parent / "defaults"
DEFAULT_CONFIG_DIR = DEFAULTS_DIR / "filipino-american"


@dataclass
class Source:
    name: str
    tier: int
    feeds: list[str]
    fallback_site: str | None = None
    feed_status: str = "not_checked"
    keyword_filter: bool = False
    label: str | None = None
    needs_second_source: bool = False

    def domains(self) -> set[str]:
        """Host names that identify this outlet (used to tag Google News results)."""
        out = set()
        for u in self.feeds:
            out.add(_host(u))
        if self.fallback_site:
            out.add(_host("https://" + self.fallback_site))
        return {d for d in out if d}


def _host(url: str) -> str:
    h = (urlparse(url).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


@dataclass
class Config:
    dir: Path
    settings: dict
    sources: list[Source]
    discovery: dict
    keywords: dict
    filter_terms: list[str] = field(default_factory=list)
    ranker: dict = field(default_factory=dict)
    rubric: str = ""
    tiers: dict = field(default_factory=dict)

    def section_ids(self) -> list[str]:
        return [s["id"] for s in self.ranker.get("sections") or []]

    def flag_ids(self) -> list[str]:
        return [f["id"] for f in self.ranker.get("flags") or []]

    @property
    def lookback(self) -> dict:
        return self.settings.get("lookback", {})

    def tier_for_host(self, host: str) -> tuple[str | None, int | None]:
        """Match a host (e.g. 'news.abs-cbn.com') to a configured source."""
        host = host.lower()
        if host.startswith("www."):
            host = host[4:]
        for s in self.sources:
            for d in s.domains():
                base = d.split("/")[0]
                if host == base or host.endswith("." + base):
                    return s.name, s.tier
        return None, None

    def google_news_queries(self) -> list[tuple[str, str]]:
        """(label, query) pairs: keyword groups, plus site: searches for outlets without a feed."""
        out: list[tuple[str, str]] = []
        for group, terms in (self.keywords.get("query_groups") or {}).items():
            for t in terms or []:
                out.append((f"kw:{group}", t))
        for s in self.sources:
            if not s.feeds and s.fallback_site:
                out.append((f"site:{s.name}", f"site:{s.fallback_site}"))
        return out


RANKER_DEFAULTS = {
    "version": 1,
    "audience": "",
    "engagement_guide": "",
    "sections": [],
    "flags": [],
    "weights": {"engagement": 0.40, "relevance": 0.35, "impact": 0.25},
    "bonus": {"tiers": [], "points": 0},
    "off_topic_relevance": 1,
}


def load_config(config_dir: str | Path | None = None) -> Config:
    d = Path(config_dir) if config_dir else DEFAULT_CONFIG_DIR
    settings = yaml.safe_load((d / "settings.yaml").read_text()) or {}
    src = yaml.safe_load((d / "sources.yaml").read_text()) or {}
    kw = yaml.safe_load((d / "keywords.yaml").read_text()) or {}
    ranker = dict(RANKER_DEFAULTS)
    if (d / "ranker.yaml").exists():
        ranker.update(yaml.safe_load((d / "ranker.yaml").read_text()) or {})
    rubric = (d / "rubric.md").read_text() if (d / "rubric.md").exists() else ""
    sources = []
    for s in src.get("sources", []):
        sources.append(
            Source(
                name=s["name"],
                tier=int(s.get("tier", 2)),
                feeds=list(s.get("feeds") or []),
                fallback_site=s.get("fallback_site"),
                feed_status=s.get("feed_status", "not_checked"),
                keyword_filter=bool(s.get("keyword_filter", False)),
                label=s.get("label"),
                needs_second_source=bool(s.get("needs_second_source", False)),
            )
        )
    terms = list(kw.get("filter_terms") or [])
    return Config(
        dir=d,
        settings=settings,
        sources=sources,
        discovery=src.get("discovery", {}),
        keywords=kw,
        filter_terms=terms,
        ranker=ranker,
        rubric=rubric,
        tiers={int(k): str(v) for k, v in (src.get("tiers") or {}).items()},
    )


def compile_terms(terms: list[str]) -> list[tuple[str, re.Pattern]]:
    return [(t, re.compile(r"(?<![\w-])" + re.escape(t) + r"(?![\w-])", re.I)) for t in terms]
