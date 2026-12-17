"""A library video built but never tagged is recognised, and the switch reaches the workers."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from mediasync import config

REPO = Path(__file__).resolve().parent.parent


def _run(script: str, title: str, probe_out: str) -> int:
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "a.m4v"; f.write_bytes(b"x")
        fake = Path(d) / "ffprobe"; fake.write_text("#!/bin/sh\nprintf '%s' \"$PROBE_OUT\"\n"); fake.chmod(0o755)
        env = dict(os.environ, PATH=f"{d}:{os.environ['PATH']}", PROBE_OUT=probe_out, VIDEO_TITLE=title, F=str(f),
                   TMDB_API_KEY="", MEDIASYNC_DIRS_READY="1")
        cmd = f'source "{REPO}/config.sh" >/dev/null 2>&1; source "{REPO}/metadata.sh"; VIDEO_TITLE="$T"; {script}'
        return subprocess.run(["bash", "-c", cmd], env=dict(env, T=title), capture_output=True).returncode


class MetaMissing(unittest.TestCase):
    def test_untagged_file_is_missing(self):
        self.assertEqual(_run('video_meta_missing "$F"', "A Movie", ""), 0)

    def test_tagged_file_is_not(self):
        self.assertNotEqual(_run('video_meta_missing "$F"', "A Movie", "A Movie\n"), 0)

    def test_nothing_known_nothing_to_add(self):
        self.assertNotEqual(_run('video_meta_missing "$F"', "", ""), 0)


class Switch(unittest.TestCase):
    def test_default_on_and_exported(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.toml"; p.write_text("")
            self.assertEqual(config.load(p).engine_env()["VIDEO_META_BACKFILL"], "1")
            p.write_text("[video]\nmeta_backfill = false\n")
            self.assertEqual(config.load(p).engine_env()["VIDEO_META_BACKFILL"], "0")


if __name__ == "__main__":
    unittest.main()
