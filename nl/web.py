"""A small local web app around the reader. Runs only on this computer (127.0.0.1).

Start:  python -m nl web        (or double-click the Start launcher)
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import webbrowser
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import db
from . import score
from .collect import Collector, HttpFetcher
from .normalize import entry_datetime, iso
from .profiles import ProfileError, Profiles, read_editable, write_editable

STATIC = Path(__file__).resolve().parent / "static"
DESKTOP = {"on": False, "window": None}  # set by nl.desktop when running in its own window
MAX_IMPORT_BYTES = 2 * 1024 ** 3


class Job:
    """One run at a time (collect or score), in a background thread."""

    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.log: list[str] = []
        self.result: dict | None = None
        self.started_at: str | None = None

    def start(self, fn, *args) -> bool:
        """fn(log, *args) -> result dict"""
        with self.lock:
            if self.running:
                return False
            self.running = True
            self.log = []
            self.result = None
            self.started_at = iso(datetime.now(timezone.utc))
        threading.Thread(target=self._run, args=(fn, args), daemon=True).start()
        return True

    def _run(self, fn, args):
        try:
            self.result = fn(self.log.append, *args)
        except Exception as e:
            self.result = {"error": f"{type(e).__name__}: {e}"}
            self.log.append(f"Stopped: {e}")
        finally:
            self.running = False

    def snapshot(self) -> dict:
        return {"running": self.running, "log": self.log[-400:], "result": self.result, "started_at": self.started_at}


class App:
    def __init__(self, home=None):
        self.profiles = Profiles(home)
        self.data_dir = self.profiles.home  # API key lives here, shared by all profiles
        self.job = Job()
        self.score_job = Job()
        self.open(self.profiles.current())

    def open(self, pid: str):
        self.profiles.path(pid)
        self.pid = pid
        self.reload()
        self.profiles.set_current(pid)

    def reload(self):
        self.cfg = self.profiles.config(self.pid)
        self.db_path = str(self.profiles.db_path(self.pid))
        conn = db.connect(self.db_path)  # create / migrate
        score.ensure_schema(conn)
        conn.close()

    def busy(self) -> bool:
        return self.job.running or self.score_job.running

    def switch(self, pid: str):
        if self.busy():
            raise ProfileError("Wait for collecting or grading to finish before switching.")
        self.open(pid)
        self.job, self.score_job = Job(), Job()

    # ---- background work

    def do_collect(self, log, max_days, only):
        conn = self.connect()
        try:
            col = Collector(self.cfg, conn, max_days_back=max_days, log=log)
            log(f"Reading feeds, up to {col.max_days} days back…")
            s = col.run(only=only)
            log(f"Done: {s.new} new stories, {s.duplicates} duplicates, {s.errors} errors.")
            return {"new": s.new, "duplicates": s.duplicates, "errors": s.errors, "capped": s.capped}
        finally:
            conn.close()

    def score_plan(self, days: int, model: str, rescore: bool) -> dict:
        if model not in score.MODELS:
            model = score.DEFAULT_MODEL
        with self.connect() as conn:
            n = len(score.candidates(conn, days, score.rubric_version(self.cfg), model, rescore))
        plans = {m: score.plan(n, m).est_cost_usd for m in score.MODELS}
        return {"count": n, "model": model, "estimates": plans,
                "models": [{"id": k, "label": v["label"]} for k, v in score.MODELS.items()],
                "default_model": score.DEFAULT_MODEL,
                "has_credentials": score.has_credentials(self.data_dir)}

    def do_score(self, log, days, model, rescore):
        with self.connect() as conn:
            rows = score.candidates(conn, days, score.rubric_version(self.cfg), model, rescore)
        if not rows:
            log("Nothing to score: every story in this period already has a score.")
            return {"scored": 0, "failed": 0, "cost_usd": 0}
        s = score.Scorer(self.cfg, self.db_path, self.data_dir, model=model, log=log)
        return s.run(rows)

    def connect(self):
        return db.connect(self.db_path)

    # ---- data

    def stories(self, days: int) -> list[dict]:
        since = iso(datetime.now(timezone.utc) - timedelta(days=days))
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT s.id, s.title, s.url, s.outlet, s.tier, s.channel, s.published_at, s.first_seen_at,
                          s.summary, s.keyword_hits, s.duplicate_of, s.picked, s.query,
                          (SELECT COUNT(*) FROM stories d WHERE d.duplicate_of = s.id) AS similar,
                          sc.score, sc.relevance, sc.impact, sc.engagement, sc.section, sc.flags AS score_flags,
                          sc.reason, sc.model AS score_model, sc.rubric_version
                   FROM stories s LEFT JOIN scores sc ON sc.story_id = s.id
                   WHERE COALESCE(s.published_at, s.first_seen_at) >= ? OR s.picked = 1
                   ORDER BY COALESCE(s.published_at, s.first_seen_at) DESC""",
                (since,),
            ).fetchall()
            return [dict(r) for r in rows]

    def similar(self, sid: int) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, title, url, outlet, published_at FROM stories WHERE duplicate_of=? ORDER BY published_at",
                (sid,),
            ).fetchall()
            return [dict(r) for r in rows]

    def feeds(self) -> list[dict]:
        keys = {u for s in self.cfg.sources for u in s.feeds} | {"gnews:" + q for _, q in self.cfg.google_news_queries()}
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM fetch_state ORDER BY kind DESC, label").fetchall()
            out = [dict(r) for r in rows if r["key"] in keys]
        have = {r["key"] for r in out}
        for s in self.cfg.sources:  # list configured feeds that haven't been read yet
            for u in s.feeds:
                if u not in have:
                    out.append({"key": u, "kind": "rss", "label": s.name, "last_status": "not read yet"})
        return out

    def set_pick(self, sid: int, picked: bool):
        with self.connect() as conn:
            conn.execute("UPDATE stories SET picked=? WHERE id=?", (1 if picked else 0, sid))

    def clear_picks(self):
        with self.connect() as conn:
            conn.execute("UPDATE stories SET picked=0 WHERE picked=1")

    def picks_csv(self) -> str:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT s.published_at, s.outlet, s.tier, sc.score, sc.section, s.title, s.url, sc.reason, s.summary "
                "FROM stories s LEFT JOIN scores sc ON sc.story_id = s.id WHERE s.picked=1 "
                "ORDER BY s.published_at DESC"
            ).fetchall()
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["published_at", "outlet", "tier", "score", "section", "title", "url", "reason", "summary"])
        for r in rows:
            w.writerow(list(r))
        return buf.getvalue()

    def info(self) -> dict:
        with self.connect() as conn:
            last = conn.execute("SELECT MAX(finished_at) FROM runs").fetchone()[0]
            total = conn.execute("SELECT COUNT(*) FROM stories").fetchone()[0]
        lb = self.cfg.lookback
        return {
            "profile": {"id": self.pid, "name": self.profiles.name(self.pid)},
            "profiles": self.profiles.list(),
            "last_run": last,
            "total_stories": total,
            "max_days_back": lb.get("max_days_back", 14),
            "sources": len(self.cfg.sources),
            "queries": len(self.cfg.google_news_queries()),
            "filter_terms": len(self.cfg.filter_terms),
            "tiers": {str(k): v for k, v in self.cfg.tiers.items()},
            "sections": {s["id"]: s.get("label") or s["id"] for s in self.cfg.ranker.get("sections") or []},
            "flags": {f["id"]: f.get("label") or f["id"] for f in self.cfg.ranker.get("flags") or []},
            "rubric_version": score.rubric_version(self.cfg),
            "data_folder": str(self.profiles.home),
            "desktop": DESKTOP["on"],
        }

    # ---- settings

    def config(self) -> dict:
        return {"profile": {"id": self.pid, "name": self.profiles.name(self.pid)},
                **read_editable(self.profiles.path(self.pid))}

    def save_config(self, part: str, data: dict) -> dict:
        if self.busy():
            raise ProfileError("Wait for collecting or grading to finish before changing settings.")
        res = write_editable(self.profiles.path(self.pid), part, data)
        self.reload()
        if res.get("weights_changed"):
            with self.connect() as conn:
                res["rescored"] = score.recompute(conn, self.cfg)
        return res

    def test_feed(self, url: str) -> dict:
        import feedparser

        if not re.match(r"https?://", url or ""):
            return {"ok": False, "error": "Feed addresses start with http:// or https://"}
        s = self.cfg.settings
        f = HttpFetcher(s.get("http", {}).get("user_agent", "NewsletterReader/1.0"), 15)
        try:
            r = f.get(url)
        except Exception as e:
            return {"ok": False, "error": f"Couldn't reach it: {type(e).__name__}"}
        if r.status >= 400:
            return {"ok": False, "error": f"The site answered HTTP {r.status}."}
        p = feedparser.parse(r.content)
        if not p.entries:
            return {"ok": False, "error": "Reached it, but it isn't a feed (no items found). Try the site's /feed or /rss address."}
        dates = [d for d in (entry_datetime(e) for e in p.entries) if d]
        return {"ok": True, "title": p.feed.get("title") or "", "items": len(p.entries),
                "newest": iso(max(dates)) if dates else None, "latest_headline": p.entries[0].get("title", "")}


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # keep the terminal quiet
            pass

        def _send(self, body, ctype="application/json", status=HTTPStatus.OK, extra=None):
            data = body if isinstance(body, bytes) else (
                json.dumps(body).encode() if ctype == "application/json" else body.encode())
            self.send_response(status)
            self.send_header("Content-Type", ctype + ("; charset=utf-8" if not ctype.startswith("image") else ""))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}") if n else {}

        def _same_origin(self) -> bool:
            # Only the page served by this app may change data.
            origin = self.headers.get("Origin")
            host = self.headers.get("Host", "")
            return origin is None or origin in (f"http://{host}",)

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path in ("/", "/index.html"):
                return self._send((STATIC / "index.html").read_bytes(), "text/html")
            if u.path == "/api/info":
                return self._send(app.info())
            if u.path == "/api/config":
                return self._send(app.config())
            if u.path == "/api/stories":
                days = int(q.get("days", ["14"])[0])
                return self._send(app.stories(days))
            if u.path == "/api/similar":
                return self._send(app.similar(int(q["id"][0])))
            if u.path == "/api/feeds":
                return self._send(app.feeds())
            if u.path == "/api/collect":
                return self._send(app.job.snapshot())
            if u.path == "/api/score/plan":
                return self._send(app.score_plan(int(q.get("days", ["14"])[0]),
                                                 q.get("model", [score.DEFAULT_MODEL])[0],
                                                 q.get("rescore", ["0"])[0] == "1"))
            if u.path == "/api/score":
                return self._send(app.score_job.snapshot())
            if u.path == "/api/picks.csv":
                name = f"picks-{datetime.now():%Y-%m-%d}.csv"
                return self._send(app.picks_csv(), "text/csv",
                                  extra={"Content-Disposition": f'attachment; filename="{name}"'})
            self._send({"error": "not found"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self):
            if not self._same_origin():
                return self._send({"error": "forbidden"}, status=HTTPStatus.FORBIDDEN)
            u = urlparse(self.path)
            if u.path == "/api/import-db":
                return self._import_db()
            try:
                b = self._body()
                r = self._post(u.path, b)
            except ProfileError as e:
                return self._send({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
            if r is not None:
                return self._send(r)
            if u.path == "/api/collect":
                md = b.get("max_days")
                md = int(md) if md not in (None, "") else None
                only = b.get("only") or None
                ok = app.job.start(app.do_collect, md, only)
                return self._send({"started": ok, **app.job.snapshot()})
            if u.path == "/api/score":
                model = b.get("model") or score.DEFAULT_MODEL
                if model not in score.MODELS:
                    return self._send({"error": "unknown model"}, status=HTTPStatus.BAD_REQUEST)
                if not score.has_credentials(app.data_dir):
                    return self._send({"error": "no API key"}, status=HTTPStatus.BAD_REQUEST)
                ok = app.score_job.start(app.do_score, int(b.get("days") or 14), model, bool(b.get("rescore")))
                return self._send({"started": ok, **app.score_job.snapshot()})
            if u.path == "/api/key":
                key = (b.get("key") or "").strip()
                if not key.startswith("sk-ant-"):
                    return self._send({"error": "That doesn't look like an Anthropic API key (they start with sk-ant-)."},
                                      status=HTTPStatus.BAD_REQUEST)
                score.save_key(app.data_dir, key)
                return self._send({"ok": True})
            if u.path == "/api/pick":
                app.set_pick(int(b["id"]), bool(b.get("picked")))
                return self._send({"ok": True})
            if u.path == "/api/clear-picks":
                app.clear_picks()
                return self._send({"ok": True})
            self._send({"error": "not found"}, status=HTTPStatus.NOT_FOUND)

        def _post(self, path, b):
            """Settings and profile routes. Returns a reply dict, or None if not one of these."""
            if path == "/api/profiles/switch":
                app.switch(b.get("id"))
                return {"ok": True}
            if path == "/api/profiles/create":
                if app.busy():
                    raise ProfileError("Wait for collecting or grading to finish first.")
                pid = app.profiles.create(b.get("name"), template=b.get("template") or None,
                                          copy_from=b.get("copy_from") or None)
                app.switch(pid)
                return {"ok": True, "id": pid}
            if path == "/api/profiles/rename":
                app.profiles.rename(b.get("id") or app.pid, b.get("name"))
                return {"ok": True}
            if path == "/api/profiles/delete":
                if app.busy():
                    raise ProfileError("Wait for collecting or grading to finish first.")
                app.profiles.delete(b.get("id"))
                app.open(app.profiles.current())
                return {"ok": True}
            if path == "/api/config":
                return {"ok": True, **app.save_config(b.get("part"), b.get("data") or {})}
            if path == "/api/test-feed":
                return app.test_feed((b.get("url") or "").strip())
            if path == "/api/open-folder":
                folder = str(app.profiles.home)
                if sys.platform == "darwin":
                    subprocess.Popen(["open", folder])
                elif sys.platform.startswith("win"):
                    os.startfile(folder)  # type: ignore[attr-defined]
                else:
                    subprocess.Popen(["xdg-open", folder])
                return {"ok": True}
            if path == "/api/open-url":
                url = b.get("url") or ""
                if re.match(r"https?://", url):
                    webbrowser.open(url)
                return {"ok": True}
            if path == "/api/quit":
                threading.Timer(0.3, lambda: os._exit(0)).start()
                return {"ok": True}
            return None

        def _import_db(self):
            n = int(self.headers.get("Content-Length") or 0)
            if not n or n > MAX_IMPORT_BYTES:
                return self._send({"error": "Choose a database file to import."}, status=HTTPStatus.BAD_REQUEST)
            if app.busy():
                return self._send({"error": "Wait for collecting or grading to finish first."}, status=HTTPStatus.BAD_REQUEST)
            fd, tmp = tempfile.mkstemp(suffix=".db", dir=app.profiles.home)
            try:
                with os.fdopen(fd, "wb") as f:
                    left = n
                    while left:
                        chunk = self.rfile.read(min(left, 1 << 20))
                        if not chunk:
                            break
                        f.write(chunk)
                        left -= len(chunk)
                count = app.profiles.import_db(app.pid, Path(tmp))
                app.reload()
                return self._send({"ok": True, "stories": count})
            except ProfileError as e:
                return self._send({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
            finally:
                Path(tmp).unlink(missing_ok=True)

    return Handler


def start_server(port: int = 8765, home=None):
    """Start the app's server in a background thread. Returns (server, url)."""
    app = App(home)
    srv = None
    for p in range(port, port + 20):  # skip a port that's already in use
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), make_handler(app))
            port = p
            break
        except OSError:
            continue
    if srv is None:
        raise SystemExit(f"No free port found between {port} and {port + 19}.")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{port}/"


def serve(port: int = 8765, open_browser: bool = True, home=None):
    """Browser mode (python -m nl web): serve, open the default browser, run until Ctrl+C."""
    srv, url = start_server(port, home)
    print(f"Newsletter reader is running at {url}")
    print("Leave this window open while you use it. Close it (or press Ctrl+C) to stop.")
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
        srv.server_close()
