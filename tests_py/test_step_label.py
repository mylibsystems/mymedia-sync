"""The NOW panel names what ffmpeg is doing: a check or a remux is not shown as an encode."""
import unittest

from mediasync.engine import step_for


class StepFor(unittest.TestCase):
    def test_null_output_is_a_check(self):
        self.assertEqual(step_for("ffmpeg", ["ffmpeg", "-i", "a.m4v", "-c", "copy", "-f", "null", "-"]), "verifying copy")

    def test_stream_copy_is_a_remux(self):
        self.assertEqual(step_for("ffmpeg", ["ffmpeg", "-i", "a.mkv", "-c:v", "copy", "-c:a", "aac", "o.m4v"]), "copying streams")

    def test_real_encode(self):
        self.assertEqual(step_for("ffmpeg", ["ffmpeg", "-i", "a.mkv", "-c:v", "libx264", "o.m4v"]), "encoding")

    def test_other_tools_unchanged(self):
        self.assertEqual(step_for("cp", []), "copying")
        self.assertEqual(step_for("unknown", []), "")


if __name__ == "__main__":
    unittest.main()
