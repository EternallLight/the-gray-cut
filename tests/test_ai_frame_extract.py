import base64
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from graycut.ai_media import inspect_frames
from graycut.cancel import CancelToken, Cancelled
from graycut.models import Asset


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not found; frame extraction needs ffmpeg")
class FrameExtractionTests(unittest.TestCase):
    def test_last_frame_remains_visible_until_the_source_ends(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for color_range in ("tv", "pc"):
                video = root / f"{color_range}.mp4"
                subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                                "testsrc=size=16x16:rate=10:duration=0.2", "-vf",
                                f"scale=out_range={color_range},format=yuv420p", "-color_range", color_range,
                                "-colorspace", "bt709", "-c:v", "libx264", str(video)], check=True)
                stat = video.stat()
                asset = Asset(color_range, str(video), video.name, 0.2, "10/1", "10/1", 10,
                              16, 16, 48000, 2, color_range, has_audio=False,
                              size=stat.st_size, mtime=stat.st_mtime)
                originals = []
                for timestamp in (0, 0.1):
                    image = root / "reference.jpg"
                    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(timestamp), "-i", str(video),
                                    "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2", "-q:v", "3",
                                    str(image)], check=True)
                    originals.append(base64.b64encode(image.read_bytes()).decode())
                first, last = originals
                self.assertNotEqual(first, last)
                for start, end, fps, expected in ((0, 0.2, 10, [first, last]),
                                                   (0.05, 0.151, 10, [last, last]),
                                                   (0.05, 0.2, 10, [last, last]),
                                                   (0.15, 0.151, 1, [last]),
                                                   (0.2, 0.2, 1, [last])):
                    with self.subTest(color_range=color_range, start=start, end=end):
                        result = inspect_frames(asset, start, end, root / f"{color_range}-{start}-{end}", fps=fps)
                        self.assertEqual([item["data"] for item in result["content"] if item["type"] == "image"],
                                         expected)
                        self.assertEqual(len(result["inspected"]), len(expected))
                        self.assertIsNone(result["next_start"])

    def test_extraction_errors_show_the_last_diagnostic_without_the_command(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "broken.mp4"
            video.write_bytes(b"not a video")
            asset = Asset("broken", str(video), video.name, 1, "10/1", "10/1", 10,
                          16, 16, 48000, 2, "broken", has_audio=False)
            with self.assertRaisesRegex(RuntimeError, "^Could not extract frames: Error opening input files:") as raised:
                inspect_frames(asset, 0, 0, directory)
            self.assertNotIn("\n", str(raised.exception))
            self.assertNotIn("-filter_complex", str(raised.exception))
            self.assertIsInstance(raised.exception.__cause__, subprocess.CalledProcessError)
            self.assertEqual(list((Path(directory) / "frames").iterdir()), [])
            token = CancelToken()
            token.cancel()
            with self.assertRaises(Cancelled):
                inspect_frames(asset, 0, 0, directory, token)


if __name__ == "__main__":
    unittest.main()
