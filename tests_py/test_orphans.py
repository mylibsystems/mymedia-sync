"""The photo library holds only what the camera archive holds: a library photo / video whose original is no
longer in the archive is removed from the desktop and the portable library."""
import os
import shutil
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mediasync.guard import Guard  # noqa: E402
from mediasync.inventory import Inventory  # noqa: E402
from mediasync.pipeline import CamItem, Pipeline  # noqa: E402
from tests_py.test_safety import FakeCtx, w  # noqa: E402


class Forget:
    def __init__(self):
        self.paths = []

    def forget(self, path):
        self.paths.append(path)


class OrphanTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d, True)
        self.ctx = FakeCtx(self.d)
        self.s = self.ctx.settings
        self.ctx.guard = Guard(camera=self.s.camera, unsorted=self.s.unsorted, protected=[], readonly=[],
                               delete_roots=[self.s.desktop_root, self.s.portable_root])
        self.ctx.verifier = Forget()
        self.p = types.SimpleNamespace(s=self.s, ctx=self.ctx, log=self.ctx.log, st=self.ctx.status,
                                       stop=threading.Event(), only=None)
        self.p._load_inbox_photos = lambda: Pipeline._load_inbox_photos(self.p)
        self.inv = Inventory()
        self.inv.camera, self.items = [], []
        self.inv.desktop["PHOTOS"], self.inv.portable["PHOTOS"] = {}, {}

    def tearDown(self):
        self.ctx.log.close()

    def original(self, rel, out, dated=True):
        w(str(self.s.camera / rel))
        self.inv.camera.append((rel, 1, 1))
        if dated:
            self.items.append(CamItem(rel, 1, 1, "photo", "2026", "09", "27", out_rel=out, plain_rel=out))

    def output(self, rel):
        for lib, listing in ((self.s.desktop("PHOTOS"), self.inv.desktop["PHOTOS"]),
                             (self.s.portable("PHOTOS"), self.inv.portable["PHOTOS"])):
            w(str(lib / rel))
            listing[rel] = (1, 1)

    def there(self, rel):
        return (os.path.isfile(self.s.desktop("PHOTOS") / rel), os.path.isfile(self.s.portable("PHOTOS") / rel))

    def run_it(self):
        return Pipeline.remove_orphans(self.p, self.inv, self.items)

    def test_copy_without_original_is_removed_from_both_libraries(self):
        self.original("OM-1/RAW/2026/09/_9270001.ORF", "2026/09/_9270001.jpg")
        self.output("2026/09/_9270001.jpg")
        self.output("2026/09/_9270002.jpg")           # its original was deleted in digiKam
        self.output("2026/09/CLIP0001.m4v")           # a video too
        self.s.orphans_max_share = 1.0
        self.assertEqual(self.run_it(), 4)
        self.assertEqual(self.there("2026/09/_9270001.jpg"), (True, True))
        self.assertEqual(self.there("2026/09/_9270002.jpg"), (False, False))
        self.assertEqual(self.there("2026/09/CLIP0001.m4v"), (False, False))
        self.assertNotIn("2026/09/_9270002.jpg", self.inv.desktop["PHOTOS"])
        kept = self.s.local_root / "BACKUPS/library-orphans" / __import__("time").strftime("%Y-%m-%d")
        self.assertTrue((kept / "2026/09/_9270002.jpg").is_file())          # the desktop copy is kept aside
        self.assertTrue((kept / "2026/09/CLIP0001.m4v").is_file())
        log = (self.s.logs / "removed-orphans.csv").read_text()
        self.assertIn("2026/09/_9270002.jpg", log)
        self.assertTrue(os.path.isfile(self.s.camera / "OM-1/RAW/2026/09/_9270001.ORF"))

    def test_photo_from_the_photos_inbox_stays(self):
        self.original("OM-1/RAW/2026/09/_9270001.ORF", "2026/09/_9270001.jpg")
        self.output("2026/09/_9270001.jpg")
        self.output("2026/09/_9270002.jpg")                 # an orphan, there before the run
        self.p.photos_at_start = set(self.inv.desktop["PHOTOS"])
        self.output("2025/07/P_1.jpg")                      # built in this run from UNSORTED/PHOTOS
        self.s.orphans_max_share = 1.0
        self.assertEqual(self.run_it(), 2)
        self.assertEqual(self.there("2025/07/P_1.jpg"), (True, True))
        self.assertEqual(self.there("2026/09/_9270002.jpg"), (False, False))
        del self.p.photos_at_start                          # a later run: remembered from the log
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.there("2025/07/P_1.jpg"), (True, True))

    def test_delete_without_keeping(self):
        self.original("OM-1/RAW/2026/09/_9270001.ORF", "2026/09/_9270001.jpg")
        self.output("2026/09/_9270001.jpg")
        self.output("2026/09/_9270002.jpg")
        self.s.orphans_max_share, self.s.orphans_keep_removed = 1.0, False
        self.assertEqual(self.run_it(), 2)
        self.assertFalse((self.s.local_root / "BACKUPS/library-orphans").exists())

    def test_nothing_is_removed_when_too_much_would_go(self):
        self.original("OM-1/RAW/2026/09/_9270001.ORF", "2026/09/_9270001.jpg")
        self.output("2026/09/_9270001.jpg")
        for n in range(5):
            self.output(f"2026/09/X{n}.jpg")
        self.s.orphans_max_share = 0.5
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.there("2026/09/X0.jpg"), (True, True))

    def test_nothing_is_removed_without_an_archive_listing(self):
        self.output("2026/09/_9270002.jpg")
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.there("2026/09/_9270002.jpg"), (True, True))

    def test_switch_off(self):
        self.original("OM-1/RAW/2026/09/_9270001.ORF", "2026/09/_9270001.jpg")
        for n in range(20):
            self.output(f"2026/09/K{n}.jpg")
        self.output("2026/09/_9270002.jpg")
        self.s.orphans_remove = False
        self.assertEqual(self.run_it(), 0)
        self.s.orphans_remove, self.s.orphans_max_share = True, 1.0
        self.assertEqual(self.run_it(), 42)

    def test_copy_of_an_original_that_could_not_be_dated_is_kept(self):
        self.original("OM-1/RAW/2026/09/_9270001.ORF", "2026/09/_9270001.jpg")
        self.original("OM-1/RAW/2026/09/_9270003.ORF", "", dated=False)
        for n in range(20):
            self.original(f"OM-1/RAW/2026/09/K{n}.ORF", f"2026/09/K{n}.jpg")
            self.output(f"2026/09/K{n}.jpg")
        self.output("2026/09/_9270003.jpg")
        self.output("2026/09/_9270003_1.jpg")
        self.output("2026/09/_9270004.jpg")
        self.assertEqual(self.run_it(), 2)
        self.assertEqual(self.there("2026/09/_9270003.jpg"), (True, True))
        self.assertEqual(self.there("2026/09/_9270003_1.jpg"), (True, True))
        self.assertEqual(self.there("2026/09/_9270004.jpg"), (False, False))


if __name__ == "__main__":
    unittest.main()
