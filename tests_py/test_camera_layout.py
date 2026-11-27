"""Camera archive layout (date / model) and the one-time migration CAMERA/YYYY/MM/DD -> CAMERA/<model>/<EXT>/YYYY/MM."""
import csv
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from mediasync import config, layout, native
from mediasync.state import State
from tools import migrate_camera_layout as mig


class CameraLayoutTests(unittest.TestCase):
    def test_model_folder(self):
        self.assertEqual(layout.model_folder("OLYMPUS IMAGING CORP.", "E-520"), "E-520")
        self.assertEqual(layout.model_folder("Panasonic", ""), "Panasonic")
        self.assertEqual(layout.model_folder(None, "  "), "Unknown")
        self.assertEqual(layout.model_folder("x", " iPhone  6s "), "iPhone 6s")
        self.assertEqual(layout.model_folder("x", "a/b:c"), "a-b-c")

    def test_camera_dir(self):
        self.assertEqual(layout.camera_dir("E-520", "P1.orf", "2007", "12", "17", "model"), "E-520/RAW/2007/12")
        self.assertEqual(layout.camera_dir("E-520", "P1.orf", "2007", "12", "17", "date"), "2007/12/17")
        self.assertEqual(layout.type_folder("noext"), "JPEG")
        for name, want in (("a.RW2", "RAW"), ("a.ORI", "RAW"), ("a.dng", "RAW"), ("a.JPG", "JPEG"), ("a.jpeg", "JPEG"),
                           ("a.HEIC", "JPEG"), ("a.png", "JPEG"), ("a.MOV", "Videos"), ("a.MTS", "Videos")):
            self.assertEqual(layout.type_folder(name), want, name)

    def test_bash_type_folder_matches_python(self):
        import subprocess
        from mediasync import fsutil
        exts = sorted(fsutil.RAW_EXT | fsutil.VIDEO_EXT | fsutil.PHOTO_EXT | {"ori", "xyz"})
        names = [f"a.{e.upper()}" for e in exts] + ["noext"]
        script = ("source <(sed -n '/^CAMERA_RAW_EXT=/,/^CAMERA_VIDEO_EXT=/p;/^camera_type_folder()/,/^}/p' orginize.sh); "
                  'for n in "$@"; do camera_type_folder "$n"; echo; done')
        out = subprocess.run(["bash", "-c", script, "x", *names], capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(out, [layout.type_folder(n) for n in names])

    def test_archive_date_both_layouts(self):
        self.assertEqual(layout.archive_date("2007/12/17/a.jpg"), ("2007", "12", "17"))
        self.assertEqual(layout.archive_date("E-520/ORF/2007/12/a.orf"), ("2007", "12", "01"))
        self.assertIsNone(layout.archive_date("digikam4.db"))

    def test_foreign_dirs(self):
        t = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, t)
        (t / "2007").mkdir()
        (t / ".dtrash").mkdir()
        self.assertEqual(layout.camera_foreign_dirs(t, "model"), ["2007"])
        self.assertEqual(layout.camera_foreign_dirs(t, "date"), [])
        (t / "E-520").mkdir()
        self.assertEqual(layout.camera_foreign_dirs(t, "date"), ["E-520"])

    def test_allocate_renames_only_in_model_layout(self):
        t = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, t)
        (t / "IMG_1.JPG").write_bytes(b"other day")
        src = t / "src.JPG"
        src.write_bytes(b"new photo")
        self.assertEqual(native._allocate(None, str(src), str(t), "IMG_1", ".JPG", 9), (str(t / "IMG_1.JPG"), "collision"))
        self.assertEqual(native._allocate(None, str(src), str(t), "IMG_1", ".JPG", 9, rename=True),
                         (str(t / "IMG_1_1.JPG"), "renamed"))


