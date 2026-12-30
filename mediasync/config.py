"""Settings (settings.toml + environment) and the derived folder layout."""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import layout

try:
    import tomllib
except ImportError:  # Python < 3.11
    tomllib = None

REPO = Path(__file__).resolve().parent.parent
SOURCE_TYPES = ("CAMERA", "DOWNLOADS", "MUSIC", "MOVIES", "TV", "PHOTOS", "VIDEO")
LIBRARY_TYPES = ("MUSIC", "MOVIES", "TV", "PHOTOS")

DEFAULTS = {
    "paths": {"local_root": "", "router_root": "/mnt/router-smb",
              "desktop_folder": "LIBRARY.DESKTOP", "portable_folder": "LIBRARY.PORTABLE"},
    "ingest": {"enabled": True, "from_root": "", "verify": True, "streams": 3},
    "run": {"workers": 0, "video_workers": 2, "retry": 1, "deep_verify": False, "nice": 0, "io_idle": False},
    "safety": {"allow_router_inputs": False, "min_free_gb": 2, "atomic_publish": True, "source_delete_check": "full"},
    "repair": {"enabled": True, "music_sources": []},
    "rotation": {"apply": True, "keep_originals": True, "refresh_thumbnails": True,
                 "backup_folder": "BACKUPS/video-rotation-originals"},
    "dates": {"video_local_time": True, "archive_folder_for_undated": True, "name_before_file_date": True},
    "layout": {"library_photos": "day", "camera": "date"},
    "imports": {"enabled": True, "folder": "IMPORTS"},
    "changed": {"rebuild": True, "max_share": 0.10},
    "orphans": {"remove": True, "max_share": 0.10, "keep_removed": True, "backup_folder": "BACKUPS/library-orphans"},
    # The name on disk of every folder the app knows by a fixed word: the inbox, the camera archive, the inbox's
    # subfolders and the library's (music, movies, tv, photos have the same name in both).
    "folders": {"unsorted": "UNSORTED", "camera": "CAMERA", "downloads": "DOWNLOADS", "music": "MUSIC",
                "movies": "MOVIES", "tv": "TV", "photos": "PHOTOS", "video": "VIDEO"},
    "video": {"audio_langs": "eng ukr rus", "tv_overrides": "tv-overrides.conf", "meta_backfill": True,
              "label_by_width": True},
    # Which profile builds the portable copy of a movie / episode, and which names go first in that queue.
    "portable": {"profile": "walkman", "base_profile": "walkman", "first": []},
    # A profile = the portable video settings of one device. `libraries` = the video libraries it is used for
    # (movies, tv; empty = both); the others are built with [portable] base_profile. Music and photos have one
    # portable form and are not part of a profile.
    "profiles": {
        "walkman": {     # Sony NWZ-A720: the values config.sh has always used
            "libraries": [], "label": "walkman", "codec": "libx264", "h264_profile": "baseline", "level": "1.3",
            "width": 320, "height": 240, "pad": True, "crf": 16, "maxrate": "768k", "bufsize": "768k", "fps": 30,
            "refs": "1", "bframes": "0", "preset": "", "audio_codec": "libfdk_aac", "audio_bitrate": "288k",
            "audio_rate": 48000, "audio_channels": 2, "full_range": True, "force_sdr": True,
            "sidecar_thumb": True, "thumb_width": 240, "thumb_height": 320,
            "tonemap": "hable", "tonemap_npl": 100, "tonemap_desat": 0,
        },
        "iphone6": {    # 1334x750 screen; H.264 High, AAC-LC stereo up to 160 kbps at 48 kHz (Apple's stated limits)
            "libraries": ["movies"], "label": "iphone6", "codec": "libx264", "h264_profile": "high", "level": "4.1",
            "width": 1334, "height": 750, "pad": False, "crf": 18, "maxrate": "10M", "bufsize": "20M", "fps": 0,
            "refs": "", "bframes": "", "preset": "medium", "audio_codec": "libfdk_aac", "audio_bitrate": "160k",
            "audio_rate": 48000, "audio_channels": 2, "full_range": False, "force_sdr": True,
            "sidecar_thumb": False, "thumb_width": 240, "thumb_height": 320,
            "tonemap": "mobius", "tonemap_npl": 100, "tonemap_desat": 0,
        },
    },
}

