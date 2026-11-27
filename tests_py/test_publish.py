"""A library file only ever appears complete, and a source is deleted only after its library copy was read in full.

The shell functions are exercised for real (convert.sh / orginize.sh), in temporary folders only.
"""
import os
import shutil
import subprocess
import tempfile
import threading
import types
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HAVE = all(shutil.which(t) for t in ("bash", "ffmpeg", "ffprobe", "flac", "exiftool"))

# The functions of orginize.sh that decide a delete (the script itself cannot be sourced: it runs on load).
ORG_FUNCS = ("source_is_removable", "same_media_length", "remove_source_if_enabled", "remove_source_after_desktop",
             "remove_source_checked", "unique_dest")
LOAD_ORG = "_ARCHIVE_OK=1; _ARCHIVED_PATH=''; " + " ".join(
    f"""eval "$(sed -n '/^{fn}() {{/,/^}}/p' "$REPO/orginize.sh")";""" for fn in ORG_FUNCS)


@unittest.skipUnless(HAVE, "bash/ffmpeg/flac/exiftool not installed")
class PublishAndDeleteGate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.t = Path(tempfile.mkdtemp(prefix="mediasync_publish_"))
        cls.lib = cls.t / "router" / "LIBRARY.DESKTOP" / "MUSIC"
        cls.inbox = cls.t / "local" / "UNSORTED" / "MUSIC"
        for d in (cls.lib, cls.inbox, cls.t / "tmp"):
            d.mkdir(parents=True)
        cls.flac = cls.t / "good.flac"
        cls.mp4 = cls.t / "good.m4v"
        cls.jpg = cls.t / "good.jpg"
        ff = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi"]
        subprocess.run(ff + ["-i", "sine=frequency=440:duration=20", "-c:a", "flac", str(cls.flac)], check=True)
        subprocess.run(ff + ["-i", "testsrc=duration=6:size=320x240:rate=25", "-f", "lavfi", "-i",
                             "sine=frequency=440:duration=6", "-c:a", "aac", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                             "-movflags", "+faststart", "-f", "mp4", str(cls.mp4)], check=True)
        subprocess.run(ff + ["-i", "testsrc=duration=1:size=1600x1200:rate=1", "-frames:v", "1", "-q:v", "2",
                             str(cls.jpg)], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.t, ignore_errors=True)

    def setUp(self):
        for d in (self.lib, self.inbox):
            for p in d.iterdir():
                p.unlink()

    def sh(self, body: str, **env) -> subprocess.CompletedProcess:
        e = dict(os.environ, REPO=str(REPO), MEDIA_PATH=str(self.t / "router"), UNSORTED_ROOT=str(self.t / "local/UNSORTED"),
                 MEDIASYNC_DIRS_READY="1", SYNC_AUTOTEE="0", TMPDIR=str(self.t / "tmp"), LOG_DIR=str(self.t / "tmp"),
                 DESKTOP_CAMERA_ROOT=str(self.t / "local/CAMERA"), STAGING_ROOT=str(self.t / "tmp"))
        e.update(env)
        return subprocess.run(["bash", "-c", 'source "$REPO/convert.sh"; set +e; ' + body], env=e,
                              capture_output=True, text=True, timeout=300)

    def cut(self, src: Path, name: str, part: float = 0.5) -> Path:
        data = src.read_bytes()
        p = self.lib / name
        p.write_bytes(data[: int(len(data) * part)])
        return p

    def hidden(self):
        return [p.name for p in self.lib.iterdir() if p.name.startswith(".")]

    # ---- publish_file -------------------------------------------------------------------------
    def test_a_copy_that_fails_midway_leaves_nothing_under_the_final_name(self):
        dest = self.lib / "01.01 - a.flac"
        r = self.sh('_same_fs() { return 1; }; cp() { head -c 1000 "$1" > "$2"; return 1; }; '
                    'publish_file "$SRC" "$DEST" copy; echo "rc=$?"', SRC=str(self.flac), DEST=str(dest))
        self.assertIn("rc=1", r.stdout, r.stderr)
        self.assertFalse(dest.exists())
        self.assertEqual(self.hidden(), [])

    def test_a_short_copy_that_reports_success_is_refused(self):
        dest = self.lib / "01.01 - a.flac"
        r = self.sh('_same_fs() { return 1; }; cp() { head -c 1000 "$1" > "$2"; return 0; }; '
                    'publish_file "$SRC" "$DEST" copy; echo "rc=$?"', SRC=str(self.flac), DEST=str(dest))
        self.assertIn("rc=1", r.stdout, r.stderr)
        self.assertFalse(dest.exists())
        self.assertEqual(self.hidden(), [])

    def test_a_failed_publish_keeps_the_file_that_was_there(self):
        dest = self.lib / "01.01 - a.flac"
        dest.write_bytes(b"previous complete file")
        self.sh('_same_fs() { return 1; }; cp() { head -c 1000 "$1" > "$2"; return 1; }; '
                'publish_file "$SRC" "$DEST" move', SRC=str(self.flac), DEST=str(dest))
        self.assertEqual(dest.read_bytes(), b"previous complete file")
        self.assertTrue(self.flac.exists())

    def test_publish_across_filesystems_copies_then_renames(self):
        staged = self.t / "tmp" / "staged.flac"
        shutil.copy(self.flac, staged)
        dest = self.lib / "01.01 - a.flac"
        r = self.sh('_same_fs() { return 1; }; publish_file "$SRC" "$DEST" move; echo "rc=$?"',
                    SRC=str(staged), DEST=str(dest))
        self.assertIn("rc=0", r.stdout, r.stderr)
        self.assertEqual(dest.read_bytes(), self.flac.read_bytes())
        self.assertFalse(staged.exists())
        self.assertEqual(self.hidden(), [])

    def test_commit_staged_and_flac_copy_go_through_publish(self):
        dest = self.lib / "01.02 - b.flac"
        r = self.sh('_same_fs() { return 1; }; cp() { head -c 1000 "$1" > "$2"; return 1; }; '
                    'convertToFlac "$SRC" "$DEST"; echo "rc=$?"', SRC=str(self.flac), DEST=str(dest))
        self.assertIn("rc=1", r.stdout, r.stderr)
        self.assertFalse(dest.exists())
        r = self.sh('convertToFlac "$SRC" "$DEST"; echo "rc=$?"', SRC=str(self.flac), DEST=str(dest))
        self.assertIn("rc=0", r.stdout, r.stderr)
        self.assertEqual(dest.read_bytes(), self.flac.read_bytes())

    def test_old_direct_write_is_still_available_behind_the_switch(self):
        dest = self.lib / "01.01 - a.flac"
        r = self.sh('publish_file "$SRC" "$DEST" copy; echo "rc=$?"', SRC=str(self.flac), DEST=str(dest),
                    ATOMIC_PUBLISH="0")
        self.assertIn("rc=0", r.stdout, r.stderr)
        self.assertEqual(dest.read_bytes(), self.flac.read_bytes())

    # ---- media_file_complete ------------------------------------------------------------------
    def complete(self, path: Path, **env) -> tuple[str, str]:
        r = self.sh('media_file_valid "$F"; echo "valid=$?"; media_file_complete "$F"; echo "complete=$?"',
                    F=str(path), **env)
        out = dict(x.split("=") for x in r.stdout.split())
        return out["valid"], out["complete"]

    def test_whole_files_pass(self):
        for src in (self.flac, self.mp4, self.jpg):
            self.assertEqual(self.complete(src), ("0", "0"), src.name)

    def test_cut_off_flac_passes_the_header_check_but_not_the_full_one(self):
        self.assertEqual(self.complete(self.cut(self.flac, "cut.flac")), ("0", "1"))

    def test_cut_off_video_passes_the_header_check_but_not_the_full_one(self):
        self.assertEqual(self.complete(self.cut(self.mp4, "cut.m4v")), ("0", "1"))

    def test_cut_off_jpeg_fails_the_full_check(self):
        self.assertEqual(self.complete(self.cut(self.jpg, "cut.jpg"))[1], "1")

    def test_header_mode_is_the_old_behaviour(self):
        self.assertEqual(self.complete(self.cut(self.flac, "cut.flac"), SOURCE_DELETE_CHECK="header"), ("0", "0"))

    # ---- the delete gate ----------------------------------------------------------------------
    def gate(self, call: str, out: Path, **env):
        src = self.inbox / "track.flac"
        shutil.copy(self.flac, src)
        r = self.sh(LOAD_ORG + call, SRC=str(src), OUT=str(out), **env)
        return src, r

    def test_source_is_kept_when_the_library_copy_is_cut_off(self):
        for call in ('remove_source_after_desktop "$SRC" "$OUT"', 'remove_source_checked "$SRC" "$OUT" "$OUT"'):
            src, r = self.gate(call, self.cut(self.flac, "cut.flac"))
            self.assertTrue(src.exists(), call)
            self.assertIn("[ERROR] Source kept", r.stderr)

    def test_source_is_kept_when_the_library_copy_is_missing(self):
        src, r = self.gate('remove_source_checked "$SRC" "$OUT" "$OUT"', self.lib / "nothing.flac")
        self.assertTrue(src.exists())

    def test_source_is_removed_when_the_library_copy_is_complete(self):
        good = self.lib / "good.flac"
        shutil.copy(self.flac, good)
        src, r = self.gate('remove_source_checked "$SRC" "$OUT" "$OUT"', good)
        self.assertFalse(src.exists(), r.stderr)
        self.assertTrue(good.exists())

    def test_a_disabled_tier_is_not_checked_and_keeps_the_source_as_before(self):
        good = self.lib / "good.flac"
        shutil.copy(self.flac, good)
        src, r = self.gate('remove_source_checked "$SRC" "$OUT" "$OUT"', good, ENABLE_PORTABLE="0")
        self.assertTrue(src.exists())
        self.assertIn("a library tier is disabled", r.stderr)


    def test_source_is_kept_when_the_library_file_of_that_name_is_another_recording(self):
        other = self.lib / "other.flac"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=300:duration=9",
                        "-c:a", "flac", str(other)], check=True)
        src, r = self.gate('remove_source_checked "$SRC" "$OUT" "$OUT"', other)
        self.assertTrue(src.exists())
        self.assertIn("different length", r.stderr)
        src, r = self.gate('remove_source_checked "$SRC" "$OUT" "$OUT"', other, SOURCE_DELETE_DURATION_TOLERANCE="0")
        self.assertFalse(src.exists(), "0 switches the comparison off")

    # ---- other guards -------------------------------------------------------------------------
    def test_a_failed_metadata_rewrite_keeps_the_finished_video(self):
        video = self.lib / "movie.m4v"
        shutil.copy(self.mp4, video)
        r = self.sh('_ffmpeg() { head -c 20000 "$GOOD" > "${@: -1}"; return 1; }; VIDEO_TITLE=x embed_video_meta "$F"; echo "rc=$?"',
                    F=str(video), GOOD=str(self.mp4))
        self.assertIn("rc=0", r.stdout, r.stderr)
        self.assertEqual(video.read_bytes(), self.mp4.read_bytes())
        # ffmpeg "succeeds" but leaves a cut-off file: still refused
        self.sh('_ffmpeg() { head -c 20000 "$GOOD" > "${@: -1}"; return 0; }; VIDEO_TITLE=x embed_video_meta "$F"',
                F=str(video), GOOD=str(self.mp4))
        self.assertEqual(video.read_bytes(), self.mp4.read_bytes())

    def test_a_good_metadata_rewrite_still_replaces_the_video(self):
        video = self.lib / "movie.m4v"
        shutil.copy(self.mp4, video)
        r = self.sh('VIDEO_TITLE="New title" embed_video_meta "$F"; echo "rc=$?"; '
                    'ffprobe -v error -show_entries format_tags=title -of default=nw=1:nk=1 "$F"', F=str(video))
        self.assertIn("New title", r.stdout, r.stderr)

    def test_name_reservation_gives_up_on_a_lock_left_behind(self):
        (self.lib / ".unique_dest.lock").mkdir()
        try:
            r = self.sh(LOAD_ORG + 'x="$(unique_dest "$D/a.jpg")"; echo "rc=$?"', D=str(self.lib),
                        UNIQUE_DEST_LOCK_TIMEOUT="1")
            self.assertIn("rc=1", r.stdout, r.stderr)
            self.assertIn("Cannot reserve", r.stderr)
            self.assertFalse((self.lib / "a.jpg").exists())
        finally:
            (self.lib / ".unique_dest.lock").rmdir()
        r = self.sh(LOAD_ORG + 'unique_dest "$D/a.jpg"', D=str(self.lib))
        self.assertEqual(r.stdout.strip(), str(self.lib / "a.jpg"))

    def test_no_answer_from_the_server_is_retried(self):
        r = self.sh('for c in 000 "" 429 503 404 200; do _http_should_retry "$c"; echo -n "$?"; done')
        self.assertEqual(r.stdout.strip(), "000011")


