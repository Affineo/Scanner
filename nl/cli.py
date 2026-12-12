"""Command line: python -m nl <command>"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import db
from .collect import Collector
from .config import load_config
from .profiles import Profiles
from .report import status_lines, write_report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="nl", description="Newsletter reader")
    ap.add_argument("--profile", help="saved configuration to use (default: the one open in the app)")
    ap.add_argument("--config", help="use this config folder instead of a saved configuration")
    ap.add_argument("--db", help="SQLite file (default: the configuration's own)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("collect", help="read feeds and Google News into the database")
    c.add_argument("--max-days", type=int, help="never read further back than this (overrides settings)")
    c.add_argument("--only", choices=["rss", "gnews"], help="run one channel only")
    c.add_argument("--source", help="only sources / queries whose name contains this text")

    r = sub.add_parser("report", help="write a Markdown summary and a CSV of recent stories")
    r.add_argument("--days", type=int, default=14)
    r.add_argument("--out", help="folder (default: reports/)")

    sub.add_parser("status", help="show each feed's last read and any errors")

    sub.add_parser("profiles", help="list saved configurations")

    w = sub.add_parser("web", help="open the app in your browser")
    w.add_argument("--port", type=int, default=8765)
    w.add_argument("--no-browser", action="store_true")

    sub.add_parser("app", help="open the app in its own window (needs pywebview)")

    a = ap.parse_args(argv)
    if a.cmd == "web":
        from .web import serve
        serve(a.port, not a.no_browser)
        return 0
    if a.cmd == "app":
        from .desktop import main as desktop_main
        return desktop_main()
    profiles = Profiles()
    if a.cmd == "profiles":
        cur = profiles.current()
        for p in profiles.list():
            print(("* " if p["id"] == cur else "  ") + f"{p['id']}: {p['name']}")
        return 0
    if a.config:
        cfg = load_config(a.config)
        db_path = a.db or "data/newsletter.db"
    else:
        pid = a.profile or profiles.current()
        cfg = profiles.config(pid)
        db_path = a.db or profiles.db_path(pid)
    conn = db.connect(db_path)

    if a.cmd == "collect":
        col = Collector(cfg, conn, max_days_back=a.max_days)
        print(f"Collecting (max {col.max_days} days back)…")
        s = col.run(only=a.only, source_filter=a.source)
        print(f"\nDone: {s.new} new stories, {s.duplicates} duplicates, {s.errors} errors.")
        if s.capped:
            print("Stopped early: hit limits.max_new_stories_per_run.")
        return 1 if s.errors and not s.new else 0

    if a.cmd == "report":
        md, csv_path = write_report(conn, a.out or cfg.settings.get("reports_dir", "reports"), a.days)
        print(f"Wrote {md}\nWrote {csv_path}")
        return 0

    if a.cmd == "status":
        print("\n".join(status_lines(conn)))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