# Profile key -> the worker variable it sets (config.sh holds the same names with the walkman values).
PROFILE_ENV = {
    "label": "PORTABLE_VIDEO_LABEL", "codec": "PORTABLE_VIDEO_CODEC", "h264_profile": "PORTABLE_VIDEO_PROFILE",
    "level": "PORTABLE_VIDEO_LEVEL", "width": "PORTABLE_VIDEO_WIDTH", "height": "PORTABLE_VIDEO_HEIGHT",
    "pad": "PORTABLE_VIDEO_PAD", "crf": "PORTABLE_VIDEO_CRF", "maxrate": "PORTABLE_VIDEO_MAXRATE",
    "bufsize": "PORTABLE_VIDEO_BUFSIZE", "fps": "PORTABLE_VIDEO_FPS", "refs": "PORTABLE_VIDEO_REFS",
    "bframes": "PORTABLE_VIDEO_BFRAMES", "preset": "PORTABLE_VIDEO_PRESET", "audio_codec": "PORTABLE_VIDEO_AUDIO_CODEC",
    "audio_bitrate": "PORTABLE_VIDEO_AUDIO_BITRATE", "audio_rate": "PORTABLE_VIDEO_AUDIO_RATE",
    "audio_channels": "PORTABLE_VIDEO_AUDIO_CHANNELS", "full_range": "PORTABLE_VIDEO_FULL_RANGE",
    "force_sdr": "PORTABLE_VIDEO_FORCE_SDR", "sidecar_thumb": "PORTABLE_VIDEO_SIDECAR_THUMB",
    "thumb_width": "PORTABLE_VIDEO_SIDECAR_THUMB_WIDTH", "thumb_height": "PORTABLE_VIDEO_SIDECAR_THUMB_HEIGHT",
    "tonemap": "PORTABLE_VIDEO_TONEMAP_ALG", "tonemap_npl": "PORTABLE_VIDEO_TONEMAP_NPL",
    "tonemap_desat": "PORTABLE_VIDEO_TONEMAP_DESAT",
}
PROFILE_LIBRARIES = ("MOVIES", "TV")     # the libraries a profile can cover


def _parse_flat_toml(text: str) -> dict:
    """Minimal TOML subset (sections, strings, ints, bools) for Python < 3.11."""
    out: dict = {}
    cur = out
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip() if '"' not in raw else raw.strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            cur = out.setdefault(line[1:-1].strip(), {})
            continue
        if "=" not in line:
            continue
        key, val = (x.strip() for x in line.split("=", 1))
        if val.startswith("["):
            val = re.findall(r'"([^"]*)"', val)
        elif val.startswith('"'):
            val = val[1: val.rfind('"')]
        elif val.lower() in ("true", "false"):
            val = val.lower() == "true"
        else:
            try:
                val = int(val)
            except ValueError:
                pass
        cur[key] = val
    return out


def _load_toml(path: Path) -> dict:
    data = path.read_bytes()
    if tomllib is not None:
        return tomllib.loads(data.decode("utf-8"))
    return _parse_flat_toml(data.decode("utf-8"))


