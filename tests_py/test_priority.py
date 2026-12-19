"""[run] nice / io_idle: read from the settings, applied to the process (children inherit it)."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from mediasync import config

REPO = Path(__file__).resolve().parent.parent


def load(extra: str):
    d = Path(tempfile.mkdtemp(prefix="mediasync_prio_"))
    f = d / "s.toml"
    f.write_text(f'[paths]\nlocal_root = "{d}/l"\nrouter_root = "{d}/r"\n{extra}')
    return config.load(f)


class Priority(unittest.TestCase):
    def test_default_is_normal_priority(self):
        s = load("")
        self.assertEqual((s.run_nice, s.run_io_idle), (0, False))

    def test_settings_are_read_and_clamped(self):
        s = load("[run]\nnice = 40\nio_idle = true\n")
        self.assertEqual((s.run_nice, s.run_io_idle), (19, True))

    def test_applied_to_the_process_and_its_children(self):
        code = ("import os, subprocess, sys; from mediasync.cli import lower_priority; base = os.nice(0); "
                "got = lower_priority(min(19, base + 3), False); "
                "child = int(subprocess.run([sys.executable, '-c', 'import os; print(os.nice(0))'], capture_output=True, text=True).stdout); "
                "print(base, got, child)")
        base, got, child = map(int, subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True).stdout.split())
        self.assertEqual(got, min(19, base + 3))
        self.assertEqual(child, got)

    def test_never_raises_priority(self):
        code = "import os; from mediasync.cli import lower_priority; os.nice(5); print(lower_priority(2, False))"
        out = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True).stdout.strip()
        self.assertGreaterEqual(int(out), 5)


if __name__ == "__main__":
    unittest.main()
