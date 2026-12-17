"""The TUI after a finished run: q quits; a closed terminal (SIGHUP) or SIGTERM quits on its own.

Regression: on 29 Nov 2026 the run finished, the terminal window was closed without q, and the
process spun on the dead terminal for good, holding the run lock (its exiftool servers left as zombies).
"""
import os
import pty
import select
import signal
import sys
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from mediasync.model import Status  # noqa: E402
from mediasync.ui_tui import ui_should_exit  # noqa: E402

# A finished run on screen: the real install_stop_signals + run_tui, nothing else.
CHILD = r"""
import collections, sys, threading
sys.path.insert(0, sys.argv[1])
from mediasync.cli import install_stop_signals
from mediasync.model import Status
from mediasync.ui_tui import run_tui

class Log:
    recent_issues = collections.deque()
    dir = sys.argv[2]

st = Status()
th = threading.Thread(target=lambda: None)
th.start(); th.join()
st.state = "done"
install_stop_signals(st, lambda *a: None)
run_tui(st, Log(), th, threading.Event(), lambda *a: None)
open(sys.argv[3], "w").write("exited")
"""


class ShouldExit(unittest.TestCase):
    def test_only_a_signal_after_the_run_ends_closes_the_screen(self):
        st = Status()
        self.assertFalse(ui_should_exit(st, run_alive=False))      # finished, no signal: wait for q
        st.stop_signal = "SIGHUP"
        self.assertFalse(ui_should_exit(st, run_alive=True))       # workers still finishing: wait for them
        self.assertTrue(ui_should_exit(st, run_alive=False))
        st.stop_signal = "SIGTERM"
        self.assertTrue(ui_should_exit(st, run_alive=False))


class FinishedRunScreen(unittest.TestCase):
    def start(self):
        import tempfile
        self.tmp = tempfile.mkdtemp(prefix="mediasync_tui_")
        self.marker = os.path.join(self.tmp, "exited")
        pid, fd = pty.fork()
        if pid == 0:
            os.environ.update(TERM="xterm-256color", LANG="C.UTF-8", LC_ALL="C.UTF-8")
            os.execv(sys.executable, [sys.executable, "-c", CHILD, str(REPO), self.tmp, self.marker])
        self.pid, self.fd = pid, fd
        self.read_for(3.0)                       # let the screen draw
        return pid, fd

    def read_for(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            r, _, _ = select.select([self.fd], [], [], 0.1)
            if r:
                try:
                    if not os.read(self.fd, 65536):
                        return
                except OSError:
                    return

    def wait_exit(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            done, _ = os.waitpid(self.pid, os.WNOHANG)
            if done:
                return True
            time.sleep(0.1)
        return False

    def tearDown(self):
        try:
            os.kill(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)
        except (ProcessLookupError, ChildProcessError):
            pass
        try:
            os.close(self.fd)
        except OSError:
            pass

    def test_closing_the_terminal_ends_the_process(self):
        self.start()
        os.close(self.fd)                         # the window closes: the kernel hangs up the session
        self.assertTrue(self.wait_exit(10), "TUI kept running after its terminal was closed")
        self.assertTrue(os.path.exists(self.marker), "run_tui did not return normally (cleanup would be skipped)")

    def test_sigterm_ends_the_process(self):
        self.start()
        os.kill(self.pid, signal.SIGTERM)
        self.read_for(1.0)
        self.assertTrue(self.wait_exit(10), "TUI kept running after SIGTERM")
        self.assertTrue(os.path.exists(self.marker))

    def test_without_a_signal_the_result_stays_until_q(self):
        self.start()
        self.assertFalse(self.wait_exit(1.5), "the finished screen closed by itself")
        os.write(self.fd, b"q")
        self.read_for(1.0)
        self.assertTrue(self.wait_exit(10), "q did not close the finished screen")
        self.assertTrue(os.path.exists(self.marker))


if __name__ == "__main__":
    unittest.main()
