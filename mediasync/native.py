"""Phases done in Python itself (no shell worker): Ingest and Backup."""
from __future__ import annotations

import os
import time

from . import layout
from . import fsutil
from .guard import ProtectedPathError

MANIFEST_HEADER = ["time", "source", "dest", "size", "mtime", "sha256", "verified"]


# ---------------------------------------------------------------------------
# INGEST — copy from the router to the local disk. The router is only ever READ.
# ---------------------------------------------------------------------------
def plan_ingest(ctx, stop) -> tuple[list, list[str]]:
    """Return (tasks-to-copy, notes). Uses a ledger so files that were already ingested (and
    since processed away) are not copied again."""
    s = ctx.settings
    notes: list[str] = []
    if not s.ingest_enabled or s.local_root is None:
        return [], ["ingest disabled"]
    src_root = s.ingest_from
    src_unsorted, src_camera = src_root / s.folder("UNSORTED"), src_root / s.folder("CAMERA")
    if not src_unsorted.is_dir() and not src_camera.is_dir():
        return [], [f"ingest source not available: {src_root}"]
    if os.path.realpath(src_root) == os.path.realpath(s.local_root):
        return [], ["ingest source is the local disk itself"]
    ledger = ctx.state.load_ingested()
    jobs = [(src_unsorted / s.folder(kind), s.source_dir(kind), f"UNSORTED/{kind}") for kind in
            ("DOWNLOADS", "MUSIC", "MOVIES", "TV", "PHOTOS", "VIDEO", "CAMERA")]
    jobs.append((src_camera, s.camera, "CAMERA"))
    tasks = []
    from .model import Task
    for src_dir, dst_dir, label in jobs:
        if stop.is_set():
            break
        for rel, size, mt in fsutil.scan_tree(src_dir):
            key = f"{label}/{rel}"
            led = ledger.get(key)
            if led and led[0] == size:
                continue
            dest = dst_dir / rel
            if os.path.lexists(dest):
                try:
                    dsize = os.stat(dest).st_size
                except OSError:
                    dsize = -1
                if dsize == size:
                    ctx.state.set_ingested(key, size, mt, "")       # already present: remember, no copy
                    continue
                tasks.append(_task(ctx, label, src_dir / rel, dest, size, mt, key, collision=True))
                continue
            tasks.append(_task(ctx, label, src_dir / rel, dest, size, mt, key))
    return tasks, notes


def _task(ctx, label, src, dest, size, mt, key, collision=False):
    from .model import Task
    return Task(ctx.next_id(), "ingest", "file", os.path.basename(str(src)), str(src), size,
                meta={"dest": str(dest), "key": key, "mtime_ns": mt, "label": label, "collision": collision})


