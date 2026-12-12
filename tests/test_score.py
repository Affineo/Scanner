"""Scoring tests with a fake Claude client (no network, no key)."""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace as NS

from nl import db, score
from nl.config import load_config


class FakeMessages:
    def __init__(self, parent, beta):
        self.parent, self.beta = parent, beta

    def create(self, **kw):
        self.parent.calls.append({"beta": self.beta, **kw})
        stories = json.loads(kw["messages"][0]["content"].split("\n", 1)[1])
        out = [{"id": s["id"], "relevance": 4, "impact": 3, "engagement": 5 if "nurse" in s["headline"].lower() else 2,
                "section": "sa_amerika", "flags": [], "reason": "Test reason."} for s in stories]
        if self.parent.drop_one:
            out = out[1:]
        return NS(stop_reason="end_turn", content=[NS(type="text", text=json.dumps({"scores": out}))],
                  usage=NS(input_tokens=1000, output_tokens=300, cache_read_input_tokens=0, cache_creation_input_tokens=0))


class FakeClient:
    def __init__(self, drop_one=False):
        self.calls = []
        self.drop_one = drop_one
        self.messages = FakeMessages(self, False)
        self.beta = NS(messages=FakeMessages(self, True))


def seed(path, n=20):
    conn = db.connect(path)
    for i in range(n):
        conn.execute(
            "INSERT INTO stories(canonical_url,url,title,norm_title,outlet,tier,channel,published_at,first_seen_at,summary)"
            " VALUES (?,?,?,?,?,?,?,datetime('now'),strftime('%Y-%m-%dT%H:%M:%SZ','now'),?)",
            (f"https://x/{i}", f"https://x/{i}", f"Story {i} nurse" if i % 2 else f"Story {i}", f"story {i}",
             "Outlet", 1, "rss", "Some text " * 50))
    conn.execute("INSERT INTO stories(canonical_url,url,title,norm_title,outlet,channel,first_seen_at,duplicate_of)"
                 " VALUES ('https://x/dup','https://x/dup','Dup','dup','O','rss',strftime('%Y-%m-%dT%H:%M:%SZ','now'),1)")
    conn.commit()
    return conn


def test_scores_all_non_duplicates_in_batches(tmp_path):
    cfg = load_config()
    path = tmp_path / "t.db"
    conn = seed(path)
    rows = score.candidates(conn, 14, score.rubric_version(cfg), score.DEFAULT_MODEL)
    assert len(rows) == 20  # duplicate skipped
    fc = FakeClient()
    res = score.Scorer(cfg, str(path), tmp_path, client=fc, log=lambda m: None).run(rows)
    assert res["scored"] == 20 and res["failed"] == 0
    assert len(fc.calls) == 2  # 15 + 5
    c = fc.calls[0]
    assert c["beta"] and c["fallbacks"] == "default" and c["model"] == "claude-opus-5-5"
    assert c["output_config"]["format"]["type"] == "json_schema" and c["output_config"]["effort"] == "low"
    assert "RUBRIC" in c["system"] and "Engagement" in c["system"]
    hi = conn.execute("SELECT score FROM scores JOIN stories ON id=story_id WHERE title LIKE '%nurse'").fetchone()[0]
    lo = conn.execute("SELECT score FROM scores JOIN stories ON id=story_id WHERE title NOT LIKE '%nurse'").fetchone()[0]
    assert hi > lo
    # second pass: nothing left to score
    assert score.candidates(conn, 14, score.rubric_version(cfg), score.DEFAULT_MODEL) == []
    assert res["cost_usd"] > 0


def test_haiku_uses_plain_endpoint_and_missing_ids_are_not_scored(tmp_path):
    cfg = load_config()
    path = tmp_path / "t.db"
    conn = seed(path, n=5)
    rows = score.candidates(conn, 14, score.rubric_version(cfg), "claude-haiku-5-5")
    fc = FakeClient(drop_one=True)
    res = score.Scorer(cfg, str(path), tmp_path, model="claude-haiku-5-5", client=fc, log=lambda m: None).run(rows)
    assert not fc.calls[0]["beta"] and "fallbacks" not in fc.calls[0]
    assert res["scored"] == 4
    assert len(score.candidates(conn, 14, score.rubric_version(cfg), "claude-haiku-5-5")) == 1


def test_overall_score():
    assert score.overall_score(5, 5, 5, 1) == 100
    assert score.overall_score(1, 5, 5, 1) == 5   # off-topic stays near zero
    assert score.overall_score(4, 3, 2, None) < score.overall_score(4, 3, 5, None)


def test_plan_estimates_scale_with_model():
    a, b = score.plan(300, "claude-opus-5-5"), score.plan(300, "claude-haiku-5-5")
    assert a.batches == 20 and a.est_cost_usd > b.est_cost_usd > 0
