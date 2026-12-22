"""Portable profiles: walkman is exactly what config.sh has always used, another profile changes only the
libraries it lists, its copies get their own name, and the workers take every value from the environment."""
import os
import subprocess
import tempfile
import threading
import types
import unittest
from pathlib import Path

from mediasync import config
from mediasync.inventory import Inventory, portable_rel
from mediasync.pipeline import Pipeline

REPO = Path(__file__).resolve().parent.parent


def settings(extra: str = ""):
    d = Path(tempfile.mkdtemp(prefix="mediasync_profiles_"))
    f = d / "settings.toml"
    f.write_text(f'[paths]\nlocal_root = "{d}/local"\nrouter_root = "{d}/router"\n{extra}')
    return config.load(f)


def bash(script: str, env: dict | None = None) -> str:
    e = {k: v for k, v in os.environ.items() if not k.startswith("PORTABLE_VIDEO_")}
    e.update({"MEDIASYNC_DIRS_READY": "1", **(env or {})})
    cmd = f'source "{REPO}/config.sh" >/dev/null 2>&1; source "{REPO}/metadata.sh"; source "{REPO}/convert.sh"; {script}'
    return subprocess.run(["bash", "-c", cmd], env=e, capture_output=True, text=True).stdout


class Walkman(unittest.TestCase):
    def test_default_profile_is_walkman_everywhere(self):
        s = settings()
        self.assertEqual((s.profile_for("MOVIES"), s.profile_for("TV")), ("walkman", "walkman"))
        self.assertEqual(s.portable_label("MOVIES"), "walkman")
        self.assertEqual(config.validate(s)[:0], [])

    def test_walkman_values_are_the_workers_own_defaults(self):
        env = settings().profile_env("MOVIES")
        out = bash("; ".join(f'echo "{k}=${k}"' for k in env))
        got = dict(line.split("=", 1) for line in out.splitlines())
        self.assertEqual(got, env)

    def test_music_and_photos_have_no_profile(self):
        s = settings('[portable]\nprofile = "iphone6s"\n')
        self.assertEqual(s.profile_env("MUSIC"), {})
        self.assertEqual(s.profile_env("PHOTOS"), {})


class Iphone(unittest.TestCase):
    def setUp(self):
        self.s = settings('[portable]\nprofile = "iphone6s"\n')

    def test_covers_movies_only(self):
        self.assertEqual((self.s.profile_for("MOVIES"), self.s.profile_for("TV")), ("iphone6s", "walkman"))
        self.assertEqual((self.s.portable_label("MOVIES"), self.s.portable_label("TV")), ("iphone6", "walkman"))

    def test_values(self):
        e = self.s.profile_env("MOVIES")
        self.assertEqual((e["PORTABLE_VIDEO_PROFILE"], e["PORTABLE_VIDEO_WIDTH"], e["PORTABLE_VIDEO_HEIGHT"]), ("high", "1334", "750"))
        self.assertEqual((e["PORTABLE_VIDEO_PAD"], e["PORTABLE_VIDEO_FULL_RANGE"], e["PORTABLE_VIDEO_SIDECAR_THUMB"]), ("0", "0", "0"))
        self.assertEqual((e["PORTABLE_VIDEO_AUDIO_BITRATE"], e["PORTABLE_VIDEO_AUDIO_CHANNELS"]), ("160k", "2"))

    def test_file_changes_one_value_and_adds_a_library(self):
        s = settings('[portable]\nprofile = "iphone6s"\n[profiles.iphone6s]\nlibraries = ["movies", "tv"]\ncrf = 20\n')
        self.assertEqual(s.profile_for("TV"), "iphone6s")
        self.assertEqual(s.profile_env("TV")["PORTABLE_VIDEO_CRF"], "20")
        self.assertEqual(s.profile_env("TV")["PORTABLE_VIDEO_WIDTH"], "1334")

    def test_unknown_profile_is_refused(self):
        s = settings('[portable]\nprofile = "nokia"\n')
        self.assertTrue(any("nokia" in p for p in config.validate(s)))

    def test_workers_take_the_profile(self):
        out = bash('echo "$PORTABLE_VIDEO_LABEL|$PORTABLE_VIDEO_WIDTH|$PORTABLE_VIDEO_PROFILE"; _portable_scale_filter 1334 750',
                   self.s.profile_env("MOVIES"))
        self.assertEqual(out.splitlines()[0], "iphone6|1334|high")
        self.assertNotIn("pad=", out.splitlines()[1])
        self.assertIn("force_divisible_by=2", out.splitlines()[1])

    def test_walkman_still_letterboxes(self):
        self.assertIn("pad=320:240", bash("_portable_scale_filter 320 240"))