class CameraMigrationTests(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.t)
        self.local = self.t / "local"
        self.cam = self.local / "CAMERA"
        files = {"2007/12/17/IMG_0087.JPG": ("Canon", "Canon PowerShot A630"),
                 "2007/12/30/IMG_0087.JPG": ("Canon", "Canon PowerShot A630"),
                 "2007/12/30/IMG_0087.CR2": ("Canon", "Canon PowerShot A630"),
                 "2016/03/13/P1.MP4": ("Panasonic", "DMC-FZ1000"),
                 "2016/03/13/scan.jpg": (None, None)}
        cache = []
        for rel, (mk, md) in files.items():
            p = self.cam / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(rel.encode())
            os.utime(p, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
            d = {"SourceFile": f"CAMERA/{rel}"}
            if mk:
                d["Make"], d["Model"] = mk, md
            cache.append(d)
        (self.cam / "2007/.DS_Store").write_bytes(b"mac")
        (self.cam / "digikam4.db").write_bytes(b"db")
        (self.cam / ".dtrash").mkdir()
        self.models = self.t / "models.json"
        self.models.write_text(json.dumps(cache))
        self.logs = self.local / "logs"
        self.logs.mkdir()
        st = State(self.logs / "state.db")
        st.set_dates([("2016/03/13/P1.MP4", 1, 1, "2016", "03", "13", "exif")])
        st.set_built([("2016/03/13/P1.MP4", "2016-03-13/P1.m4v")])
        st.set_rotation([("2016/03/13/P1.MP4", 1, 1)])
        db = sqlite3.connect(self.logs / "state.db")
        db.execute("INSERT INTO durations VALUES(?,?,?,?)", (f"{self.cam}/2016/03/13/P1.MP4", 1, 1, 2.0))
        db.commit()
        db.close()
        (self.logs / "camera-built.tsv").write_text("2016/03/13/P1.MP4\t2016-03-13/P1.m4v\n")
        with open(self.logs / "unrecoverable-originals.csv", "w", newline="") as f:
            csv.writer(f).writerows([["time", "file", "size", "mtime_ns", "reason"],
                                     ["t", "2016/03/13/scan.jpg", "0", "1", "empty"]])
        self.settings = self.t / "settings.toml"
        self.settings.write_text(f'[paths]\nlocal_root = "{self.local}"\nrouter_root = "{self.t}/router"\n')

    def run_tool(self, *args):
        return mig.main(["--settings", str(self.settings), "--no-running-check", "--models", str(self.models), *args])

    def test_plan_only_changes_nothing(self):
        before = sorted(str(p) for p in self.t.rglob("*"))
        self.assertEqual(self.run_tool(), 0)
        self.assertEqual(sorted(str(p) for p in self.t.rglob("*")), before)

    def test_apply(self):
        self.assertEqual(self.run_tool("--apply"), 0)
        c = self.cam
        self.assertEqual((c / "Canon PowerShot A630/JPEG/2007/12/IMG_0087.JPG").read_bytes(), b"2007/12/17/IMG_0087.JPG")
        # the later day's JPG and its RAW get the same suffix
        self.assertEqual((c / "Canon PowerShot A630/JPEG/2007/12/IMG_0087_1.JPG").read_bytes(), b"2007/12/30/IMG_0087.JPG")
        self.assertEqual((c / "Canon PowerShot A630/RAW/2007/12/IMG_0087_1.CR2").read_bytes(), b"2007/12/30/IMG_0087.CR2")
        self.assertTrue((c / "DMC-FZ1000/Videos/2016/03/P1.MP4").is_file())
        self.assertTrue((c / "Unknown/JPEG/2016/03/scan.jpg").is_file())
        self.assertEqual((c / "DMC-FZ1000/Videos/2016/03/P1.MP4").stat().st_mtime_ns, 1_600_000_000_000_000_000)
        self.assertFalse((c / "2007").exists() or (c / "2016").exists())
        self.assertTrue((c / "digikam4.db").is_file() and (c / ".dtrash").is_dir())
        self.assertEqual((self.local / "BACKUPS/camera-leftovers/2007/.DS_Store").read_bytes(), b"mac")
        db = sqlite3.connect(self.logs / "state.db")
        new = "DMC-FZ1000/Videos/2016/03/P1.MP4"
        self.assertEqual([r[0] for r in db.execute("SELECT path FROM dates")], [new])
        self.assertEqual([r[0] for r in db.execute("SELECT path FROM rotation")], [new])
        self.assertEqual(dict(db.execute("SELECT arch_rel,out_rel FROM built")), {new: "2016-03-13/P1.m4v"})
        self.assertEqual([r[0] for r in db.execute("SELECT path FROM durations")], [f"{c}/{new}"])
        self.assertEqual((self.logs / "camera-built.tsv").read_text(), f"{new}\t2016-03-13/P1.m4v\n")
        self.assertIn("Unknown/JPEG/2016/03/scan.jpg", (self.logs / "unrecoverable-originals.csv").read_text())
        s = config.load(self.settings)
        self.assertEqual(layout.camera_foreign_dirs(s.camera, "model"), [])
        self.assertFalse((self.logs / "camera-layout-plan.json").exists())

    def test_rerun_is_harmless(self):
        self.run_tool("--apply")
        snap = sorted(str(p) for p in self.cam.rglob("*"))
        self.assertEqual(self.run_tool("--apply"), 0)
        self.assertEqual(sorted(str(p) for p in self.cam.rglob("*")), snap)

    def test_interrupted_run_finishes_same_plan(self):
        files, _ = mig.scan(self.cam)
        models = mig.read_models(self.cam, list(files), self.models)
        mapping, renamed = mig.plan(self.cam, files, models)
        (self.logs / "camera-layout-plan.json").write_text(json.dumps({"mapping": mapping, "renamed": renamed}))
        dst = self.cam / mapping["2007/12/30/IMG_0087.JPG"]
        dst.parent.mkdir(parents=True)
        os.rename(self.cam / "2007/12/30/IMG_0087.JPG", dst)          # one file moved, then interrupted
        self.assertEqual(self.run_tool("--apply"), 0)
        self.assertTrue((self.cam / "Canon PowerShot A630/RAW/2007/12/IMG_0087_1.CR2").is_file())
        self.assertTrue((self.cam / "Canon PowerShot A630/JPEG/2007/12/IMG_0087_1.JPG").is_file())

    def test_retype_from_extension_folders(self):
        c = self.cam
        old = {"DMC-FZ1000/RW2/2016/03/P2.RW2": b"raw", "DMC-FZ1000/JPG/2016/03/P2.JPG": b"jpg",
               "DMC-FZ1000/JPEG/2016/03/P3.jpeg": b"jpeg", "DMC-FZ1000/MP4/2016/03/P1.MP4": b"vid"}
        shutil.rmtree(c / "2007")
        shutil.rmtree(c / "2016")
        for rel, data in old.items():
            (c / rel).parent.mkdir(parents=True, exist_ok=True)
            (c / rel).write_bytes(data)
        db = sqlite3.connect(self.logs / "state.db")
        db.execute("UPDATE dates SET path='DMC-FZ1000/MP4/2016/03/P1.MP4'")
        db.execute("UPDATE built SET arch_rel='DMC-FZ1000/MP4/2016/03/P1.MP4'")
        db.commit()
        db.close()
        before = sorted(str(p) for p in self.t.rglob("*"))
        self.assertEqual(self.run_tool("--retype"), 0)                       # plan only
        self.assertEqual(sorted(str(p) for p in self.t.rglob("*")), before)
        self.assertEqual(self.run_tool("--retype", "--apply"), 0)
        self.assertEqual((c / "DMC-FZ1000/RAW/2016/03/P2.RW2").read_bytes(), b"raw")
        self.assertEqual((c / "DMC-FZ1000/JPEG/2016/03/P2.JPG").read_bytes(), b"jpg")
        self.assertEqual((c / "DMC-FZ1000/JPEG/2016/03/P3.jpeg").read_bytes(), b"jpeg")
        self.assertEqual((c / "DMC-FZ1000/Videos/2016/03/P1.MP4").read_bytes(), b"vid")
        self.assertEqual(sorted(os.listdir(c / "DMC-FZ1000")), ["JPEG", "RAW", "Videos"])
        db = sqlite3.connect(self.logs / "state.db")
        self.assertEqual([r[0] for r in db.execute("SELECT path FROM dates")], ["DMC-FZ1000/Videos/2016/03/P1.MP4"])
        self.assertEqual([r[0] for r in db.execute("SELECT arch_rel FROM built")], ["DMC-FZ1000/Videos/2016/03/P1.MP4"])

    def test_settings_and_validate(self):
        self.settings.write_text(self.settings.read_text() + '[layout]\ncamera = "model"\n')
        s = config.load(self.settings)
        self.assertEqual(s.engine_env()["CAMERA_LAYOUT"], "model")
        self.assertTrue(any("migrate_camera_layout" in p for p in config.validate(s)))


if __name__ == "__main__":
    unittest.main()
