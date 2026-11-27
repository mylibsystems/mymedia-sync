"""Photo library layout (day / month) and the one-time migration between them."""
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from mediasync import config, layout
from mediasync.state import State
from tools import migrate_library_layout as mig


class LayoutTests(unittest.TestCase):
    def test_photo_dir(self):
        self.assertEqual(layout.photo_dir("2007", "12", "17", "day"), "2007-12-17")
        self.assertEqual(layout.photo_dir("2007", "12", "17", "month"), "2007/12")

    def test_normalize(self):
        self.assertEqual(layout.normalize("Month"), "month")
        self.assertEqual(layout.normalize("weekly"), "day")
        self.assertEqual(layout.normalize(None), "day")

    def test_foreign_dirs(self):
        t = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, t)
        (t / "2007-12-17").mkdir()
        self.assertEqual(layout.foreign_dirs(t, "month"), ["2007-12-17"])
        self.assertEqual(layout.foreign_dirs(t, "day"), [])
        (t / "2007").mkdir()
        self.assertEqual(layout.foreign_dirs(t, "day"), ["2007"])


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.t)
        for lib in ("LIBRARY.DESKTOP", "LIBRARY.PORTABLE"):
            (self.t / "router" / lib / "PHOTOS").mkdir(parents=True)

    def load(self, body):
        f = self.t / "settings.toml"
        f.write_text(f'[paths]\nlocal_root = "{self.t}/local"\nrouter_root = "{self.t}/router"\n' + body)
        return config.load(f)

    def test_default_is_day(self):
        s = self.load("")
        self.assertEqual(s.library_photos, "day")
        self.assertEqual(s.engine_env()["LIBRARY_PHOTO_LAYOUT"], "day")

    def test_month_setting(self):
        s = self.load('[layout]\nlibrary_photos = "month"\n')
        self.assertEqual(s.engine_env()["LIBRARY_PHOTO_LAYOUT"], "month")

    def test_refuses_unmigrated_library(self):
        (self.t / "router/LIBRARY.DESKTOP/PHOTOS/2007-12-17").mkdir()
        s = self.load('[layout]\nlibrary_photos = "month"\n')
        self.assertTrue(any("migrate_library_layout" in p for p in config.validate(s)))
        s = self.load("")
        self.assertFalse(any("migrate_library_layout" in p for p in config.validate(s)))


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.t)
        self.d = self.t / "router/LIBRARY.DESKTOP/PHOTOS"
        self.p = self.t / "router/LIBRARY.PORTABLE/PHOTOS"
        files = {"2007-12-17": ["IMG_0087.jpg", "IMG_0001.jpg"],
                 "2007-12-30": ["IMG_0087.jpg", "IMG_0087.m4v", "IMG_0002.jpg"],
                 "2008-01-05": ["P1.m4v"]}
        for root in (self.d, self.p):
            for day, names in files.items():
                (root / day).mkdir(parents=True)
                for n in names:
                    (root / day / n).write_bytes(f"{root.parent.name}/{day}/{n}".encode())
        self.logs = self.t / "local/logs"
        self.logs.mkdir(parents=True)
        st = State(self.logs / "state.db")
        st.set_dates([("2007/12/17/IMG_0087.JPG", 1, 1, "2007", "12", "17", "exif"),
                      ("2007/12/30/IMG_0087.JPG", 1, 1, "2007", "12", "30", "exif"),
                      ("2007/12/30/IMG_0087.MOV", 1, 1, "2007", "12", "30", "exif"),
                      ("2008/01/05/P1.MP4", 1, 1, "2008", "01", "05", "exif")])
        st.set_built([("2008/01/05/P1.MP4", "2008-01-05/P1.m4v")])
        db = sqlite3.connect(self.logs / "state.db")
        for root in (self.d, self.p):
            db.execute("INSERT OR REPLACE INTO verified VALUES(?,?,?,?,?,?)",
                       (f"{root}/2007-12-30/IMG_0087.jpg", 1, 1, 1, "ok", 0))
        db.commit()
        db.close()
        (self.logs / "camera-built.tsv").write_text("2008/01/05/P1.MP4\t2008-01-05/P1.m4v\n")
        self.settings = self.t / "settings.toml"
        self.settings.write_text(f'[paths]\nlocal_root = "{self.t}/local"\nrouter_root = "{self.t}/router"\n')

    def run_tool(self, *args):
        return mig.main(["--settings", str(self.settings), "--no-running-check", *args])

    def test_plan_only_changes_nothing(self):
        before = sorted(str(p) for p in self.t.rglob("*"))
        self.assertEqual(self.run_tool(), 0)
        self.assertEqual(sorted(str(p) for p in self.t.rglob("*")), before)

    def test_apply_moves_both_libraries_and_state(self):
        self.assertEqual(self.run_tool("--apply"), 0)
        for root in (self.d, self.p):
            lib = root.parent.name
            self.assertEqual(sorted(os.listdir(root)), ["2007", "2008"])
            self.assertEqual((root / "2007/12/IMG_0087.jpg").read_bytes(), f"{lib}/2007-12-17/IMG_0087.jpg".encode())
            # the later day's photo AND its Live Photo video get the same suffix
            self.assertEqual((root / "2007/12/IMG_0087_1.jpg").read_bytes(), f"{lib}/2007-12-30/IMG_0087.jpg".encode())
            self.assertEqual((root / "2007/12/IMG_0087_1.m4v").read_bytes(), f"{lib}/2007-12-30/IMG_0087.m4v".encode())
            self.assertTrue((root / "2008/01/P1.m4v").is_file())
            self.assertFalse(any(layout.DAY_DIR.match(n) for n in os.listdir(root)))
        db = sqlite3.connect(self.logs / "state.db")
        built = dict(db.execute("SELECT arch_rel,out_rel FROM built"))
        self.assertEqual(built["2008/01/05/P1.MP4"], "2008/01/P1.m4v")
        self.assertEqual(built["2007/12/30/IMG_0087.JPG"], "2007/12/IMG_0087_1.jpg")
        self.assertEqual(built["2007/12/30/IMG_0087.MOV"], "2007/12/IMG_0087_1.m4v")
        self.assertNotIn("2007/12/17/IMG_0087.JPG", built)          # kept its plain name: found as before
        paths = {p for (p,) in db.execute("SELECT path FROM verified")}
        self.assertIn(f"{self.d}/2007/12/IMG_0087_1.jpg", paths)
        self.assertIn(f"{self.p}/2007/12/IMG_0087_1.jpg", paths)
        self.assertEqual((self.logs / "camera-built.tsv").read_text(), "2008/01/05/P1.MP4\t2008/01/P1.m4v\n")
        self.assertTrue(list(self.logs.glob("library-layout-day-to-month-*.csv")))

    def test_empty_day_folders_removed(self):
        (self.d / "2009-02-03").mkdir()
        self.assertEqual(self.run_tool("--apply"), 0)
        self.assertEqual(layout.foreign_dirs(self.d, "month"), [])

    def test_rerun_is_harmless(self):
        self.run_tool("--apply")
        snapshot = sorted(str(p) for p in self.d.rglob("*"))
        self.assertEqual(self.run_tool("--apply"), 0)
        self.assertEqual(sorted(str(p) for p in self.d.rglob("*")), snapshot)

    def test_interrupted_run_finishes_same_plan(self):
        mapping, clashes = mig.plan([self.d, self.p])
        (self.logs / "library-layout-plan.json").write_text(__import__("json").dumps({"mapping": mapping, "clashes": clashes}))
        (self.d / "2007/12").mkdir(parents=True)                  # desktop half done, portable not
        os.rename(self.d / "2007-12-30/IMG_0087.jpg", self.d / "2007/12/IMG_0087_1.jpg")
        self.assertEqual(self.run_tool("--apply"), 0)
        for root in (self.d, self.p):
            self.assertTrue((root / "2007/12/IMG_0087_1.jpg").is_file())
            self.assertFalse((root / "2007/12/IMG_0087_2.jpg").exists())
        self.assertFalse((self.logs / "library-layout-plan.json").exists())

    def test_never_overwrites(self):
        (self.d / "2007/12").mkdir(parents=True)
        (self.d / "2007/12/IMG_0001.jpg").write_bytes(b"someone else")
        self.assertEqual(self.run_tool("--apply"), 0)
        self.assertEqual((self.d / "2007/12/IMG_0001.jpg").read_bytes(), b"someone else")
        self.assertTrue((self.d / "2007/12/IMG_0001_1.jpg").is_file())


if __name__ == "__main__":
    unittest.main()
