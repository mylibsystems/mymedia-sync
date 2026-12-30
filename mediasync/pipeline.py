"""The pipeline: plan -> ingest -> backup -> desktop -> portable -> finalize (+ confirmation)."""
from __future__ import annotations

import csv
import itertools
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from . import fsutil, native, rotation
from .config import REPO, SOURCE_TYPES
from .engine import Engine
from .guard import Guard, ProtectedPathError
from . import layout
from .repair import Repairer
from .inventory import Verifier, is_output_media, portable_rel, scan_inventory, Inventory
from .logs import RunLog
from .model import Status, Task
from .probe import ExifPool, capture_date, configure as probe_configure
from .runner import TaskRunner
from .space import SpaceWatch
from .state import State

# Source folder -> (library, worker label rule). Same mapping as the stages in sync.sh.
SOURCE_STAGES = [("DOWNLOADS", "MOVIES"), ("MUSIC", "MUSIC"), ("MOVIES", "MOVIES"), ("TV", "TV"), ("PHOTOS", "PHOTOS")]


def script(name: str) -> str:
    return str(REPO / name)



def keep_long_encode(lib: str, detail: str) -> bool:
    """A movie/TV output that fails only the end-of-file decode check is kept, not deleted and re-encoded."""
    return lib in ("MOVIES", "TV") and detail.startswith(("end of the file cannot be decoded",
                                                         "decode error near the end"))

class Ctx:
    """Everything the phases share."""

    def __init__(self, settings, status: Status, log: RunLog, state: State, guard: Guard, stop: threading.Event):
        self.settings, self.status, self.log, self.state, self.guard, self.stop = settings, status, log, state, guard, stop
        log.status = status                    # the UI counters follow what is logged
        probe_configure(settings)
        self.engine = Engine(status, log, stop)
        self.verifier = Verifier(state, log, deep_all=settings.deep_verify, threads=16)
        self.camera_lock = threading.Lock()
        self.session_date = time.strftime("%Y-%m-%d")     # the IMPORTS folder of this run
        self._ids = itertools.count(1)
        self._exif: ExifPool | None = None
        self._exif_lock = threading.Lock()

    def next_id(self) -> int:
        return next(self._ids)

    def exif(self) -> ExifPool:
        with self._exif_lock:
            if self._exif is None:
                self._exif = ExifPool(4)
            return self._exif

    def close(self):
        if self._exif:
            self._exif.close()


@dataclass
class CamItem:
    rel: str
    size: int
    mtime: int
    kind: str
    y: str
    m: str
    d: str
    out_rel: str = ""
    plain_rel: str = ""
    d_state: str = "missing"        # ok | missing | bad
    d_detail: str = ""
    note: str = ""


UNRECOVERABLE_FILE = "unrecoverable-originals.csv"
INBOX_PHOTOS_FILE = "photos-without-original.csv"


