"""Saved configurations ("profiles"). Each profile is a folder with its own config files and story database.

    <home>/profiles/<id>/profile.yaml     name
    <home>/profiles/<id>/settings.yaml    lookback, Google News region, limits
    <home>/profiles/<id>/sources.yaml     outlets, feeds, tiers
    <home>/profiles/<id>/keywords.yaml    Google News searches and filter terms
    <home>/profiles/<id>/ranker.yaml      audience, sections, flags, weights
    <home>/profiles/<id>/rubric.md        free-text grading rubric
    <home>/profiles/<id>/stories.db       collected stories, picks and grades
    <home>/state.json                     which profile is open
    <home>/anthropic_api_key.txt          shared by all profiles
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import yaml

from .config import DEFAULTS_DIR, Config, load_config

APP_NAME = "Newsletter Reader"
DEFAULT_PROFILE = "filipino-american"
DEFAULT_PROFILE_NAME = "Filipino American news"
CONFIG_FILES = ["settings.yaml", "sources.yaml", "keywords.yaml", "ranker.yaml", "rubric.md"]
DB_NAME = "stories.db"


def app_home() -> Path:
    """Where the app keeps profiles and data. NL_HOME overrides (used by tests)."""
    if os.environ.get("NL_HOME"):
        return Path(os.environ["NL_HOME"]).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    if sys.platform.startswith("win"):
        return Path(os.environ.get("APPDATA", Path.home())) / APP_NAME
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "newsletter-reader"


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s[:40] or "profile"


class ProfileError(ValueError):
    pass


class Profiles:
    def __init__(self, home: Path | None = None):
        self.home = Path(home) if home else app_home()
        self.dir = self.home / "profiles"
        self.dir.mkdir(parents=True, exist_ok=True)
        if not self.list():
            self.create(DEFAULT_PROFILE_NAME, template="filipino-american", pid=DEFAULT_PROFILE)

    # ---- listing

    def list(self) -> list[dict]:
        out = []
        for d in sorted(self.dir.iterdir()) if self.dir.exists() else []:
            if d.is_dir() and (d / "profile.yaml").exists():
                meta = yaml.safe_load((d / "profile.yaml").read_text()) or {}
                out.append({"id": d.name, "name": meta.get("name") or d.name})
        out.sort(key=lambda p: (p["id"] != DEFAULT_PROFILE, p["name"].lower()))
        return out

    def path(self, pid: str) -> Path:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", pid or "") or not (self.dir / pid / "profile.yaml").exists():
            raise ProfileError(f"No saved configuration called {pid!r}.")
        return self.dir / pid

    def db_path(self, pid: str) -> Path:
        return self.path(pid) / DB_NAME

    def config(self, pid: str) -> Config:
        return load_config(self.path(pid))

    def name(self, pid: str) -> str:
        return (yaml.safe_load((self.path(pid) / "profile.yaml").read_text()) or {}).get("name") or pid

    # ---- current

    def current(self) -> str:
        f = self.home / "state.json"
        try:
            pid = json.loads(f.read_text()).get("profile")
            self.path(pid)
            return pid
        except Exception:
            return self.list()[0]["id"]

    def set_current(self, pid: str):
        self.path(pid)
        (self.home / "state.json").write_text(json.dumps({"profile": pid}))

    # ---- changes

    def create(self, name: str, template: str | None = None, copy_from: str | None = None, pid: str | None = None) -> str:
        name = (name or "").strip()
        if not name:
            raise ProfileError("Give the configuration a name.")
        if any(p["name"].lower() == name.lower() for p in self.list()):
            raise ProfileError(f"There is already a configuration called “{name}”.")
        pid = pid or slugify(name)
        base, n = pid, 2
        while (self.dir / pid).exists():
            pid, n = f"{base}-{n}", n + 1
        src = self.path(copy_from) if copy_from else DEFAULTS_DIR / (template or "blank")
        if not src.is_dir():
            raise ProfileError("Unknown template.")
        dst = self.dir / pid
        tmp = self.dir / f".{pid}.tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir()
        for f in src.iterdir():
            if f.is_file() and f.name != "profile.yaml" and f.suffix in (".yaml", ".md"):
                shutil.copy2(f, tmp / f.name)
        (tmp / "profile.yaml").write_text(yaml.safe_dump({"name": name, "created": datetime.now().isoformat(timespec="seconds")},
                                                         allow_unicode=True, sort_keys=False))
        tmp.rename(dst)
        return pid

    def rename(self, pid: str, name: str):
        name = (name or "").strip()
        if not name:
            raise ProfileError("Give the configuration a name.")
        if any(p["name"].lower() == name.lower() and p["id"] != pid for p in self.list()):
            raise ProfileError(f"There is already a configuration called “{name}”.")
        f = self.path(pid) / "profile.yaml"
        meta = yaml.safe_load(f.read_text()) or {}
        meta["name"] = name
        f.write_text(yaml.safe_dump(meta, allow_unicode=True, sort_keys=False))

    def delete(self, pid: str):
        p = self.path(pid)
        if len(self.list()) <= 1:
            raise ProfileError("You can't delete the only configuration.")
        trash = self.home / "deleted"
        trash.mkdir(exist_ok=True)
        # Kept, not destroyed, so a mistake can be undone by moving the folder back.
        p.rename(trash / f"{pid}-{datetime.now():%Y%m%d-%H%M%S}")
        if self.current() == pid:
            self.set_current(self.list()[0]["id"])

    def import_db(self, pid: str, source: Path) -> int:
        """Replace a profile's stories with a database from the older reader. Returns story count.

        The profile's current database is kept beside it as stories-before-import-<time>.db."""
        n = check_story_db(source)
        dst = self.db_path(pid)
        if dst.exists():
            dst.rename(dst.with_name(f"stories-before-import-{datetime.now():%Y%m%d-%H%M%S}.db"))
        shutil.copy2(source, dst)
        return n


