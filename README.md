# MyMedia Sync

## Quick start (Python app)

```
make            # runs everything, no parameters; configuration lives in settings.toml
make dry-run    # plan only
make verify     # deep re-check of every output
make test
```

`make` runs `python3 -m mediasync`, a single terminal app with the phases
**Scan/verify → Ingest → Backup (UNSORTED → IMPORTS + CAMERA) → Desktop → Portable**. The UI has a fixed layout that fits the
terminal (only the UP NEXT list scrolls): overall progress and ETA, a CATEGORIES panel (MUSIC, MOVIES, TV,
PHOTOS: files complete / total and % in LIBRARY.DESKTOP and LIBRARY.PORTABLE), per-phase bars, per-file
progress for every running worker (tagged with its category), and issues. Keys: `q` quit, `p` pause, arrows/PgUp/PgDn scroll.
`--plain` gives plain-text output.

* **Encoding is unchanged.** All ffmpeg / magick / exiftool / flac commands still run in
  `orginize.sh`, `portablize.sh`, `convert.sh`, `metadata.sh`; Python plans, verifies and shows progress.
* **Inputs are local.** `CAMERA` and `UNSORTED` live on a fast local disk (`[paths] local_root`);
  logs and staging are there too. Ingest copies them from the router (copy only, checksums logged).
  Nothing on the router is moved or deleted, except the library outputs the app rebuilds.
* **CAMERA is protected.** Never deleted, overwritten or renamed (`mediasync/guard.py`, unit-tested).
* **IMPORTS: an extra copy of every new original.** While a new original is archived from UNSORTED into CAMERA
  it is also copied, checksum-verified, to `<local_root>/IMPORTS/<session date>/`: one flat folder per sync
  session, named by the day the run started (`IMPORTS/2026-12-30/`), holding only the files that session
  imported. A name already taken there by a different file gets `_1`, `_2` ... The folder is write-only
  (nothing is read from it, CAMERA is always filled from UNSORTED); if the copy fails the original stays in
  UNSORTED. `[imports] enabled` / `folder` in `settings.toml`; every copy is listed in `logs/imports.csv`.
* **Always verified.** Every run scans all files; zero-length, corrupt, truncated or short outputs are
  detected (JPEG structure, ffprobe duration vs. source, tail decode) and rebuilt. Moving camera
  originals from UNSORTED into CAMERA: every file from a camera card is archived whatever its format (RAW,
  video, `.ORI`, sidecars; only OS noise like `.DS_Store` is skipped), and known photo/video formats also get
  library copies. A copy that is already archived (same bytes) is removed from UNSORTED;
  an empty or unreadable original is never archived and stays in UNSORTED (listed once in
  `bad-originals-left-in-inbox.csv`); a different file with the same name is never renamed or overwritten, it
  stays in UNSORTED with a warning and both checksums in `collisions.csv`.
* **Filed under the local capture day** (`[dates]` in `settings.toml`). iPhone videos use the local capture time
  (`Keys:CreationDate`), not the UTC `CreateDate`; a file without any capture date keeps the date of the
  `CAMERA/YYYY/MM/DD` folder it already sits in, else a date in its name, and only then its modification date.
* **A rotation set in digiKam reaches every player** (`[rotation]` in `settings.toml`). digiKam stores a video's
  rotation as an XMP tag that players ignore; the run writes it into the track header of the MP4 / MOV in
  `CAMERA` (header only, streams compared bit for bit, name and date kept, original copied to
  `BACKUPS/video-rotation-originals/`), drops the stale file-manager thumbnail and rebuilds the library copies.
  This is the one change the app makes to an archived file. `tools/apply_digikam_rotation.py` does the same
  from digiKam's database for files that carry no XMP tag.
