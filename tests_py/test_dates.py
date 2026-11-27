"""The day a photo / video is filed under: local time for Apple videos, the archive folder for undated files
that are already archived, a date in the file name before the file's modification date."""
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from mediasync import probe

REPO = Path(__file__).resolve().parent.parent
TODAY = time.strftime("%Y:%m:%d")


class FakePool:
    """Answers like exiftool: the embedded-tags request gets `embedded`, the file-date request gets today."""

    def __init__(self, embedded=""):
        self.embedded, self.calls = embedded, []

    def run(self, args):
        self.calls.append(args)
        return TODAY + "\n" if "-FileModifyDate" in args else self.embedded


class CaptureDate(unittest.TestCase):
    def setUp(self):
        self.saved = dict(probe.OPTIONS)

    def tearDown(self):
        probe.OPTIONS.update(self.saved)

    def test_local_creation_date_is_asked_before_the_utc_one(self):
        pool = FakePool("2018:02:09\n2018:02:10\n")
        self.assertEqual(probe.capture_date("/in/IMG_0006.mov", pool)[:3], ("2018", "02", "09"))
        args = pool.calls[0]
        self.assertLess(args.index("-Keys:CreationDate"), args.index("-QuickTime:CreateDate"))
        self.assertLess(args.index("-DateTimeOriginal"), args.index("-Keys:CreationDate"))
        probe.OPTIONS["video_local_time"] = False
        pool = FakePool()
        probe.capture_date("/in/x.mov", pool)
        self.assertNotIn("-Keys:CreationDate", pool.calls[0])

    def test_undated_file_in_the_archive_keeps_its_folder_date(self):
        got = probe.capture_date("/d/CAMERA/2014/05/17/_5177775.jpg", FakePool(), archive_root="/d/CAMERA")
        self.assertEqual(got, ("2014", "05", "17", "archive folder"))
        # not below a day folder of the archive: no such shortcut
        got = probe.capture_date("/d/CAMERA/misc/_5177775.jpg", FakePool(), archive_root="/d/CAMERA")
        self.assertEqual(got[3], "filesystem date")
        # an inbox file is not in the archive
        got = probe.capture_date("/d/UNSORTED/CAMERA/2014/05/17/_5177775.jpg", FakePool(), archive_root="/d/CAMERA")
        self.assertEqual(got[3], "filesystem date")
        probe.OPTIONS["archive_folder_for_undated"] = False
        got = probe.capture_date("/d/CAMERA/2014/05/17/_5177775.jpg", FakePool(), archive_root="/d/CAMERA")
        self.assertEqual(got[3], "filesystem date")

    def test_embedded_date_always_wins(self):
        got = probe.capture_date("/d/CAMERA/2014/05/17/20161021_192143.jpg", FakePool("2015:01:02\n"), archive_root="/d/CAMERA")
        self.assertEqual(got, ("2015", "01", "02", "embedded metadata"))

    def test_date_in_the_name_is_used_before_the_file_date(self):
        for name, want in (("20161021_192143.jpg", ("2016", "10", "21")), ("IMG-20200101-WA0001.jpg", ("2020", "01", "01")),
                           ("2019-05-04 10.11.12.mp4", ("2019", "05", "04"))):
            self.assertEqual(probe.capture_date(f"/in/{name}", FakePool()), (*want, "file name"), name)
        for name in ("P1050288.JPG", "38231120002.jpg", "IMG_7067.JPG", "20161341_000000.jpg", "18991231_1.jpg"):
            self.assertEqual(probe.capture_date(f"/in/{name}", FakePool())[3], "filesystem date", name)
        probe.OPTIONS["name_before_file_date"] = False
        self.assertEqual(probe.capture_date("/in/20161021_192143.jpg", FakePool())[3], "filesystem date")


@unittest.skipUnless(all(shutil.which(t) for t in ("bash", "ffmpeg", "exiftool")), "bash/ffmpeg/exiftool not installed")
class WorkerDate(unittest.TestCase):
    """read_photo_date in metadata.sh gives the same answers on real files."""

    @classmethod
    def setUpClass(cls):
        cls.t = Path(tempfile.mkdtemp(prefix="mediasync_dates_"))
        cls.cam = cls.t / "local/CAMERA"
        (cls.cam / "2014/05/17").mkdir(parents=True)
        (cls.t / "in").mkdir()
        (cls.t / "tmp").mkdir()
        cls.jpg = cls.t / "plain.jpg"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=1:size=64x48:rate=1",
                        "-frames:v", "1", str(cls.jpg)], check=True)
        cls.mov = cls.t / "in" / "IMG_0006.mov"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=1:size=64x48:rate=5",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "use_metadata_tags",
                        "-metadata", "creation_time=2018-02-10T07:47:51Z",
                        "-metadata", "com.apple.quicktime.creationdate=2018-02-09T23:47:51-0800", str(cls.mov)], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.t, ignore_errors=True)

    def date(self, path, **env) -> str:
        e = dict(os.environ, REPO=str(REPO), MEDIA_PATH=str(self.t / "router"), UNSORTED_ROOT=str(self.t / "local/UNSORTED"),
                 MEDIASYNC_DIRS_READY="1", SYNC_AUTOTEE="0", TMPDIR=str(self.t / "tmp"), LOG_DIR=str(self.t / "tmp"),
                 DESKTOP_CAMERA_ROOT=str(self.cam), STAGING_ROOT=str(self.t / "tmp"), F=str(path))
        e.update(env)
        r = subprocess.run(["bash", "-c", 'source "$REPO/convert.sh"; set +e; read_photo_date "$F" 2>/dev/null; '
                                          'echo "$DATE_YEAR:$DATE_MONTH:$DATE_DAY"'], env=e, capture_output=True, text=True)
        return r.stdout.strip().splitlines()[-1]

    def copy(self, rel) -> Path:
        p = self.t / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(self.jpg, p)
        return p

    def test_apple_video_is_filed_under_its_local_day(self):
        self.assertEqual(self.date(self.mov), "2018:02:09")
        self.assertEqual(self.date(self.mov, DATE_VIDEO_LOCAL_TIME="0"), "2018:02:10")

    def test_undated_archive_file_keeps_its_folder_date(self):
        p = self.copy("local/CAMERA/2014/05/17/_5177775.jpg")
        self.assertEqual(self.date(p), "2014:05:17")
        self.assertEqual(self.date(p, DATE_ARCHIVE_FOLDER_FOR_UNDATED="0"), TODAY)

    def test_name_date_before_file_date(self):
        self.assertEqual(self.date(self.copy("in/20161021_192143.jpg")), "2016:10:21")
        self.assertEqual(self.date(self.copy("in/IMG-20200101-WA0001.jpg")), "2020:01:01")
        self.assertEqual(self.date(self.copy("in/P1050288.jpg")), TODAY)
        self.assertEqual(self.date(self.copy("in/20161021_192143.jpg"), DATE_NAME_BEFORE_FILE_DATE="0"), TODAY)


if __name__ == "__main__":
    unittest.main()
