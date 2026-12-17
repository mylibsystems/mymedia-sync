"""Every folder name is a setting: the two libraries ([paths] desktop_folder / portable_folder, which may sit deeper
than one level: library/desktop) and every folder known by a fixed word ([folders]: unsorted, camera, music ...).
The old upper-case names stay the default."""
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

    def test_folder_words_have_names_on_disk(self):
        low = "[folders]\n" + "".join(f'{k} = "{k}"\n' for k in config.DEFAULTS["folders"])
        s = config.load(write_settings(self.t, 'desktop_folder = "library/desktop"\n' + low))
        self.assertEqual(s.unsorted, self.t / "local/unsorted")
        self.assertEqual(s.camera, self.t / "local/camera")
        self.assertEqual(s.source_dir("CAMERA"), self.t / "local/unsorted/camera")
        self.assertEqual(s.source_dir("DOWNLOADS"), self.t / "local/unsorted/downloads")
        self.assertEqual(s.desktop("TV"), self.t / "router/library/desktop/tv")
        self.assertEqual(s.portable("PHOTOS"), self.t / "router/LIBRARY.PORTABLE/photos")
        env = s.engine_env()
        self.assertEqual(env["FOLDER_TV"], "tv")
        self.assertEqual(env["MUSIC_SOURCE"], str(self.t / "local/unsorted/music"))
        self.assertEqual(env["DESKTOP_CAMERA_ROOT"], str(self.t / "local/camera"))

    def test_the_default_folder_words_are_upper_case(self):
        s = config.load(write_settings(self.t))
        self.assertEqual((s.unsorted, s.camera), (self.t / "local/UNSORTED", self.t / "local/CAMERA"))
        self.assertEqual(s.source_dir("MUSIC"), self.t / "local/UNSORTED/MUSIC")
        self.assertEqual(s.engine_env()["FOLDER_PHOTOS"], "PHOTOS")
        self.assertEqual(s.rotation_backup_folder, "BACKUPS/video-rotation-originals")

    def test_two_folder_words_with_one_name_are_refused(self):
        s = config.load(write_settings(self.t, '[folders]\nmusic = "media"\nmovies = "Media"\n'))
        self.assertTrue(any("[folders]" in p for p in config.validate(s)))

    def test_the_workers_know_a_library_folder_by_its_name(self):
        """orginize.sh treats a file by the library folder it goes to (TV, MUSIC, PHOTOS): by the configured name, as
        a whole folder name."""
        script = ('source ./config.sh >/dev/null 2>&1; for MEDIA_ROOT in "$@"; do '
                  'if [[ "${MEDIA_ROOT}/" == *"/${FOLDER_TV}/"* ]]; then printf "tv "; '
                  'elif [[ "${MEDIA_ROOT}/" == *"/${FOLDER_MUSIC}/"* ]]; then printf "music "; '
                  'elif [[ "${MEDIA_ROOT}/" == *"/${FOLDER_PHOTOS}/"* ]]; then printf "photos "; else printf "other "; fi; done')
        env = dict(os.environ, MEDIA_PATH="/r", MEDIASYNC_DIRS_READY="1", FOLDER_TV="tv", FOLDER_MUSIC="music",
                   FOLDER_PHOTOS="photos")
        roots = ["/r/library/desktop/tv", "/r/library/portable/music", "/r/library/desktop/photos", "/r/tvshows/movies"]
        out = subprocess.run(["bash", "-c", script, "x", *roots], cwd=REPO, env=env, capture_output=True, text=True).stdout
        self.assertEqual(out.split(), ["tv", "music", "photos", "other"])
        for line in ('if [[ "${MEDIA_ROOT}/" == *"/${FOLDER_TV}/"* ]]; then', 'if [[ "${MEDIA_ROOT}/" == *"/${FOLDER_MUSIC}/"* ]]; then',
                     'if [[ "${MEDIA_ROOT}/" == *"/${FOLDER_PHOTOS}/"* ]]; then'):
            self.assertIn(line, (REPO / "orginize.sh").read_text())

    def test_an_empty_name_falls_back_to_the_default(self):
        s = config.load(write_settings(self.t, 'desktop_folder = ""\nportable_folder = "/"\n'))
        self.assertEqual((s.desktop_folder, s.portable_folder), ("LIBRARY.DESKTOP", "LIBRARY.PORTABLE"))

    def test_the_workers_swap_one_library_for_the_other(self):
        """The shell workers find the sibling folder in the other library by swapping the configured names."""
        script = ('source ./config.sh >/dev/null 2>&1; d="$MEDIA_PATH/$LIBRARY_DESKTOP_NAME/MOVIES/A (2001)"; '
                  'printf "%s|%s|%s" "${d/$LIBRARY_DESKTOP_NAME/$LIBRARY_PORTABLE_NAME}" "$DESKTOP_TV_ROOT" "$PORTABLE_MUSIC_ROOT"')
        for desk, port in (("library/desktop", "library/portable"), ("LIBRARY.DESKTOP", "LIBRARY.PORTABLE")):
            env = dict(os.environ, MEDIA_PATH="/r", LIBRARY_DESKTOP_NAME=desk, LIBRARY_PORTABLE_NAME=port,
                       MEDIASYNC_DIRS_READY="1")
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
        self.args = [f"{r}/LIBRARY.DESKTOP={r}/library/desktop", f"{r}/LIBRARY.PORTABLE={r}/library/portable",
                     "--settings", str(self.sf)]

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
    def test_a_run_with_every_folder_renamed_uses_only_the_named_folders(self):
        t = Path(tempfile.mkdtemp(prefix="mediasync_named_"))
        subprocess.run([str(REPO / "tests_py/make_fixture.sh"), str(t)], check=True, capture_output=True)
        router = t / "router"
        (router / "library").mkdir()
        (router / "LIBRARY.DESKTOP").rename(router / "library/desktop")
        (router / "LIBRARY.PORTABLE").rename(router / "library/portable")
        for top in (router / "library/desktop", router / "library/portable", router / "UNSORTED", router):
            for sub in list(top.iterdir()):                      # every folder known by a fixed word, lower-case
                if sub.is_dir() and sub.name.isupper():
                    sub.rename(sub.with_name(sub.name.lower()))
        sf = t / "settings.toml"
        low = "[folders]\n" + "".join(f'{k} = "{k}"\n' for k in config.DEFAULTS["folders"])
        sf.write_text(sf.read_text().replace(
            "[ingest]", 'desktop_folder = "library/desktop"\nportable_folder = "library/portable"\n[ingest]', 1)
            + '[imports]\nfolder = "imports"\n' + low)
        r = subprocess.run([sys.executable, "-m", "mediasync", "--plain"], cwd=REPO,
                           env=dict(os.environ, MEDIASYNC_SETTINGS=str(sf)), capture_output=True, text=True, timeout=900)
        self.assertIn("EVERYTHING CONFIRMED COMPLETE", r.stdout, r.stdout[-1500:])
        d, p = router / "library/desktop", router / "library/portable"
        for rel in ("photos/2026-10-20/IMG_6337.jpg", "photos/2026-10-20/IMG_6337.m4v", "photos/2026-10-22/V_new.m4v",
                    "photos/2025-07-04/P_1.jpg", "music/Artist/2020 - Album/01.01 - Song One.flac"):
            self.assertTrue((d / rel).is_file(), f"desktop missing {rel}")
        for rel in ("photos/2026-10-20/IMG_6337.jpg", "photos/2026-10-20/IMG_6337.m4v", "photos/2026-10-22/V_new.m4v",
                    "music/Artist/2020 - Album/01.01 - Song One.m4a"):
            self.assertTrue((p / rel).is_file(), f"portable missing {rel}")
        local = t / "local"
        self.assertTrue((local / "camera/2026/10/22/NEW_1.jpg").is_file())           # archived under the named folders
        self.assertTrue(any((local / "imports").rglob("NEW_1.jpg")))
        self.assertEqual([q.name for q in (local / "unsorted").rglob("*") if q.is_file()], [])
        upper = [str(q.relative_to(t)) for top in (router, router / "library/desktop", router / "library/portable",
                                                   local, local / "unsorted")
                 for q in top.iterdir() if q.is_dir() and q.name.isupper()]
        self.assertEqual(upper, [])                                                  # no upper-case folder came back
        self.assertFalse(list(router.rglob(".media-sync-staging-*")))


if __name__ == "__main__":
    unittest.main()
