"""Command line entry point: `python3 -m mediasync` (no arguments needed)."""
from __future__ import annotations

import argparse
import fcntl
import os
import signal
import sys
import threading

from . import __version__, config
from .guard import Guard
from .logs import RunLog
from .model import Status
from .pipeline import Ctx, Pipeline
from .state import State


def build_guard(s: config.Settings) -> Guard:
    cam, uns = s.folder("CAMERA"), s.folder("UNSORTED")
    protected = [s.router_root / cam, s.ingest_from / cam]
    readonly = []
    if s.local_root is not None:
        readonly = [s.ingest_from / uns, s.ingest_from / cam, s.router_root / uns, s.router_root / cam]
    delete_roots = [s.desktop_root, s.portable_root, s.staging]
    return Guard(camera=s.camera, unsorted=s.unsorted, protected=protected, readonly=readonly,
                 delete_roots=delete_roots, types=[s.folder(k) for k in config.SOURCE_TYPES])


def install_stop_signals(status, request_stop) -> None:
    """SIGTERM, and SIGHUP (terminal closed / ssh dropped), stop the workers and remember which signal it was.

    The TUI exits on its own once the run is over and a signal asked to stop: nobody is left to press q
    (a closed terminal used to leave the process spinning forever, holding the run lock).
    """
    def on_signal(signum, frame):
        status.stop_signal = signal.Signals(signum).name
        request_stop()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGHUP, on_signal)


def lower_priority(nice: int, io_idle: bool) -> int:
    """Run this process, and every worker it starts, behind the rest of the machine: CPU niceness raised to
    `nice` (0 = leave it) and, with io_idle, disk work only when nothing else wants the disk. Returns the
    niceness in effect. Never fails a run: a system that refuses is left as it is."""
    try:
        cur = os.nice(0)
        if nice > cur:
            cur = os.nice(nice - cur)
    except OSError:
        cur = 0
    if io_idle:
        try:
            import subprocess
            subprocess.run(["ionice", "-c", "3", "-p", str(os.getpid())], capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
    return cur


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="mediasync", description="MyMedia sync: ingest → backup → desktop → portable")
    ap.add_argument("--settings", help="path to settings.toml")
    ap.add_argument("--plain", action="store_true", help="plain text progress instead of the full-screen UI")
    ap.add_argument("--dry-run", action="store_true", help="scan and verify only; change nothing")
    ap.add_argument("--verify", action="store_true", help="deep-check every output again (ignore the cache)")
    ap.add_argument("--ingest-only", action="store_true",
                    help="only copy CAMERA/UNSORTED from the router to the local disk (no library work)")
    ap.add_argument("libraries", nargs="*", choices=["movies", "tv"], metavar="movies|tv",
                    help="work on these video libraries only: their inbox folder, desktop and portable copies "
                         "(no ingest, no camera archive, no music, no photos)")
    ap.add_argument("--profile", "-profile", help="portable profile for this run (settings.toml [profiles.<name>]; "
                                                  "default: [portable] profile)")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)

    s = config.load(args.settings)
    if args.verify:
        s.deep_verify = True
    if args.profile:
        s.portable_profile = args.profile.strip()
    problems = config.validate(s)
    if problems:
        for p in problems:
            print(f"mediasync: {p}", file=sys.stderr)
        return 2

    s.logs.mkdir(parents=True, exist_ok=True)
    lock = open(s.logs / ".mediasync.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("mediasync: another run is already in progress (lock held).", file=sys.stderr)
        return 3

    state = State(s.logs / "state.db")
    log = RunLog(s.logs)
    prior = {k: r for k in ("ingest", "backup", "desktop", "portable") if (r := state.last_rate(k))}
    status = Status(prior_rates=prior)
    status.slots = max(4, min(8, max(s.n_workers, s.ingest_streams)))
    stop = threading.Event()
    ctx = Ctx(s, status, log, state, build_guard(s), stop)
    pipe = Pipeline(ctx)
    pipe.ingest_only = args.ingest_only
    pipe.only = {x.upper() for x in args.libraries}
    if s.run_nice or s.run_io_idle:
        log.info("start", f"priority: nice {lower_priority(s.run_nice, s.run_io_idle)}"
                          + (", disk idle" if s.run_io_idle else ""))
    log.info("start", f"mediasync {__version__}  local_root={s.local_root}  router_root={s.router_root}  dry_run={args.dry_run}")
    log.info("start", "portable video profile: " + ", ".join(f"{lib.lower()} = {s.profile_for(lib)}" for lib in config.PROFILE_LIBRARIES)
             + (f"   only: {' '.join(sorted(x.lower() for x in pipe.only))}" if pipe.only else ""))

    def target():
        if args.dry_run:
            try:
                status.state = "running"
                pipe.phase_scan()
                status.state = "done"
            except Exception as e:
                log.error("pipeline", f"{type(e).__name__}: {e}")
                status.state = "failed"
            finally:
                status.finished = __import__("time").time()
        else:
            pipe.run()

    th = threading.Thread(target=target, name="pipeline", daemon=True)

    def request_stop(*_):
        stop.set()
        status.stop_requested = True
        status.state = "finishing"
        ctx.engine.terminate_all()

    install_stop_signals(status, request_stop)
    th.start()
    use_tui = sys.stdout.isatty() and not args.plain and os.environ.get("TERM", "") not in ("", "dumb")
    try:
        if use_tui:
            from .ui_tui import run_tui
            run_tui(status, log, th, stop, request_stop)
        else:
            from .ui_plain import run_plain
            signal.signal(signal.SIGINT, request_stop)
            run_plain(status, log, th)
    finally:
        stop.set()
        th.join(timeout=120)
        ctx.close()
        log.close()
        state.close()
    snap = status.snapshot()
    if use_tui:
        try:
            print(f"mediasync: {snap['state']}  (logs: {log.dir})")
            for ln in snap["summary"]:
                print("  " + ln)
            sys.stdout.flush()
        except OSError:
            pass                      # terminal closed: the summary is in the run log
    failed = sum(p[5] for p in snap["phases"])
    return 0 if snap["state"] == "done" and failed == 0 and log.counts["ERROR"] == 0 else 1
