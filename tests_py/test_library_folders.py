"""The two library folders are settings ([paths] desktop_folder / portable_folder), and may sit deeper than one level
(library/desktop, library/portable). The old names stay the default."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from mediasync import config

REPO = Path(__file__).resolve().parent.parent
TOOLS = ("ffmpeg", "ffprobe", "exiftool", "convert", "flac")


def write_settings(folder: Path, extra: str = "") -> Path:
    f = folder / "settings.toml"
    f.write_text(f'[paths]\nlocal_root = "{folder}/local"\nrouter_root = "{folder}/router"\n{extra}')
    return f


class Names(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp(prefix="mediasync_names_"))

    def test_the_default_names_are_the_old_ones(self):
        s = config.load(write_settings(self.t))
        self.assertEqual(s.desktop_root, self.t / "router/LIBRARY.DESKTOP")
        self.assertEqual(s.portable_root, self.t / "router/LIBRARY.PORTABLE")
        env = s.engine_env()
        self.assertEqual((env["LIBRARY_DESKTOP_NAME"], env["LIBRARY_PORTABLE_NAME"]), ("LIBRARY.DESKTOP", "LIBRARY.PORTABLE"))

    def test_named_folders_reach_the_app_and_the_workers(self):
        s = config.load(write_settings(self.t, 'desktop_folder = "/library/desktop/"\nportable_folder = "library/portable"\n'))
        self.assertEqual(s.desktop("MUSIC"), self.t / "router/library/desktop/MUSIC")
        self.assertEqual(s.portable("TV"), self.t / "router/library/portable/TV")
        env = s.engine_env()
        self.assertEqual(env["LIBRARY_DESKTOP_NAME"], "library/desktop")
        self.assertEqual(env["DESKTOP_PHOTOS_ROOT"], str(self.t / "router/library/desktop/PHOTOS"))
        self.assertEqual(env["PORTABLE_PHOTOS_ROOT"], str(self.t / "router/library/portable/PHOTOS"))

    def test_an_empty_name_falls_back_to_the_default(self):
        s = config.load(write_settings(self.t, 'desktop_folder = ""\nportable_folder = "/"\n'))
        self.assertEqual((s.desktop_folder, s.portable_folder), ("LIBRARY.DESKTOP", "LIBRARY.PORTABLE"))

    def test_the_workers_swap_one_library_for_the_other(self):
        """The shell workers find the sibling folder in the other library by swapping the configured names."""
        script = ('source ./config.sh >/dev/null 2>&1; d="$MEDIA_PATH/$LIBRARY_DESKTOP_NAME/MOVIES/A (2001)"; '
                  'printf "%s|%s|%s" "${d/$LIBRARY_DESKTOP_NAME/$LIBRARY_PORTABLE_NAME}" "$DESKTOP_TV_ROOT" "$PORTABLE_MUSIC_ROOT"')
        for desk, port in (("library/desktop", "library/portable"), ("LIBRARY.DESKTOP", "LIBRARY.PORTABLE")):
            env = dict(os.environ, MEDIA_PATH="/r", LIBRARY_DESKTOP_NAME=desk, LIBRARY_PORTABLE_NAME=port)
            for k in list(env):
                if k.endswith("_ROOT"):
                    del env[k]
            out = subprocess.run(["bash", "-c", script], cwd=REPO, env=env, capture_output=True, text=True).stdout
            self.assertEqual(out, f"/r/{port}/MOVIES/A (2001)|/r/{desk}/TV|/r/{port}/MUSIC")


class StateFollowsTheFolders(unittest.TestCase):
    """tools/migrate_library_root.py: after the folders move, the remembered paths move with them."""

    def setUp(self):
        import importlib.util
        import sqlite3
        spec = importlib.util.spec_from_file_location("migrate_library_root", REPO / "tools/migrate_library_root.py")
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)
        self.t = Path(tempfile.mkdtemp(prefix="mediasync_root_"))
        for sub in ("local/logs", "router/library/desktop", "router/library/portable"):
            (self.t / sub).mkdir(parents=True)
        self.sf = write_settings(self.t, 'desktop_folder = "library/desktop"\nportable_folder = "library/portable"\n')
        self.state = self.t / "local/logs/state.db"
        db = sqlite3.connect(self.state)
        db.execute("CREATE TABLE verified(path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, ok INTEGER, detail TEXT, ts REAL)")
        db.execute("CREATE TABLE durations(path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, dur REAL)")
        r = self.t / "router"
        db.executemany("INSERT INTO verified VALUES(?,?,?,1,'',0)", [
            (f"{r}/LIBRARY.DESKTOP/MUSIC/A/1.flac", 10, 1), (f"{r}/LIBRARY.PORTABLE/MUSIC/A/1.m4a", 5, 2),
            (f"{r}/LIBRARY.DESKTOPX/keep.flac", 1, 1), ("/elsewhere/LIBRARY.DESKTOP/keep.flac", 1, 1),
            (f"{r}/LIBRARY.DESKTOP/TV/100%_done/e.m4v", 7, 3),
            (f"{r}/LIBRARY.DESKTOP/MOVIES/again.m4v", 1, 1), (f"{r}/library/desktop/MOVIES/again.m4v", 9, 9)])
        db.execute("INSERT INTO durations VALUES(?,?,?,?)", (f"{r}/LIBRARY.PORTABLE/MOVIES/m.m4v", 3, 4, 61.5))
        db.commit()
        db.close()
        self.args = [f"{r}/LIBRARY.DESKTOP", f"{r}/LIBRARY.PORTABLE", "--settings", str(self.sf)]

    def rows(self, table="verified"):
        import sqlite3
        db = sqlite3.connect(self.state)
        try:
            return {str(Path(p).relative_to(self.t)) if p.startswith(str(self.t)) else p: size
                    for p, size in db.execute(f"SELECT path, size FROM {table}")}
        finally:
            db.close()

    def test_the_plan_changes_nothing(self):
        before = self.rows()
        self.assertEqual(self.tool.main(self.args), 0)
        self.assertEqual(self.rows(), before)
        self.assertFalse((self.t / "local/logs/state.db.before-library-root").exists())

    def test_apply_moves_only_the_paths_under_the_two_old_folders(self):
        self.assertEqual(self.tool.main(self.args + ["--apply"]), 0)
        self.assertEqual(self.rows(), {
            "router/library/desktop/MUSIC/A/1.flac": 10, "router/library/portable/MUSIC/A/1.m4a": 5,
            "router/LIBRARY.DESKTOPX/keep.flac": 1, "/elsewhere/LIBRARY.DESKTOP/keep.flac": 1,
            "router/library/desktop/TV/100%_done/e.m4v": 7,
            "router/library/desktop/MOVIES/again.m4v": 9})          # verified again after the move: the new row wins
        self.assertEqual(self.rows("durations"), {"router/library/portable/MOVIES/m.m4v": 3})
        self.assertTrue((self.t / "local/logs/state.db.before-library-root").is_file())
        self.assertEqual(self.tool.main(self.args + ["--apply"]), 0)       # again: nothing left, nothing broken
        self.assertEqual(len(self.rows()), 6)

    def test_apply_refuses_when_the_new_folder_is_not_there(self):
        (self.t / "router/library/portable").rmdir()
        before = self.rows()
        self.assertEqual(self.tool.main(self.args + ["--apply"]), 1)
        self.assertEqual(self.rows(), before)


@unittest.skipUnless(all(subprocess.run(["which", t], capture_output=True).returncode == 0 for t in TOOLS),
                     "media tools not installed")
class WholeRunIntoNamedFolders(unittest.TestCase):
    def test_a_run_builds_both_libraries_in_the_named_folders_only(self):
        t = Path(tempfile.mkdtemp(prefix="mediasync_named_"))
        subprocess.run([str(REPO / "tests_py/make_fixture.sh"), str(t)], check=True, capture_output=True)
        router = t / "router"
        (router / "library").mkdir()
        (router / "LIBRARY.DESKTOP").rename(router / "library/desktop")
        (router / "LIBRARY.PORTABLE").rename(router / "library/portable")
        sf = t / "settings.toml"
        sf.write_text(sf.read_text().replace(
            "[ingest]", 'desktop_folder = "library/desktop"\nportable_folder = "library/portable"\n[ingest]', 1))
        r = subprocess.run([sys.executable, "-m", "mediasync", "--plain"], cwd=REPO,
                           env=dict(os.environ, MEDIASYNC_SETTINGS=str(sf)), capture_output=True, text=True, timeout=900)
        self.assertIn("EVERYTHING CONFIRMED COMPLETE", r.stdout, r.stdout[-1500:])
        d, p = router / "library/desktop", router / "library/portable"
        for rel in ("PHOTOS/2026-10-20/IMG_6337.jpg", "PHOTOS/2026-10-20/IMG_6337.m4v", "PHOTOS/2026-10-22/V_new.m4v",
                    "PHOTOS/2025-07-04/P_1.jpg", "MUSIC/Artist/2020 - Album/01.01 - Song One.flac"):
            self.assertTrue((d / rel).is_file(), f"desktop missing {rel}")
        for rel in ("PHOTOS/2026-10-20/IMG_6337.jpg", "PHOTOS/2026-10-20/IMG_6337.m4v", "PHOTOS/2026-10-22/V_new.m4v",
                    "MUSIC/Artist/2020 - Album/01.01 - Song One.m4a"):
            self.assertTrue((p / rel).is_file(), f"portable missing {rel}")
        self.assertFalse((router / "LIBRARY.DESKTOP").exists())
        self.assertFalse((router / "LIBRARY.PORTABLE").exists())
        self.assertFalse(list(router.rglob(".media-sync-staging-*")))


if __name__ == "__main__":
    unittest.main()