class RunnerTests(unittest.TestCase):
    def test_other_work_starts_behind_a_long_line_of_videos(self):
        from mediasync.model import Status, Task
        from mediasync.runner import TaskRunner
        stop, photo_done = threading.Event(), threading.Event()
        tasks = [Task(i, "desktop", "video", f"v{i}", f"v{i}") for i in range(1, 601)]
        tasks.append(Task(601, "desktop", "photo", "p", "p"))

        def handler(t):
            if t.kind == "photo":
                photo_done.set()
            elif t.id == 1:
                self.assertTrue(photo_done.wait(20), "the photo never started while a video was running")
            return True

        failed = TaskRunner(Status(), stop, workers=2, video_workers=1).run(tasks, handler)
        self.assertEqual(failed, [])
        self.assertTrue(photo_done.is_set())

    def test_an_exception_in_a_task_is_logged(self):
        from mediasync.model import Status, Task
        from mediasync.runner import TaskRunner
        seen = []
        log = types.SimpleNamespace(error=lambda phase, msg, file="": seen.append((phase, msg, file)))

        def handler(t):
            raise FileNotFoundError("gone")

        failed = TaskRunner(Status(), threading.Event(), workers=1, log=log).run(
            [Task(1, "desktop", "photo", "p", "/x/p.jpg")], handler)
        self.assertEqual(len(failed), 1)
        self.assertEqual(seen, [("desktop", "internal error: FileNotFoundError: gone", "/x/p.jpg")])


