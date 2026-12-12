"""Copy the old reader's stories, picks, grades and API key into the app's Filipino American profile.

    python packaging/migrate_old_data.py /path/to/old/pipeline
Never overwrites a profile that already has stories; the old folder is left untouched.
"""
import shutil
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from nl.profiles import DEFAULT_PROFILE, Profiles  # noqa: E402

old = Path(sys.argv[1]).expanduser()
src_db = old / "data" / "newsletter.db"
p = Profiles()
dst = p.db_path(DEFAULT_PROFILE)
if src_db.exists():
    have = 0
    if dst.exists():
        have = sqlite3.connect(dst).execute("SELECT COUNT(*) FROM stories").fetchone()[0]
    if have:
        print(f"Skipped stories: the app already has {have} stories in '{p.name(DEFAULT_PROFILE)}'.")
    else:
        n = p.import_db(DEFAULT_PROFILE, src_db)
        print(f"Copied {n} stories (with picks and grades) from {src_db}")
else:
    print(f"No old database at {src_db}")
key = old / "data" / "anthropic_api_key.txt"
if key.exists() and not (p.home / key.name).exists():
    shutil.copy2(key, p.home / key.name)
    (p.home / key.name).chmod(0o600)
    print("Copied the saved Anthropic API key.")
print(f"App data folder: {p.home}")
