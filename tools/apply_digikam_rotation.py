#!/usr/bin/env python3
"""Write the rotation chosen in digiKam into the video container, so every player shows it.

digiKam stores a rotated video's orientation in its database and as an XMP tag (XMP-tiff:Orientation); video
players read only the rotation in the track header.  For every MP4 / MOV / M4V of the camera archive whose
digiKam orientation differs from the rotation in the file, this tool writes that rotation with exiftool.
Only the header changes: the audio and video streams are compared bit for bit before the original is replaced,
the file keeps its size, name and modification time, and the untouched original is first copied to
<local_root>/BACKUPS/video-rotation-originals/.

    python3 tools/apply_digikam_rotation.py                 # list what would change
    python3 tools/apply_digikam_rotation.py --apply         # do it
    python3 tools/apply_digikam_rotation.py --apply --only 2026/09/27/P1050184.MP4
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mediasync import config, rotation  # noqa: E402

WANT = {6: 90, 3: 180, 8: 270}          # EXIF orientation -> degrees clockwise
EXTS = (".mp4", ".mov", ".m4v")
BACKUP_DIR = "BACKUPS/video-rotation-originals"
LOG_NAME = "video-rotation-applied.csv"


def sha256(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(4 << 20), b""):
            h.update(b)
    return h.hexdigest()


def streams_hash(path) -> str:
    r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-map", "0:v:0", "-map", "0:a?",
                        "-c", "copy", "-f", "streamhash", "-hash", "md5", "-"], capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError(f"cannot hash the streams: {r.stderr.strip()[:200]}")
    return r.stdout.strip()


def file_rotations(paths: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for i in range(0, len(paths), 300):
        r = subprocess.run(["exiftool", "-json", "-api", "LargeFileSupport=1", "-Composite:Rotation", *paths[i:i + 300]],
                           capture_output=True, text=True)
        for row in json.loads(r.stdout or "[]"):
            out[row["SourceFile"]] = int(row.get("Rotation", 0) or 0)
    return out


def running(*pgrep_args: str) -> bool:
    return subprocess.run(["pgrep", *pgrep_args], capture_output=True).returncode == 0


def plan(camera: Path) -> list[tuple[str, int, int]]:
    """(relative path, rotation in the file now, rotation digiKam shows) for every video that needs the change."""
    db = sqlite3.connect(f"file:{camera / 'digikam4.db'}?mode=ro", uri=True)
    q = """SELECT a.relativePath, i.name, ii.orientation FROM Images i
           JOIN ImageInformation ii ON ii.imageid = i.id JOIN Albums a ON a.id = i.album
           WHERE i.status = 1 AND i.category = 2 AND ii.orientation IN (3, 6, 8)"""
    cand = {}
    for rel, name, ori in db.execute(q):
        p = camera / rel.lstrip("/") / name
        if name.lower().endswith(EXTS) and p.is_file():
            cand[str(p)] = WANT[ori]
    db.close()
    have = file_rotations(sorted(cand))
    return sorted((os.path.relpath(p, camera), have.get(p, 0), want) for p, want in cand.items() if have.get(p, 0) != want)


def apply_one(camera: Path, local_root: Path, rel: str, have: int, want: int, log) -> str:
    src = camera / rel
    backup = local_root / BACKUP_DIR / rel
    tmp = src.with_name(f".{src.name}.rot-tmp")
    st = src.stat()
    before = sha256(src)
    backup.parent.mkdir(parents=True, exist_ok=True)
    if not backup.exists():
        shutil.copy2(src, backup)
    if sha256(backup) != before:
        return "backup differs from the original; nothing changed"
    if tmp.exists():
        return f"leftover temporary file {tmp.name}; nothing changed"
    r = subprocess.run(["exiftool", "-q", "-P", "-api", "LargeFileSupport=1", f"-Rotation={want}", "-o", str(tmp), str(src)],
                       capture_output=True, text=True)
    if r.returncode != 0 or not tmp.is_file():
        return f"exiftool failed: {r.stderr.strip()[:160]}"
    try:
        if tmp.stat().st_size != st.st_size:
            raise RuntimeError(f"size changed ({st.st_size} -> {tmp.stat().st_size})")
        if file_rotations([str(tmp)]).get(str(tmp)) != want:
            raise RuntimeError("the rotation was not written")
        if streams_hash(tmp) != streams_hash(src):
            raise RuntimeError("audio / video streams differ")
    except RuntimeError as e:
        os.rename(tmp, tmp.with_name(tmp.name + ".rejected"))
        return f"check failed ({e}); original untouched, rejected copy kept beside it"
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(tmp, src)
    rotation.drop_thumbnails(src)          # the file manager keys thumbnails by name + date, which did not change
    log.writerow([time.strftime("%F %T"), rel, have, want, str(backup), before, sha256(src)])
    return "rotated"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="change the files (default: only list)")
    ap.add_argument("--only", action="append", default=[], help="path relative to CAMERA; may be repeated")
    ap.add_argument("--limit", type=int, default=0, help="stop after this many files")
    args = ap.parse_args()
    s = config.load()
    if s.local_root is None:
        print("no local_root in settings.toml", file=sys.stderr)
        return 2
    camera = s.camera
    todo = plan(camera)
    if args.only:
        todo = [t for t in todo if t[0] in set(args.only)]
    if args.limit:
        todo = todo[: args.limit]
    total = sum((camera / t[0]).stat().st_size for t in todo)
    print(f"{len(todo)} video(s) to rotate, {total / 1e9:.1f} GB")
    if not args.apply:
        for rel, have, want in todo[:40]:
            print(f"  {rel}: {have} -> {want}")
        return 0
    if running("-x", "digikam") or running("-f", "^python3 -m mediasync"):
        print("digiKam or a sync run is active: close it first", file=sys.stderr)
        return 3
    counts: dict[str, int] = {}
    logf = s.logs / LOG_NAME
    new = not logf.exists()
    with open(logf, "a", newline="") as fh:
        log = csv.writer(fh)
        if new:
            log.writerow(["time", "file", "rotation_before", "rotation_after", "backup", "sha256_before", "sha256_after"])
        for n, (rel, have, want) in enumerate(todo, 1):
            if have != 0:
                res = f"skipped: the file already has a different rotation ({have})"
            else:
                try:
                    res = apply_one(camera, s.local_root, rel, have, want, log)
                except (OSError, RuntimeError) as e:
                    res = f"failed: {e}"
            fh.flush()
            counts[res.split(":")[0].split(" (")[0]] = counts.get(res.split(":")[0].split(" (")[0], 0) + 1
            print(f"[{n}/{len(todo)}] {rel}: {res}", flush=True)
    print("result:", ", ".join(f"{v} {k}" for k, v in sorted(counts.items())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
