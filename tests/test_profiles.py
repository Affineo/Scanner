"""Profiles, the settings editor and the app's HTTP routes (offline: feeds come from a local server)."""
from __future__ import annotations

import json
import shutil
import sqlite3
import threading
import urllib.request
from email.utils import format_datetime
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from nl import db, score
from nl.profiles import DEFAULT_PROFILE, ProfileError, Profiles, read_editable, write_editable


def test_first_start_seeds_filipino_profile(tmp_path):
    p = Profiles(tmp_path)
    assert [x["id"] for x in p.list()] == [DEFAULT_PROFILE]
    cfg = p.config(DEFAULT_PROFILE)
    assert len(cfg.sources) == 26 and "sa_amerika" in cfg.section_ids()
    assert "showbiz" in cfg.section_ids() and "unconfirmed_rumor" in cfg.flag_ids()
    assert score.rubric_version(cfg) == "3"
    assert p.current() == DEFAULT_PROFILE


def test_create_copy_blank_rename_delete(tmp_path):
    p = Profiles(tmp_path)
    a = p.create("Bay Area housing", template="blank")
    assert a == "bay-area-housing" and p.config(a).sources == []
    b = p.create("Fil-Am copy", copy_from=DEFAULT_PROFILE)
    assert len(p.config(b).sources) == 26
    with pytest.raises(ProfileError):
        p.create("bay area HOUSING")
    p.rename(a, "Housing")
    assert p.name(a) == "Housing"
    p.set_current(a)
    p.delete(a)
    assert a not in [x["id"] for x in p.list()] and p.current() != a
    assert any((tmp_path / "deleted").iterdir())  # kept, not erased
    with pytest.raises(ProfileError):
        p.path("../etc")


def test_editing_round_trips_and_validates(tmp_path):
    p = Profiles(tmp_path)
    d = p.path(DEFAULT_PROFILE)
    e = read_editable(d)
    # unchanged save keeps the rubric version
    r = write_editable(d, "ranking", e["ranking"])
    assert not r["ranking_changed"] and not r["weights_changed"] and p.config(DEFAULT_PROFILE).ranker["version"] == 3
    # weights only: no new version, but weights_changed
    e["ranking"]["weights"] = {"engagement": 1, "relevance": 1, "impact": 1}
    r = write_editable(d, "ranking", e["ranking"])
    assert r["weights_changed"] and not r["ranking_changed"]
    # rubric text: new version
    e["ranking"]["rubric"] += "\nPrefer stories from Hawaii."
    e["ranking"]["sections"].append({"id": "", "label": "Sports & games"})
    r = write_editable(d, "ranking", e["ranking"])
    cfg = p.config(DEFAULT_PROFILE)
    assert r["ranking_changed"] and cfg.ranker["version"] == 4 and "sports_games" in cfg.section_ids()

    e["topic"]["groups"] = [{"name": "Housing Costs", "queries": "rent control\n\n\"eviction\" Oakland"}]
    e["topic"]["filter_terms"] = ["rent", "eviction"]
    write_editable(d, "topic", e["topic"])
    cfg = p.config(DEFAULT_PROFILE)
    assert ("kw:housing_costs", '"eviction" Oakland') in cfg.google_news_queries()
    assert cfg.filter_terms == ["rent", "eviction"]
    assert "local_terms" in yaml.safe_load((d / "keywords.yaml").read_text())  # untouched keys kept

    e["sources"]["list"].append({"name": "Oaklandside", "tier": 1, "feeds": ["https://oaklandside.org/feed/"],
                                 "fallback_site": "https://oaklandside.org/", "keyword_filter": True})
    write_editable(d, "sources", e["sources"])
    s = p.config(DEFAULT_PROFILE).sources[-1]
    assert s.name == "Oaklandside" and s.fallback_site == "oaklandside.org" and s.keyword_filter
    assert "discovery" in yaml.safe_load((d / "sources.yaml").read_text())
    with pytest.raises(ProfileError):
        write_editable(d, "sources", {"tiers": [], "list": [{"name": "X", "feeds": ["ftp://x"]}]})
    with pytest.raises(ProfileError):
        write_editable(d, "sources", {"tiers": [], "list": [{"name": "X"}, {"name": "x"}]})

    write_editable(d, "collecting", {"max_days_back": 5, "first_run_days": 9, "google_news": False,
                                     "language": "tl", "country": "ph", "max_new_stories_per_run": 300})
    st = p.config(DEFAULT_PROFILE).settings
    assert st["lookback"]["max_days_back"] == 5 and st["lookback"]["first_run_days"] == 5
    assert st["google_news"]["params"] == {"hl": "tl", "gl": "PH", "ceid": "PH:tl"} and not st["google_news"]["enabled"]
    with pytest.raises(ProfileError):
        write_editable(d, "collecting", {"language": "English!", "country": "US"})


def test_weights_and_bonus_from_ranker():
    r = {"weights": {"engagement": 1, "relevance": 0, "impact": 0}, "bonus": {"tiers": [2], "points": 10},
         "off_topic_relevance": 0}
    assert score.overall_score(1, 0, 5, None, r) == 100
    assert score.overall_score(1, 0, 3, 2, r) == 70
    assert score.overall_score(0, 5, 5, 2, r) == 0


