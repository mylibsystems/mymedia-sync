#!/usr/bin/env python3
"""One-time rewrite of the sync state after folders were moved or renamed by hand.

The state remembers every file it has verified by its full path. When a folder moves or is renamed (16 Dec 2026:
<router>/LIBRARY.DESKTOP -> <router>/library/desktop, then MUSIC -> music and so on, CAMERA -> camera on the local
disk) the files themselves are untouched (same size, same modification time), so only the path prefix is rewritten
and the next run verifies nothing again and rebuilds nothing. The folders are moved by hand; this tool never touches
a media file.

    python3 tools/migrate_library_root.py OLD=NEW [OLD=NEW ...]            # plan only: counts, nothing touched
    python3 tools/migrate_library_root.py OLD=NEW [OLD=NEW ...] --apply    # rewrite the state

OLD and NEW are full folders (/mnt/router-smb/LIBRARY.DESKTOP=/mnt/router-smb/library/desktop). Only whole folder
names match: OLD never matches a longer name that starts the same. With --apply every NEW folder must be there, and
the state file is copied to state.db.before-library-root first (once). Set the new names in settings.toml as well.
Safe to run again: nothing is left to rewrite.
"""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mediasync import config  # noqa: E402

TABLES = ("verified", "durations", "dates", "rotation")      # every table keyed by a path


def rewrite(db: sqlite3.Connection, pairs, apply: bool) -> dict:
    """Rewrite the path prefix old -> new in every table. Returns {(table, old): rows}. A new path already in the
    table (a file verified again after the move) wins: its old row is dropped."""
    counts = {}
    for old, new in pairs:
        old, new = old.rstrip("/") + "/", new.rstrip("/") + "/"
        n = len(old)
        for table in TABLES:
            has = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            if not has:
                continue
            rows = db.execute(f"SELECT count(*) FROM {table} WHERE substr(path, 1, ?) = ?", (n, old)).fetchone()[0]
            counts[(table, old)] = rows
            if apply and rows:
                db.execute(f"DELETE FROM {table} WHERE substr(path, 1, ?) = ? AND (? || substr(path, ?)) IN "
                           f"(SELECT path FROM {table})", (n, old, new, n + 1))
                db.execute(f"UPDATE {table} SET path = ? || substr(path, ?) WHERE substr(path, 1, ?) = ?",
                           (new, n + 1, n, old))
    return counts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("pairs", nargs="+", metavar="OLD=NEW")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--settings", default=None)
    a = ap.parse_args(argv)
    pairs = []
    for item in a.pairs:
        old, sep, new = item.partition("=")
        if not sep or not old.strip("/") or not new.strip("/"):
            print(f"not OLD=NEW: {item}")
            return 1
        if old.rstrip("/") == new.rstrip("/"):
            continue
        if a.apply and not Path(new).is_dir():
            print(f"the new folder is not there: {new} (is the disk mounted, was the folder moved?)")
            return 1
        pairs.append((old, new))
    s = config.load(a.settings)
    state = s.logs / "state.db"
    if not state.is_file():
        print(f"no state at {state}: nothing to rewrite")
        return 0
    if a.apply:
        keep = state.with_name("state.db.before-library-root")
        if not keep.exists():
            shutil.copy2(state, keep)
            print(f"state copied to {keep}")
    db = sqlite3.connect(str(state), timeout=60)
    try:
        with db:
            counts = rewrite(db, pairs, a.apply)
    finally:
        db.close()
    for old, new in pairs:
        found = {t: rows for (t, o), rows in counts.items() if o == old.rstrip("/") + "/" and rows}
        print(f"{old}  ->  {new}: " + (", ".join(f"{t} {rows}" for t, rows in found.items()) or "no paths"))
    print("state rewritten" if a.apply else "plan only; --apply rewrites the state")
    return 0


if __name__ == "__main__":
    sys.exit(main())
