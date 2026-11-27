"""A rotation set in digiKam (XMP tag) is written into the video's track header; nothing else in the archive changes."""
import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
import types
import unittest
from pathlib import Path

from mediasync import rotation
from mediasync.guard import Guard, ProtectedPathError
from mediasync.state import State

HAVE = all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "exiftool"))


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


@unittest.skipUnless(HAVE, "ffmpeg/exiftool not installed")
class RotationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.t = Path(tempfile.mkdtemp(prefix="mediasync_rot_"))
        cls.clip = cls.t / "clip.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=10",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-movflags", "+faststart", str(cls.clip)], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.t, ignore_errors=True)

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(dir=self.t))
        self.cam = self.d / "local/CAMERA"
        self.day = self.cam / "2026/09/27"
        self.day.mkdir(parents=True)
        (self.d / "local/UNSORTED").mkdir()
        self.guard = Guard(camera=self.cam, unsorted=self.d / "local/UNSORTED",
                           delete_roots=[self.d / "router/LIBRARY.DESKTOP", self.d / "router/LIBRARY.PORTABLE"])

    def video(self, name="P1.MP4", orientation=None) -> Path:
        p = self.day / name
        shutil.copy(self.clip, p)
        if orientation is not None:
            subprocess.run(["exiftool", "-q", "-n", "-overwrite_original", f"-XMP-tiff:Orientation={orientation}", str(p)], check=True)
        os.utime(p, (1_600_000_000, 1_600_000_000))
        return p

    def test_scan_and_wanted(self):
        a, b, c = self.video("a.MP4", 8), self.video("b.MP4"), self.video("c.MP4", 1)
        info = rotation.scan([str(a), str(b), str(c)])
        self.assertEqual(info[str(a)], (8, 0))
        self.assertEqual(rotation.wanted(*info[str(a)]), 270)
        self.assertIsNone(rotation.wanted(*info[str(b)]))      # never touched in digiKam
        self.assertIsNone(rotation.wanted(*info[str(c)]))      # "normal" is not an instruction
        self.assertEqual((rotation.wanted(6, 0), rotation.wanted(3, 0), rotation.wanted(6, 90), rotation.wanted(3, 90)),
                         (90, 180, None, 180))
        self.assertTrue(rotation.is_candidate("x/IMG_1.mov") and not rotation.is_candidate("x/00001.MTS"))

    def test_apply_changes_only_the_header(self):
        p = self.video("P1.MP4", 8)
        before, streams, st = sha(p), rotation.streams_hash(p), p.stat()
        backup = self.d / "local/BACKUPS/video-rotation-originals/2026/09/27/P1.MP4"
        ok, detail = rotation.apply(self.guard, p, 270, backup)
        self.assertTrue(ok, detail)
        self.assertEqual(rotation.scan([str(p)])[str(p)], (8, 270))
        self.assertEqual(rotation.streams_hash(p), streams)
        self.assertEqual(p.stat().st_mtime_ns, st.st_mtime_ns)
        self.assertEqual(sha(backup), before)                   # the untouched original is kept
        self.assertEqual([x.name for x in self.day.iterdir()], ["P1.MP4"])   # no temporary file left
        self.assertIsNone(rotation.wanted(*rotation.scan([str(p)])[str(p)]))  # nothing left to do
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream_side_data=rotation",
                            "-of", "default=nw=1:nk=1", str(p)], capture_output=True, text=True)
        self.assertIn(r.stdout.split()[0], ("90", "-270"))      # what players read (counter-clockwise sign)

    def test_guard_allows_only_the_prepared_rewrite(self):
        p = self.video("P1.MP4")
        other = self.day / ".P2.MP4.rot-tmp"
        other.write_bytes(b"x")
        with self.assertRaises(ProtectedPathError):
            self.guard.rewrite_camera_file(other, p)             # prepared for another file
        stray = self.d / "local/UNSORTED/.P1.MP4.rot-tmp"
        stray.write_bytes(b"x")
        with self.assertRaises(ProtectedPathError):
            self.guard.rewrite_camera_file(stray, p)             # not beside the original
        tmp = self.day / ".P9.MP4.rot-tmp"
        tmp.write_bytes(b"x")
        with self.assertRaises(ProtectedPathError):
            self.guard.rewrite_camera_file(tmp, self.day / "P9.MP4")   # never creates a file
        with self.assertRaises(ProtectedPathError):
            self.guard.rewrite_camera_file(self.d / "local/UNSORTED/.x.rot-tmp", self.d / "local/UNSORTED/x")
        self.assertEqual(sha(p), sha(self.clip))

    def test_thumbnails_of_the_file_are_dropped(self):
        cache = self.d / "thumbs"
        p = "/mnt/media local/CAMERA/2026/09/27/P 1.MP4"
        name = hashlib.md5(b"file:///mnt/media%20local/CAMERA/2026/09/27/P%201.MP4").hexdigest() + ".png"
        for sub in ("normal", "large", "fail/gnome-thumbnail-factory"):
            (cache / sub).mkdir(parents=True)
            (cache / sub / name).write_bytes(b"png")
        keep = cache / "normal" / ("0" * 32 + ".png")
        keep.write_bytes(b"png")
        self.assertEqual(rotation.drop_thumbnails(p, cache), 3)
        self.assertTrue(keep.exists())

    def test_the_sync_step_rotates_and_drops_the_library_copies(self):
        from mediasync.pipeline import Pipeline
        from mediasync import fsutil
        p, plain = self.video("P1.MP4", 8), self.video("P2.MP4")
        desk, port = self.d / "router/LIBRARY.DESKTOP/PHOTOS", self.d / "router/LIBRARY.PORTABLE/PHOTOS"
        outs = []
        for root in (desk, port):
            for n in ("P1.m4v", "P2.m4v"):
                (root / "2026-09-27").mkdir(parents=True, exist_ok=True)
                (root / "2026-09-27" / n).write_bytes(b"old copy")
                outs.append(root / "2026-09-27" / n)
        logs = self.d / "local/logs"
        logs.mkdir()
        state = State(logs / "state.db")
        events = []
        log = types.SimpleNamespace(info=lambda *a, **k: events.append(("info", a)), warn=lambda *a, **k: events.append(("warn", a)),
                                    error=lambda *a, **k: events.append(("error", a)), record=lambda *a, **k: None)
        s = types.SimpleNamespace(rotation_apply=True, rotation_keep_originals=True, rotation_refresh_thumbnails=False,
                                  library_photos="day", camera=self.cam, local_root=self.d / "local",
                                  desktop=lambda lib: self.d / "router/LIBRARY.DESKTOP" / lib,
                                  portable=lambda lib: self.d / "router/LIBRARY.PORTABLE" / lib)
        fake = types.SimpleNamespace(
            s=s, st=types.SimpleNamespace(message=""), stop=threading.Event(), log=log,
            inv=types.SimpleNamespace(camera=list(fsutil.scan_tree(self.cam))),
            ctx=types.SimpleNamespace(state=state, guard=self.guard, verifier=types.SimpleNamespace(forget=lambda p: None)))
        fake._drop_outputs = lambda rel, built, dates=None: Pipeline._drop_outputs(fake, rel, built, dates)
        fake._remove_damaged = lambda path, why: Pipeline._remove_damaged(fake, path, why)
        Pipeline.phase_rotate(fake)
        self.assertEqual([e for e in events if e[0] == "error"], [])
        self.assertEqual(rotation.scan([str(p)])[str(p)][1], 270)
        self.assertEqual(sha(plain), sha(self.clip))                         # a video without the tag is not touched
        self.assertEqual([o.exists() for o in outs], [False, True, False, True])
        self.assertTrue((self.d / "local/BACKUPS/video-rotation-originals/2026/09/27/P1.MP4").is_file())
        self.assertEqual(set(state.load_rotation()), {"2026/09/27/P1.MP4", "2026/09/27/P2.MP4"})
        # second run: nothing to look at, nothing changes
        before = sha(p)
        fake.inv.camera = list(fsutil.scan_tree(self.cam))
        Pipeline.phase_rotate(fake)
        self.assertEqual(sha(p), before)
        s.rotation_apply = False
        state.close()


if __name__ == "__main__":
    unittest.main()
