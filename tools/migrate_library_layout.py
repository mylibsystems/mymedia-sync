#!/usr/bin/env python3
"""One-time move of the photo libraries between folder layouts, without rebuilding anything.

    day   = LIBRARY.*/PHOTOS/YYYY-MM-DD/<name>
    month = LIBRARY.*/PHOTOS/YYYY/MM/<name>

Both libraries (desktop and portable) get the same new paths. Files are renamed on the share (no data copied,
size and modification time unchanged), nothing is ever overwritten, and the sync state is rewritten to the new
paths (verified, durations, built, logs/camera-built.tsv), so the next run detects no change and rebuilds nothing.

When two days of one month hold the same name (IMG_0087.jpg on the 17th and the 30th), the earlier day keeps it
and every file of the later day with that stem (photo, Live Photo video, sidecar) gets the same free _N suffix.

    python3 tools/migrate_library_layout.py            # plan only: counts, clashes, nothing touched
    python3 tools/migrate_library_layout.py --apply    # move, update the state, log every move
The plan is saved (logs/library-layout-plan.json) before the first move, so an interrupted run
finishes with exactly the same names. Afterwards set [layout] library_photos to the new layout in settings.toml (the sync refuses to run while the
library and the setting disagree). Safe to run again: moved files are recognised and skipped.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mediasync import config, fsutil, layout  # noqa: E402

SIDE = (".xmp", "_exiftool_tmp")


def stem_of(name: str) -> str:
    low = name
    for s in SIDE:
        if low.lower().endswith(s):
            low = low[: -len(s)]
    return os.path.splitext(low)[0]


def with_suffix(name: str, n: int) -> str:
    stem = stem_of(name)
    return f"{stem}_{n}{name[len(stem):]}"


def sync_running() -> bool:
    return subprocess.run(["pgrep", "-f", r"^python3 -m mediasync"], capture_output=True).returncode == 0


def day_dirs(root: Path) -> dict[str, tuple[str, str, str]]:
    """day folder -> (y, m, d)."""
    out = {}
    if root.is_dir():
        for n in os.listdir(root):
            mt = layout.DAY_DIR.match(n)
            if mt and (root / n).is_dir():
                out[n] = mt.groups()
    return out


def month_names(roots) -> dict[str, set[str]]:
    """Names (lower case) already in month folders: an earlier, partial run."""
    taken: dict[str, set[str]] = {}
    for root in roots:
        for y in (os.listdir(root) if root.is_dir() else []):
            if layout.YEAR_DIR.match(y) and (root / y).is_dir():
                for m in os.listdir(root / y):
                    if layout.MONTH_DIR.match(m) and (root / y / m).is_dir():
                        taken.setdefault(f"{y}/{m}", set()).update(x.lower() for x in os.listdir(root / y / m))
    return taken


def plan(roots) -> tuple[dict[str, str], list]:
    """{old_rel: new_rel}, the same for both libraries; clash groups that got a _N suffix."""
    files: dict[str, set[str]] = {}
    ymd: dict[str, tuple] = {}
    for root in roots:
        for folder, g in day_dirs(root).items():
            ymd[folder] = g
            for n in os.listdir(root / folder):
                p = root / folder / n
                if p.is_dir():
                    raise SystemExit(f"unexpected subfolder: {p}")
                files.setdefault(folder, set()).add(n)
    taken = month_names(roots)
    mapping: dict[str, str] = {}
    clashes = []
    for folder in sorted(files, key=lambda f: ymd[f]):            # earlier day first: it keeps the name
        y, m, d = ymd[folder]
        new = layout.photo_dir(y, m, d, "month")
        used = taken.setdefault(new, set())
        groups: dict[str, list[str]] = {}
        for n in sorted(files[folder]):
            groups.setdefault(stem_of(n).lower(), []).append(n)
        for names in groups.values():
            k = 0
            while True:
                cand = [n if k == 0 else with_suffix(n, k) for n in names]
                if not any(c.lower() in used for c in cand):
                    break
                k += 1
            if k:
                clashes.append((folder, names, k))
            for n, c in zip(names, cand):
                used.add(c.lower())
                mapping[f"{folder}/{n}"] = f"{new}/{c}"
    return mapping, clashes


def move(roots, mapping, log_rows, apply: bool) -> tuple[int, int]:
    moved = already = 0
    for root in roots:
        for old, new in mapping.items():
            src, dst = root / old, root / new
            if not src.exists():
                already += dst.exists()
                continue
            if dst.exists():
                raise SystemExit(f"refusing to overwrite {dst} (source {src} still there)")
            if apply:
                dst.parent.mkdir(parents=True, exist_ok=True)
                size = src.stat().st_size
                os.rename(src, dst)
                if dst.stat().st_size != size or src.exists():
                    raise SystemExit(f"rename did not complete: {src} -> {dst}")
                log_rows.append([time.strftime("%F %T"), str(root), old, new])
            moved += 1
    return moved, already


def remove_empty(roots, apply: bool) -> int:
    """Remove day folders left empty (moved now, or empty already: the sync refuses to run while any remain)."""
    n = 0
    for root in roots:
        for f in day_dirs(root):
            p = root / f
            if p.is_dir() and not os.listdir(p):
                if apply:
                    p.rmdir()
                n += 1
    return n


def update_state(db_path: Path, tsv: Path, roots, mapping, apply: bool) -> dict:
    """Rewrite every stored library path; record built rows for renamed outputs that had none."""
    stats: dict[str, int] = {}
    absmap = {}
    for root in roots:
        for prefix in {str(root), str(root).replace("/mnt/router-smb/", "/mnt/router-nfs/")}:
            for old, new in mapping.items():
                absmap[f"{prefix}/{old}"] = f"{prefix}/{new}"
    db = sqlite3.connect(db_path)
    for table in ("verified", "durations"):
        hits = [(absmap[p], p) for (p,) in db.execute(f"SELECT path FROM {table}") if p in absmap]
        stats[table] = len(hits)
        if apply:
            db.executemany(f"DELETE FROM {table} WHERE path=?", [(n,) for n, _ in hits])
            db.executemany(f"UPDATE {table} SET path=? WHERE path=?", hits)
    built = dict(db.execute("SELECT arch_rel,out_rel FROM built"))
    upd = [(mapping[o], a) for a, o in built.items() if o in mapping]
    renamed = {o: n for o, n in mapping.items() if os.path.basename(o) != os.path.basename(n)}
    add = []
    for rel, y, m, d in (db.execute("SELECT path,y,m,d FROM dates") if renamed else []):
        if rel in built:
            continue
        stem = os.path.splitext(os.path.basename(rel))[0]
        ext = "m4v" if fsutil.classify(rel) == "video" else "jpg"
        old = f"{y}-{m}-{d}/{stem}.{ext}"
        if old in renamed:
            add.append((rel, renamed[old]))
    stats["built updated"], stats["built added"] = len(upd), len(add)
    if apply:
        db.executemany("UPDATE built SET out_rel=? WHERE arch_rel=?", upd)
        db.executemany("INSERT OR REPLACE INTO built VALUES(?,?)", add)
        db.commit()
    db.close()
    if tsv.is_file():
        out, n = [], 0
        for line in tsv.read_text(errors="replace").splitlines():
            a = line.split("\t")
            if len(a) >= 2 and a[1] in mapping:
                a[1] = mapping[a[1]]
                n += 1
            out.append("\t".join(a))
        stats["camera-built.tsv"] = n
        if apply and n:
            tmp = tsv.with_name(tsv.name + ".tmp")
            tmp.write_text("\n".join(out) + "\n")
            os.replace(tmp, tsv)
    return stats


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="move the files (default: plan only)")
    ap.add_argument("--settings", default=None)
    ap.add_argument("--no-running-check", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    s = config.load(a.settings)
    if not a.no_running_check and sync_running():
        print("a sync is running: stop it first", file=sys.stderr)
        return 2
    roots = [s.desktop("PHOTOS"), s.portable("PHOTOS")]
    for r in roots:
        if not r.is_dir():
            print(f"library not mounted: {r}", file=sys.stderr)
            return 2
    plan_file = s.logs / "library-layout-plan.json"
    if plan_file.is_file():                       # an interrupted run: finish exactly the same plan
        saved = json.loads(plan_file.read_text())
        mapping, clashes = saved["mapping"], [tuple(c) for c in saved["clashes"]]
        print(f"continuing the saved plan {plan_file}")
    else:
        mapping, clashes = plan(roots)
        if a.apply and mapping:
            tmp = plan_file.with_name(plan_file.name + ".tmp")
            tmp.write_text(json.dumps({"mapping": mapping, "clashes": clashes}))
            os.replace(tmp, plan_file)
    folders = sorted({o.rsplit("/", 1)[0] for o in mapping})
    print(f"{len(mapping):,} file names in {len(folders):,} day folders -> PHOTOS/YYYY/MM; "
          f"{len(clashes)} name clash group(s) get a _N suffix")
    for folder, names, k in clashes[:8]:
        print(f"  {folder}: {', '.join(names)} -> _{k}")
    log_rows: list = []
    moved, already = move(roots, mapping, log_rows, a.apply)
    stats = update_state(s.logs / "state.db", s.logs / "camera-built.tsv", roots, mapping, a.apply)
    empty = remove_empty(roots, a.apply)
    if log_rows:
        logf = s.logs / f"library-layout-day-to-month-{time.strftime('%Y%m%d-%H%M%S')}.csv"
        with open(logf, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["time", "library", "from", "to"])
            w.writerows(log_rows)
        print(f"log: {logf}")
    done = "moved" if a.apply else "to move"
    print(f"files {done}: {moved:,} (already moved: {already:,}); empty day folders "
          f"{'removed' if a.apply else 'to remove'}: {empty:,}")
    print(("state rows rewritten: " if a.apply else "state rows to rewrite: ")
          + ", ".join(f"{k} {v:,}" for k, v in stats.items()))
    if a.apply:
        plan_file.unlink(missing_ok=True)
    print('now set [layout] library_photos = "month" in settings.toml' if a.apply
          else "plan only; nothing was changed. Run again with --apply.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
