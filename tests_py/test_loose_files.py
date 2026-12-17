"""A file put directly into an inbox folder (no folder of its own) is planned, labelled by its name."""
import types
import unittest
from pathlib import Path

from mediasync.pipeline import Pipeline


def plan(unsorted):
    n = iter(range(1, 1000))
    s = types.SimpleNamespace(source_dir=lambda kind: Path("/inbox") / kind)
    me = types.SimpleNamespace(s=s, ctx=types.SimpleNamespace(next_id=lambda: next(n)))
    return Pipeline.plan_combined(me, types.SimpleNamespace(unsorted=unsorted))


ROWS = {"MOVIES": [("Some.Movie.2020.2160p.mkv", 10, 0), ("Folder/In.Folder.2019.mkv", 10, 0), ("notes.txt", 1, 0)],
        "TV": [("Show.S01E02.mkv", 10, 0)],
        "MUSIC": [("stray.flac", 10, 0), ("Artist/Album/01.flac", 10, 0)]}


class LooseFiles(unittest.TestCase):
    def test_a_loose_video_is_planned_and_labelled_by_its_name(self):
        by = {t.src: t for t in plan(ROWS)}
        m = by["/inbox/MOVIES/Some.Movie.2020.2160p.mkv"]
        self.assertEqual((m.meta["top"], m.meta["srcdir"], m.meta["lib"]), ("Some.Movie.2020.2160p", "/inbox/MOVIES/", "MOVIES"))
        self.assertEqual(by["/inbox/TV/Show.S01E02.mkv"].meta["top"], "Show.S01E02")

    def test_a_file_in_a_folder_is_planned_as_before(self):
        t = {t.src: t for t in plan(ROWS)}["/inbox/MOVIES/Folder/In.Folder.2019.mkv"]
        self.assertEqual((t.meta["top"], t.meta["srcdir"]), ("Folder", "/inbox/MOVIES/Folder/"))

    def test_loose_music_is_planned_with_an_empty_label_and_other_files_stay_out(self):
        by = {t.src: t for t in plan(ROWS)}
        self.assertEqual((by["/inbox/MUSIC/stray.flac"].meta["top"], by["/inbox/MUSIC/stray.flac"].meta["srcdir"]), ("", "/inbox/MUSIC/"))
        self.assertNotIn("/inbox/MOVIES/notes.txt", by)
        self.assertEqual(by["/inbox/MUSIC/Artist/Album/01.flac"].meta["top"], "Artist")


if __name__ == "__main__":
    unittest.main()