* **Folder layouts** (`[layout]` in `settings.toml`). Photo libraries: `library_photos = "day"`
  (`PHOTOS/YYYY-MM-DD/`) or `"month"` (`PHOTOS/YYYY/MM/`), the same in both libraries. Camera archive:
  `camera = "date"` (`CAMERA/YYYY/MM/DD/`) or `"model"` (`CAMERA/<model>/<RAW|JPEG|Videos>/YYYY/MM/`, model from the file,
  else its maker, else `Unknown`; a different original of another day with the same name goes in as `<name>_N`).
  An existing library / archive is switched once with `tools/migrate_library_layout.py --apply` and
  `tools/migrate_camera_layout.py --apply`: files are renamed in place (no data copied, nothing rebuilt), the
  sync state follows them, every move is logged. The run refuses to start while the folders and the setting
  disagree.
* **A library file only ever appears complete** (`[safety] atomic_publish`, default `true`). A finished
  output is copied under a hidden temporary name in its destination folder (`.partial-<pid>-<n>.tmp`), its size
  is compared, and it is renamed into place. A stop, a network drop or a full disk leaves no cut-off file
  under the final name; leftovers of a killed worker are removed in the finalize step.
* **A source is deleted only after its library copy was read in full** (`[safety] source_delete_check`,
  default `"full"`): FLAC and other audio are decoded, every video packet is read, JPEG/PNG are decoded. A
  copy that is missing, cut off or damaged keeps the source in UNSORTED and logs an error (a cut-off file
  still reports its full length in the header, which is all the old check, `"header"`, looked at).

The old bash orchestration is still available as `make legacy-sync`.