class ConfirmTests(unittest.TestCase):
    def test_damaged_desktop_music_and_video_are_reported(self):
        from mediasync.inventory import Inventory
        from mediasync.pipeline import Pipeline
        verdicts = {"A/2000 - B/01.01 - x.flac": (False, "only 5 of 9 samples decode"),
                    "A/2000 - B/01.02 - y.flac": (True, "ok"),
                    "M (2000)/M (2000) [1080p].m4v": (False, "end of the file cannot be decoded"),
                    "N (2001)/N (2001) [1080p].m4v": (False, "unreadable (ffprobe cannot read it)")}
        inv = Inventory()
        inv.desktop = {"MUSIC": {k: (1, 1) for k in verdicts if k.endswith(".flac")},
                       "MOVIES": {k: (1, 1) for k in verdicts if k.endswith(".m4v")}, "TV": {}}
        inv.desktop["MUSIC"]["A/2000 - B/cover.jpg"] = (1, 1)
        fake = types.SimpleNamespace(
            s=types.SimpleNamespace(desktop=lambda lib: Path("/lib") / lib), stop=threading.Event(),
            ctx=types.SimpleNamespace(verifier=types.SimpleNamespace(
                check_many=lambda items, stop=None: {it[0]: verdicts[it[0]] for it in items})))
        fake._output_kind = lambda lib, rel: Pipeline._output_kind(fake, lib, rel)
        got = Pipeline.damaged_desktop(fake, inv)
        # the movie that only fails the end-of-file decode is kept (keep_long_encode), as everywhere else
        self.assertEqual([(lib, rel) for lib, rel, _ in got],
                         [("MOVIES", "N (2001)/N (2001) [1080p].m4v"), ("MUSIC", "A/2000 - B/01.01 - x.flac")])


