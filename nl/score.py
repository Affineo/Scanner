"""AI scoring: Claude grades each story for relevance, impact and predicted reader engagement.

Engagement is a PREDICTION from the headline and summary. It becomes measurable only once
issues go out and click data comes back; then the rubric gets tuned against real clicks.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .config import Config
from .normalize import first_words, iso

# Models offered in the app. Prices are Anthropic list prices per million tokens
# (input, output), as of Dec 2026. Update here if they change.
MODELS = {
    "claude-opus-5-5": {"label": "Claude Opus 5.5 (best judgment)", "price": (4.00, 20.00), "fallbacks": True},
    "claude-sonnet-5-5": {"label": "Claude Sonnet 5.5 (balanced)", "price": (2.00, 10.00), "fallbacks": True},
    "claude-haiku-5-5": {"label": "Claude Haiku 5.5 (cheapest)", "price": (0.10, 0.50), "fallbacks": False},
}
DEFAULT_MODEL = "claude-opus-5-5"

BATCH_SIZE = 15
SUMMARY_WORDS_FOR_SCORING = 120
# Rough token estimates used for the cost preview (measured cost is shown after a run).
EST_SYSTEM_TOKENS = 1800
EST_INPUT_PER_STORY = 230
EST_OUTPUT_PER_STORY = 110
EST_OUTPUT_PER_BATCH = 400  # reasoning at low effort

SCORES_SCHEMA = """
CREATE TABLE IF NOT EXISTS scores (
    story_id       INTEGER PRIMARY KEY REFERENCES stories(id),
    model          TEXT NOT NULL,
    rubric_version TEXT NOT NULL,
    relevance      INTEGER,
    impact         INTEGER,
    engagement     INTEGER,
    section        TEXT,
    flags          TEXT,
    reason         TEXT,
    score          INTEGER,     -- 0-100, computed from the three grades (see overall_score)
    scored_at      TEXT NOT NULL
);
"""

def output_schema(cfg: Config) -> dict:
    sections = cfg.section_ids() + ["none"]
    flags = cfg.flag_ids()
    flag_schema = {"type": "string", "enum": flags} if flags else {"type": "string"}
    return {
        "type": "object",
        "properties": {
            "scores": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "relevance": {"type": "integer", "enum": [0, 1, 2, 3, 4, 5]},
                        "impact": {"type": "integer", "enum": [0, 1, 2, 3, 4, 5]},
                        "engagement": {"type": "integer", "enum": [0, 1, 2, 3, 4, 5]},
                        "section": {"type": "string", "enum": sections},
                        "flags": {"type": "array", "items": flag_schema},
                        "reason": {"type": "string"},
                    },
                    "required": ["id", "relevance", "impact", "engagement", "section", "flags", "reason"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["scores"],
        "additionalProperties": False,
    }


INSTRUCTIONS = """You score candidate stories for a newsletter{audience}.
You get a batch of stories (headline, outlet, date and the start of the text). Score every story in the batch,
using the rubric below, and return one entry per story id.

Relevance (0-5): how directly the story concerns this newsletter's topic and readers. 0 = off-topic.
Impact (0-5): how much it changes what a reader knows, pays, risks or can do.
Engagement (0-5) predicts how likely a reader is to open, click and forward this item. Judge it the way an
experienced newsletter editor for this audience would.
{guide}
Never inflate engagement for clickbait value alone; a sensational story with no relevance still scores low overall.

"reason" is one short sentence (under 25 words) a busy editor can scan: why it would or would not engage readers.
If the text is too thin to judge, say so in the reason and score conservatively.

Sections (pick exactly one; use "none" for stories that fit no section):
{sections}

Flags (apply any that fit, or none):
{flags}