> A metadata-first pipeline that normalizes your personal media library into two
> parallel tiers — one for desktop/hi-fi, one for portable devices.
> Part of the **[mylibsystems](https://github.com/mylibsystems)** community.

<!-- Purpose -->
![Media Library](https://img.shields.io/badge/media-library%20manager-8A2BE2?style=flat-square)
![Dual Tier](https://img.shields.io/badge/output-desktop%20%2B%20portable-4c1?style=flat-square)
![Metadata First](https://img.shields.io/badge/metadata-first-orange?style=flat-square)

<!-- Technology -->
![Bash](https://img.shields.io/badge/Bash-4EAA25?style=flat-square&logo=gnubash&logoColor=white)
![macOS](https://img.shields.io/badge/macOS-only-000000?style=flat-square&logo=apple&logoColor=white)
![FFmpeg](https://img.shields.io/badge/FFmpeg-007808?style=flat-square&logo=ffmpeg&logoColor=white)
![ExifTool](https://img.shields.io/badge/ExifTool-metadata-555?style=flat-square)
![MusicBrainz](https://img.shields.io/badge/MusicBrainz-BA478F?style=flat-square&logo=musicbrainz&logoColor=white)
![TMDB](https://img.shields.io/badge/TMDB-01B4E4?style=flat-square&logo=themoviedatabase&logoColor=white)

<!-- Media formats -->
![FLAC](https://img.shields.io/badge/audio-FLAC-1D6FB8?style=flat-square)
![AAC / M4A](https://img.shields.io/badge/audio-AAC%20M4A-1D6FB8?style=flat-square)
![H.264](https://img.shields.io/badge/video-H.264-E44D26?style=flat-square)
![JPEG](https://img.shields.io/badge/photo-JPEG-F7B500?style=flat-square)

<!-- Meta -->
![License: MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)
![Status: v2](https://img.shields.io/badge/status-v2-informational?style=flat-square)

**MyMedia Sync** is a set of bash scripts that automate importing, organizing, converting, and
backing up a personal media library. It ingests music, movies, TV, and photos from a camera, a
downloads inbox, and existing raw collections, then normalizes each file and files it into a clean,
tag-driven library on an external drive.

Every import produces **two parallel output trees**: a **desktop/hi-fi** tier (FLAC lossless,
full-resolution video, print-quality photos) and a **portable** tier (AAC M4A, 320×240 H.264, resized
JPEG) tuned for devices like the Sony Walkman NWZ-A720. Source files are **moved** (not copied) out of
the inbox after a successful import, leaving the source folder empty.

Metadata for every media type is fetched from authoritative internet databases (MusicBrainz, AcoustID,
TMDB, TheTVDB, Last.fm) and embedded into the output files. **Folder structure always reflects the
embedded metadata — never the original source folder names.**

---

## Why MyMedia Sync?

A media library is only as good as its structure. Most tools either transcode *or* organize;
MyMedia Sync does both, deterministically, for two device tiers at once:

- **Metadata-first.** Folder layout is derived from authoritative tags, not messy source folder names.
- **Two tiers, one pass.** Every file yields a desktop/hi-fi copy and a portable copy in a single run.
- **Tier parity.** The portable copy inherits the **same embedded metadata and cover art** as its desktop
  counterpart (title, year, genre, TV tags, artwork); only the long description is dropped and the cover
  art is downscaled for the device.
- **Preserve-first metadata.** Existing embedded tags and cover art are kept verbatim; the internet is
  consulted only to *fill in what's missing* and to *flag* suspicious mismatches — never to overwrite.
- **Idempotent & safe.** Every step checks for an existing output before acting; sources are removed
  only after both outputs are verified on disk. Re-running is always safe.
- **Configurable device targets.** All resolution, bitrate, and quality knobs live in `config.sh`,
  with documented Sony NWZ-A720 defaults you can override on the command line.
- **Parallel by default.** Per-folder imports run as capped background jobs across all CPU cores.

---

## What it does

| Capability | Description |
|------------|-------------|
| **Multi-source import** | Ingests from a camera SD card, a downloads inbox, and existing raw music/movie/photo/video collections. |
| **Dual-tier output** | Produces a desktop/hi-fi tree and a portable tree from every source file. |
| **Audio pipeline** | Desktop FLAC (lossless, original bit depth/rate) + portable AAC-LC M4A, with embedded tags and 500×500 cover art. |
| **Video pipeline** | Desktop H.264 High Profile (original resolution) + portable H.264 Baseline 320×240 for the Walkman. |
| **Photo pipeline** | Desktop print-quality JPEG (EXIF preserved) + portable 320 px JPEG with embedded thumbnail. |
| **Metadata enrichment** | Fills missing tags from MusicBrainz / AcoustID / TMDB / TheTVDB / Last.fm; preserves existing tags. |
| **Tag-driven organization** | Files into `Artist/Year - Album`, `Title (Year)`, `Series/S01E01`, or `YYYY/MM/DD` from embedded metadata. |
| **Playlists** | Generates per-album and per-artist `.m3u8` playlists for the music library. |
| **Backup & transfer** | Replicates the library structure to a backup destination (move or export/copy). |
| **Logging** | Per-run logs with rotation and archived full-run history under `logs/`. |

---

## Proposed architecture

MyMedia Sync is a modular pipeline so each stage can evolve independently — new sources, new device
targets, new metadata providers, or new output formats.

```mermaid
flowchart LR
    subgraph Sources["Sources (moved after import)"]
        CAM[Camera / SD card]
        INBOX[Downloads inbox]
        RAW[Raw music / movies / photos / video]
    end

    subgraph Core["MyMedia Sync Core"]
        SYNC[sync.sh\norchestrator]
        IMPORT[import.sh\nfile walker]
        ORG[orginize.sh\nstrategy router]
        META[metadata.sh\nMusicBrainz / TMDB / Last.fm]
        CONV[convert.sh\nffmpeg / sips / exiftool]
        PLAY[playlist.sh\nm3u8 generator]
    end

    subgraph Library["Library (two tiers)"]
        DESK[(LIBRARY.DESKTOP\nFLAC / H.264 High / JPEG 92)]
        PORT[(LIBRARY.PORTABLE\nAAC / H.264 Baseline / JPEG 85)]
    end

    CAM --> SYNC
    INBOX --> SYNC
    RAW --> SYNC
    SYNC --> IMPORT --> ORG
    ORG --> META
    ORG --> CONV
    META --> CONV
    CONV --> DESK
    CONV --> PORT
    DESK --> PLAY
    PORT --> PLAY
```

### Component breakdown

- **`sync.sh`** — Entry point / orchestrator. Sources `config.sh`, rotates logs, then runs the
  camera → downloads → music → movies → cleanup stages, using capped parallel background jobs.
- **`config.sh`** — Shared configuration: device target parameters, API keys, source/library roots,
  concurrency limits, and filename/length rules. Sourced by every other script.
- **`import.sh`** — Walks a source directory (`find -type f`, depth 8) and dispatches each file to
  `orginize.sh`, capturing worker output into the run log.
- **`orginize.sh`** — Per-file organizer. Routes by extension to a strategy (`orginizeByTags`,
  `orginizeByDate`, `orginizeByVideoMeta`, `orginizeDefault`), builds the tag-driven path, and
  moves the converted output into the correct library sub-tree.
- **`metadata.sh`** — Reads existing tags, then fills gaps from MusicBrainz/AcoustID (audio),
  TMDB/TheTVDB (video), and Cover Art Archive/Last.fm (art), with per-album caching.
- **`convert.sh`** — Transcodes to the desktop and portable formats via `ffmpeg`, `sips`, and
  `exiftool`, staging in a `.syncing` directory before the final move.
- **`playlist.sh`** — Builds per-album and per-artist `.m3u8` playlists with staleness checks.
- **`backup.sh` / `transfer.sh`** — Replicate the library structure to a backup destination,
  moving or (with `export`) copying, always non-destructively.
- **`clean.sh`** — Standalone RAW cleanup utility (removes paired/redundant RAW artifacts).

### Design principles

- **Metadata-first** — folder structure is always derived from authoritative tags, never source names.
- **Preserve-first** — existing tags and cover art are kept verbatim; the internet only fills gaps.
- **Idempotent & non-destructive** — outputs are skipped if present; `cp -n`/`mv -n` throughout.
- **Source destruction only on success** — a source is removed only after both outputs are verified.
- **Best-effort lookups** — metadata fetches time out (10 s default); a file is never blocked on one.
- **Configurable device targets** — every quality knob is a documented variable in `config.sh`.

---

## Current status

Two implementations live side by side:

- **`v1/`** — the original scripts (`sync`, `import`, `convert`, `transfer`, `backup`, `orginize`,
  `export`, `clean`).
- **`v2/`** — the current, hardened pipeline with shared `config.sh`, `metadata.sh`, `playlist.sh`,
  per-album metadata caching, log rotation/archival under `logs/`, and extensive real-library
  fixes (Unicode-safe naming, compilation/"Various Artists" grouping, tags-first layout, edition
  handling, filename length limits, and bash 3.2 crash-safe file walking).

See [SPECIFICATION.md](SPECIFICATION.md) for the full design reference.

> **Platform note:** MyMedia Sync is currently **macOS-only** — it relies on macOS-specific tools
> (`sips`, AudioToolbox) and `/Volumes/` mount paths. **Ubuntu / Linux support is planned for the
> v3 release.**

## Requirements

Runs on **macOS** (uses `sips` and `/Volumes/` paths). Requires:

| Tool | Purpose |
|------|---------|
| `ffmpeg` (with `libfdk_aac`, `libx264`) | Audio/video transcoding |
| `exiftool` | Read/write EXIF, XMP, IPTC metadata |
| `sips` | Native image conversion/resizing (built-in) |
| `AtomicParsley` | Embed metadata/cover art into MP4/M4A |
| `metaflac` (`flac`) | Embed metadata into FLAC |
| `eyeD3` | MP3 ID3v2.3 tags |
| `fpcalc` (`chromaprint`) | Audio fingerprinting for AcoustID/MusicBrainz |
| `curl` / `jq` | API calls + JSON parsing |

```bash
brew install ffmpeg exiftool atomicparsley flac chromaprint jq
pip install eyeD3
```

## Setup

Set your source and library paths in `config.sh`. Put API keys (`TMDB_API_KEY`, `LASTFM_API_KEY`,
`ACOUSTID_API_KEY`) in a git-ignored `config.local.sh` (or export them). By default a successful import
**moves** files: sources in `UNSORTED` are removed after verified conversion (or when the output already
exists); set `DELETE_AFTER_IMPORT=0` to keep them.

## Usage

Run the full pipeline, or a single media type, from the repo root:

```bash
# Full sync
bash v2/sync.sh

# A single stage, with an inline override
bash v2/sync.sh music MEDIA_PATH=/Volumes/WD-BLUE
```

## Output

Every source file is normalized into two tag-driven trees:

```
LIBRARY.DESKTOP/MUSIC/Pink Floyd/1973 - The Dark Side of the Moon/1.01 - track.flac
LIBRARY.PORTABLE/MUSIC/Pink Floyd/1973 - The Dark Side of the Moon/1.01 - track.m4a

LIBRARY.DESKTOP/MOVIES/Blade Runner 2049 (2017)/Blade Runner 2049 (2017).mp4
LIBRARY.PORTABLE/PHOTOS/2024/06/P1040321.jpg          ([layout] library_photos = "month")
CAMERA/DMC-FZ1000/RAW/2024/06/P1040321.RW2             ([layout] camera = "model")
```

## Scripts

| Script | Description |
|--------|-------------|
| `sync.sh` | Orchestrator — runs all pipeline stages in order |
| `config.sh` | Shared configuration (targets, keys, paths, limits) |
| `import.sh` | Walks a source dir and dispatches each file to `orginize.sh` |
| `orginize.sh` | Per-file organizer / strategy router |
| `metadata.sh` | Fetches and fills missing metadata |
| `convert.sh` | Transcodes to desktop and portable formats |
| `playlist.sh` | Generates per-album/per-artist `.m3u8` playlists |
| `backup.sh` / `transfer.sh` | Replicate the library to a backup destination |
| `clean.sh` | RAW cleanup utility |

---

## Release

`make release MSG="feat: what changed"` commits every change on the laptop, rebases on and pushes
to `master`. The push starts the GitHub Actions **Release** workflow (`.github/workflows/release.yml`):
it runs `make test`, then commitizen reads the Conventional Commits since the last tag
(`feat:` → minor, `fix:` → patch, `feat!:` → major), bumps the version in `.cz.toml` and
`mediasync/__init__.py`, updates `CHANGELOG.md`, tags `v<version>` and pushes the bump commit back.
`make dist dist-check` builds and smoke-tests `mymedia-sync-<version>.tar.gz` (+ `.sha256`), and a
GitHub Release `v<version>` carries it. A `docs:`/`chore:` push only runs the tests.
`MSG` defaults to `fix: release local changes`. Run `git pull` after a release to get the bump commit.

## License

Released under the [MIT License](LICENSE). © 2026 MyLib Systems.

## Repairing damaged music

Before anything is imported (so an UNSORTED copy is used for the repair instead of being discarded), the app decodes every desktop FLAC (passes are remembered, so only new or changed files
cost time). A damaged file is replaced from a good copy found in the folders listed under `[repair] music_sources`
in `settings.toml` (for example the SD card the music came from) and in `UNSORTED/MUSIC`. The copy must pass the strict FLAC test; the library
file keeps its own tags and cover art, and only the audio is taken from the source. The damaged original is saved to
`<local_root>/repair-backup/` first, its portable copy is removed so the portable step rebuilds it from the healthy
file, and every action is logged in `logs/repair-music.csv`. Files with no (or a damaged) source copy are left as they
are and reported.