class SweepPartials(unittest.TestCase):
    def test_stale_unfinished_copies_are_removed_live_ones_and_the_camera_archive_are_not(self):
        from mediasync.guard import Guard
        from mediasync.pipeline import Pipeline
        t = Path(tempfile.mkdtemp())
        try:
            desk, port, cam, uns = t / "r/LIBRARY.DESKTOP", t / "r/LIBRARY.PORTABLE", t / "l/CAMERA", t / "l/UNSORTED"
            for d in (desk / "MUSIC/A/B", port / "MUSIC/A/B", cam / "2026/01/01", uns):
                d.mkdir(parents=True)
            stale = desk / "MUSIC/A/B/.partial-999999999-1.tmp"
            stale2 = port / "MUSIC/A/B/.partial-999999998-3.tmp"
            live = desk / "MUSIC/A/B" / f".partial-{os.getpid()}-1.tmp"
            keep = desk / "MUSIC/A/B/01.01 - a.flac"
            camera = cam / "2026/01/01/.partial-999999999-1.tmp"
            for p in (stale, stale2, live, keep, camera):
                p.write_bytes(b"x")
            fake = types.SimpleNamespace(
                s=types.SimpleNamespace(desktop_root=desk, portable_root=port),
                ctx=types.SimpleNamespace(guard=Guard(camera=cam, unsorted=uns, delete_roots=[desk, port])))
            self.assertEqual(Pipeline.sweep_partials(fake), 2)
            self.assertFalse(stale.exists() or stale2.exists())
            self.assertTrue(live.exists() and keep.exists() and camera.exists())
        finally:
            shutil.rmtree(t, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
