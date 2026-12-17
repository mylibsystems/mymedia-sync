"""Curated TV overrides (tv-overrides.conf) and the [video] settings. Temporary folders only, no network:
the workers' own functions are run in bash with http_get replaced by a stub."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from mediasync import config

REPO = Path(__file__).resolve().parent.parent
HAVE = all(shutil.which(t) for t in ("bash", "jq", "awk"))

CONF = """# comment
show|Телепузы|Oddbods|69173
show|Grizzy.and.the.Lemmings.Season.01-04|Grizzy & the Lemmings|74415
show|No Id Show|Plain Show|
show|With Poster|Poster Show|7|/abc.jpg
show|With Url|Url Show||https://example.org/p.jpg
episode|Oddbods|S01E02|1|2|Parental Instincts + Sheriff of Oddsville|2016
episode|Oddbods|Party Monsters|0|1||
"""

STUB = r"""
http_get() {
    echo "$*" >> "$CALLS"
    case "$*" in
        */tv/69173\?*)            echo '{"poster_path":"/p.jpg","genres":[{"name":"Animation"}]}' ;;
        */season/0/episode/1\?*)  echo '{"name":"Party Monsters","air_date":"2018-10-01","overview":"A party."}' ;;
        *) return 1 ;;
    esac
}
"""


@unittest.skipUnless(HAVE, "bash/jq/awk not installed")
class Overrides(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp(prefix="mediasync_tvovr_"))
        self.conf = self.t / "tv-overrides.conf"
        self.conf.write_text(CONF, encoding="utf-8")
        self.addCleanup(shutil.rmtree, self.t, True)

    def sh(self, body, conf=None):
        env = dict(os.environ, REPO=str(REPO), CALLS=str(self.t / "calls"), TMDB_API_KEY="k",
                   TV_OVERRIDES_FILE=str(self.conf if conf is None else conf), LC_ALL="C.UTF-8")
        r = subprocess.run(["bash", "-c", 'source "$REPO/metadata.sh"\n' + STUB + body], env=env,
                           capture_output=True, text=True, timeout=60)
        return r.stdout.strip()

    def test_a_source_folder_is_mapped_to_its_show_and_id(self):
        self.assertEqual(self.sh('tv_override_show "Телепузы" && echo "$TV_OVR_SHOW|$TV_OVR_TMDB_ID"'), "Oddbods|69173")
        self.assertEqual(self.sh('tv_override_show "" "grizzy.and.the.lemmings.season.01-04" && echo "$TV_OVR_SHOW|$TV_OVR_TMDB_ID"'),
                         "Grizzy & the Lemmings|74415")
        self.assertEqual(self.sh('tv_override_show "No Id Show" && echo "$TV_OVR_SHOW|[$TV_OVR_TMDB_ID]"'), "Plain Show|[]")

    def test_a_show_may_name_its_poster(self):
        self.assertEqual(self.sh('tv_override_show "With Poster" && echo "$TV_OVR_TMDB_ID|$TV_OVR_POSTER"'),
                         "7|https://image.tmdb.org/t/p/original/abc.jpg")
        self.assertEqual(self.sh('tv_override_show "With Url" && echo "[$TV_OVR_TMDB_ID]|$TV_OVR_POSTER"'),
                         "[]|https://example.org/p.jpg")
        self.assertEqual(self.sh('tv_override_show "Телепузы" && echo "[$TV_OVR_POSTER]"'), "[]")

    def test_an_unlisted_folder_and_a_missing_file_change_nothing(self):
        self.assertEqual(self.sh('tv_override_show "Friends" || echo "none[$TV_OVR_SHOW]"'), "none[]")
        self.assertEqual(self.sh('tv_override_show "Телепузы" || echo none', conf=self.t / "absent"), "none")
        self.assertEqual(self.sh('tv_override_show "Телепузы" || echo none', conf=""), "none")
        self.assertEqual(self.sh('tv_override_episode "Oddbods" "S01E03" || echo none'), "none")

    def test_an_episode_is_found_by_its_number_or_by_the_file_name(self):
        self.assertEqual(self.sh('tv_override_episode "Oddbods" "S01E02" "x" && echo "$TV_OVR_SEASON|$TV_OVR_EPISODE|$TV_OVR_TITLE|$TV_OVR_YEAR"'),
                         "1|2|Parental Instincts + Sheriff of Oddsville|2016")
        self.assertEqual(self.sh('tv_override_episode "Oddbods" "" "Party Monsters" && echo "$TV_OVR_SEASON|$TV_OVR_EPISODE|[$TV_OVR_TITLE]"'),
                         "0|1|[]")

    def test_a_given_title_takes_poster_and_genre_from_the_show_and_no_episode_text(self):
        out = self.sh('VIDEO_TITLE="Given" VIDEO_YEAR=2016 VIDEO_DESC="" VIDEO_GENRE=""; fetch_video_meta_tv_by_id 69173 1 2; '
                      'echo "$VIDEO_TITLE|$VIDEO_YEAR|[$VIDEO_DESC]|$VIDEO_GENRE|$VIDEO_SEASON|$VIDEO_EPISODE|$VIDEO_POSTER_URL"')
        self.assertEqual(out, "Given|2016|[]|Animation|1|2|https://image.tmdb.org/t/p/original/p.jpg")
        self.assertNotIn("/episode/", (self.t / "calls").read_text())

    def test_without_a_given_title_the_episode_comes_from_the_show_by_number(self):
        out = self.sh('VIDEO_TITLE="" VIDEO_YEAR="" VIDEO_DESC="" VIDEO_GENRE=""; fetch_video_meta_tv_by_id 69173 0 1; '
                      'echo "$VIDEO_TITLE|$VIDEO_YEAR|$VIDEO_DESC|$VIDEO_GENRE"')
        self.assertEqual(out, "Party Monsters|2018|A party.|Animation")
        self.assertNotIn("search/tv", (self.t / "calls").read_text())


class VideoSettings(unittest.TestCase):
    def load(self, text):
        t = Path(tempfile.mkdtemp(prefix="mediasync_vset_"))
        self.addCleanup(shutil.rmtree, t, True)
        (t / "settings.toml").write_text(text, encoding="utf-8")
        return config.load(t / "settings.toml")

    def test_defaults_keep_the_earlier_languages_and_the_repo_file(self):
        env = self.load("").engine_env()
        self.assertEqual(env["DESKTOP_VIDEO_AUDIO_LANGS"], "eng ukr rus")
        self.assertEqual(env["PORTABLE_VIDEO_AUDIO_LANGS"], "eng ukr rus")
        self.assertEqual(env["TV_OVERRIDES_FILE"], str(REPO / "tv-overrides.conf"))

    def test_the_languages_and_the_file_are_settings(self):
        env = self.load('[video]\naudio_langs = " ENG  ukr "\ntv_overrides = ""\n').engine_env()
        self.assertEqual(env["DESKTOP_VIDEO_AUDIO_LANGS"], "eng ukr")
        self.assertEqual(env["PORTABLE_VIDEO_AUDIO_LANGS"], "eng ukr")
        self.assertEqual(env["TV_OVERRIDES_FILE"], "")

    @unittest.skipUnless(shutil.which("bash"), "bash not installed")
    def test_the_workers_take_the_exported_values(self):
        env = dict(os.environ, DESKTOP_VIDEO_AUDIO_LANGS="eng ukr", PORTABLE_VIDEO_AUDIO_LANGS="eng", TV_OVERRIDES_FILE="",
                   MEDIASYNC_DIRS_READY="1")       # without it config.sh makes its default folders on the real share
        r = subprocess.run(["bash", "-c", f'source "{REPO}/config.sh"; echo "$DESKTOP_VIDEO_AUDIO_LANGS|$PORTABLE_VIDEO_AUDIO_LANGS|[$TV_OVERRIDES_FILE]"'],
                           env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.stdout.strip(), "eng ukr|eng|[]")


if __name__ == "__main__":
    unittest.main()