def ingest_task(ctx, task) -> bool:
    log, guard, s = ctx.log, ctx.guard, ctx.settings
    src, dest = task.src, task.meta["dest"]
    is_camera = task.meta["label"] == "CAMERA"
    if task.meta.get("collision"):
        # A different file already has this name locally: keep it, copy nothing, record both checksums.
        try:
            a = fsutil.sha256_file(dest)
            b = fsutil.sha256_file(src)
        except OSError as e:
            log.error("ingest", f"cannot compare colliding files: {e}", src)
            return False
        if a == b:
            ctx.state.set_ingested(task.meta["key"], task.size, task.meta["mtime_ns"], b)
            return True
        log.collision("ingest", src, dest, "(not copied)", os.path.getsize(dest), a, task.size, b)
        task.note = "name collision: not copied"
        return False
    ddir = os.path.dirname(dest)
    tmp = os.path.join(ddir, f".{os.path.basename(dest)}.partial-{os.getpid()}-{task.id}")
    try:
        os.makedirs(ddir, exist_ok=True)
        (guard.check_camera_add if is_camera else guard.check_write)(dest)
        task.step = "copying"

        def prog(n):
            task.bytes_done += n
            task.pct = 100.0 * task.bytes_done / max(task.size, 1)
            with ctx.status.lock:
                ctx.status.bytes_done += n

        sha, total = fsutil.copy_verified(src, tmp, prog)
        verified = False
        if s.ingest_verify:
            task.step = "verifying"
            task.pct = None
            if fsutil.sha256_file(tmp) != sha:
                log.error("ingest", "copy does not match the source (checksum) — discarded", src)
                _drop_tmp(ctx, tmp, is_camera)
                return False
            verified = True
        if os.path.lexists(dest):
            log.warn("ingest", "destination appeared during the copy; not overwritten", dest)
            _drop_tmp(ctx, tmp, is_camera)
            return False
        if is_camera:
            guard.publish_camera_file(tmp, dest)
        else:
            os.rename(tmp, dest)
        ctx.state.set_ingested(task.meta["key"], total, task.meta["mtime_ns"], sha)
        ctx.log.record("manifest.csv", MANIFEST_HEADER,
                       [_now(), src, dest, total, task.meta["mtime_ns"], sha, int(verified)])
        return True
    except ProtectedPathError as e:
        log.error("ingest", str(e), src)
        return False
    except OSError as e:
        log.error("ingest", f"copy failed: {e}", src)
        task.note = f"copy failed: {e}"
        _drop_tmp(ctx, tmp, is_camera)
        return False


def _drop_tmp(ctx, tmp, is_camera):
    try:
        if is_camera:
            ctx.guard.remove_temp_in_camera(tmp)
        elif os.path.lexists(tmp):
            ctx.guard.remove_file(tmp)
    except (OSError, ProtectedPathError):
        pass


def _now():
    import time
    return time.strftime("%F %T")


# ---------------------------------------------------------------------------
# BACKUP — UNSORTED/CAMERA -> CAMERA (the protected archive). Never overwrites.
# ---------------------------------------------------------------------------
def plan_backup(ctx, inv) -> list:
    from .model import Task
    tasks = []
    root = ctx.settings.source_dir("CAMERA")
    for rel, size, mt in inv.unsorted.get("CAMERA", []):
        if not fsutil.is_camera_original(os.path.basename(rel)):
            continue
        tasks.append(Task(ctx.next_id(), "backup", "file", os.path.basename(rel), str(root / rel), size,
                          meta={"rel": rel, "mtime_ns": mt}))
    return tasks


