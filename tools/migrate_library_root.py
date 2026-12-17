#!/usr/bin/env python3
"""One-time rewrite of the sync state after the library folders were moved or renamed on the router.

The state remembers every library file it has verified by its full path. When the folders move (16 Dec 2026:
<router>/LIBRARY.DESKTOP -> <router>/library/desktop, <router>/LIBRARY.PORTABLE -> <router>/library/portable) the
files themselves are untouched (same size, same modification time), so only the path prefix is rewritten and the
next run verifies nothing again and rebuilds nothing. The folders are moved by hand (one `mv` each on the router);
this tool never touches a media file.

    python3 tools/migrate_library_root.py OLD_DESKTOP OLD_PORTABLE            # plan only: counts, nothing touched
    python3 tools/migrate_library_root.py OLD_DESKTOP OLD_PORTABLE --apply    # rewrite the state

OLD_DESKTOP and OLD_PORTABLE are the full old folders (/mnt/router-smb/LIBRARY.DESKTOP); the new ones are read
from settings.toml ([paths] router_root, desktop_folder, portable_folder), so set those first. With --apply the
state file is copied to state.db.before-library-root first. Safe to run again: nothing is left to rewrite.
"""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mediasync import config  # noqa: E402

TABLES = ("verified", "durations", "dates", "rotation")      # every table keyed by a full path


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
    ap.add_argument("old_desktop")
    ap.add_argument("old_portable")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--settings", default=None)
    a = ap.parse_args(argv)
    s = config.load(a.settings)
    pairs = [(a.old_desktop, str(s.desktop_root)), (a.old_portable, str(s.portable_root))]
    for old, new in pairs:
        if old.rstrip("/") == new.rstrip("/"):
            print(f"nothing to do: {old} is the folder in settings.toml")
            return 0
        if a.apply and not Path(new).is_dir():
            print(f"the new folder is not there: {new} (is the share mounted, were the folders moved?)")
            return 1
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
        print(f"{old}  ->  {new}")
        for (table, o), rows in counts.items():
            if o == old.rstrip("/") + "/":
                print(f"    {table:10s} {rows} paths")
    print("state rewritten" if a.apply else "plan only; --apply rewrites the state")
    return 0


if __name__ == "__main__":
    sys.exit(main())
