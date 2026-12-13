"""IMPORTS: the extra copy of every new camera original, one flat folder per sync session."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mediasync import config, fsutil, native  # noqa: E402
from mediasync.guard import ProtectedPathError  # noqa: E402
from mediasync.model import Task  # noqa: E402
from tests_py.test_safety import FakeCtx, w  # noqa: E402

SESSION = "2026-12-30"


class ImportsTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d, True)
        self.ctx = FakeCtx(self.d)
        self.ctx.session_date = SESSION
        self.s = self.ctx.settings
        self.folder = self.s.local_root / "IMPORTS" / SESSION

    def tearDown(self):
        self.ctx.log.close()
        if hasattr(self.ctx, "_pool"):
            self.ctx._pool.close()

    def _photo(self, rel, date, color="red"):
        path = str(self.s.unsorted / "CAMERA" / rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        subprocess.run(["convert", "-size", "64x48", f"xc:{color}", path], check=True)
        subprocess.run(["exiftool", "-q", "-overwrite_original", f"-DateTimeOriginal={date}", path], check=True)
        return path

    def _backup(self, n, src):
        return native.backup_task(self.ctx, Task(n, "backup", "file", os.path.basename(src), src, os.path.getsize(src)))

    def test_settings_default_and_off(self):
        self.assertEqual(self.s.imports, self.s.local_root / "IMPORTS")
        self.s.imports_enabled = False
        self.assertIsNone(self.s.imports)
        self.assertEqual(config.DEFAULTS["imports"], {"enabled": True, "folder": "IMPORTS"})

    def test_new_original_goes_to_the_session_folder_and_to_the_archive(self):
        src = self._photo("100/sub/IMG_1.jpg", "2026:10:20 10:00:00")
        data = open(src, "rb").read()
        self.assertTrue(self._backup(1, src))
        self.assertEqual(os.listdir(self.folder), ["IMG_1.jpg"])            # flat: no subfolders, no temp left
        self.assertEqual(open(self.folder / "IMG_1.jpg", "rb").read(), data)
        self.assertEqual(open(self.s.camera / "2026/10/20/IMG_1.jpg", "rb").read(), data)
        self.assertFalse(os.path.exists(src))
        self.assertIn("IMG_1.jpg", open(self.s.logs / "imports.csv").read())

    def test_same_name_different_file_is_renamed(self):
        a = self._photo("100/IMG_1.jpg", "2026:10:20 10:00:00", "red")
        b = self._photo("101/IMG_1.jpg", "2026:10:21 10:00:00", "blue")
        da, db = open(a, "rb").read(), open(b, "rb").read()
        self.assertTrue(self._backup(1, a))
        self.assertTrue(self._backup(2, b))
        self.assertEqual(sorted(os.listdir(self.folder)), ["IMG_1.jpg", "IMG_1_1.jpg"])
        self.assertEqual(open(self.folder / "IMG_1.jpg", "rb").read(), da)
        self.assertEqual(open(self.folder / "IMG_1_1.jpg", "rb").read(), db)

    def test_already_archived_original_is_not_new(self):
        a = self._photo("100/IMG_1.jpg", "2026:10:20 10:00:00")
        w(self.s.camera / "2026/10/20/IMG_1.jpg", open(a, "rb").read())
        self.assertTrue(self._backup(1, a))
        self.assertFalse(os.path.exists(self.folder / "IMG_1.jpg"))

    def test_same_bytes_are_not_copied_twice_in_a_session(self):
        a = self._photo("100/IMG_1.jpg", "2026:10:20 10:00:00")
        first = native.import_copy(self.ctx, a, os.path.getsize(a))
        self.assertEqual(native.import_copy(self.ctx, a, os.path.getsize(a)), first)
        self.assertEqual(os.listdir(self.folder), ["IMG_1.jpg"])

    def test_off_makes_no_folder(self):
        self.s.imports_enabled = False
        a = self._photo("100/IMG_1.jpg", "2026:10:20 10:00:00")
        self.assertTrue(self._backup(1, a))
        self.assertFalse(os.path.exists(self.s.local_root / "IMPORTS"))
        self.assertTrue(os.path.exists(self.s.camera / "2026/10/20/IMG_1.jpg"))

    def test_failed_copy_leaves_the_original_in_the_inbox(self):
        a = self._photo("100/IMG_1.jpg", "2026:10:20 10:00:00")
        real = fsutil.copy_verified

        def broken(src, tmp, progress=None):
            real(src, tmp, progress)
            raise OSError("disk full")

        fsutil.copy_verified = broken
        self.addCleanup(setattr, fsutil, "copy_verified", real)
        self.assertFalse(self._backup(1, a))
        self.assertTrue(os.path.exists(a))
        self.assertFalse(os.path.exists(self.s.camera / "2026/10/20/IMG_1.jpg"))
        self.assertEqual(os.listdir(self.folder), [])

    def test_imports_is_never_a_source(self):
        w(self.folder / "OLD_1.jpg", b"an earlier import")
        w(self.d / "router/UNSORTED/CAMERA/x.jpg", b"router")
        tasks, _ = native.plan_ingest(self.ctx, self.ctx.stop)
        self.assertEqual([t.src for t in tasks], [str(self.d / "router/UNSORTED/CAMERA/x.jpg")])

        class Inv:
            unsorted = {"CAMERA": list(fsutil.scan_tree(self.s.source_dir("CAMERA")))}
        self.assertEqual(native.plan_backup(self.ctx, Inv), [])
        self.assertEqual(open(self.folder / "OLD_1.jpg", "rb").read(), b"an earlier import")

    def test_guard_never_overwrites_or_deletes_a_copy(self):
        g = self.ctx.guard
        old = w(self.folder / "IMG_1.jpg", b"kept")
        tmp = w(self.folder / ".IMG_1.jpg.partial-1-1", b"new")
        with self.assertRaises(ProtectedPathError):
            g.add_new_file(tmp, old)
        with self.assertRaises(ProtectedPathError):
            g.remove_own_temp(old)
        with self.assertRaises(ProtectedPathError):
            g.remove_file(old)
        self.assertEqual(open(old, "rb").read(), b"kept")
        g.remove_own_temp(tmp)
        self.assertFalse(os.path.exists(tmp))
        cam_tmp = w(self.s.camera / "2026/.a.jpg.partial-1-1", b"x")
        with self.assertRaises(ProtectedPathError):
            g.add_new_file(cam_tmp, self.s.camera / "2026/a.jpg")
        with self.assertRaises(ProtectedPathError):
            g.remove_own_temp(cam_tmp)


if __name__ == "__main__":
    unittest.main()
