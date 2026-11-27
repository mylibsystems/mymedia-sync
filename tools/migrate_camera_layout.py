#!/usr/bin/env python3
"""One-time move of the camera archive from CAMERA/YYYY/MM/DD to CAMERA/<model>/<type>/YYYY/MM, rebuilding nothing.

    <model> = camera model from the file, else its maker, else "Unknown"   (mediasync/layout.py model_folder)
    <type>  = RAW | JPEG | Videos                                          (mediasync/layout.py type_folder)

--retype re-sorts an archive that is already in the model layout into the current <type> folders (it was first
migrated with one folder per extension: JPG, RW2, MOV ...); same guarantees, same state rewrite.

Every original keeps its bytes and modification time (a rename on the same disk). Year and month are the ones of the
folder the file is in now. The sync state is rewritten to the new paths (dates, rotation, built, durations, verified,
logs/camera-built.tsv, logs/unrecoverable-originals.csv), so the next run detects no change and rebuilds nothing.

When two days of one month put the same name into one folder (IMG_0087.JPG on the 17th and the 30th), the earlier day
keeps it and every file of the later day with that stem (its JPG, RAW, ...) gets the same free _N suffix; each such
rename is listed. Hidden leftovers (.DS_Store, .*.partial-*) are moved to <local_root>/BACKUPS/camera-leftovers/,
never deleted. digiKam's own files in CAMERA (digikam4.db ..., .dtrash) are not touched; digiKam rescans the folders.

    python3 tools/migrate_camera_layout.py [--models logs/camera-models-*.json]          # plan only
    python3 tools/migrate_camera_layout.py [--models ...] --apply                        # move + state
Refuses while a sync or digiKam runs. The plan is saved (logs/camera-layout-plan.json) before the first move, so
an interrupted run finishes with exactly the same names. Afterwards set [layout] camera = "model" in settings.toml.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mediasync import config, layout  # noqa: E402

DAY = re.compile(r"^([12]\d{3})/(0[1-9]|1[0-2])/(0[1-9]|[12]\d|3[01])$")


def running(*pattern) -> bool:
    return subprocess.run(["pgrep", *pattern], capture_output=True).returncode == 0


def scan(cam: Path):
    """(originals {old_rel: (y, m, d)}, hidden leftovers [rel]) of the date layout."""
    files, hidden = {}, []
    for y in sorted(os.listdir(cam)):
        if not layout.YEAR_DIR.match(y) or not (cam / y).is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(cam / y):
            rel_dir = os.path.relpath(dirpath, cam)
            for n in filenames:
                rel = f"{rel_dir}/{n}"
                if n.startswith("."):
                    hidden.append(rel)
                    continue
                mt = DAY.match(rel_dir)
                if not mt:
                    raise SystemExit(f"original outside a YYYY/MM/DD folder: {rel}")
                files[rel] = mt.groups()
    return files, hidden


def read_models(cam: Path, rels, cache: Path | None) -> dict[str, str]:
    """old_rel -> model folder; from an exiftool -json cache where it has the file, exiftool otherwise."""
    tags: dict[str, tuple] = {}
    if cache and cache.is_file():
        for d in json.loads(cache.read_text(errors="replace") or "[]"):
            p = Path(d.get("SourceFile", ""))
            p = p if p.is_absolute() else cam.parent / p
            if not (d.get("Make") or d.get("Model")):
                continue                     # a fast read misses iPhone MOV tags stored after the video data
            try:
                tags[str(p.relative_to(cam))] = (d.get("Make"), d.get("Model"))
            except ValueError:
                pass
    need = [r for r in rels if r not in tags]
    for i in range(0, len(need), 1000):
        part = need[i:i + 1000]
        r = subprocess.run(["exiftool", "-q", "-q", "-json", "-Make", "-Model", "-@", "-"],
                           input="\n".join(str(cam / x) for x in part), capture_output=True, text=True)
        for d in json.loads(r.stdout or "[]"):
            tags[os.path.relpath(d["SourceFile"], cam)] = (d.get("Make"), d.get("Model"))
        print(f"  read camera model of {min(i + 1000, len(need)):,}/{len(need):,} files not in the cache", flush=True)
    return {r: layout.model_folder(*tags.get(r, (None, None))) for r in rels}


def plan(cam: Path, files: dict, models: dict):
    """{old_rel: new_rel} and the renamed groups."""
    groups: dict[tuple, list[str]] = {}
    for rel, (y, m, d) in files.items():
        stem = os.path.splitext(os.path.basename(rel))[0]
        groups.setdefault((y, m, d, stem.lower()), []).append(rel)
    used: dict[str, set[str]] = {}
    mapping, renamed = {}, []
    for key in sorted(groups):                                   # earlier day first: it keeps the name
        y, m, d, _ = key
        rels = sorted(groups[key])
        k = 0
        while True:
            cand = []
            for rel in rels:
                name = os.path.basename(rel)
                stem, ext = os.path.splitext(name)
                new_name = name if k == 0 else f"{stem}_{k}{ext}"
                folder = layout.camera_dir(models[rel], name, y, m, d, "model")
                cand.append((folder, new_name))
            if not any(n.lower() in used.get(f, set()) or (cam / f / n).exists() for f, n in cand):
                break
            k += 1
        for rel, (f, n) in zip(rels, cand):
            used.setdefault(f, set()).add(n.lower())
            mapping[rel] = f"{f}/{n}"
        if k:
            renamed.append((rels, k))
    return mapping, renamed


def model_files(cam: Path) -> list[str]:
    """Every original of the model layout: <model>/<type>/YYYY/MM/<name>."""
    out = []
    for model in sorted(os.listdir(cam)):
        if model.startswith(".") or layout.YEAR_DIR.match(model) or not (cam / model).is_dir():
            continue
        for dirpath, _, filenames in os.walk(cam / model):
            for n in filenames:
                rel = os.path.relpath(os.path.join(dirpath, n), cam)
                if rel.count("/") != 4 or not layout.archive_date(rel.split("/", 2)[2]):
                    raise SystemExit(f"not <model>/<type>/YYYY/MM/<name>: {rel}")
                out.append(rel)
    return out


def retype_plan(cam: Path) -> dict[str, str]:
    """{old_rel: new_rel} for originals whose <type> folder is not the current rule."""
    mapping, seen = {}, {}
    for rel in model_files(cam):
        model, typ, y, m, name = rel.split("/")
        want = layout.type_folder(name)
        new = f"{model}/{want}/{y}/{m}/{name}"
        key = new.lower()
        if key in seen and seen[key] != rel:
            raise SystemExit(f"two originals would share one name: {seen[key]} and {rel} -> {new}")
        seen[key] = rel
        if typ != want:
            mapping[rel] = new
    return mapping


def remove_empty_model_dirs(cam: Path, apply: bool) -> int:
    n = 0
    for model in sorted(os.listdir(cam)):
        if model.startswith(".") or not (cam / model).is_dir():
            continue
        for dirpath, _, _ in sorted(os.walk(cam / model), key=lambda w: -w[0].count("/")):
            if dirpath != str(cam / model) and not os.listdir(dirpath):
                if apply:
                    os.rmdir(dirpath)
                n += 1
    return n


def retype(s, a) -> int:
    cam = s.camera
    mapping = retype_plan(cam)
    moves: dict[str, int] = {}
    for o, n in mapping.items():
        k = f"{o.split('/')[1]} -> {n.split('/')[1]}"
        moves[k] = moves.get(k, 0) + 1
    print(f"{len(mapping):,} originals change <type> folder")
    for k, c in sorted(moves.items(), key=lambda x: -x[1]):
        print(f"  {c:7,}  {k}")
    log_rows = []
    for old, new in mapping.items():
        src, dst = cam / old, cam / new
        if dst.exists():
            raise SystemExit(f"refusing to overwrite {dst}")
        if a.apply:
            st = src.stat()
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(src, dst)
            st2 = dst.stat()
            if src.exists() or st2.st_size != st.st_size or st2.st_mtime_ns != st.st_mtime_ns:
                raise SystemExit(f"rename did not complete cleanly: {src} -> {dst}")
            log_rows.append([time.strftime("%F %T"), old, new, "retype"])
    stats = rewrite_state(s, mapping, a.apply)
    empty = remove_empty_model_dirs(cam, a.apply)
    if log_rows:
        logf = s.logs / f"camera-layout-retype-{time.strftime('%Y%m%d-%H%M%S')}.csv"
        with open(logf, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["time", "from", "to", "note"])
            w.writerows(log_rows)
        print(f"log: {logf}")
    print(f"originals {'moved' if a.apply else 'to move'}: {len(mapping):,}; empty folders "
          f"{'removed' if a.apply else 'to remove'}: {empty:,}")
    print(("state rows rewritten: " if a.apply else "state rows to rewrite: ")
          + ", ".join(f"{k} {v:,}" for k, v in stats.items()))
    if not a.apply:
        print("plan only; nothing was changed. Run again with --apply.")
    return 0


def rewrite_state(s, mapping: dict, apply: bool) -> dict:
    stats: dict[str, int] = {}
    cam = str(s.camera)
    db = sqlite3.connect(s.logs / "state.db")

    def rekey(table, col, conv):
        rows = [r[0] for r in db.execute(f"SELECT {col} FROM {table}")]
        hits = [(conv[r], r) for r in rows if r in conv]
        stats[table] = len(hits)
        if apply:
            db.executemany(f"DELETE FROM {table} WHERE {col}=?", [(n,) for n, _ in hits])
            db.executemany(f"UPDATE {table} SET {col}=? WHERE {col}=?", hits)

    rekey("dates", "path", mapping)
    rekey("rotation", "path", mapping)
    rekey("built", "arch_rel", mapping)
    absmap = {f"{cam}/{o}": f"{cam}/{n}" for o, n in mapping.items()}
    rekey("durations", "path", absmap)
    rekey("verified", "path", absmap)
    if apply:
        db.commit()
    db.close()
    for fname, col, sep in (("camera-built.tsv", 0, "\t"), ("unrecoverable-originals.csv", 1, ",")):
        f = s.logs / fname
        if not f.is_file():
            continue
        if sep == ",":
            with open(f, newline="") as fh:
                rows = list(csv.reader(fh))
        else:
            rows = [line.split("\t") for line in f.read_text(errors="replace").splitlines()]
        n = 0
        for r in rows:
            if len(r) > col and r[col] in mapping:
                r[col] = mapping[r[col]]
                n += 1
        stats[fname] = n
        if apply and n:
            tmp = f.with_name(f.name + ".tmp")
            if sep == ",":
                with open(tmp, "w", newline="") as fh:
                    csv.writer(fh).writerows(rows)
            else:
                tmp.write_text("\n".join("\t".join(r) for r in rows) + "\n")
            os.replace(tmp, f)
    return stats


def remove_empty_dirs(cam: Path, apply: bool) -> int:
    n = 0
    for y in sorted(os.listdir(cam)):
        if not layout.YEAR_DIR.match(y) or not (cam / y).is_dir():
            continue
        for dirpath, _, _ in sorted(os.walk(cam / y), key=lambda w: -w[0].count("/")):
            if not os.listdir(dirpath):
                if apply:
                    os.rmdir(dirpath)
                n += 1
    return n


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="move the files (default: plan only)")
    ap.add_argument("--models", default=None, help="exiftool -json -Make -Model output to reuse")
    ap.add_argument("--retype", action="store_true", help="archive already in the model layout: re-sort <type> folders")
    ap.add_argument("--settings", default=None)
    ap.add_argument("--no-running-check", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    s = config.load(a.settings)
    cam = s.camera
    if not a.no_running_check:
        if running("-f", r"^python3 -m mediasync"):
            print("a sync is running: stop it first", file=sys.stderr)
            return 2
        if running("-x", "digikam"):
            print("digiKam is open: close it first", file=sys.stderr)
            return 2
    if not cam.is_dir():
        print(f"camera archive not mounted: {cam}", file=sys.stderr)
        return 2
    if a.retype:
        return retype(s, a)
    plan_file = s.logs / "camera-layout-plan.json"
    files, hidden = scan(cam)
    if plan_file.is_file():
        saved = json.loads(plan_file.read_text())
        mapping, renamed = saved["mapping"], saved["renamed"]
        print(f"continuing the saved plan {plan_file}")
        new = sorted(set(files) - set(mapping))
        if new:
            raise SystemExit(f"{len(new)} original(s) not in the saved plan (e.g. {new[0]}): remove {plan_file} "
                             f"only if no file has been moved yet")
    else:
        print(f"{len(files):,} originals in the date layout; reading camera models ...", flush=True)
        models = read_models(cam, list(files), Path(a.models) if a.models else None)
        mapping, renamed = plan(cam, files, models)
        if a.apply and mapping:
            tmp = plan_file.with_name(plan_file.name + ".tmp")
            tmp.write_text(json.dumps({"mapping": mapping, "renamed": renamed}))
            os.replace(tmp, plan_file)
    folders: dict[str, int] = {}
    for n in mapping.values():
        top = n.split("/", 2)
        folders[f"{top[0]}/{top[1]}"] = folders.get(f"{top[0]}/{top[1]}", 0) + 1
    print(f"{len(mapping):,} originals -> {len(folders)} <model>/<type> folders; {len(renamed)} name group(s) get a _N suffix")
    for f, c in sorted(folders.items(), key=lambda x: -x[1])[:25]:
        print(f"  {c:7,}  {f}")
    for rels, k in renamed[:6]:
        print(f"  renamed: {', '.join(rels)} -> _{k}")
    log_rows, moved, already = [], 0, 0
    for old, new in mapping.items():
        src, dst = cam / old, cam / new
        if not src.exists():
            already += dst.exists()
            continue
        if dst.exists():
            raise SystemExit(f"refusing to overwrite {dst} (source {src} still there)")
        if a.apply:
            st = src.stat()
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(src, dst)
            st2 = dst.stat()
            if src.exists() or st2.st_size != st.st_size or st2.st_mtime_ns != st.st_mtime_ns:
                raise SystemExit(f"rename did not complete cleanly: {src} -> {dst}")
            log_rows.append([time.strftime("%F %T"), old, new, "renamed" if os.path.basename(old) != os.path.basename(new) else ""])
        moved += 1
    leftovers = (s.local_root or cam.parent) / "BACKUPS" / "camera-leftovers"
    for rel in hidden:
        dst = leftovers / rel
        if a.apply:
            if dst.exists():
                raise SystemExit(f"refusing to overwrite {dst}")
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(cam / rel, dst)
            log_rows.append([time.strftime("%F %T"), rel, str(dst), "hidden leftover moved out"])
    stats = rewrite_state(s, mapping, a.apply)
    empty = remove_empty_dirs(cam, a.apply)
    if log_rows:
        logf = s.logs / f"camera-layout-date-to-model-{time.strftime('%Y%m%d-%H%M%S')}.csv"
        with open(logf, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["time", "from", "to", "note"])
            w.writerows(log_rows)
        print(f"log: {logf}")
    print(f"originals {'moved' if a.apply else 'to move'}: {moved:,} (already moved: {already:,}); hidden leftovers "
          f"{'moved to ' + str(leftovers) if a.apply else 'to move out'}: {len(hidden)}; empty date folders "
          f"{'removed' if a.apply else 'to remove'}: {empty:,}")
    print(("state rows rewritten: " if a.apply else "state rows to rewrite: ")
          + ", ".join(f"{k} {v:,}" for k, v in stats.items()))
    if a.apply:
        plan_file.unlink(missing_ok=True)
        print('now set [layout] camera = "model" in settings.toml')
    else:
        print("plan only; nothing was changed. Run again with --apply.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