def check_story_db(path: Path) -> int:
    with open(path, "rb") as f:
        if f.read(16) != b"SQLite format 3\x00":
            raise ProfileError("That file isn't a reader database (expected newsletter.db).")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return conn.execute("SELECT COUNT(*) FROM stories").fetchone()[0]
    except sqlite3.DatabaseError:
        raise ProfileError("That database has no stories table.")
    finally:
        conn.close()


# ---------------------------------------------------------------- editable config
# The app edits config through these: a plain dict per part, validated before it is written.

def _yaml(p: Path) -> dict:
    return (yaml.safe_load(p.read_text()) or {}) if p.exists() else {}


def _dump(p: Path, header: str, data: dict):
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(header + yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=110))
    tmp.replace(p)


def _lines(v) -> list[str]:
    if isinstance(v, str):
        v = v.splitlines()
    return [str(x).strip() for x in (v or []) if str(x).strip()]


def _id(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (s or "").lower()).strip("_")


def read_editable(d: Path) -> dict:
    st = _yaml(d / "settings.yaml")
    src = _yaml(d / "sources.yaml")
    kw = _yaml(d / "keywords.yaml")
    cfg = load_config(d)
    gn = st.get("google_news", {}) or {}
    params = gn.get("params") or {}
    lb = st.get("lookback", {}) or {}
    return {
        "sources": {
            "tiers": [{"tier": k, "label": v} for k, v in sorted(cfg.tiers.items())],
            "list": [{
                "name": s.get("name", ""), "tier": int(s.get("tier", 2)), "feeds": list(s.get("feeds") or []),
                "fallback_site": s.get("fallback_site") or "", "keyword_filter": bool(s.get("keyword_filter", False)),
                "label": s.get("label") or "", "note": s.get("feed_note") or "",
                "needs_second_source": bool(s.get("needs_second_source", False)),
            } for s in src.get("sources") or []],
        },
        "topic": {
            "groups": [{"name": g, "queries": list(q or [])} for g, q in (kw.get("query_groups") or {}).items()],
            "filter_terms": list(kw.get("filter_terms") or []),
            "deprioritize": list(kw.get("deprioritize") or []),
            "local_terms": list(kw.get("local_terms") or []),
        },
        "ranking": {
            "audience": cfg.ranker.get("audience") or "",
            "engagement_guide": cfg.ranker.get("engagement_guide") or "",
            "sections": cfg.ranker.get("sections") or [],
            "flags": cfg.ranker.get("flags") or [],
            "weights": cfg.ranker.get("weights"),
            "bonus": cfg.ranker.get("bonus"),
            "off_topic_relevance": cfg.ranker.get("off_topic_relevance", 1),
            "version": cfg.ranker.get("version", 1),
            "rubric": cfg.rubric,
        },
        "collecting": {
            "max_days_back": int(lb.get("max_days_back", 14)),
            "first_run_days": int(lb.get("first_run_days", 7)),
            "google_news": bool(gn.get("enabled", True)),
            "language": params.get("hl", "en-US"),
            "country": params.get("gl", "US"),
            "max_new_stories_per_run": int((st.get("limits") or {}).get("max_new_stories_per_run", 1500)),
        },
    }