@dataclass
class Settings:
    local_root: Path | None
    router_root: Path
    ingest_enabled: bool
    ingest_from: Path
    ingest_verify: bool
    ingest_streams: int
    workers: int
    video_workers: int
    retry: int
    deep_verify: bool
    allow_router_inputs: bool
    min_free_gb: float = 2.0
    atomic_publish: bool = True
    source_delete_check: str = "full"
    rotation_apply: bool = True
    rotation_keep_originals: bool = True
    rotation_refresh_thumbnails: bool = True
    date_video_local_time: bool = True
    date_archive_folder_for_undated: bool = True
    date_name_before_file_date: bool = True
    library_photos: str = "day"
    camera_layout: str = "date"
    imports_enabled: bool = True
    imports_folder: str = "IMPORTS"
    changed_rebuild: bool = True
    changed_max_share: float = 0.10
    orphans_remove: bool = True
    orphans_max_share: float = 0.10
    orphans_keep_removed: bool = True
    orphans_backup_folder: str = "BACKUPS/library-orphans"          # under local_root
    video_audio_langs: str = "eng ukr rus"
    tv_overrides: str = "tv-overrides.conf"
    video_meta_backfill: bool = True
    video_label_by_width: bool = True
    run_nice: int = 0
    run_io_idle: bool = False
    portable_profile: str = "walkman"
    portable_base_profile: str = "walkman"
    portable_first: tuple = ()
    profiles: dict = field(default_factory=lambda: {k: dict(v) for k, v in DEFAULTS["profiles"].items()})
    repair_enabled: bool = True
    repair_music_sources: tuple = ()
    desktop_folder: str = "LIBRARY.DESKTOP"     # under router_root; may hold a slash ("library/desktop")
    portable_folder: str = "LIBRARY.PORTABLE"
    folders: dict = field(default_factory=dict)   # "MUSIC" -> its name on disk; a missing word is its own name
    rotation_backup_folder: str = "BACKUPS/video-rotation-originals"   # under local_root
    repo: Path = REPO
    settings_file: Path | None = None

    # ---- derived layout -------------------------------------------------
    def folder(self, kind: str) -> str:
        """The name on disk of the folder the app calls UNSORTED, CAMERA, MUSIC ... ([folders] in settings.toml)."""
        return self.folders.get(kind, kind)

    @property
    def inputs_on_router(self) -> bool:
        return self.local_root is None

    @property
    def inputs_root(self) -> Path:
        return self.local_root if self.local_root else self.router_root

    @property
    def unsorted(self) -> Path:
        return self.inputs_root / self.folder("UNSORTED")

    @property
    def camera(self) -> Path:
        return self.inputs_root / self.folder("CAMERA")

    @property
    def imports(self) -> Path | None:
        """Extra copy of every new camera original, one flat folder per sync session; None = off. Write-only:
        no phase ever reads it."""
        if not self.imports_enabled or self.local_root is None or not self.imports_folder:
            return None
        return self.local_root / self.imports_folder

    @property
    def tv_overrides_file(self) -> str:
        """The curated TV overrides file the workers read; "" = none."""
        if not self.tv_overrides:
            return ""
        p = Path(self.tv_overrides)
        return str(p if p.is_absolute() else self.repo / p)

    @property
    def logs(self) -> Path:
        return (self.local_root / "logs") if self.local_root else (self.repo / "logs")

    @property
    def staging(self) -> Path:
        return (self.local_root / ".mediasync-staging") if self.local_root else Path("/tmp/mediasync-staging")

    @property
    def desktop_root(self) -> Path:
        return self.router_root / self.desktop_folder

    @property
    def portable_root(self) -> Path:
        return self.router_root / self.portable_folder

    def source_dir(self, kind: str) -> Path:
        return self.unsorted / self.folder(kind)

    def desktop(self, kind: str) -> Path:
        return self.desktop_root / self.folder(kind)

    def portable(self, kind: str) -> Path:
        return self.portable_root / self.folder(kind)

    @property
    def min_free_bytes(self) -> int:
        return int(max(0.0, self.min_free_gb) * 1024 ** 3)

    @property
    def n_workers(self) -> int:
        return self.workers if self.workers > 0 else max(1, os.cpu_count() or 2)

    # ---- portable profiles ----------------------------------------------
    def profile_for(self, lib: str) -> str:
        """The profile that builds this library's portable video: the chosen one where it covers the library,
        the base profile everywhere else."""
        p = self.profiles.get(self.portable_profile)
        if p is not None and lib in PROFILE_LIBRARIES:
            libs = [str(x).upper() for x in (p.get("libraries") or [])]
            if not libs or lib in libs:
                return self.portable_profile
        return self.portable_base_profile

    def profile_env(self, lib: str) -> dict:
        """The worker variables of that profile ({} for a library without portable video)."""
        if lib not in PROFILE_LIBRARIES:
            return {}
        base = DEFAULTS["profiles"]["walkman"]
        p = {**base, **self.profiles.get(self.profile_for(lib), {})}
        out = {}
        for key, var in PROFILE_ENV.items():
            v = p.get(key, base[key])
            out[var] = ("1" if v else "0") if isinstance(v, bool) else str(v)
        return out

    def portable_label(self, lib: str) -> str:
        return self.profile_env(lib).get("PORTABLE_VIDEO_LABEL", DEFAULTS["profiles"]["walkman"]["label"])

    # ---- engine (bash workers) environment ------------------------------
    def engine_env(self, extra: dict | None = None) -> dict:
        """Environment for the shell workers; points them at the same folders."""
        env = dict(os.environ)
        env.update({
            "MEDIA_PATH": str(self.router_root),
            "LIBRARY_DESKTOP_NAME": self.desktop_folder,
            "LIBRARY_PORTABLE_NAME": self.portable_folder,
            "UNSORTED_ROOT": str(self.unsorted),
            **{f"FOLDER_{k}": self.folder(k) for k in ("UNSORTED",) + SOURCE_TYPES},
            **{f"{k}_SOURCE": str(self.source_dir(k)) for k in SOURCE_TYPES},
            "DESKTOP_MUSIC_ROOT": str(self.desktop("MUSIC")),
            "DESKTOP_MOVIES_ROOT": str(self.desktop("MOVIES")),
            "DESKTOP_TV_ROOT": str(self.desktop("TV")),
            "DESKTOP_PHOTOS_ROOT": str(self.desktop("PHOTOS")),
            "DESKTOP_CAMERA_ROOT": str(self.camera),
            "PORTABLE_MUSIC_ROOT": str(self.portable("MUSIC")),
            "PORTABLE_MOVIES_ROOT": str(self.portable("MOVIES")),
            "PORTABLE_TV_ROOT": str(self.portable("TV")),
            "PORTABLE_PHOTOS_ROOT": str(self.portable("PHOTOS")),
            "STAGING_ROOT": str(self.staging),
            "LOG_DIR": str(self.logs / "engine"),
            "CAMERA_INDEX_FILE": str(self.logs / "camera-built.tsv"),
            "DEGRADED_LOG": str(self.logs / "camera-degraded.tsv"),
            "BUILD_PROGRESS_FILE": str(self.logs / ".camera-build-progress"),
            "DELETE_AFTER_IMPORT": "1",
            "ATOMIC_PUBLISH": "1" if self.atomic_publish else "0",
            "SOURCE_DELETE_CHECK": self.source_delete_check,
            "DATE_VIDEO_LOCAL_TIME": "1" if self.date_video_local_time else "0",
            "DATE_ARCHIVE_FOLDER_FOR_UNDATED": "1" if self.date_archive_folder_for_undated else "0",
            "DATE_NAME_BEFORE_FILE_DATE": "1" if self.date_name_before_file_date else "0",
            "LIBRARY_PHOTO_LAYOUT": self.library_photos,
            "CAMERA_LAYOUT": self.camera_layout,
            "DESKTOP_VIDEO_AUDIO_LANGS": self.video_audio_langs,
            "PORTABLE_VIDEO_AUDIO_LANGS": self.video_audio_langs,
            "TV_OVERRIDES_FILE": self.tv_overrides_file,
            "VIDEO_META_BACKFILL": "1" if self.video_meta_backfill else "0",
            "VIDEO_LABEL_BY_WIDTH": "1" if self.video_label_by_width else "0",
            "SYNC_AUTOTEE": "0",
            "MEDIASYNC_DIRS_READY": "1",          # the app creates the folders once; workers skip mkdir
            "MAX_PARALLEL_JOBS": str(self.n_workers),
            "TMPDIR": str(self.staging / "tmp"),
        })
        if extra:
            env.update({k: str(v) for k, v in extra.items()})
        return env