def backup_task(ctx, task) -> bool:
    from .probe import capture_date
    log, guard, s = ctx.log, ctx.guard, ctx.settings
    src = task.src
    why = _bad_original(src, task.size)
    if why:
        # A bad original is never moved into the camera archive: it stays in the inbox, listed once.
        _note_bad_original(ctx, src, task.size, why)
        task.note = f"bad original left in the inbox ({why})"
        return True
    task.step = "dating"
    d = capture_date(src, ctx.exif())
    if d is None:
        log.warn("backup", "cannot determine the capture date; left in the inbox", src)
        task.note = "no capture date"
        return False
    y, m, dd, how = d
    name = os.path.basename(src)
    base, ext = os.path.splitext(name)
    model = camera_model(ctx.exif(), src) if s.camera_layout == "model" else ""
    ddir = s.camera / layout.camera_dir(model, name, y, m, dd, s.camera_layout)
    task.step = "archiving"
    with ctx.camera_lock:                       # one original at a time
        try:
            dest, status = _allocate(ctx, src, ddir, base, ext, task.size, rename=s.camera_layout == "model")
        except OSError as e:
            log.error("backup", f"cannot inspect the archive: {e}", src)
            return False
        if status == "collision":
            # Same name, different content (very unlikely): never rename, never overwrite; the original stays put.
            log.collision("backup", src, dest, "(left unprocessed in the inbox)", os.path.getsize(dest),
                          fsutil.sha256_file(dest), task.size, fsutil.sha256_file(src))
            task.note = "name collision: left in the inbox"
            return True
        if status == "identical":
            try:
                guard.remove_file(src)
            except (OSError, ProtectedPathError) as e:
                log.error("backup", f"already archived, but cannot remove the inbox copy: {e}", src)
                return False
            task.note = "already archived (identical)"
            return True
        if status == "renamed":
            # Month folders: a different original of another day already holds the name -> next free _N name.
            log.info("backup", f"name taken in {os.path.relpath(ddir, s.camera)} by a different file: "
                               f"archived as {os.path.basename(dest)}", src)
            task.note = f"archived as {os.path.basename(dest)}"
        try:
            import_copy(ctx, src, task.size, task.id)       # the extra copy exists before the original moves
        except OSError as e:
            log.error("backup", f"extra copy to IMPORTS failed; the original stays in the inbox: {e}", src)
            task.note = "extra copy failed: left in the inbox"
            return False
        os.makedirs(ddir, exist_ok=True)
        try:
            if fsutil.same_filesystem(src, ddir):
                guard.move_into_camera(src, dest)
            else:
                tmp = os.path.join(ddir, f".{os.path.basename(dest)}.partial-{os.getpid()}-{task.id}")
                guard.new_file_in_camera(dest)

                def prog(n):
                    task.bytes_done += n
                    task.pct = 100.0 * task.bytes_done / max(task.size, 1)

                sha, total = fsutil.copy_verified(src, tmp, prog)
                if fsutil.sha256_file(tmp) != sha or total != task.size:
                    guard.remove_temp_in_camera(tmp)
                    log.error("backup", "archive copy does not match the original — discarded", src)
                    return False
                guard.publish_camera_file(tmp, dest)
                guard.remove_file(src)
        except (OSError, ProtectedPathError) as e:
            log.error("backup", f"archiving failed: {e}", src)
            return False
    rel = os.path.relpath(dest, s.camera)
    try:
        st = os.stat(dest)
        ctx.state.set_dates([(rel, st.st_size, st.st_mtime_ns, y, m, dd, how)])
    except OSError:
        pass
    task.meta["dest"] = str(dest)
    return True


IMPORTS_HEADER = ["time", "session", "source", "copy", "size", "sha256"]


def session_date(ctx) -> str:
    """The day this sync session started (YYYY-MM-DD): one IMPORTS folder per session, also across midnight."""
    d = getattr(ctx, "session_date", None)
    if not d:
        d = ctx.session_date = time.strftime("%Y-%m-%d")
    return d


def import_copy(ctx, src, size, tid=0):
    """Extra copy of a NEW original into <imports>/<session date>/ (flat, no subfolders), checksum-verified.

    A name taken by a different file gets the next free "_N"; the same bytes already there (an earlier try of this
    session) are not copied twice. Returns the copy's path, None when [imports] is off; raises OSError on failure.
    The folder is write-only for this program: the camera archive is always filled from the inbox, never from it."""
    root = ctx.settings.imports
    if root is None:
        return None
    session = session_date(ctx)
    ddir = os.path.join(root, session)
    os.makedirs(ddir, exist_ok=True)
    base, ext = os.path.splitext(os.path.basename(src))
    dest, sha, i = os.path.join(ddir, base + ext), None, 0
    while os.path.lexists(dest):
        if os.path.getsize(dest) == size:
            sha = sha or fsutil.sha256_file(src)
            if fsutil.sha256_file(dest) == sha:
                return dest
        i += 1
        dest = os.path.join(ddir, f"{base}_{i}{ext}")
    tmp = os.path.join(ddir, f".{os.path.basename(dest)}.partial-{os.getpid()}-{tid}")
    try:
        got, total = fsutil.copy_verified(src, tmp)
        if total != size or fsutil.sha256_file(tmp) != got:
            raise OSError("the copy does not match the original")
        ctx.guard.add_new_file(tmp, dest)
    except OSError:
        try:
            ctx.guard.remove_own_temp(tmp)
        except OSError:
            pass
        raise
    ctx.log.record("imports.csv", IMPORTS_HEADER, [_now(), session, str(src), dest, total, got])
    return dest