class Names(unittest.TestCase):
    def test_label_in_the_name(self):
        self.assertEqual(portable_rel("MOVIES", "A (2020)/A (2020) [4K].m4v"), "A (2020)/A (2020) [walkman].m4v")
        self.assertEqual(portable_rel("MOVIES", "A (2020)/A (2020) [4K].m4v", "iphone6"), "A (2020)/A (2020) [iphone6].m4v")
        self.assertEqual(portable_rel("MUSIC", "a/b.flac", "iphone6"), "a/b.m4a")


class Plan(unittest.TestCase):
    """The walkman copy of a movie neither counts as the iPhone copy nor is touched; TV stays walkman."""

    def plan(self, s, only=()):
        p = types.SimpleNamespace(s=s, only=set(only), stop=threading.Event(), log=types.SimpleNamespace(warn=lambda *a, **k: None),
                                  ctx=types.SimpleNamespace(verifier=types.SimpleNamespace(
                                      check_many=lambda items, **k: {it[0]: (True, "") for it in items})),
                                  st=None, _output_kind=lambda lib, rel: Pipeline._output_kind(None, lib, rel))
        inv = Inventory()
        inv.desktop = {"MOVIES": {"A (2020)/A (2020) [4K].m4v": (10, 1)}, "TV": {"S/S01E01 - x [1K].m4v": (10, 1)},
                       "MUSIC": {}, "PHOTOS": {}}
        inv.portable = {"MOVIES": {"A (2020)/A (2020) [walkman].m4v": (5, 1)}, "TV": {"S/S01E01 - x [walkman].m4v": (5, 1)},
                        "MUSIC": {}, "PHOTOS": {}}
        return Pipeline.plan_portable(p, inv)

    def test_walkman_run_has_nothing_to_do(self):
        self.assertEqual(self.plan(settings())["todo"], [])

    def test_iphone_run_adds_the_movie_copy_only(self):
        todo = self.plan(settings('[portable]\nprofile = "iphone6s"\n'))["todo"]
        self.assertEqual([(t["lib"], t["prel"]) for t in todo], [("MOVIES", "A (2020)/A (2020) [iphone6].m4v")])

    def test_movies_only_run_leaves_tv_out(self):
        s = settings('[portable]\nprofile = "iphone6s"\n[profiles.iphone6s]\nlibraries = []\n')
        self.assertEqual(sorted(t["lib"] for t in self.plan(s)["todo"]), ["MOVIES", "TV"])
        self.assertEqual([t["lib"] for t in self.plan(s, only={"MOVIES"})["todo"]], ["MOVIES"])


class ResolutionWord(unittest.TestCase):
    def label(self, w, h, by_width="1"):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "ffprobe"
            fake.write_text('#!/bin/sh\ncase "$*" in *stream=width*) echo "$W";; *stream=height*) echo "$H";; esac\n')
            fake.chmod(0o755)
            return bash('probe_video_info /x.mkv >/dev/null 2>&1; echo "$VIDEO_RES_LABEL"',
                        {"PATH": f"{d}:{os.environ['PATH']}", "W": str(w), "H": str(h), "VIDEO_LABEL_BY_WIDTH": by_width}).strip()

    def test_wide_film_goes_by_width(self):
        self.assertEqual(self.label(3840, 1600), "4K")
        self.assertEqual(self.label(1920, 800), "2K")
        self.assertEqual(self.label(3840, 2160), "4K")
        self.assertEqual(self.label(600, 408), "SD")

    def test_switch_off_is_height_alone(self):
        self.assertEqual(self.label(3840, 1600, "0"), "2K")


if __name__ == "__main__":
    unittest.main()
