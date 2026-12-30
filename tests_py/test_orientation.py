"""A portrait photo is turned in the library copy and keeps its metadata, also when its EXIF block is larger than
one JPEG segment (64 KB, OM-1 maker notes): ImageMagick cannot read such a block and damages it on rewrite."""
import os
import pathlib
import subprocess
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
TOOLS = ("exiftool", "magick")


def _tag(path, *tags):
    out = subprocess.run(["exiftool", "-m", "-n", "-s3", *tags, str(path)], capture_output=True, text=True).stdout
    return out.strip().splitlines()


@unittest.skipUnless(all(subprocess.run(["which", t], capture_output=True).returncode == 0 for t in TOOLS),
                     "exiftool and ImageMagick are needed")
class TestOrientation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _photo(self, name, orientation, comment):
        f = self.t / name
        subprocess.run(["magick", "-size", "200x100", "plasma:fractal", str(f)], check=True)
        subprocess.run(["exiftool", "-m", "-q", "-n", "-overwrite_original", f"-IFD0:Orientation={orientation}",
                        "-Make=TestCam", "-DateTimeOriginal=2026:10:18 13:20:46", f"-UserComment={comment}", str(f)],
                       check=True)
        return f

    def _env(self):
        """The workers stay inside the test folder: nothing is created on the router or the local disk."""
        t = str(self.t)
        return dict(os.environ, MEDIA_PATH=t + "/router", UNSORTED_ROOT=t + "/local/UNSORTED", MEDIASYNC_DIRS_READY="1",
                    SYNC_AUTOTEE="0", TMPDIR=t, LOG_DIR=t, STAGING_ROOT=t)

    def _orient(self, f):
        return subprocess.run(["bash", "-c", 'source "$0/convert.sh"; set +e; image_auto_orient "$1"', str(REPO), str(f)],
                              capture_output=True, text=True, env=self._env())

    def _check(self, f, size, comment):
        self.assertEqual(_tag(f, "-ImageSize"), [size])
        self.assertEqual(_tag(f, "-IFD0:Orientation"), ["1"])
        self.assertEqual(_tag(f, "-Make", "-DateTimeOriginal"), ["TestCam", "2026:10:18 13:20:46"])
        self.assertEqual(_tag(f, "-UserComment"), [comment])
        self.assertEqual(_tag(f, "-Warning"), [])

    def test_portrait_is_turned(self):
        f = self._photo("a.jpg", 8, "small")
        self.assertEqual(self._orient(f).returncode, 0)
        self._check(f, "100 200", "small")

    def test_large_exif_is_turned_and_kept(self):
        big = "x" * 90000                                  # more than one JPEG segment holds
        f = self._photo("b.jpg", 6, big)
        self.assertEqual(self._orient(f).returncode, 0)
        self._check(f, "100 200", big)

    def test_upright_photo_is_not_rewritten(self):
        big = "y" * 90000
        f = self._photo("c.jpg", 1, big)
        before = f.read_bytes()
        self.assertEqual(self._orient(f).returncode, 0)
        self.assertEqual(f.read_bytes(), before)

    def test_scaling_keeps_no_damaged_metadata(self):
        big = "z" * 90000
        f = self._photo("d.jpg", 1, big)
        out = self.t / "e.jpg"
        r = subprocess.run(["bash", "-c", 'source "$0/convert.sh"; set +e; image_scale_jpeg "$1" "$2" 100 90',
                            str(REPO), str(f), str(out)], capture_output=True, text=True, env=self._env())
        self.assertEqual(r.returncode, 0)
        self.assertEqual(_tag(out, "-ImageSize"), ["100 50"])
        self.assertEqual(_tag(out, "-Warning"), [])


if __name__ == "__main__":
    unittest.main()
