"""Folder layout of the photo libraries (LIBRARY.DESKTOP/PHOTOS and LIBRARY.PORTABLE/PHOTOS).

"day"   = PHOTOS/YYYY-MM-DD/<name>   (the original layout)
"month" = PHOTOS/YYYY/MM/<name>
The portable library mirrors the desktop paths, so one setting ([layout] library_photos) drives both.
Switching an existing library is done once with tools/migrate_library_layout.py.
"""
from __future__ import annotations

import os
import re

from . import fsutil

LAYOUTS = ("day", "month")
DAY_DIR = re.compile(r"^([12]\d{3})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")
YEAR_DIR = re.compile(r"^[12]\d{3}$")
MONTH_DIR = re.compile(r"^(0[1-9]|1[0-2])$")


def normalize(value) -> str:
    v = str(value or "").strip().lower()
    return v if v in LAYOUTS else "day"


def photo_dir(y: str, m: str, d: str, layout: str) -> str:
    """Library folder (relative to PHOTOS) of a photo / video taken on y-m-d."""
    return f"{y}/{m}" if layout == "month" else f"{y}-{m}-{d}"


def foreign_dirs(photos_root, layout: str, limit: int = 3) -> list[str]:
    """Top-level folders of a photo library that belong to the OTHER layout (a library not migrated yet)."""
    out: list[str] = []
    try:
        names = sorted(os.listdir(photos_root))
    except OSError:
        return out
    for n in names:
        if not os.path.isdir(os.path.join(photos_root, n)):
            continue
        if (layout == "month" and DAY_DIR.match(n)) or (layout == "day" and YEAR_DIR.match(n)):
            out.append(n)
            if len(out) >= limit:
                break
    return out


# ---------------------------------------------------------------------------------------------------------------
# Camera archive (CAMERA/)
#   "date"  = CAMERA/YYYY/MM/DD/<name>                 (the original layout)
#   "model" = CAMERA/<model>/<type>/YYYY/MM/<name>     <model> = camera model, else maker, else "Unknown";
#                                                      <type> = RAW | JPEG | Videos (type_folder below)
# Switching an existing archive is done once with tools/migrate_camera_layout.py.
CAMERA_LAYOUTS = ("date", "model")
UNKNOWN_MODEL = "Unknown"
_BAD_CHARS = re.compile(r'[/\\:*?"<>|\x00-\x1f]+')
_ARCHIVE_DATE = re.compile(r"^(?:[^/]+/[^/]+/)?([12]\d{3})/(0[1-9]|1[0-2])/(?:(0[1-9]|[12]\d|3[01])/)?[^/]+$")


def normalize_camera(value) -> str:
    v = str(value or "").strip().lower()
    return v if v in CAMERA_LAYOUTS else "date"


def model_folder(make, model) -> str:
    """Folder name for a camera: its model, else its maker, else "Unknown" (safe on exFAT / SMB)."""
    for v in (model, make):
        v = _BAD_CHARS.sub("-", " ".join(str(v or "").split())).strip(" .-")
        if v:
            return v[:80]
    return UNKNOWN_MODEL


TYPE_RAW, TYPE_JPEG, TYPE_VIDEOS = "RAW", "JPEG", "Videos"
RAW_EXTRA = {"ori"}                       # OM System / Olympus .ORI frames are raw originals too


def type_folder(name: str) -> str:
    """RAW for every raw format, Videos for every video format, JPEG for every other image (JPG, HEIC, PNG ...)."""
    e = fsutil.ext_of(name)
    if e in fsutil.RAW_EXT or e in RAW_EXTRA:
        return TYPE_RAW
    if e in fsutil.VIDEO_EXT:
        return TYPE_VIDEOS
    return TYPE_JPEG


def camera_dir(model: str, name: str, y: str, m: str, d: str, layout: str) -> str:
    """Archive folder (relative to CAMERA) of an original."""
    if layout == "model":
        return f"{model}/{type_folder(name)}/{y}/{m}"
    return f"{y}/{m}/{d}"


def archive_date(rel: str) -> tuple[str, str, str] | None:
    """(YYYY, MM, DD) a file's archive folder stands for, in either layout; DD is "01" when the folder is a month."""
    mt = _ARCHIVE_DATE.match(rel)
    if not mt:
        return None
    return mt.group(1), mt.group(2), mt.group(3) or "01"


def camera_foreign_dirs(camera_root, layout: str, limit: int = 3) -> list[str]:
    """Top-level folders of the archive that belong to the OTHER layout (an archive not migrated yet)."""
    out: list[str] = []
    try:
        names = sorted(os.listdir(camera_root))
    except OSError:
        return out
    for n in names:
        if n.startswith(".") or not os.path.isdir(os.path.join(camera_root, n)):
            continue
        if (layout == "model") == bool(YEAR_DIR.match(n)):
            out.append(n)
            if len(out) >= limit:
                break
    return out
