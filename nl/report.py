"""Readable output of what the reader collected, so Chris can judge it."""
from __future__ import annotations

import csv
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .normalize import iso


def write_report(conn: sqlite3.Connection, out_dir: str | Path, days: int = 14,
                 now: datetime | None = None) -> tuple[Path, Path]:
    now = now or datetime.now(timezone.utc)
    since = iso(now - timedelta(days=days))
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%Y-%m-%d")

    rows = conn.execute(
        """SELECT s.*, (SELECT COUNT(*) FROM stories d WHERE d.duplicate_of = s.id) AS also_covered_by
           FROM stories s
           WHERE COALESCE(s.published_at, s.first_seen_at) >= ?
           ORDER BY COALESCE(s.published_at, s.first_seen_at) DESC""",
        (since,),
    ).fetchall()

    csv_path = out / f"stories-{stamp}.csv"
    cols = ["id", "published_at", "channel", "tier", "outlet", "title", "url", "keyword_hits",
            "duplicate_of", "also_covered_by", "query", "summary"]
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(cols + ["pick"])
        for r in rows:
            w.writerow([r[c] for c in cols] + [""])

    primary = [r for r in rows if r["duplicate_of"] is None]
    dups = len(rows) - len(primary)
    state = conn.execute("SELECT * FROM fetch_state ORDER BY kind, label").fetchall()

    md = [f"# Reader results, last {days} days (as of {now:%Y-%m-%d %H:%M} UTC)", ""]
    md.append(f"{len(primary)} unique stories ({dups} more were duplicates of these). "
              f"Full list with summaries: `{csv_path.name}`.")
    md += ["", "## Stories by outlet", "", "| Outlet | Tier | Channel | Unique stories |", "| --- | --- | --- | --- |"]
    counts: dict[tuple, int] = {}
    for r in primary:
        k = (r["outlet"] or "unknown", r["tier"], r["channel"])
        counts[k] = counts.get(k, 0) + 1
    for (outlet, tier, ch), n in sorted(counts.items(), key=lambda kv: -kv[1]):
        md.append(f"| {outlet} | {tier if tier is not None else 'not in list'} | {ch} | {n} |")

    md += ["", "## Feed and query health", "",
           "| Feed / query | Status | Last read (UTC) | Items | New | Pages | Note |",
           "| --- | --- | --- | --- | --- | --- | --- |"]
    for s in state:
        label = s["label"] if s["kind"] == "rss" else f"Google News: {s['key'][6:]}"
        note = s["last_error"] or s["last_note"] or ""
        md.append(f"| {label} | {s['last_status']} | {(s['last_attempt_at'] or '')[:16]} | "
                  f"{s['last_items'] or 0} | {s['last_new'] or 0} | {s['last_pages'] or 0} | {note} |")

    md += ["", "## Newest 60 unique stories", ""]
    for r in primary[:60]:
        when = (r["published_at"] or r["first_seen_at"])[:10]
        more = f" (+{r['also_covered_by']} similar)" if r["also_covered_by"] else ""
        md.append(f"- {when} · **{r['outlet']}** · [{r['title']}]({r['url']}){more}")

    md_path = out / f"report-{stamp}.md"
    md_path.write_text("\n".join(md) + "\n", encoding="utf-8")
    return md_path, csv_path


def status_lines(conn: sqlite3.Connection) -> list[str]:
    out = []
    for s in conn.execute("SELECT * FROM fetch_state ORDER BY kind, label"):
        label = s["label"] if s["kind"] == "rss" else s["key"]
        out.append(f"{label[:45]:<45} {s['last_status'] or '':<12} last ok {(s['last_success_at'] or 'never')[:16]:<16} "
                   f"{(s['last_error'] or s['last_note'] or '')}")
    n = conn.execute("SELECT COUNT(*), SUM(duplicate_of IS NULL) FROM stories").fetchone()
    out.append(f"\n{n[0]} stories stored, {n[1] or 0} unique.")
    return out