RUBRIC
"""


def system_prompt(cfg: Config) -> str:
    r = cfg.ranker
    aud = (r.get("audience") or "").strip()
    secs = "\n".join(f"- {s['id']}: {s.get('label') or s['id']}" for s in r.get("sections") or []) or "- (none defined)"
    flags = "\n".join(f"- {f['id']}: {f.get('label') or f['id']}" for f in r.get("flags") or []) or "- (none defined)"
    return INSTRUCTIONS.format(audience=f" for {aud}" if aud else "", guide=(r.get("engagement_guide") or "").strip(),
                               sections=secs, flags=flags) + cfg.rubric


@dataclass
class Plan:
    count: int
    batches: int
    est_input_tokens: int
    est_output_tokens: int
    est_cost_usd: float
    model: str


def ensure_schema(conn: sqlite3.Connection):
    conn.executescript(SCORES_SCHEMA)


def rubric_version(cfg: Config) -> str:
    return str(cfg.ranker.get("version", 1))


def overall_score(relevance: int, impact: int, engagement: int, tier: int | None, ranker: dict | None = None) -> int:
    """0-100 from the three grades, using the profile's weights. Off-topic stories drop to near zero."""
    r = ranker or {}
    if relevance <= int(r.get("off_topic_relevance", 1)):
        return relevance * 5
    w = r.get("weights") or {"engagement": 0.40, "relevance": 0.35, "impact": 0.25}
    we, wr, wi = (max(0.0, float(w.get(k, 0))) for k in ("engagement", "relevance", "impact"))
    total = (we + wr + wi) or 1.0
    base = (we * engagement + wr * relevance + wi * impact) / total / 5 * 100
    b = r.get("bonus") or ({"tiers": [1, 3], "points": 3} if ranker is None else {})
    bonus = float(b.get("points", 0)) if tier in (b.get("tiers") or []) else 0
    return int(round(max(0, min(100, base + bonus))))


def recompute(conn: sqlite3.Connection, cfg: Config) -> int:
    """Re-apply the profile's weights to stories already graded (no AI calls)."""
    ensure_schema(conn)
    rows = conn.execute("SELECT sc.story_id, sc.relevance, sc.impact, sc.engagement, s.tier FROM scores sc "
                        "JOIN stories s ON s.id = sc.story_id").fetchall()
    for r in rows:
        conn.execute("UPDATE scores SET score=? WHERE story_id=?",
                     (overall_score(r[1], r[2], r[3], r[4], cfg.ranker), r[0]))
    conn.commit()
    return len(rows)


def candidates(conn: sqlite3.Connection, days: int, version: str, model: str, rescore: bool = False) -> list[sqlite3.Row]:
    ensure_schema(conn)
    since = iso(datetime.now(timezone.utc) - timedelta(days=days))
    # A story counts as graded once it has a score under the current rubric version, from any model.
    where = "" if rescore else "AND (sc.story_id IS NULL OR sc.rubric_version != ?)"
    params = [since] + ([] if rescore else [version])
    return conn.execute(
        f"""SELECT s.id, s.title, s.outlet, s.tier, s.published_at, s.first_seen_at, s.summary
            FROM stories s LEFT JOIN scores sc ON sc.story_id = s.id
            WHERE s.duplicate_of IS NULL AND COALESCE(s.published_at, s.first_seen_at) >= ? {where}
            ORDER BY COALESCE(s.published_at, s.first_seen_at) DESC""",
        params,
    ).fetchall()


def plan(n: int, model: str) -> Plan:
    batches = (n + BATCH_SIZE - 1) // BATCH_SIZE
    tin = batches * EST_SYSTEM_TOKENS + n * EST_INPUT_PER_STORY
    tout = n * EST_OUTPUT_PER_STORY + batches * EST_OUTPUT_PER_BATCH
    pin, pout = MODELS[model]["price"]
    return Plan(n, batches, tin, tout, round(tin / 1e6 * pin + tout / 1e6 * pout, 2), model)


def cost(model: str, tin: int, tout: int, cache_read: int = 0, cache_write: int = 0) -> float:
    pin, pout = MODELS[model]["price"]
    return tin / 1e6 * pin + tout / 1e6 * pout + cache_read / 1e6 * pin * 0.1 + cache_write / 1e6 * pin * 1.25


# ---------------------------------------------------------------- credentials

def key_file(data_dir: Path) -> Path:
    return data_dir / "anthropic_api_key.txt"


def saved_key(data_dir: Path) -> str | None:
    f = key_file(data_dir)
    return f.read_text().strip() if f.exists() else None


def save_key(data_dir: Path, key: str):
    data_dir.mkdir(parents=True, exist_ok=True)
    f = key_file(data_dir)
    f.write_text(key.strip())
    try:
        os.chmod(f, 0o600)
    except OSError:
        pass


def has_credentials(data_dir: Path) -> bool:
    if saved_key(data_dir) or os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return True
    # A sign-in from `ant auth login` is stored here and picked up by the SDK automatically.
    return (Path.home() / ".config" / "anthropic").exists()


