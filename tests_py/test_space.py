"""Free-space monitoring: figures for the UI, and a full disk stops the run before any work is done."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from mediasync.space import SpaceWatch  # noqa: E402
from mediasync.ui_tui import compose, width  # noqa: E402
from tests_py.test_ui_layout import make_snapshot  # noqa: E402


class SpaceWatchTests(unittest.TestCase):
    def test_reports_free_and_total_and_merges_same_filesystem(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d) / "a", Path(d) / "b"
            a.mkdir()
            b.mkdir()
            w = SpaceWatch([("library", a), ("library", b), ("gone", Path(d) / "missing")], 0)
            disks = w.sample()
            self.assertEqual([x.label for x in disks], ["library"])
            self.assertGreater(disks[0].total, disks[0].free)
            self.assertFalse(disks[0].low)

    def test_low_when_below_minimum(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(SpaceWatch([("x", Path(d))], 1 << 60).sample()[0].low)
            self.assertFalse(SpaceWatch([("x", Path(d))], 0).sample()[0].low)


class DiskRowTests(unittest.TestCase):
    def test_disk_row_is_shown_and_fits_every_size(self):
        snap = make_snapshot("mid")
        snap["disks"] = [("source", 2 << 40, 4 << 40, False), ("library", 0, 4 << 40, True)]
        frame = compose(snap, 30, 100, time.time())
        text = ["".join(t for t, _ in row) for row in frame]
        self.assertTrue(any("library: 0 B free of 4.0 TB" in r for r in text))
        for rows, cols in ((15, 60), (24, 80), (40, 200)):
            for row in compose(snap, rows, cols, time.time()):
                self.assertEqual(sum(width(t) for t, _ in row), cols)


class FullDiskRun(unittest.TestCase):
    def test_run_stops_before_any_work_when_a_disk_is_full(self):
        with tempfile.TemporaryDirectory() as d:
            t = Path(d)
            for sub in ("local", "router/LIBRARY.DESKTOP", "router/LIBRARY.PORTABLE"):
                (t / sub).mkdir(parents=True)
            (t / "settings.toml").write_text(
                f'[paths]\nlocal_root = "{t}/local"\nrouter_root = "{t}/router"\n'
                '[safety]\nmin_free_gb = 100000000\n')
            r = subprocess.run([sys.executable, "-m", "mediasync", "--plain"], cwd=REPO, capture_output=True,
                               text=True, timeout=120, env=dict(os.environ, MEDIASYNC_SETTINGS=str(t / "settings.toml")))
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("Out of disk space", r.stdout)
            self.assertIn("finished: failed", r.stdout)
            self.assertFalse((t / "local" / "UNSORTED").exists())       # nothing was created or copied


if __name__ == "__main__":
    unittest.main()
