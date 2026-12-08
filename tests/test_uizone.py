"""Reserved bottom UI-zone detection and stream-edge hints (schema 1.2)."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from shortform_review import ReviewOptions, review
from shortform_review import media
from shortform_review.rules import media_edge


def stats(*frames):
    lines = []
    for number, (time, low, high) in enumerate(frames):
        lines += [f"frame:{number} pts:{number} pts_time:{time}",
                  f"lavfi.signalstats.YMIN={low}", f"lavfi.signalstats.YMAX={high}"]
    return "\n".join(lines)


class UIZoneParserTests(unittest.TestCase):
    def test_detail_frames_become_intervals_until_next_frame(self):
        output = stats((0, 16, 18), (.5, 16, 200), (1, 16, 210), (1.5, 16, 17), (2, 16, 17))
        self.assertEqual(media.parse_ui_zone(output, 2.5, .5, 32), [(.5, 1.5)])

    def test_detail_at_last_frame_extends_to_decoded_eof(self):
        output = stats((0, 16, 17), (1, 20, 180))
        self.assertEqual(media.parse_ui_zone(output, 2.0, .5, 32), [(1, 2.0)])

    def test_short_flash_below_minimum_is_ignored_and_range_threshold_applies(self):
        output = stats((0, 16, 200), (.1, 16, 17), (.2, 16, 47), (.3, 16, 48), (.4, 16, 17))
        self.assertEqual(media.parse_ui_zone(output, .5, .05, 32), [(0, .1), (.3, .4)])
        self.assertEqual(media.parse_ui_zone(output, .5, .5, 32), [])

    def test_partial_records_and_frame_count_mismatch_fail_closed(self):
        partial = stats((0, 16, 17)) + "\nframe:1 pts:1 pts_time:0.5\nlavfi.signalstats.YMIN=16"
        with self.assertRaises(media.MediaError):
            media.parse_ui_zone(partial, 1, .5, 32)
        with self.assertRaises(media.MediaError):
            media.parse_ui_zone(stats((0, 16, 17)), 1, .5, 32, expected_frames=2)
        self.assertEqual(media.parse_ui_zone(stats((0, 16, 17), (.5, 16, 17)), 1, .5, 32, expected_frames=2), [])

    def test_equal_timestamps_use_the_last_frame_shown(self):
        output = stats((0, 16, 200), (.1, 16, 17), (.1, 16, 200), (1, 16, 17))
        self.assertEqual(media.parse_ui_zone(output, 1.5, .05, 32), [(0, 1)])
        # A zero-duration low frame must not split a 0.6 s high interval below the 0.5 s minimum.
        output = stats((0, 16, 200), (.3, 16, 17), (.3, 16, 200), (.6, 16, 17))
        self.assertEqual(media.parse_ui_zone(output, .9, .5, 32, expected_frames=4), [(0, .6)])

    def test_band_option_keeps_full_precision(self):
        argv = []
        def fake_run(command, timeout):
            argv.extend(command)
            raise media.MediaError("stop")
        info = media.MediaInfo("mp4", 1, 1, None, 0, None, "stream", None)
        from unittest.mock import patch
        with patch.object(media, "_tool", return_value="ffmpeg"), patch.object(media, "_run", side_effect=fake_run):
            with self.assertRaises(media.MediaError):
                media.detect(Path("/synthetic/a.mp4"), "uizone", info, ReviewOptions(detect=("uizone",), ui_zone_top=.9999999), {"ffmpeg": "t"})
        self.assertIn("trunc(ih*0.9999999)", argv[argv.index("-vf") + 1])

    def test_missing_statistics_fail_closed(self):
        with self.assertRaises(media.MediaError):
            media.parse_ui_zone("", 1, .5, 32)
        with self.assertRaises(media.MediaError):
            media.parse_ui_zone("lavfi.signalstats.YMAX=200", 1, .5, 32)


class OptionsAndEdgeTests(unittest.TestCase):
    def test_ui_zone_options_are_validated_and_recorded(self):
        for bad in ({"ui_zone_top": .4}, {"ui_zone_top": 1}, {"ui_zone_min_range": 0}, {"min_ui_zone_duration": 0}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ReviewOptions(**bad)
        options = ReviewOptions(detect=("uizone", "black"))
        self.assertEqual(options.detect, ("black", "uizone"))
        self.assertEqual(options.to_dict()["ui_zone_top"], .8)

    def test_media_edge(self):
        self.assertEqual(media_edge(61.82, 62.366, 62.366), "end")
        self.assertEqual(media_edge(0, 1, 10), "start")
        self.assertEqual(media_edge(0.01, 9.99, 10), "whole")
        self.assertIsNone(media_edge(3, 4, 10))
        self.assertIsNone(media_edge(3, 4, None))


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and ffprobe are required")
class UIZoneIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        # 108x192 portrait, black frame. A grey "panel" stays above the band the
        # whole time; a white "evidence line" sits inside the bottom 20% from 1 s to 2 s.
        # The tone stops at 2.5 s, leaving a 0.5 s tail of silence.
        cls.video = cls.root / "layout.mp4"
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error",
            "-f", "lavfi", "-i", "color=c=black:s=108x192:r=10:d=3",
            "-f", "lavfi", "-i", "sine=frequency=500:duration=2.5",
            "-vf", "drawbox=x=0:y=40:w=108:h=100:c=gray:t=fill,"
                   "drawbox=x=8:y=160:w=80:h=8:c=white:t=fill:enable='between(t,1,1.95)'",
            "-af", "apad=whole_dur=3", "-t", "3",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(cls.video),
        ], check=True, capture_output=True, timeout=30)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_detail_in_reserved_band_is_a_candidate_and_tail_silence_is_marked(self):
        report = review(self.video, options=ReviewOptions(detect=("silence", "uizone")))
        self.assertEqual(next(c.status for c in report.checks if c.name == "uizone"), "executed", report.to_dict())
        zone = [f for f in report.findings if f.rule == "media.ui_zone"]
        self.assertEqual(len(zone), 1, report.to_dict())
        self.assertAlmostEqual(zone[0].start_seconds, 1, delta=.11)
        self.assertAlmostEqual(zone[0].end_seconds, 2, delta=.11)
        self.assertIsNone(zone[0].media_edge)
        silence = [f for f in report.findings if f.rule == "media.silence"]
        self.assertEqual(len(silence), 1, report.to_dict())
        self.assertEqual(silence[0].media_edge, "end")

    def test_ten_bit_and_odd_height_use_eight_bit_rows(self):
        cases = {
            # Spread 17 in 8-bit: must stay below 32 even when stored as 10-bit.
            "ten-bit.mkv": (["-f", "lavfi", "-i", "color=c=0x101010:s=64x128:r=10:d=1",
                             "-vf", "drawbox=x=0:y=110:w=64:h=18:c=0x212121:t=fill",
                             "-c:v", "ffv1", "-pix_fmt", "yuv420p10le"], "clean"),
            # Only the last row of an odd-height 4:2:0 frame is bright. geq, not
            # drawbox: FFmpeg 6.1 drawbox leaves that last row unpainted.
            "odd.mkv": (["-f", "lavfi", "-i", "color=c=black:s=100x101:r=10:d=1",
                         "-vf", "format=yuv420p,geq=lum='if(eq(Y,H-1),235,16)':cb=128:cr=128",
                         "-c:v", "ffv1", "-pix_fmt", "yuv420p"], "needs_review"),
        }
        for name, (args, state) in cases.items():
            path = self.root / name
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *args, str(path)], check=True, capture_output=True, timeout=30)
            with self.subTest(name=name):
                report = review(path, options=ReviewOptions(detect=("uizone",)))
                self.assertEqual(report.state, state, report.to_dict())

    def test_band_below_detail_is_clean(self):
        report = review(self.video, options=ReviewOptions(detect=("uizone",), ui_zone_top=.9))
        self.assertEqual(report.state, "clean", report.to_dict())

    def test_uizone_not_requested_is_skipped(self):
        report = review(self.video, options=ReviewOptions(detect=("black",)))
        self.assertEqual(next(c.status for c in report.checks if c.name == "uizone"), "skipped")


if __name__ == "__main__":
    unittest.main()