def make_client(data_dir: Path):
    import anthropic

    key = saved_key(data_dir)
    return anthropic.Anthropic(api_key=key, max_retries=4) if key else anthropic.Anthropic(max_retries=4)


# ---------------------------------------------------------------- scoring

class Scorer:
    def __init__(self, cfg: Config, db_path: str, data_dir: Path, model: str = DEFAULT_MODEL,
                 log: Callable[[str], None] = print, client=None, workers: int = 4):
        if model not in MODELS:
            raise ValueError(f"unknown model {model}")
        self.cfg = cfg
        self.db_path = db_path
        self.model = model
        self.log = log
        self.client = client or make_client(data_dir)
        self.workers = workers
        self.version = rubric_version(cfg)
        self.system = system_prompt(cfg)
        self.schema = output_schema(cfg)
        self.usage = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        self._lock = threading.Lock()

    def _story_block(self, r) -> dict:
        return {
            "id": r["id"],
            "outlet": r["outlet"],
            "source_tier": r["tier"],
            "date": (r["published_at"] or r["first_seen_at"] or "")[:10],
            "headline": r["title"],
            "text_start": first_words(r["summary"] or "", SUMMARY_WORDS_FOR_SCORING) or "(no text in feed)",
        }

    def _call(self, batch: list) -> list[dict]:
        stories = [self._story_block(r) for r in batch]
        kwargs = dict(
            model=self.model,
            max_tokens=16000,
            system=self.system,
            cache_control={"type": "ephemeral"},
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": self.schema}},
            messages=[{"role": "user", "content": "Score these stories:\n" + json.dumps(stories, ensure_ascii=False)}],
        )
        if MODELS[self.model]["fallbacks"]:
            resp = self.client.beta.messages.create(
                betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
        else:
            resp = self.client.messages.create(**kwargs)
        u = resp.usage
        with self._lock:
            self.usage["input"] += u.input_tokens or 0
            self.usage["output"] += u.output_tokens or 0
            self.usage["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0
            self.usage["cache_write"] += getattr(u, "cache_creation_input_tokens", 0) or 0
        if resp.stop_reason == "refusal":
            raise RuntimeError("the model declined this batch")
        if resp.stop_reason == "max_tokens":
            raise RuntimeError("response was cut off (max_tokens)")
        text = next(b.text for b in resp.content if b.type == "text")
        return json.loads(text)["scores"]

    def run(self, rows: list) -> dict:
        batches = [rows[i:i + BATCH_SIZE] for i in range(0, len(rows), BATCH_SIZE)]
        tiers = {r["id"]: r["tier"] for r in rows}
        known_flags = set(self.cfg.flag_ids())
        done = failed = 0
        self.log(f"Scoring {len(rows)} stories in {len(batches)} batches with {MODELS[self.model]['label']}…")
        conn = sqlite3.connect(self.db_path)
        ensure_schema(conn)
        try:
            with ThreadPoolExecutor(max_workers=self.workers) as ex:
                futs = {ex.submit(self._call, b): b for b in batches}
                for fut in as_completed(futs):
                    batch = futs[fut]
                    try:
                        results = fut.result()
                    except Exception as e:
                        failed += len(batch)
                        self.log(f"  ! batch of {len(batch)} failed: {type(e).__name__}: {e}")
                        continue
                    ids = {r["id"] for r in batch}
                    now = iso(datetime.now(timezone.utc))
                    for s in results:
                        if s["id"] not in ids:
                            continue
                        sc = overall_score(s["relevance"], s["impact"], s["engagement"], tiers.get(s["id"]), self.cfg.ranker)
                        conn.execute(
                            "INSERT OR REPLACE INTO scores VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (s["id"], self.model, self.version, s["relevance"], s["impact"], s["engagement"],
                             s["section"], ",".join(f for f in s["flags"] if f in known_flags) or None, s["reason"].strip(), sc, now),
                        )
                        done += 1
                    conn.commit()
                    self.log(f"  scored {done} of {len(rows)}")
        finally:
            conn.close()
        spent = cost(self.model, self.usage["input"], self.usage["output"],
                     self.usage["cache_read"], self.usage["cache_write"])
        self.log(f"Done: {done} scored, {failed} failed. Actual cost about ${spent:.2f}.")
        return {"scored": done, "failed": failed, "cost_usd": round(spent, 2), "usage": self.usage}