def _folder(value, default: str) -> str:
    """A library folder name relative to router_root: no leading or trailing slash, never empty."""
    return str(value or "").strip().strip("/") or default


def load(path: str | os.PathLike | None = None) -> Settings:
    """Load settings.toml (path, $MEDIASYNC_SETTINGS or <repo>/settings.toml)."""
    cfg = {sec: dict(vals) for sec, vals in DEFAULTS.items()}
    sf = Path(path or os.environ.get("MEDIASYNC_SETTINGS") or REPO / "settings.toml")
    used = None
    if sf.is_file():
        for sec, vals in _load_toml(sf).items():
            if isinstance(vals, dict):
                cfg.setdefault(sec, {}).update(vals)
        used = sf
    p, ing, run, saf = cfg["paths"], cfg["ingest"], cfg["run"], cfg["safety"]
    rep = cfg.get("repair", {})
    dat = cfg.get("dates", {})
    rot = cfg.get("rotation", {})
    lay = cfg.get("layout", {})
    imp = cfg.get("imports", {})
    orp = cfg.get("orphans", {})
    chg = cfg.get("changed", {})
    vid = cfg.get("video", {})
    por = cfg.get("portable", {})
    profiles = {k: dict(v) for k, v in DEFAULTS["profiles"].items()}
    if sf.is_file():
        for name, vals in (_load_toml(sf).get("profiles") or {}).items():
            if isinstance(vals, dict):
                profiles.setdefault(str(name), {}).update(vals)      # a profile in the file adds to / changes the built-in one
    first = por.get("first") or []
    if isinstance(first, str):
        first = [first]
    srcs = rep.get("music_sources") or []
    if isinstance(srcs, str):
        srcs = [srcs]
    local = str(p.get("local_root") or "").strip()
    router = Path(str(p.get("router_root") or "/mnt/router-smb"))
    from_root = str(ing.get("from_root") or "").strip()
    return Settings(
        local_root=Path(local) if local else None,
        router_root=router,
        desktop_folder=_folder(p.get("desktop_folder"), "LIBRARY.DESKTOP"),
        portable_folder=_folder(p.get("portable_folder"), "LIBRARY.PORTABLE"),
        folders={k.upper(): _folder(cfg.get("folders", {}).get(k), k.upper()) for k in DEFAULTS["folders"]},
        rotation_backup_folder=_folder(rot.get("backup_folder"), "BACKUPS/video-rotation-originals"),
        ingest_enabled=bool(ing.get("enabled", True)),
        ingest_from=Path(from_root) if from_root else router,
        ingest_verify=bool(ing.get("verify", True)),
        ingest_streams=max(1, int(ing.get("streams", 3))),
        workers=int(run.get("workers", 0)),
        video_workers=max(1, int(run.get("video_workers", 2))),
        retry=max(0, int(run.get("retry", 1))),
        deep_verify=bool(run.get("deep_verify", False)),
        run_nice=max(0, min(19, int(run.get("nice", 0) or 0))),
        run_io_idle=bool(run.get("io_idle", False)),
        allow_router_inputs=bool(saf.get("allow_router_inputs", False)),
        min_free_gb=float(saf.get("min_free_gb", 2)),
        atomic_publish=bool(saf.get("atomic_publish", True)),
        source_delete_check="header" if str(saf.get("source_delete_check", "full")).strip().lower() == "header" else "full",
        rotation_apply=bool(rot.get("apply", True)),
        rotation_keep_originals=bool(rot.get("keep_originals", True)),
        rotation_refresh_thumbnails=bool(rot.get("refresh_thumbnails", True)),
        date_video_local_time=bool(dat.get("video_local_time", True)),
        date_archive_folder_for_undated=bool(dat.get("archive_folder_for_undated", True)),
        date_name_before_file_date=bool(dat.get("name_before_file_date", True)),
        library_photos=layout.normalize(lay.get("library_photos", "day")),
        camera_layout=layout.normalize_camera(lay.get("camera", "date")),
        imports_enabled=bool(imp.get("enabled", True)),
        changed_rebuild=bool(chg.get("rebuild", True)),
        changed_max_share=float(chg.get("max_share", 0.10)),
        orphans_remove=bool(orp.get("remove", True)),
        orphans_max_share=float(orp.get("max_share", 0.10)),
        orphans_keep_removed=bool(orp.get("keep_removed", True)),
        orphans_backup_folder=_folder(orp.get("backup_folder"), "BACKUPS/library-orphans"),
        imports_folder=str(imp.get("folder", "IMPORTS") or "").strip().strip("/"),
        video_audio_langs=" ".join(str(vid.get("audio_langs", "eng ukr rus") or "").lower().split()),
        tv_overrides=str(vid.get("tv_overrides", "tv-overrides.conf") or "").strip(),
        video_meta_backfill=bool(vid.get("meta_backfill", True)),
        video_label_by_width=bool(vid.get("label_by_width", True)),
        portable_profile=str(por.get("profile", "walkman") or "walkman").strip(),
        portable_base_profile=str(por.get("base_profile", "walkman") or "walkman").strip(),
        portable_first=tuple(str(x) for x in first if str(x).strip()),
        profiles=profiles,
        repair_enabled=bool(rep.get("enabled", True)),
        repair_music_sources=tuple(str(x) for x in srcs if str(x).strip()),
        settings_file=used,
    )