def test_import_old_database(tmp_path):
    old = tmp_path / "old" / "newsletter.db"
    conn = db.connect(old)
    conn.execute("INSERT INTO stories(canonical_url,url,title,norm_title,channel,first_seen_at,picked)"
                 " VALUES ('u','u','Old story','old story','rss','2026-12-10T00:00:00Z',1)")
    conn.commit(); conn.close()
    p = Profiles(tmp_path / "home")
    assert p.import_db(DEFAULT_PROFILE, old) == 1
    c = sqlite3.connect(p.db_path(DEFAULT_PROFILE))
    assert c.execute("SELECT title, picked FROM stories").fetchone() == ("Old story", 1)
    bad = tmp_path / "x.db"; bad.write_text("hello")
    with pytest.raises(ProfileError):
        p.import_db(DEFAULT_PROFILE, bad)


# ---------------------------------------------------------------- HTTP, end to end

NOW = datetime.now(timezone.utc)


WORDS = ["Council votes on rent control", "Tenants rally downtown over rent", "New eviction data released",
         "Landlords sue city over rent rules", "Mayor proposes housing bond", "School board weighs rent aid for teachers"]


def _rss(n, prefix):
    items = "".join(
        f"<item><title>{WORDS[i]}</title><link>http://feeds.test/{prefix}/{i}</link>"
        f"<pubDate>{format_datetime(NOW - timedelta(hours=i * 5))}</pubDate><description>Text {i} on rent and housing.</description></item>"
        for i in range(n))
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>{prefix} feed</title>{items}</channel></rss>'.encode()


@pytest.fixture
def feed_server():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            if self.path.startswith("/a.xml"):
                body, code = _rss(6, "alpha"), 200
            elif self.path.startswith("/notfeed"):
                body, code = b"<html><body>hi</body></html>", 200
            else:
                body, code = b"", 404
            self.send_response(code); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_app_routes_end_to_end(tmp_path, feed_server):
    from nl import web
    srv, url = web.start_server(18765, tmp_path)

    def call(path, body=None, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(url + path.lstrip("/"), data=data, method="POST" if data is not None else "GET",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            return json.loads(e.read())

    try:
        info = call("/api/info")
        assert info["profile"]["id"] == DEFAULT_PROFILE and info["sources"] == 26 and info["sections"]["pera"] == "Pera"
        assert call("/api/profiles/create", {"name": "Housing", "template": "blank"})["ok"]
        assert call("/api/info")["profile"]["name"] == "Housing"
        cfg = call("/api/config")
        assert cfg["sources"]["list"] == []

        # test-feed
        assert call("/api/test-feed", {"url": feed_server + "/a.xml"})["items"] == 6
        assert not call("/api/test-feed", {"url": feed_server + "/notfeed"})["ok"]
        assert "404" in call("/api/test-feed", {"url": feed_server + "/missing"})["error"]

        cfg["sources"]["list"] = [{"name": "Alpha", "tier": 1, "feeds": [feed_server + "/a.xml"]},
                                  {"name": "Broken", "tier": 2, "feeds": [feed_server + "/missing"]}]
        assert call("/api/config", {"part": "sources", "data": cfg["sources"]})["ok"]
        assert call("/api/config", {"part": "collecting", "data": {**cfg["collecting"], "google_news": False}})["ok"]
        cfg["topic"]["filter_terms"] = ["rent"]
        call("/api/config", {"part": "topic", "data": cfg["topic"]})
        bad = call("/api/config", {"part": "sources", "data": {"list": [{"name": "Z", "feeds": ["nope"]}]}})
        assert "http" in bad["error"]

        call("/api/collect", {"max_days": 3})
        for _ in range(100):
            j = call("/api/collect")
            if not j["running"] and j["result"]:
                break
            threading.Event().wait(0.1)
        assert j["result"]["new"] == 6 and j["result"]["errors"] == 1, j
        stories = call("/api/stories?days=14")
        assert len(stories) == 6 and all(s["keyword_hits"] == "rent" for s in stories)
        feeds = call("/api/feeds")
        assert {f["label"]: f["last_status"] for f in feeds} == {"Alpha": "ok", "Broken": "error"}

        # Fil-Am profile keeps its own (empty) stories
        assert call("/api/profiles/switch", {"id": DEFAULT_PROFILE})["ok"]
        assert call("/api/stories?days=14") == []
        assert call("/api/profiles/switch", {"id": "housing"})["ok"]
        assert len(call("/api/stories?days=14")) == 6

        # grading weights change re-scores existing grades without AI
        app_db = tmp_path / "profiles" / "housing" / "stories.db"
        c = sqlite3.connect(app_db)
        score.ensure_schema(c)
        c.execute("INSERT INTO scores VALUES (1,'m','1',4,2,5,NULL,NULL,'r',0,'now')"); c.commit()
        rk = call("/api/config")["ranking"]
        rk["weights"] = {"engagement": 1, "relevance": 0, "impact": 0}
        res = call("/api/config", {"part": "ranking", "data": rk})
        assert res["rescored"] == 1 and not res["ranking_changed"]
        assert c.execute("SELECT score FROM scores").fetchone()[0] == 100

        # import
        r = call("/api/import-db", raw=b"not a db")
        assert "isn't a reader database" in r["error"]
        assert call("/api/profiles/delete", {"id": "housing"})["ok"]
        assert call("/api/info")["profile"]["id"] == DEFAULT_PROFILE
        page = urllib.request.urlopen(url).read().decode()
        assert "Saved configurations" in page
    finally:
        srv.shutdown()