class Pipeline:
    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self.s = ctx.settings
        self.st = ctx.status
        self.log = ctx.log
        self.stop = ctx.stop
        self.runner = TaskRunner(self.st, self.stop, workers=self.s.n_workers, video_workers=self.s.video_workers,
                                 log=self.log)
        self.inv: Inventory | None = None
        self.unrecoverable = self._load_unrecoverable()
        self.cam_items: list[CamItem] = []
        self.ingest_tasks: list[Task] = []
        self.combined_music_ctx: dict[str, str] = {}
        self.music_touched = False
        self.ingest_only = False
        self.only: set = set()      # {"MOVIES"} / {"TV"}: a run for these video libraries alone (cli: movies, tv)
        self.space: SpaceWatch | None = None
        self.disk_full = False
        self._full_lock = threading.Lock()
        self._space_done = threading.Event()

    # ======================================================================
    # Disk space: sampled regularly for the UI; a full disk stops the run with a clear message
    # ======================================================================
    def _make_space_watch(self) -> SpaceWatch:
        s = self.s
        targets = [("source", s.local_root)] if s.local_root else []
        if not self.ingest_only:
            targets += [("library", s.desktop_root), ("library", s.portable_root)]
        return SpaceWatch(targets, s.min_free_bytes)

    def _check_space(self) -> bool:
        """Refresh the disk figures shown in the UI; stop the run when a disk is (nearly) full."""
        if self.space is None:
            return self.disk_full
        infos = self.space.sample()
        self.st.disks = [(d.label, d.free, d.total, d.low) for d in infos]
        low = [d for d in infos if d.low]
        if low:
            d = low[0]
            self._abort_disk_full(f"Out of disk space: {d.label} has {fsutil.human_bytes(d.free)} free of "
                                  f"{fsutil.human_bytes(d.total)} (minimum {fsutil.human_bytes(self.s.min_free_bytes)}). "
                                  f"Free some space ({d.path}) and run again.")
        return self.disk_full

    def _abort_disk_full(self, msg: str) -> None:
        with self._full_lock:
            if self.disk_full:
                return
            self.disk_full = True
        self.log.error("space", msg)
        self.st.message = msg
        self.st.summary = [msg]
        self.st.stop_requested = True
        self.stop.set()
        self.ctx.engine.terminate_all()

    def _space_loop(self) -> None:
        while not self._space_done.wait(5.0):
            try:
                self._check_space()
            except Exception:
                pass

    def _failed_for_space(self, text: str = "") -> bool:
        """After a failed task: is a full disk the reason?"""
        if "No space left on device" in text:
            self._abort_disk_full("Out of disk space: a worker reported 'No space left on device'. "
                                  "Free some space on the disk it writes to and run again.")
        return self._check_space()

    # ======================================================================
    def run(self) -> None:
        st = self.st
        try:
            st.state = "running"
            self.space = self._make_space_watch()
            if not self._check_space():
                threading.Thread(target=self._space_loop, name="space-watch", daemon=True).start()
                os.makedirs(self.s.staging / "tmp", exist_ok=True)
                os.makedirs(self.s.logs / "engine", exist_ok=True)
                self._make_folders()
                self._import_engine_index()
                names = ("scan", "ingest") if self.ingest_only else \
                    ("scan", "desktop", "portable", "finalize") if self.only else \
                    ("scan", "ingest", "backup", "rotate", "repair", "desktop", "portable", "finalize")
                for name in names:
                    if self.stop.is_set():
                        break
                    getattr(self, f"phase_{name}")()
            st.state = "failed" if self.disk_full else "stopped" if self.stop.is_set() else "done"
        except Exception as e:                          # report, never crash silently
            import traceback
            self.log.error("pipeline", f"{type(e).__name__}: {e}")
            self.log.error("pipeline", traceback.format_exc().replace("\n", " | ")[:1500])
            st.state = "failed"
            st.message = f"{type(e).__name__}: {e}"
        finally:
            self._space_done.set()
            self.ctx.engine.terminate_all()
            self.ctx.verifier.flush()
            st.finished = time.time()
            self._write_history()

    def _make_folders(self) -> None:
        """The folders config.sh would create (so the workers can skip that step)."""
        for kind in ("DOWNLOADS", "MUSIC", "MOVIES", "TV", "PHOTOS", "VIDEO", "CAMERA"):
            os.makedirs(self.s.source_dir(kind), exist_ok=True)
        os.makedirs(self.s.camera, exist_ok=True)
        for lib in ("MUSIC", "MOVIES", "TV", "PHOTOS"):
            os.makedirs(self.s.desktop(lib), exist_ok=True)
            os.makedirs(self.s.portable(lib), exist_ok=True)

    def _write_history(self):
        for key in ("ingest", "backup", "desktop", "portable"):
            ph = self.st.phases[key]
            if ph.state == "done" and ph.done > 0:
                self.ctx.state.add_history(key, ph.done, ph.active_seconds)

    def _import_engine_index(self) -> None:
        """The shell workers record archive -> output in a TSV; keep it in the database."""
        idx = self.s.logs / "camera-built.tsv"
        for path in (idx, REPO / "logs" / ".camera-built.tsv"):
            if not path.is_file():
                continue
            rows = {}
            try:
                for line in path.read_text(errors="replace").splitlines():
                    a = line.split("\t")
                    if len(a) >= 2 and a[0] and a[1]:
                        rows[a[0]] = a[1]
            except OSError:
                continue
            if rows:
                self.ctx.state.set_built(list(rows.items()))

    # ======================================================================
    # PHASE 0 — scan & verify
    # ======================================================================
    def phase_scan(self):
        ctx, st = self.ctx, self.st
        st.begin_phase("scan", 1, "listing folders")
        st.message = "Listing every input and output folder…"
        self.inv = scan_inventory(self.s, st, self.log, self.stop)
        self.photos_at_start = set(self.inv.desktop.get("PHOTOS", {}))
        if self.stop.is_set():
            return
        # ingest plan (router listing)
        st.message = "Planning ingest from the router…"
        self.ingest_tasks, notes = ([], []) if self.only else native.plan_ingest(ctx, self.stop)
        for n in notes:
            self.log.info("scan", n)
        ing_bytes = sum(t.size for t in self.ingest_tasks)
        st.bytes_total = ing_bytes
        if self.ingest_tasks and self.s.local_root is not None:
            free = shutil.disk_usage(self.s.local_root).free
            if ing_bytes > free:
                raise RuntimeError(f"not enough free space on the local disk for the ingest: need "
                                   f"{fsutil.human_bytes(ing_bytes)}, free {fsutil.human_bytes(free)}")
        if self.ingest_only:
            st.plan_phase("ingest", len(self.ingest_tasks), "files to copy")
            st.end_phase("scan")
            return
        # camera: dates + desktop verification
        self.cam_items = self.plan_camera(self.inv, scan_phase=True)
        todo_desktop = [c for c in self.cam_items if c.d_state not in ("ok", "unrecoverable")]
        # portable (all libraries)
        port = self.plan_portable(self.inv, scan_phase=True)
        backup_tasks = [] if self.only else native.plan_backup(ctx, self.inv)
        combined = self.plan_combined(self.inv, dry=True)
        # files that will only arrive through the ingest still need backup / desktop / portable
        in_cam = in_cam_media = in_comb = 0
        for t in self.ingest_tasks:
            label = t.meta.get("label", "")
            c = fsutil.classify(t.name)
            if label == "UNSORTED/CAMERA":
                in_cam += fsutil.is_camera_original(t.name)
                in_cam_media += fsutil.classify(t.name) in ("photo", "video")
            elif label == "UNSORTED/MUSIC":
                in_comb += c == "audio"
            elif label.startswith("UNSORTED/") and label != "UNSORTED/VIDEO":
                in_comb += c in ("video", "photo")
        n_backup = len(backup_tasks) + in_cam                 # every camera file is archived ...
        n_new = sum(1 for t in backup_tasks if fsutil.classify(t.name) in ("photo", "video")) + in_cam_media   # ... only media gets library copies
        n_comb = len(combined) + in_comb
        self._plan_categories(port, todo_desktop, backup_tasks, combined)
        st.plan_phase("ingest", len(self.ingest_tasks), "files to copy")
        st.plan_phase("backup", n_backup, "files to archive")
        st.plan_phase("desktop", len(todo_desktop) + n_new + n_comb, "outputs to build")
        st.plan_phase("portable", len(port["todo"]) + len(todo_desktop) + n_new + n_comb, "outputs to derive")
        confirmed = sum(1 for c in self.cam_items if c.d_state == "ok")
        st.end_phase("scan")
        st.summary = [f"confirmed complete: {confirmed:,} camera files have a valid desktop copy, "
                      f"{port['ok']:,} valid portable copies"]
        self.log.info("scan", f"confirmed: {confirmed} camera files with valid desktop output; "
                              f"{port['ok']} valid portable outputs; to do: ingest {len(self.ingest_tasks)}, "
                              f"backup {n_backup}, desktop {len(todo_desktop) + n_new + n_comb}, "
                              f"portable {len(port['todo']) + len(todo_desktop) + n_new + n_comb}")

    def _plan_categories(self, port: dict, todo_desktop: list, backup_tasks: list, combined: list) -> None:
        """Per-category counters for the CATEGORIES panel: what is complete now and what this run will add."""
        st = self.st
        by_lib = port.get("by_lib", {})
        todo_p, blocked_p = {}, {}
        for t in port["todo"]:
            todo_p[t["lib"]] = todo_p.get(t["lib"], 0) + 1
        for t in port["blocked"]:
            blocked_p[t["lib"]] = blocked_p.get(t["lib"], 0) + 1
        for lib in ("MUSIC", "MOVIES", "TV", "PHOTOS"):
            info = by_lib.get(lib, {"total": 0, "ok": 0})
            if lib == "PHOTOS":
                # Counted in library files, like the portable column: a RAW and its JPEG share one output file.
                items = [c for c in self.cam_items if c.d_state != "unrecoverable"]
                missing = {c.out_rel or c.plain_rel for c in items if c.d_state == "missing"}
                bad = {c.out_rel for c in items if c.d_state == "bad"}
                st.cat_plan(lib, d_total=info["total"] + len(missing), d_done=info["total"] - len(bad))
                st.cat_plan(lib, p_total=len(missing) + len(bad))
            else:
                bad = blocked_p.get(lib, 0)
                st.cat_plan(lib, d_total=info["total"], d_done=info["total"] - bad)
            # a damaged camera output is rebuilt on the desktop side, so its portable copy is planned there
            held = 0 if lib == "PHOTOS" else blocked_p.get(lib, 0)
            st.cat_plan(lib, p_total=info["ok"] + todo_p.get(lib, 0) + held, p_done=info["ok"])
        new = sum(1 for t in backup_tasks if fsutil.classify(t.name) in ("photo", "video")) \
            + sum(1 for t in self.ingest_tasks if t.cat == "PHOTOS" and t.meta.get("label", "").endswith("CAMERA")
                  and fsutil.classify(t.name) in ("photo", "video"))
        st.cat_plan("PHOTOS", d_total=new, p_total=new)
        for t in combined:
            st.cat_plan(t.cat, d_total=1, p_total=1)
        for t in self.ingest_tasks:
            label = t.meta.get("label", "")
            c = fsutil.classify(t.name)
            if label == "UNSORTED/MUSIC" and c == "audio":
                st.cat_plan("MUSIC", d_total=1, p_total=1)
            elif label.startswith("UNSORTED/") and label not in ("UNSORTED/VIDEO", "UNSORTED/CAMERA") and c in ("video", "photo"):
                st.cat_plan(t.cat, d_total=1, p_total=1)

    # ---------------------------------------------------------------- camera
    def plan_camera(self, inv: Inventory, *, scan_phase: bool = False) -> list[CamItem]:
        ctx, st = self.ctx, self.st
        if getattr(self, "only", None):
            return []               # a movies / tv run leaves the camera archive and the photo library alone
        dates = ctx.state.load_dates()
        built = ctx.state.load_built()
        items: list[CamItem] = []
        need = []
        for rel, size, mt in inv.camera:
            base = os.path.basename(rel)
            kind = fsutil.classify(base)
            if kind not in ("photo", "video"):
                continue
            c = dates.get(rel)
            if c and c[0] == size and c[1] == mt:
                items.append(CamItem(rel, size, mt, kind, c[2], c[3], c[4]))
            else:
                need.append((rel, size, mt, kind))
        if need:
            st.message = f"Reading capture dates ({len(need):,} files)…"
            if scan_phase:
                st.set_total("scan", len(need))
            pool = ctx.exif()
            root = str(self.s.camera)

            def one(n):
                rel, size, mt, kind = n
                try:
                    return n, capture_date(os.path.join(root, rel), pool, archive_root=root)
                except Exception:
                    return n, None

            rows = []
            with ThreadPoolExecutor(4) as ex:
                for i, (n, d) in enumerate(ex.map(one, need), 1):
                    rel, size, mt, kind = n
                    if d is None:
                        self.log.warn("scan", "no capture date; cannot be placed in the library", rel)
                        continue
                    items.append(CamItem(rel, size, mt, kind, d[0], d[1], d[2]))
                    rows.append((rel, size, mt, d[0], d[1], d[2], d[3]))
                    if scan_phase and i % 100 == 0:
                        st.advance("scan", done=100)
                    if self.stop.is_set():
                        break
            ctx.state.set_dates(rows)
        # expected desktop output + existence
        desk = inv.desktop.get("PHOTOS", {})
        check = []
        for it in items:
            stem = os.path.splitext(os.path.basename(it.rel))[0]
            ext = "m4v" if it.kind == "video" else "jpg"
            folder = layout.photo_dir(it.y, it.m, it.d, self.s.library_photos)
            it.plain_rel = f"{folder}/{stem}.{ext}"
            out = built.get(it.rel) or it.plain_rel
            if out not in desk and it.plain_rel in desk:
                out = it.plain_rel
            if out not in desk:
                variants = [f"{folder}/{stem}_{n}.{ext}" for n in range(1, 10)]
                hit = next((v for v in variants if v in desk), None)
                if hit and it.rel not in built:
                    out, it.note = hit, "variant name"
            it.out_rel = out
            if out in desk:
                size, mt = desk[out]
                ref = None
                if it.kind == "video":
                    ref = (str(self.s.camera / it.rel), it.size, it.mtime)
                check.append((it.rel, str(self.s.desktop("PHOTOS") / out), size, mt, it.kind, ref))
            else:
                it.d_state = "missing"
        if check:
            st.message = f"Verifying {len(check):,} desktop outputs…"
            if scan_phase:
                st.set_total("scan", len(need) + len(check))
            base_done = len(need)

            def prog(n):
                if scan_phase:
                    with st.lock:
                        ph = st.phases["scan"]
                        ph.done = base_done + n

            res = ctx.verifier.check_many(check, progress=prog, stop=self.stop)
            by_rel = {it.rel: it for it in items}
            for key, (ok, detail) in res.items():
                it = by_rel[key]
                it.d_state = "ok" if ok else "bad"
                it.d_detail = detail
        for it in items:
            u = self.unrecoverable.get(it.rel)
            if it.d_state != "ok" and u and u == (it.size, it.mtime):
                it.d_state, it.d_detail = "unrecoverable", "original is empty or damaged"
        return items

    # -------------------------------------------------------------- portable
    def plan_portable(self, inv: Inventory, *, scan_phase: bool = False) -> dict:
        """Which desktop outputs lack a valid portable copy (all four libraries)."""
        ctx, st = self.ctx, self.st
        todo: list[dict] = []
        ok_count = 0
        blocked = 0
        by_lib: dict[str, dict] = {}
        for lib in ("PHOTOS", "MUSIC", "MOVIES", "TV"):
            if getattr(self, "only", None) and lib not in self.only:
                continue
            desk = inv.desktop.get(lib, {})
            port = inv.portable.get(lib, {})
            entries = []
            for rel, (size, mt) in desk.items():
                kind = self._output_kind(lib, rel)
                if not kind:
                    continue
                prel = portable_rel(lib, rel, self.s.portable_label(lib))
                entries.append((rel, size, mt, kind, prel))
            # 1) existing portable copies
            checks = []
            for rel, size, mt, kind, prel in entries:
                if prel in port:
                    psize, pmt = port[prel]
                    ref = (str(self.s.desktop(lib) / rel), size, mt) if kind != "photo" else None
                    checks.append((rel, str(self.s.portable(lib) / prel), psize, pmt, kind, ref))
            res = ctx.verifier.check_many(checks, stop=self.stop) if checks else {}
            ok_before = ok_count
            need_desktop_check = []
            for rel, size, mt, kind, prel in entries:
                r = res.get(rel)
                if r is not None and r[0]:
                    ok_count += 1
                    continue
                if r is not None and keep_long_encode(lib, r[1]):
                    # Hours of encoding must not be thrown away over an end-of-file decode complaint
                    # (length already matches the desktop file): keep it and say so.
                    self.log.warn("portable", f"kept, not rebuilt ({r[1]}); check this file if it misbehaves",
                                  str(self.s.portable(lib) / prel))
                    ok_count += 1
                    continue
                need_desktop_check.append((rel, str(self.s.desktop(lib) / rel), size, mt, kind, None))
                if r is not None:
                    todo_reason = f"damaged portable: {r[1]}"
                else:
                    todo_reason = "missing"
                todo.append({"lib": lib, "rel": rel, "prel": prel, "kind": kind, "size": size,
                             "reason": todo_reason, "desktop_ok": True})
            # 2) a portable copy can only be derived from a valid desktop file
            if need_desktop_check:
                dres = ctx.verifier.check_many(need_desktop_check, stop=self.stop)
                for t in todo:
                    if t["lib"] == lib and t["desktop_ok"]:
                        okd = dres.get(t["rel"], (True, ""))
                        t["desktop_ok"] = okd[0]
                        t["desktop_detail"] = okd[1]
            by_lib[lib] = {"total": len(entries), "ok": ok_count - ok_before}
        buildable = [t for t in todo if t["desktop_ok"]]
        blocked = len(todo) - len(buildable)
        return {"todo": buildable, "blocked": [t for t in todo if not t["desktop_ok"]], "ok": ok_count,
                "by_lib": by_lib}

    def _output_kind(self, lib: str, rel: str) -> str | None:
        base = os.path.basename(rel)
        if lib == "PHOTOS":
            return is_output_media(rel)
        if fsutil.is_hidden(base):
            return None
        e = fsutil.ext_of(base)
        if lib == "MUSIC":
            return "audio" if e == "flac" else None
        return "video" if e == "m4v" else None

    # ------------------------------------------------- non-camera sources
    def plan_combined(self, inv: Inventory, dry: bool = False) -> list[Task]:
        """UNSORTED music/movies/tv/photos/downloads: one worker builds desktop then portable."""
        tasks: list[Task] = []
        for kind, lib in SOURCE_STAGES:
            if getattr(self, "only", None) and lib not in self.only:
                continue
            rows = inv.unsorted.get(kind, [])
            by_top: dict[str, list] = {}
            for rel, size, mt in rows:
                if "/" not in rel:
                    # A file put directly into the folder is an item like any other: nothing has to sit in a
                    # folder of its own. A video / photo is labelled by its name, music by its own tags.
                    by_top.setdefault("", []).append((rel, size))
                    continue
                by_top.setdefault(rel.split("/", 1)[0], []).append((rel, size))
            for folder, files in sorted(by_top.items()):
                srcdir = str(self.s.source_dir(kind) / folder).rstrip("/") + "/"   # trailing slash, as sync.sh passes it
                for rel, size in sorted(files):
                    c = fsutil.classify(os.path.basename(rel))
                    ok = (c == "audio") if kind == "MUSIC" else (c in ("video", "photo"))
                    if not ok:
                        continue
                    full = str(self.s.source_dir(kind) / rel)
                    top = folder or ("" if kind == "MUSIC" else os.path.splitext(os.path.basename(rel))[0])
                    t = Task(self.ctx.next_id(), "desktop", "video" if c == "video" else ("audio" if c == "audio" else "photo"),
                             os.path.basename(rel), full, size, units=2,
                             meta={"combined": True, "stage": kind, "lib": lib, "top": top, "srcdir": srcdir})
                    tasks.append(t)
        return tasks

    # ======================================================================
    # PHASE — ingest
    # ======================================================================
    def phase_ingest(self):
        st = self.st
        tasks = self.ingest_tasks
        if not tasks:
            st.begin_phase("ingest", 0)
            st.end_phase("ingest", "skipped")
            return
        st.begin_phase("ingest", len(tasks), "copying router → local disk (router is never modified)")
        self.log.info("ingest", f"{len(tasks)} files, {fsutil.human_bytes(sum(t.size for t in tasks))}")
        runner = TaskRunner(st, self.stop, workers=self.s.ingest_streams, log=self.log)

        def handler(t):
            ok = native.ingest_task(self.ctx, t)
            if ok:
                st.advance("ingest", done=1)
            return ok

        failed = runner.run(tasks, handler, retries=self.s.retry)
        if failed:
            self._failed_for_space(" ".join(t.note or "" for t in failed))
            st.advance("ingest", failed=len(failed))
            for t in failed:
                self.log.error("ingest", f"not copied: {t.note or 'failed'}", t.src)
        st.end_phase("ingest")
        # the local trees changed
        self._refresh_local()

    def _refresh_local(self):
        inv = self.inv
        s = self.s
        for kind in SOURCE_TYPES:
            inv.unsorted[kind] = list(fsutil.scan_tree(s.source_dir(kind)))
        inv.camera = list(fsutil.scan_tree(s.camera))

    # ======================================================================
    # PHASE — backup (UNSORTED/CAMERA -> CAMERA)
    # ======================================================================
    def phase_backup(self):
        st = self.st
        tasks = native.plan_backup(self.ctx, self.inv)
        if not tasks:
            st.begin_phase("backup", 0)
            st.end_phase("backup", "skipped")
            return
        st.begin_phase("backup", len(tasks), "moving originals into the camera archive")
        runner = TaskRunner(st, self.stop, workers=4, log=self.log)

        def handler(t):
            ok = native.backup_task(self.ctx, t)
            if ok:
                st.advance("backup", done=1)
            return ok

        failed = runner.run(tasks, handler, retries=0)
        if failed:
            st.advance("backup", failed=len(failed))
        st.end_phase("backup")
        self.inv.camera = list(fsutil.scan_tree(self.s.camera))
        self.inv.unsorted["CAMERA"] = list(fsutil.scan_tree(self.s.source_dir("CAMERA")))

    # ======================================================================
    # PHASE — rotate (a rotation chosen in digiKam is written into the archive video; its outputs are rebuilt)
    # ======================================================================
    def phase_rotate(self):
        s, st, ctx = self.s, self.st, self.ctx
        if not s.rotation_apply or self.stop.is_set():
            return
        root = str(s.camera)
        seen = ctx.state.load_rotation()
        todo = [(rel, size, mt) for rel, size, mt in self.inv.camera
                if rotation.is_candidate(rel) and seen.get(rel) != (size, mt)]
        if not todo:
            return
        st.message = f"Checking {len(todo):,} archive videos for a rotation set in digiKam…"
        self.log.info("rotate", f"{len(todo)} archive videos to check")
        built = ctx.state.load_built()
        dates = ctx.state.load_dates()
        done = failed = 0
        for i in range(0, len(todo), 300):
            if self.stop.is_set():
                return
            part = todo[i:i + 300]
            info = rotation.scan([os.path.join(root, rel) for rel, _, _ in part])
            checked = []
            for rel, size, mt in part:
                path = os.path.join(root, rel)
                if path not in info:
                    continue                                    # unreadable now: looked at again next run
                want = rotation.wanted(*info[path])
                if want is None:
                    checked.append((rel, size, mt))
                    continue
                if self.stop.is_set():
                    break
                st.message = f"Rotating {os.path.basename(rel)} ({want}°), as set in digiKam…"
                backup = (s.local_root / getattr(s, "rotation_backup_folder", rotation.BACKUP_DIR) / rel) if (s.rotation_keep_originals and s.local_root) else None
                try:
                    ok, detail = rotation.apply(ctx.guard, path, want, backup)
                except (OSError, RuntimeError, ProtectedPathError) as e:
                    ok, detail = False, str(e)
                if not ok:
                    failed += 1
                    self.log.error("rotate", f"rotation not written: {detail}", path)
                    continue
                done += 1
                self._drop_outputs(rel, built, dates)
                self._rotated = getattr(self, "_rotated", set()) | {rel}
                if s.rotation_refresh_thumbnails:
                    rotation.drop_thumbnails(path)
                self.log.info("rotate", f"{detail} written, as set in digiKam; library copies will be rebuilt", path)
                self.log.record("video-rotation-applied.csv", ["time", "file", "rotation_before", "rotation_after", "backup"],
                                [time.strftime("%F %T"), rel, info[path][1], want, str(backup or "")])
                try:
                    stt = os.stat(path)
                    checked.append((rel, stt.st_size, stt.st_mtime_ns))
                except OSError:
                    pass
            ctx.state.set_rotation(checked)
        if done or failed:
            self.log.info("rotate", f"{done} video(s) rotated, {failed} failed")

    def _drop_outputs(self, rel: str, built: dict, dates: dict | None = None) -> bool:
        """Remove the desktop and portable copies made from an archive file that has just changed.
        True when none of them is left."""
        left = False
        c = (dates or {}).get(rel)
        y, m, d = (c[2], c[3], c[4]) if c else (layout.archive_date(rel) or ("", "", ""))
        stem = os.path.splitext(os.path.basename(rel))[0]
        ext = "m4v" if fsutil.classify(rel) == "video" else "jpg"
        for out in {built.get(rel) or "", f"{layout.photo_dir(y, m, d, self.s.library_photos)}/{stem}.{ext}"} - {""}:
            for lib_root in (self.s.desktop("PHOTOS"), self.s.portable("PHOTOS")):
                path = str(lib_root / out)
                if os.path.isfile(path):
                    self._remove_damaged(path, "its camera original changed")
                    left = left or os.path.isfile(path)
        return not left

    def rebuild_changed(self) -> int:
        """Any change to a camera original reaches the libraries: an original whose size or modification time
        differs from what was recorded for it has its desktop and portable copies removed, so this run rebuilds
        them. An original seen for the first time is only recorded."""
        s, ctx = self.s, self.ctx
        self.changed_rebuilt = 0
        if not getattr(s, "changed_rebuild", True) or self.stop.is_set() or not self.inv or not self.inv.camera:
            return 0
        known = ctx.state.load_source()
        rotated = getattr(self, "_rotated", set())
        new, changed, total = [], [], 0
        for rel, size, mt in self.inv.camera:
            if fsutil.classify(os.path.basename(rel)) not in ("photo", "video"):
                continue
            total += 1
            if rel in rotated:                      # rewritten by this run; its copies are already removed
                try:
                    stt = os.stat(s.camera / rel)
                    new.append((rel, stt.st_size, stt.st_mtime_ns))
                except OSError:
                    pass
                continue
            k = known.get(rel)
            if k is None:
                new.append((rel, size, mt))
            elif k != (size, mt):
                changed.append((rel, size, mt, k[0]))
        ctx.state.set_source(new)
        if not changed:
            return 0
        cap = float(getattr(s, "changed_max_share", 0.10))
        if len(changed) > cap * total:
            self.log.warn("changed", f"{len(changed):,} of {total:,} camera originals look changed, more than "
                                     f"[changed] max_share = {cap:g}: nothing rebuilt (timestamps shifted?)")
            return 0
        self.st.message = f"{len(changed):,} camera originals changed: their library copies are rebuilt…"
        built, dates = ctx.state.load_built(), ctx.state.load_dates()
        done = []
        for rel, size, mt, was in changed:
            if self.stop.is_set():
                break
            if not self._drop_outputs(rel, built, dates):
                continue                            # a copy could not be removed: tried again next run
            done.append((rel, size, mt))
            self.log.record("rebuilt-changed.csv", ["time", "file", "size_before", "size_now"],
                            [time.strftime("%F %T"), rel, was, size])
        ctx.state.drop_built([r for r, _, _ in done])
        ctx.state.set_source(done)
        self.changed_rebuilt = len(done)
        self.log.info("changed", f"{len(done):,} camera original(s) changed since their library copies were made: "
                                 f"the copies are rebuilt")
        return len(done)

    # ======================================================================
    # PHASE — desktop
    # ======================================================================
    def phase_desktop(self):
        st = self.st
        self.rebuild_changed()
        # fresh plan: archive may have grown, desktop listing may have changed
        self.inv.desktop["PHOTOS"] = {r: (sz, mt) for r, sz, mt in fsutil.scan_tree(self.s.desktop("PHOTOS"))}
        items = [c for c in self.plan_camera(self.inv) if c.d_state not in ("ok", "unrecoverable")]
        tasks: list[Task] = []
        for c in items:
            src = str(self.s.camera / c.rel)
            expected = str(self.s.desktop("PHOTOS") / (c.out_rel if c.d_state == "bad" else c.plain_rel))
            t = Task(self.ctx.next_id(), "desktop", c.kind, os.path.basename(c.rel), src, c.size,
                     argv=[script("orginize.sh"), src, "camera", str(self.s.desktop("PHOTOS")), str(self.s.camera)],
                     env=self.s.engine_env({"CAMERA_PHASE": "build", "ENABLE_PORTABLE": "0"}),
                     meta={"camera": True, "rel": c.rel, "expected": expected, "plain_rel": c.plain_rel,
                           "remove_first": [expected] if c.d_state == "bad" else [],
                           "reason": c.d_detail})
            tasks.append(t)
        combined = self.plan_combined(self.inv)
        self._prepare_combined(combined)
        tasks += combined
        tasks.sort(key=lambda t: (0 if t.kind == "video" else 1, -t.size))
        st.begin_phase("desktop", len(tasks), "building the desktop library")
        self.log.info("desktop", f"{len(tasks)} outputs to build")
        if not tasks:
            st.end_phase("desktop", "done")
            return

        def handler(t):
            ok = self._engine_task(t)
            if ok:
                st.advance("desktop", done=1)
                st.cat_advance(t.cat, "d", done=1)
                if t.meta.get("combined"):
                    st.advance("portable", done=1)       # the same worker also built the portable copy
                    st.cat_advance(t.cat, "p", done=1)
            return ok

        failed = self.runner.run(tasks, handler, retries=self.s.retry,
                                 on_retry=lambda t: self.log.info("desktop", "retrying", t.src))
        if failed:
            st.advance("desktop", failed=len(failed))
            for t in failed:
                st.cat_advance(t.cat, "d", failed=1)
                if t.meta.get("combined"):
                    st.advance("portable", failed=1)
                    st.cat_advance(t.cat, "p", failed=1)
        st.end_phase("desktop")

    def _prepare_combined(self, tasks: list[Task]) -> None:
        """Music needs the per-album context first; build commands for every combined task."""
        by_dir: dict[str, list[Task]] = {}
        for t in tasks:
            by_dir.setdefault(t.meta["srcdir"], []).append(t)
        for srcdir, ts in by_dir.items():
            stage = ts[0].meta["stage"]
            env_extra = {}
            if stage == "MUSIC":
                if self.stop.is_set():
                    break
                ctxdir = str(self.s.staging / "albumctx" / str(abs(hash(srcdir)) % 10**9))
                self._album_context(srcdir, ctxdir)
                env_extra["ALBUM_CTX_DIR"] = ctxdir
                self.music_touched = True
            for t in ts:
                lib = t.meta["lib"]
                t.argv = [script("orginize.sh"), t.src, t.meta["top"], str(self.s.desktop(lib)), t.meta["srcdir"]]
                t.env = self.s.engine_env({**env_extra, **self.s.profile_env(lib)})

    def _album_context(self, srcdir: str, ctxdir: str) -> None:
        t = Task(self.ctx.next_id(), "desktop", "audio", f"album context: {os.path.basename(srcdir)}", srcdir, 0,
                 argv=[script("album_ctx.sh"), ctxdir, srcdir], env=self.s.engine_env())
        t.state, t.started = "running", time.time()
        with self.st.lock:
            self.st.active[t.id] = t
        try:
            res = self.ctx.engine.run(t)
            if res.rc != 0:
                self.log.warn("desktop", f"album context step exited {res.rc}; embedded tags will be used", srcdir)
        finally:
            with self.st.lock:
                self.st.active.pop(t.id, None)

    # ---------------------------------------------------------- engine tasks
    def _load_unrecoverable(self) -> dict:
        """Camera originals that can never be imported (empty or not an image): rel -> (size, mtime_ns)."""
        out: dict = {}
        f = self.s.logs / UNRECOVERABLE_FILE
        try:
            with open(f, newline="") as fh:
                for r in csv.DictReader(fh):
                    out[r["file"]] = (int(r["size"]), int(r["mtime_ns"]))
        except (OSError, ValueError, KeyError):
            pass
        return out

    def _mark_unrecoverable(self, t: Task) -> bool:
        """A camera original that cannot be read at all is recorded once and no longer reported as an error."""
        try:
            st_ = os.stat(t.src)
        except OSError:
            return False
        why = "original is empty (0 bytes)" if st_.st_size == 0 else "original is damaged (not a readable image)"
        rel = t.meta.get("rel", t.src)
        self.log.record(UNRECOVERABLE_FILE, ["time", "file", "size", "mtime_ns", "reason"],
                        [time.strftime("%F %T"), rel, st_.st_size, st_.st_mtime_ns, why])
        self.unrecoverable[rel] = (st_.st_size, st_.st_mtime_ns)
        self.log.warn("desktop", f"cannot be imported: {why}; listed in logs/{UNRECOVERABLE_FILE}", t.src)
        t.note = "unrecoverable original"
        return True

    def _engine_task(self, t: Task) -> bool:
        ctx, log = self.ctx, self.log
        for path in t.meta.get("remove_first", []):
            self._remove_damaged(path, t.meta.get("reason", "damaged"))
        res = ctx.engine.run(t)
        if res.rc != 0 and t.meta.get("camera") and t.kind == "photo":
            blob = " ".join(list(res.tail) + [m for _, m in res.problems])
            if "Broken/unreadable SOURCE file" in blob and self._mark_unrecoverable(t):
                return True
        for lvl, msg in res.problems:
            (log.error if lvl == "ERROR" else log.warn)(t.phase, msg[:300], t.src)
        if res.rc != 0:
            tail = " | ".join(res.tail[-3:])[:300]
            log.error(t.phase, f"worker failed (exit {res.rc}): {tail}", t.src)
            t.note = f"exit {res.rc}"
            self._failed_for_space(" ".join(list(res.tail) + [m for _, m in res.problems]))
            return False
        return self._post_verify(t, res)

    def _remove_damaged(self, path: str, why: str) -> None:
        try:
            self.ctx.guard.remove_file(path)
            self.ctx.verifier.forget(path)
            self.log.warn("verify", f"damaged output removed so it is rebuilt ({why})", path)
            self.log.record("removed-damaged.csv", ["time", "path", "reason"], [time.strftime("%F %T"), path, why])
        except FileNotFoundError:
            pass
        except (OSError, ProtectedPathError) as e:
            self.log.error("verify", f"cannot remove damaged output: {e}", path)

    def _post_verify(self, t: Task, res) -> bool:
        v = self.ctx.verifier
        if t.meta.get("camera"):
            desk_root = str(self.s.desktop("PHOTOS"))
            outs = [p for p in res.outputs if p.startswith(desk_root + "/")]
            path = outs[-1] if outs else t.meta["expected"]
            try:
                stt = os.stat(path)
            except OSError:
                self.log.error("desktop", "worker reported success but the output does not exist", t.src)
                return False
            ref = (t.src, t.size, os.stat(t.src).st_mtime_ns) if t.kind == "video" else None
            ok, detail = v.check(path, stt.st_size, stt.st_mtime_ns, t.kind, ref)
            v.flush()
            if not ok:
                self.log.error("desktop", f"output failed verification ({detail}); kept for inspection, "
                                          f"it is rebuilt on the next run", path)
                return False
            out_rel = os.path.relpath(path, desk_root)
            self.ctx.state.set_built([(t.meta["rel"], out_rel)])
            if out_rel != t.meta["plain_rel"]:
                self.log.record("name-variants.csv", ["time", "archive_file", "stored_as", "size"],
                                [time.strftime("%F %T"), t.meta["rel"], out_rel, stt.st_size])
            return True
        if t.meta.get("portable"):
            path = t.meta["expected"]
            try:
                stt = os.stat(path)
            except OSError:
                self.log.error("portable", "worker reported success but the output does not exist", t.src)
                return False
            ref = None
            if t.kind != "photo":
                ds = os.stat(t.src)
                ref = (t.src, ds.st_size, ds.st_mtime_ns)
            ok, detail = v.check(path, stt.st_size, stt.st_mtime_ns, t.kind, ref)
            v.flush()
            if not ok and keep_long_encode(t.meta.get("lib", ""), detail):
                self.log.warn("portable", f"kept, not re-encoded ({detail}); check this file if it misbehaves", path)
                return True
            if not ok:
                self.log.error("portable", f"output failed verification ({detail}); kept for inspection, "
                                           f"it is rebuilt on the next run", path)
                return False
            return True
        # combined worker: verify whatever it reported
        bad = False
        for p in res.outputs:
            e = fsutil.ext_of(p)
            kind = "audio" if e in ("flac", "m4a") else "video" if e in ("m4v", "mp4") else "photo" if e in ("jpg", "jpeg") else None
            if not kind or fsutil.is_hidden(os.path.basename(p)):
                continue
            try:
                stt = os.stat(p)
            except OSError:
                continue
            ok, detail = v.check(p, stt.st_size, stt.st_mtime_ns, kind, None)
            if not ok:
                self.log.error(t.phase, f"output failed verification ({detail}); kept for inspection, "
                                        f"it is rebuilt on the next run", p)
                bad = True
        v.flush()
        return not bad

    # ======================================================================
    # PHASE — portable
    # ======================================================================
    def repair_music(self) -> None:
        """Fix damaged desktop FLACs from the configured source folders before portable copies are derived."""
        if not self.s.repair_enabled or self.stop.is_set():
            return
        st = self.st
        st.message = "Checking desktop music and repairing damaged files from the repair sources…"
        last = [0]

        def total(n: int) -> None:
            st.begin_phase("scan", n, f"verifying {n:,} desktop music files (repair step; passes are remembered)")

        def prog(done: int) -> None:
            st.advance("scan", done=done - last[0])
            last[0] = done
            st.message = f"Verifying desktop music: {done:,} files checked"

        def status(msg: str) -> None:
            st.message = msg

        counts = Repairer(self.s, self.log, self.ctx.guard, self.ctx.verifier, self.stop).run(prog, total, status)
        st.end_phase("scan")
        if counts:
            self.log.info("repair", "result: " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())))
            if any(k.startswith("repaired") for k in counts):
                self.music_touched = True

    def phase_repair(self):
        """Before anything is imported: an UNSORTED copy of a damaged library track must be used, not discarded."""
        self.repair_music()

    def phase_portable(self):
        st = self.st
        inv = self.inv
        for lib in ("PHOTOS", "MUSIC", "MOVIES", "TV"):
            inv.desktop[lib] = {r: (sz, mt) for r, sz, mt in fsutil.scan_tree(self.s.desktop(lib))}
            inv.portable[lib] = {r: (sz, mt) for r, sz, mt in fsutil.scan_tree(self.s.portable(lib))}
        st.message = "Verifying what is already in the portable library…"
        plan = self.plan_portable(inv)
        tasks: list[Task] = []
        for it in plan["todo"]:
            lib, rel, prel, kind = it["lib"], it["rel"], it["prel"], it["kind"]
            dfile = str(self.s.desktop(lib) / rel)
            pfile = str(self.s.portable(lib) / prel)
            wkind = "audio" if lib == "MUSIC" else "video" if lib in ("MOVIES", "TV") else "photo"
            tasks.append(Task(self.ctx.next_id(), "portable", "video" if kind == "video" else kind, os.path.basename(rel), dfile,
                              it["size"],
                              argv=[script("portablize.sh"), "one", wkind, dfile, str(self.s.desktop(lib)), str(self.s.portable(lib))],
                              env=self.s.engine_env(self.s.profile_env(lib)),
                              meta={"portable": True, "expected": pfile, "lib": lib,
                                    "remove_first": [pfile] if it["reason"].startswith("damaged") else [],
                                    "reason": it["reason"]}))
        for b in plan["blocked"]:
            self.log.warn("portable", f"cannot derive: desktop copy is damaged ({b.get('desktop_detail', '')})",
                          str(self.s.desktop(b["lib"]) / b["rel"]))
        first = [x.lower() for x in self.s.portable_first]
        tasks.sort(key=lambda t: (0 if t.kind == "video" else 1,
                                  0 if any(x in t.src.lower() for x in first) else 1, -t.size))
        st.begin_phase("portable", len(tasks), "deriving the portable library from the desktop one")
        self.log.info("portable", f"{len(tasks)} outputs to derive ({len(plan['blocked'])} blocked by damaged desktop files)")
        if not tasks:
            st.end_phase("portable")
            return

        def handler(t):
            ok = self._engine_task(t)
            if ok:
                st.advance("portable", done=1)
                st.cat_advance(t.cat, "p", done=1)
                if t.meta["lib"] == "MUSIC":
                    self.music_touched = True
            return ok

        failed = self.runner.run(tasks, handler, retries=self.s.retry,
                                 on_retry=lambda t: self.log.info("portable", "retrying", t.src))
        if failed:
            st.advance("portable", failed=len(failed))
            for t in failed:
                st.cat_advance(t.cat, "p", failed=1)
        st.end_phase("portable")

    # ======================================================================
    # PHASE — finalize (cleanup, playlists, confirmation)
    # ======================================================================
    def phase_finalize(self):
        st = self.st
        st.begin_phase("finalize", 1, "cleanup and final confirmation")
        st.message = "Cleaning up…"
        self.sweep_staging()
        self.cleanup_inbox()
        if self.music_touched and not self.stop.is_set():
            self.make_playlists()
        if not self.stop.is_set():
            self.confirm()
        st.advance("finalize", done=1)
        st.end_phase("finalize")

    def sweep_staging(self) -> None:
        n = 0
        for root in (self.s.desktop_root, self.s.portable_root, self.s.staging):
            if not root.is_dir():
                continue
            try:
                out = subprocess.run(["find", str(root), "-maxdepth", "5", "-type", "d", "-name", ".media-sync-staging-*"],
                                     capture_output=True, text=True, timeout=600).stdout.split("\n")
            except (OSError, subprocess.SubprocessError):
                continue
            for d in filter(None, out):
                pid = d.rsplit("-", 1)[-1]
                if pid.isdigit() and os.path.isdir(f"/proc/{pid}"):
                    continue
                try:
                    shutil.rmtree(d)
                    n += 1
                except OSError:
                    pass
        n += self.sweep_partials()
        self.log.info("finalize", f"removed {n} stale staging folder(s)")

    def sweep_partials(self) -> int:
        """Unfinished copies a killed worker left in the libraries (".partial-<pid>-<n>.tmp", see publish_file)."""
        n = 0
        for root in (self.s.desktop_root, self.s.portable_root):
            if not root.is_dir():
                continue
            try:
                out = subprocess.run(["find", str(root), "-maxdepth", "6", "-type", "f", "-name", ".partial-*-*.tmp"],
                                     capture_output=True, text=True, timeout=600).stdout.split("\n")
            except (OSError, subprocess.SubprocessError):
                continue
            for f in filter(None, out):
                pid = os.path.basename(f).split("-")[1]
                if pid.isdigit() and os.path.isdir(f"/proc/{pid}"):
                    continue
                try:
                    self.ctx.guard.remove_file(f)
                    n += 1
                except (OSError, ProtectedPathError):
                    pass
        return n

    def cleanup_inbox(self) -> None:
        """Remove emptied folders in the local inbox (never the type folders, never the camera archive)."""
        removed = 0
        for kind in SOURCE_TYPES:
            root = self.s.source_dir(kind)
            if not root.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(root, topdown=False):
                if Path(dirpath) == root:
                    continue
                real = [f for f in filenames if f.lower() not in fsutil.NOISE_NAMES and not f.startswith("._")]
                if real or [d for d in dirnames if os.path.isdir(os.path.join(dirpath, d))]:
                    continue
                try:
                    for f in filenames:
                        self.ctx.guard.remove_file(os.path.join(dirpath, f))
                    if self.ctx.guard.remove_empty_dir(dirpath):
                        removed += 1
                except (OSError, ProtectedPathError):
                    pass
        self.log.info("finalize", f"removed {removed} empty inbox folder(s)")

    def make_playlists(self) -> None:
        self.st.message = "Generating music playlists…"
        env = self.s.engine_env()
        cmd = ('source "$0/config.sh" >/dev/null 2>&1; source "$0/playlist.sh"; '
               'generate_music_playlists "$DESKTOP_MUSIC_ROOT" flac; generate_music_playlists "$PORTABLE_MUSIC_ROOT" m4a')
        r = subprocess.run(["bash", "-c", cmd, str(REPO)], env=env, capture_output=True, text=True)
        self.log.info("finalize", f"playlists generated (exit {r.returncode})")

    def damaged_desktop(self, inv: Inventory) -> list[tuple[str, str, str]]:
        """(library, file, detail) for desktop music / movie / TV files that fail verification. They have no
        camera original to be rebuilt from, so nothing else in the confirmation would mention them."""
        out = []
        for lib in ("MUSIC", "MOVIES", "TV"):
            if getattr(self, "only", None) and lib not in self.only:
                continue
            checks = []
            for rel, (size, mt) in inv.desktop.get(lib, {}).items():
                kind = self._output_kind(lib, rel)
                if kind:
                    checks.append((rel, str(self.s.desktop(lib) / rel), size, mt, kind, None))
            if not checks:
                continue
            for rel, (ok, detail) in self.ctx.verifier.check_many(checks, stop=self.stop).items():
                if not ok and not keep_long_encode(lib, detail):
                    out.append((lib, rel, detail))
        return sorted(out)

    def _load_inbox_photos(self) -> set:
        """Library photos / videos built from the UNSORTED/PHOTOS inbox: they never had a camera original."""
        out: set = set()
        try:
            with open(self.s.logs / INBOX_PHOTOS_FILE, newline="") as fh:
                for r in csv.DictReader(fh):
                    out.add(r["file"])
        except (OSError, KeyError):
            pass
        return out

    def remove_orphans(self, inv: Inventory, items: list) -> int:
        """The photo library holds only what the camera archive holds: a photo / video of the desktop or portable
        PHOTOS library whose original is no longer in the archive is removed. Returns the number of files removed."""
        s = self.s
        if not getattr(s, "orphans_remove", True) or getattr(self, "only", None) or self.stop.is_set():
            return 0
        if not items or not s.camera.is_dir():
            return 0                    # no archive listing: nothing can be called an orphan
        expected = {c.out_rel or c.plain_rel for c in items}
        known = {c.rel for c in items}
        # Built in this run from something other than the archive (the UNSORTED/PHOTOS inbox): it never had a
        # camera original, so it is remembered and stays.
        inbox = self._load_inbox_photos()
        start = getattr(self, "photos_at_start", None)
        if start is not None:
            for rel in inv.desktop.get("PHOTOS", {}):
                if rel not in start and rel not in expected and rel not in inbox and is_output_media(rel):
                    inbox.add(rel)
                    self.log.record(INBOX_PHOTOS_FILE, ["time", "file"], [time.strftime("%F %T"), rel])
        expected |= inbox
        # an archive file that could not be placed this run (no capture date read) keeps whatever carries its name
        unplaced = {os.path.splitext(os.path.basename(rel))[0].lower() for rel, _, _ in inv.camera
                    if rel not in known and fsutil.classify(os.path.basename(rel)) in ("photo", "video")}
        label = s.portable_label("PHOTOS")
        libs = (("desktop", s.desktop("PHOTOS"), inv.desktop.get("PHOTOS", {}), expected),
                ("portable", s.portable("PHOTOS"), inv.portable.get("PHOTOS", {}),
                 {portable_rel("PHOTOS", r, label) for r in expected}))
        found = []
        for name, root, listing, exp in libs:
            for rel in listing:
                if rel in exp or not is_output_media(rel):
                    continue
                stem = os.path.splitext(os.path.basename(rel))[0].lower()
                if stem in unplaced or re.sub(r"_\d+$", "", stem) in unplaced:
                    continue
                found.append((name, root, listing, rel))
        if not found:
            return 0
        total = sum(len(listing) for _, _, listing, _ in libs)
        if len(found) > s.orphans_max_share * total:
            self.log.error("orphans", f"{len(found):,} of {total:,} library photos / videos have no original in the "
                                      f"camera archive: more than [orphans] max_share = {s.orphans_max_share}, so "
                                      f"nothing is removed. Check that the archive is whole, then raise max_share.")
            return 0
        self.st.message = f"Removing {len(found):,} library file(s) whose original left the camera archive…"
        n = 0
        keep = (s.local_root / s.orphans_backup_folder / time.strftime("%Y-%m-%d")) \
            if (s.orphans_keep_removed and s.local_root is not None) else None
        for name, root, listing, rel in found:
            path = str(root / rel)
            try:
                if keep is not None and name == "desktop":
                    dst = keep / rel
                    k = 0
                    while dst.exists():
                        k += 1
                        dst = keep / f"{os.path.splitext(rel)[0]}_{k}{os.path.splitext(rel)[1]}"
                    os.makedirs(dst.parent, exist_ok=True)
                    self.ctx.guard.check_write(dst)
                    shutil.copy2(path, dst)
                    if os.path.getsize(dst) != os.path.getsize(path):
                        raise OSError("the kept copy is not whole")
                self.ctx.guard.remove_file(path)
            except FileNotFoundError:
                pass
            except (OSError, ProtectedPathError) as e:
                self.log.error("orphans", f"cannot remove: {e}", path)
                continue
            self.ctx.verifier.forget(path)
            listing.pop(rel, None)
            n += 1
            self.log.record("removed-orphans.csv", ["time", "library", "file", "reason"],
                            [time.strftime("%F %T"), name, rel, "original is not in the camera archive"])
        self.log.info("orphans", f"{n:,} library file(s) removed: their original is no longer in the camera archive")
        return n

    def confirm(self) -> None:
        """Re-scan everything and report what is confirmed complete and what is not."""
        st = self.st
        st.message = "Final confirmation: scanning everything once more…"
        inv = scan_inventory(self.s, st, self.log, self.stop)
        self.inv = inv
        items = self.plan_camera(inv)
        bad = [c for c in items if c.d_state not in ("ok", "unrecoverable")]
        unrec = [c for c in items if c.d_state == "unrecoverable"]
        orphans = self.remove_orphans(inv, items)
        port = self.plan_portable(inv)
        undated = 0
        lines = [] if getattr(self, "only", None) else [
            f"camera archive: {len(items):,} media files → {len({c.out_rel or c.plain_rel for c in items}):,} library "
            f"photo/video files (a RAW and its JPEG share one output)",
            f"desktop confirmed: {len(items) - len(bad) - len(unrec):,}   not complete: {len(bad):,}"
            + (f"   unrecoverable originals: {len(unrec):,}" if unrec else ""),
        ]
        lines.append(f"portable confirmed: {port['ok']:,}   not complete: {len(port['todo']) + len(port['blocked']):,}")
        if getattr(self, "changed_rebuilt", 0):
            lines.append(f"rebuilt, their camera original changed: {self.changed_rebuilt:,} (logs/rebuilt-changed.csv)")
        if orphans:
            lines.append(f"removed from the libraries, original no longer in the camera archive: {orphans:,} file(s) "
                         f"(logs/removed-orphans.csv)")
        left = sum(len(v) for k, v in inv.unsorted.items() if k != "CAMERA")
        lines.append(f"inbox: {sum(len(v) for v in inv.unsorted.values()):,} file(s) left")
        for c in bad[:200]:
            self.log.record("final-report.csv", ["time", "what", "file", "state", "detail"],
                            [time.strftime("%F %T"), "desktop", c.rel, c.d_state, c.d_detail])
        for it in (port["todo"] + port["blocked"])[:2000]:
            self.log.record("final-report.csv", ["time", "what", "file", "state", "detail"],
                            [time.strftime("%F %T"), "portable", it["rel"], it["reason"], it.get("desktop_detail", "")])
        damaged = self.damaged_desktop(inv)
        if damaged:
            lines.append(f"damaged desktop music / movie / TV files: {len(damaged):,} (logs/final-report.csv)")
            for lib, rel, detail in damaged[:2000]:
                self.log.record("final-report.csv", ["time", "what", "file", "state", "detail"],
                                [time.strftime("%F %T"), "desktop", f"{lib}/{rel}", "damaged", detail])
        st.summary = lines
        for ln in lines:
            self.log.info("confirm", ln)
        if damaged:
            self.log.warn("confirm", f"not complete: {len(damaged)} damaged desktop music / movie / TV file(s)")
        if not bad and not port["todo"] and not port["blocked"] and not damaged:
            st.summary.append("EVERYTHING CONFIRMED COMPLETE" if not unrec else
                              f"EVERYTHING CONFIRMED COMPLETE except {len(unrec)} unrecoverable original(s) "
                              f"(logs/{UNRECOVERABLE_FILE})")
            self.log.info("confirm", "everything confirmed complete")
