"""Any change to a camera original is applied on the next run: its library copies are removed and rebuilt."""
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
from mediasync.pipeline import Pipeline  # noqa: E402
from tests_py.test_safety import FakeCtx, w  # noqa: E402


class Forget:
    def forget(self, path):
        pass


class ChangedTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d, True)
        self.ctx = FakeCtx(self.d)
        self.s = self.ctx.settings
        self.ctx.guard = Guard(camera=self.s.camera, unsorted=self.s.unsorted, protected=[], readonly=[],
                               delete_roots=[self.s.desktop_root, self.s.portable_root])
        self.ctx.verifier = Forget()
        self.s.changed_max_share = 1.0
        self.p = types.SimpleNamespace(s=self.s, ctx=self.ctx, log=self.ctx.log, st=self.ctx.status,
                                       stop=threading.Event(), inv=Inventory())
        self.p._drop_outputs = lambda rel, built, dates=None: Pipeline._drop_outputs(self.p, rel, built, dates)
        self.p._remove_damaged = lambda path, why: Pipeline._remove_damaged(self.p, path, why)
        self.p.inv.camera = []
        self.sizes = {}

    def tearDown(self):
        self.ctx.log.close()

    def original(self, rel, out, size=10, mtime=100):
        w(str(self.s.camera / rel))
        self.sizes[rel] = (size, mtime)
        self.p.inv.camera = [(r, s, m) for r, (s, m) in self.sizes.items()]
        self.ctx.state.set_built([(rel, out)])
        for lib in (self.s.desktop("PHOTOS"), self.s.portable("PHOTOS")):
            w(str(lib / out))

    def touch(self, rel, size, mtime):
        self.sizes[rel] = (size, mtime)
        self.p.inv.camera = [(r, s, m) for r, (s, m) in self.sizes.items()]

    def there(self, out):
        return (os.path.isfile(self.s.desktop("PHOTOS") / out), os.path.isfile(self.s.portable("PHOTOS") / out))

    def run_it(self):
        return Pipeline.rebuild_changed(self.p)

    def test_first_run_only_records(self):
        self.original("OM-1/RAW/2026/09/A.ORF", "2026/09/A.jpg")
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.there("2026/09/A.jpg"), (True, True))
        self.assertEqual(self.ctx.state.load_source(), {"OM-1/RAW/2026/09/A.ORF": (10, 100)})

    def test_changed_original_drops_both_copies_once(self):
        self.original("OM-1/RAW/2026/09/A.ORF", "2026/09/A.jpg")
        self.original("OM-1/MOV/2026/09/B.MOV", "2026/09/B.m4v")
        self.run_it()
        self.touch("OM-1/RAW/2026/09/A.ORF", 12, 200)            # metadata written into the file
        self.touch("OM-1/MOV/2026/09/B.MOV", 10, 300)            # same size, newer
        self.assertEqual(self.run_it(), 2)
        self.assertEqual(self.there("2026/09/A.jpg"), (False, False))
        self.assertEqual(self.there("2026/09/B.m4v"), (False, False))
        self.assertTrue(os.path.isfile(self.s.camera / "OM-1/RAW/2026/09/A.ORF"))
        self.assertNotIn("OM-1/RAW/2026/09/A.ORF", self.ctx.state.load_built())
        self.assertIn("OM-1/RAW/2026/09/A.ORF", (self.s.logs / "rebuilt-changed.csv").read_text())
        for lib in (self.s.desktop("PHOTOS"), self.s.portable("PHOTOS")):
            w(str(lib / "2026/09/A.jpg"))                        # rebuilt
        self.assertEqual(self.run_it(), 0)                       # the next run leaves it
        self.assertEqual(self.there("2026/09/A.jpg"), (True, True))

    def test_unchanged_original_keeps_its_copies(self):
        self.original("OM-1/RAW/2026/09/A.ORF", "2026/09/A.jpg")
        self.original("OM-1/RAW/2026/09/C.ORF", "2026/09/C.jpg")
        self.run_it()
        self.touch("OM-1/RAW/2026/09/A.ORF", 11, 100)
        self.assertEqual(self.run_it(), 1)
        self.assertEqual(self.there("2026/09/C.jpg"), (True, True))

    def test_nothing_is_rebuilt_when_too_many_look_changed(self):
        for n in range(10):
            self.original(f"OM-1/RAW/2026/09/K{n}.ORF", f"2026/09/K{n}.jpg")
        self.run_it()
        for n in range(10):
            self.touch(f"OM-1/RAW/2026/09/K{n}.ORF", 10, 100 + 3600)   # every timestamp shifted
        self.s.changed_max_share = 0.5
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.there("2026/09/K0.jpg"), (True, True))
        self.assertEqual(self.ctx.state.load_source()["OM-1/RAW/2026/09/K0.ORF"], (10, 100))

    def test_video_rotated_by_this_run_is_not_rebuilt_twice(self):
        rel = "OM-1/MOV/2026/09/B.MOV"
        self.original(rel, "2026/09/B.m4v")
        self.run_it()
        self.p._rotated = {rel}                                   # phase_rotate rewrote it and dropped its copies
        self.assertEqual(self.run_it(), 0)
        stt = os.stat(self.s.camera / rel)
        self.assertEqual(self.ctx.state.load_source()[rel], (stt.st_size, stt.st_mtime_ns))

    def test_switch_off(self):
        self.original("OM-1/RAW/2026/09/A.ORF", "2026/09/A.jpg")
        self.run_it()
        self.touch("OM-1/RAW/2026/09/A.ORF", 12, 200)
        self.s.changed_rebuild = False
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.there("2026/09/A.jpg"), (True, True))
        self.s.changed_rebuild = True
        self.assertEqual(self.run_it(), 1)

    def test_copy_that_cannot_be_removed_is_tried_again(self):
        self.original("OM-1/RAW/2026/09/A.ORF", "2026/09/A.jpg")
        self.run_it()
        self.touch("OM-1/RAW/2026/09/A.ORF", 12, 200)
        self.ctx.guard = Guard(camera=self.s.camera, unsorted=self.s.unsorted, protected=[], readonly=[],
                               delete_roots=[])
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.ctx.state.load_source()["OM-1/RAW/2026/09/A.ORF"], (10, 100))


if __name__ == "__main__":
    unittest.main()
