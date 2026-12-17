"""A video rotated in digiKam plays rotated everywhere.

digiKam records the rotation of a video as an XMP tag inside the file (XMP-tiff:Orientation); video players read
only the rotation in the track header.  This module finds archive videos where the two differ and writes the
track rotation with exiftool.  Only the header changes: the audio / video streams are compared bit for bit before
the original is replaced, the file keeps its name and modification time, and (keep_originals) the untouched
original is first copied to <local_root>/BACKUPS/video-rotation-originals/ ([rotation] backup_folder).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import urllib.parse
from pathlib import Path

EXTS = (".mp4", ".mov", ".m4v")             # containers with a track rotation (MTS / AVI have none)
WANT = {3: 180, 6: 90, 8: 270}              # EXIF orientation -> degrees clockwise; 1 and mirrored values: no action
BACKUP_DIR = "BACKUPS/video-rotation-originals"
TMP_SUFFIX = ".rot-tmp"


def is_candidate(name: str) -> bool:
    return name.lower().endswith(EXTS)


def scan(paths: list[str], batch: int = 300) -> dict[str, tuple[int | None, int]]:
    """path -> (XMP orientation or None, track rotation in degrees) for every file exiftool could read."""
    out: dict[str, tuple[int | None, int]] = {}
    for i in range(0, len(paths), batch):
        r = subprocess.run(["exiftool", "-json", "-n", "-api", "LargeFileSupport=1", "-XMP-tiff:Orientation",
                            "-Composite:Rotation", *paths[i:i + batch]], capture_output=True, text=True)
        try:
            rows = json.loads(r.stdout or "[]")
        except ValueError:
            continue
        for row in rows:
            try:
                ori = int(row["Orientation"]) if "Orientation" in row else None
                out[row["SourceFile"]] = (ori, int(float(row.get("Rotation", 0) or 0)) % 360)
            except (TypeError, ValueError):
                continue
    return out


def wanted(orientation: int | None, rotation: int) -> int | None:
    """Degrees to write, or None when the file already plays the way digiKam shows it."""
    want = WANT.get(orientation)
    return want if want is not None and want != rotation else None


def _sha256(path) -> str:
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


def apply(guard, src, want: int, backup: Path | None) -> tuple[bool, str]:
    """Write the rotation into src (a file of the camera archive). (done, detail)."""
    src = Path(src)
    tmp = src.with_name(f".{src.name}{TMP_SUFFIX}")
    st = src.stat()
    if tmp.exists():
        return False, f"leftover temporary file {tmp.name}"
    if backup is not None:
        backup.parent.mkdir(parents=True, exist_ok=True)
        if not backup.exists():
            shutil.copy2(src, backup)
            if _sha256(backup) != _sha256(src):
                return False, "the backup copy differs from the original"
    r = subprocess.run(["exiftool", "-q", "-P", "-api", "LargeFileSupport=1", f"-Rotation={want}", "-o", str(tmp), str(src)],
                       capture_output=True, text=True)
    if r.returncode != 0 or not tmp.is_file():
        return False, f"exiftool failed: {r.stderr.strip()[:160]}"
    try:
        got = scan([str(tmp)]).get(str(tmp), (None, -1))[1]
        if got != want:
            raise RuntimeError(f"the rotation was not written ({got})")
        if streams_hash(tmp) != streams_hash(src):
            raise RuntimeError("audio / video streams differ")
    except RuntimeError as e:
        os.rename(tmp, tmp.with_name(tmp.name + ".rejected"))
        return False, f"check failed ({e}); original untouched"
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    guard.rewrite_camera_file(tmp, src)
    return True, f"rotation {want}"


def drop_thumbnails(path, cache: Path | None = None) -> int:
    """Remove the file manager's cached thumbnails of this file (they are keyed by name and modification time,
    which did not change), so the next look renders a fresh one."""
    cache = cache or Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "thumbnails"
    uri = "file://" + urllib.parse.quote(os.path.abspath(os.fspath(path)), safe="/!$&'()*+,;=:@~._-")
    name = hashlib.md5(uri.encode()).hexdigest() + ".png"
    n = 0
    try:
        dirs = [d for d in cache.iterdir() if d.is_dir()]
    except OSError:
        return 0
    for d in dirs:
        for f in (d / name, *d.glob(f"*/{name}")):
            try:
                f.unlink()
                n += 1
            except OSError:
                pass
    return n