def write_editable(d: Path, part: str, data: dict) -> dict:
    """Validate and save one part. Returns {"ranking_changed": bool, "weights_changed": bool}."""
    out = {"ranking_changed": False, "weights_changed": False}
    if part == "sources":
        src = _yaml(d / "sources.yaml")
        tiers = {}
        for t in data.get("tiers") or []:
            try:
                n = int(t["tier"])
            except (KeyError, TypeError, ValueError):
                continue
            tiers[n] = str(t.get("label") or "").strip() or f"Tier {n}"
        lst, seen = [], set()
        for s in data.get("list") or []:
            name = str(s.get("name") or "").strip()
            if not name:
                continue
            if name.lower() in seen:
                raise ProfileError(f"Two sources are called “{name}”. Give each a different name.")
            seen.add(name.lower())
            feeds = _lines(s.get("feeds"))
            for f in feeds:
                if not re.match(r"https?://", f):
                    raise ProfileError(f"{name}: feed addresses must start with http:// or https:// ({f}).")
            site = re.sub(r"^https?://", "", str(s.get("fallback_site") or "").strip()).strip("/")
            item = {"name": name, "tier": int(s.get("tier") or 2), "feeds": feeds}
            if site:
                item["fallback_site"] = site
            if s.get("keyword_filter"):
                item["keyword_filter"] = True
            if s.get("needs_second_source"):
                item["needs_second_source"] = True
            if str(s.get("label") or "").strip():
                item["label"] = str(s["label"]).strip()
            if str(s.get("note") or "").strip():
                item["feed_note"] = str(s["note"]).strip()
            item["feed_status"] = "live" if feeds else ("no_feed" if site else "not_checked")
            lst.append(item)
        new = {"tiers": tiers or {1: "Tier 1"}, "sources": lst}
        for k, v in src.items():  # keep anything the app doesn't edit (e.g. discovery)
            if k not in new:
                new[k] = v
        _dump(d / "sources.yaml", "# Outlets to read. Edited in the app under Settings > Sources.\n", new)
    elif part == "topic":
        kw = _yaml(d / "keywords.yaml")
        groups = {}
        for g in data.get("groups") or []:
            name = _id(g.get("name")) or "search"
            base, n = name, 2
            while name in groups:
                name, n = f"{base}_{n}", n + 1
            groups[name] = _lines(g.get("queries"))
        kw["query_groups"] = groups
        kw["filter_terms"] = _lines(data.get("filter_terms"))
        if "deprioritize" in data:
            kw["deprioritize"] = _lines(data.get("deprioritize"))
        if "local_terms" in data:
            kw["local_terms"] = _lines(data.get("local_terms"))
        _dump(d / "keywords.yaml", "# Topic words. Edited in the app under Settings > Topic words.\n", kw)
    elif part == "ranking":
        old = _yaml(d / "ranker.yaml")
        old_rubric = (d / "rubric.md").read_text() if (d / "rubric.md").exists() else ""

        def items(v):
            res, seen = [], set()
            for x in v or []:
                label = str(x.get("label") or "").strip()
                i = _id(x.get("id") or label)
                if not i or i == "none" or i in seen:
                    continue
                seen.add(i)
                res.append({"id": i, "label": label or i})
            return res

        w = data.get("weights") or {}
        try:
            weights = {k: round(max(0.0, float(w.get(k, 0))), 3) for k in ("engagement", "relevance", "impact")}
        except (TypeError, ValueError):
            raise ProfileError("Weights must be numbers.")
        if not sum(weights.values()):
            raise ProfileError("At least one weight must be above zero.")
        b = data.get("bonus") or {}
        try:
            bonus = {"tiers": sorted({int(x) for x in (b.get("tiers") or [])}), "points": float(b.get("points") or 0)}
            off = int(data.get("off_topic_relevance", 1))
        except (TypeError, ValueError):
            raise ProfileError("Bonus tiers and points must be numbers.")
        if bonus["points"] == int(bonus["points"]):
            bonus["points"] = int(bonus["points"])
        new = {
            "audience": str(data.get("audience") or "").strip(),
            "engagement_guide": str(data.get("engagement_guide") or "").strip() + "\n",
            "sections": items(data.get("sections")),
            "flags": items(data.get("flags")),
            "weights": weights,
            "bonus": bonus,
            "off_topic_relevance": max(0, min(5, off)),
        }
        rubric = str(data.get("rubric") if data.get("rubric") is not None else old_rubric)
        graded_by_ai = ("audience", "engagement_guide", "sections", "flags")
        prompt_changed = any(new[k] != old.get(k) for k in graded_by_ai) or rubric.strip() != old_rubric.strip()
        out["weights_changed"] = any(new[k] != old.get(k) for k in ("weights", "bonus", "off_topic_relevance"))
        version = int(old.get("version", 1)) + (1 if prompt_changed else 0)
        _dump(d / "ranker.yaml", "# How stories are graded. Edited in the app under Settings > Ranking.\n"
                                 "# version goes up by one each time the grading instructions change.\n",
              {"version": version, **new})
        (d / "rubric.md").write_text(rubric)
        out["ranking_changed"] = prompt_changed
        out["version"] = version
    elif part == "collecting":
        st = _yaml(d / "settings.yaml")
        try:
            mdb = max(1, min(90, int(data.get("max_days_back", 14))))
            frd = max(1, min(mdb, int(data.get("first_run_days", 7))))
            cap = max(50, min(20000, int(data.get("max_new_stories_per_run", 1500))))
        except (TypeError, ValueError):
            raise ProfileError("Days and limits must be whole numbers.")
        lang = str(data.get("language") or "en-US").strip()
        country = str(data.get("country") or "US").strip().upper()
        if not re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z]{2,4})?", lang) or not re.fullmatch(r"[A-Z]{2}", country):
            raise ProfileError("Language looks like en-US or tl; country is a two-letter code like US or PH.")
        st.setdefault("lookback", {}).update({"max_days_back": mdb, "first_run_days": frd})
        gn = st.setdefault("google_news", {})
        gn["enabled"] = bool(data.get("google_news", True))
        gn["params"] = {"hl": lang, "gl": country, "ceid": f"{country}:{lang.split('-')[0]}"}
        st.setdefault("limits", {})["max_new_stories_per_run"] = cap
        _dump(d / "settings.yaml", "# Run settings. The main ones are edited in the app under Settings > Collecting.\n", st)
    else:
        raise ProfileError("Unknown settings part.")
    load_config(d)  # fails loudly if something unreadable was written
    return out