def camera_model(pool, path) -> str:
    """Archive folder name of the camera that took this file (model, else maker, else Unknown)."""
    tags = {}
    for line in pool.run(["-s", "-Make", "-Model", os.fspath(path)]).splitlines():
        k, sep, v = line.partition(":")
        if sep:
            tags[k.strip()] = v.strip()
    return layout.model_folder(tags.get("Make"), tags.get("Model"))


def _allocate(ctx, src, ddir, base, ext, size, rename=False):
    """(path, status) for an original that is to enter the archive.

    "identical": the same bytes are already archived (under the plain name or an old "_N" twin) -> the inbox copy
    is redundant.  "collision": the plain name belongs to a different file.  "new": the plain name is free.
    "renamed" (rename=True, the month-folder layout): the plain name belongs to a different file, so the original
    goes in under the first free "_N" name."""
    plain = os.path.join(ddir, f"{base}{ext}")
    if not os.path.lexists(plain):
        return plain, "new"
    sha = None
    i = 0
    cand = plain
    while os.path.lexists(cand):
        try:
            if os.path.getsize(cand) == size:
                sha = sha or fsutil.sha256_file(src)
                if fsutil.sha256_file(cand) == sha:
                    return cand, "identical"
        except OSError:
            pass
        i += 1
        cand = os.path.join(ddir, f"{base}_{i}{ext}")
    if rename:
        return cand, "renamed"
    return plain, "collision"


def _bad_original(path, size):
    """Why this camera original must not enter the archive, or "" when it looks usable."""
    path = str(path)
    if size <= 0:
        return "empty file"
    kind = fsutil.classify(os.path.basename(path))
    if kind == "photo" and path.lower().endswith((".jpg", ".jpeg")):
        ok, detail = fsutil.jpeg_check(path)
        if not ok and detail.startswith("truncated") and _jpeg_decodes(path):
            return ""                  # e.g. Olympus appends extra data after the end-of-image marker
        return "" if ok else detail
    if kind == "video" and not _video_readable(path):
        return "unreadable video"
    return ""


def _jpeg_decodes(path):
    """The whole picture decodes without a single warning (so it is not cut off)."""
    import subprocess
    try:
        r = subprocess.run(["magick", path, "-resize", "1x1", "null:"], capture_output=True, text=True, timeout=300)
        return r.returncode == 0 and not r.stderr.strip()
    except (OSError, subprocess.SubprocessError):
        return False


def _video_readable(path):
    """ffprobe can read the container and reports a length (warnings such as a missing QuickTime chapter
    track, common on camera files, do not matter)."""
    import subprocess
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                            "default=nw=1:nk=1", path], capture_output=True, text=True, timeout=120)
        return r.returncode == 0 and float(r.stdout.strip().splitlines()[0]) > 0
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return False


def _note_bad_original(ctx, path, size, why):
    """Warn and list a bad original the first time it is seen; later runs stay quiet about it."""
    seen = getattr(ctx, "_bad_seen", None)
    if seen is None:
        seen = ctx._bad_seen = set()
        f = ctx.settings.logs / "bad-originals-left-in-inbox.csv"
        try:
            import csv
            with open(f, newline="") as fh:
                seen.update((r[1], r[2]) for r in list(csv.reader(fh))[1:] if len(r) > 2)
        except OSError:
            pass
    key = (str(path), str(size))
    if key in seen:
        return
    seen.add(key)
    ctx.log.record("bad-originals-left-in-inbox.csv", ["time", "file", "size", "problem"],
                   [time.strftime("%F %T"), str(path), str(size), why])
    ctx.log.warn("backup", f"bad original (not archived, left in the inbox): {why}", str(path))