def validate(s: Settings) -> list[str]:
    """Return a list of blocking problems (empty list = good to run)."""
    problems: list[str] = []
    names = [s.folder(k) for k in SOURCE_TYPES]
    if len(set(n.lower() for n in names)) != len(names) or any("/" in n for n in names + [s.folder("UNSORTED")]):
        problems.append(f"[folders] every name must be one folder name, and no two alike: {sorted(names)}")
    for what, name in (("profile", s.portable_profile), ("base_profile", s.portable_base_profile)):
        if name not in s.profiles:
            problems.append(f"[portable] {what} = \"{name}\" is not a profile; known: {', '.join(sorted(s.profiles))}")
    labels = {str(p.get("label", DEFAULTS["profiles"]["walkman"]["label"])) for p in s.profiles.values()}
    if len(labels) != len(s.profiles) or any("/" in x or "[" in x or "]" in x or not x.strip() for x in labels):
        problems.append("[profiles] every profile needs its own label (the word in the file name), without / [ ]")
    d, q = s.desktop_folder, s.portable_folder
    if d == q or d.startswith(q + "/") or q.startswith(d + "/"):
        problems.append(f"[paths] desktop_folder and portable_folder must be two separate folders: {d!r}, {q!r}")
    wrong = layout.camera_foreign_dirs(s.camera, s.camera_layout)
    if wrong:
        problems.append(f"{s.camera} still has folders of the other camera layout ({', '.join(wrong)} ...) but "
                        f"[layout] camera = \"{s.camera_layout}\": run tools/migrate_camera_layout.py first")
    for tier in (s.desktop("PHOTOS"), s.portable("PHOTOS")):
        wrong = layout.foreign_dirs(tier, s.library_photos)
        if wrong:
            problems.append(f"{tier} still has folders of the other photo layout ({", ".join(wrong)} ...) but "
                            f"[layout] library_photos = \"{s.library_photos}\": run tools/migrate_library_layout.py first")
    if s.inputs_on_router and not s.allow_router_inputs:
        problems.append(
            "No local disk configured: set [paths] local_root in settings.toml "
            "(inputs CAMERA/UNSORTED must live on the fast local disk; the router copy "
            "is never modified). To work directly on the router anyway, set "
            "[safety] allow_router_inputs = true.")
    for label, path in (("desktop library", s.desktop_root), ("portable library", s.portable_root)):
        if not path.is_dir():
            problems.append(f"{label} is not available: {path} (is the router share mounted?)")
    if s.local_root is not None and not s.local_root.is_dir():
        problems.append(f"local_root does not exist: {s.local_root} (is the disk mounted?)")
    return problems


if __name__ == "__main__":  # quick manual check
    st = load()
    print(st)
    print("\n".join(validate(st)) or "settings OK", file=sys.stderr)
