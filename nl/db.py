"""SQLite store. One file; created on first use."""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS stories (
    id             INTEGER PRIMARY KEY,
    canonical_url  TEXT NOT NULL UNIQUE,
    url            TEXT NOT NULL,
    title          TEXT NOT NULL,
    norm_title     TEXT NOT NULL,
    outlet         TEXT,
    source_name    TEXT,          -- configured source it matched, if any
    tier           INTEGER,       -- from sources.yaml; NULL = outlet not in our list
    channel        TEXT NOT NULL, -- 'rss' or 'google_news'
    query          TEXT,          -- feed URL or Google News query that found it
    published_at   TEXT,          -- ISO 8601 UTC; NULL if the feed gave no date
    first_seen_at  TEXT NOT NULL,
    author         TEXT,
    summary        TEXT,          -- first N words of the item's text, HTML stripped
    keyword_hits   TEXT,          -- comma-separated filter_terms found
    duplicate_of   INTEGER REFERENCES stories(id),
    run_id         INTEGER REFERENCES runs(id)
);
CREATE INDEX IF NOT EXISTS stories_published ON stories(published_at);
CREATE INDEX IF NOT EXISTS stories_seen ON stories(first_seen_at);

-- One row per feed URL or Google News query: drives "read back to the last run".
CREATE TABLE IF NOT EXISTS fetch_state (
    key              TEXT PRIMARY KEY,
    kind             TEXT NOT NULL,  -- 'rss' or 'google_news'
    label            TEXT,
    last_success_at  TEXT,
    last_attempt_at  TEXT,
    etag             TEXT,
    modified         TEXT,
    last_status      TEXT,
    last_error       TEXT,
    last_items       INTEGER,
    last_new         INTEGER,
    last_pages       INTEGER,
    last_note        TEXT
);

CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    max_days_back INTEGER,
    new_stories   INTEGER DEFAULT 0,
    duplicates    INTEGER DEFAULT 0,
    errors        INTEGER DEFAULT 0
);
"""


def connect(path: str | Path) -> sqlite3.Connection:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(stories)")}
    if "picked" not in cols:  # added for the web app; older databases get it on first open
        conn.execute("ALTER TABLE stories ADD COLUMN picked INTEGER NOT NULL DEFAULT 0")
        conn.commit()
    return conn
