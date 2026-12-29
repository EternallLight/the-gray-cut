import base64
import os
import re
import subprocess
import tempfile
import unittest
import wave
from itertools import product
from pathlib import Path
from unittest import mock

import numpy as np

from broll_fixtures import WORD, text_page
from graycut.ai_media import (assess_boundary, boundary_evidence, fit_highlight, fit_text_box, inspect_frames,
                              region_change)
from graycut.broll_timeline import OverlayClip
from graycut.effect_rules import placed_effects
from graycut.models import Asset, SpokenToken


class MediaEvidenceTests(unittest.TestCase):
    def test_words_vad_and_continuous_energy_prevent_unsafe_cuts(self):
        quiet = np.zeros((400, 2))
        word = SpokenToken(0, "take", 1.9, 2.1, "quiet consonant", 0.9)
        self.assertFalse(assess_boundary(4, [word], [], 2, 0, quiet, 0.01)["safe"])
        self.assertFalse(assess_boundary(4, [], [(1.9, 2.1)], 2, 0, quiet, 0.01)["safe"])
        no_silence = assess_boundary(4, [], [], 2, 0, np.full((400, 2), 0.2), 0.01)
        self.assertFalse(no_silence["safe"])
        self.assertEqual(no_silence["candidate_boundaries"], [])
        self.assertTrue(assess_boundary(4, [], [], 2, 0, quiet, 0.01)["safe"])
        self.assertIsNotNone(assess_boundary(4, [], [], 0, 0, quiet, 0.01)["limitation"])

    def test_original_stereo_energy_and_paged_frames(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rate = 48000
            channel = np.zeros(rate * 4, dtype=np.int16)
            channel[:rate] = (np.sin(np.arange(rate) * 2 * np.pi * 440 / rate) * 9000).astype(np.int16)
            stereo = np.column_stack([channel, -channel])
            wav = root / "opposite.wav"
            with wave.open(str(wav), "wb") as output:
                output.setnchannels(2)
                output.setsampwidth(2)
                output.setframerate(rate)
                output.writeframes(stereo.tobytes())
            asset = Asset("take", str(wav), wav.name, 4, "30/1", "30/1", 30,
                          64, 64, rate, 2, "test")
            measured = boundary_evidence(asset, [], [], 0.5)
            self.assertFalse(measured["safe"])
            self.assertEqual(len(measured["channel_threshold_db"]), 2)
            self.assertTrue(boundary_evidence(asset, [], [], 2)["safe"])
            video = root / "frames.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=10",
                            "-t", "2", "-c:v", "libx264", str(video)], check=True)
            asset.path, asset.duration_s = str(video), 2
            launches = []
            popen = subprocess.Popen

            def page(*args, **kwargs):
                launches.clear()
                with mock.patch("subprocess.Popen", lambda cmd, **kw: launches.append(cmd) or popen(cmd, **kw)):
                    return inspect_frames(asset, *args, root, **kwargs)

            def single(timestamp, crop=None):
                output = root / "single.jpg"
                vf = ([f"crop=iw*{crop[2]}:ih*{crop[3]}:iw*{crop[0]}:ih*{crop[1]}"] if crop else []) + ["scale='min(1280,iw)':-2"]
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(timestamp), "-i", str(video), "-frames:v", "1",
                                "-vf", ",".join(vf), "-q:v", "3", str(output)], check=True)
                return base64.b64encode(output.read_bytes()).decode()

            def images(result):
                return [item["data"] for item in result["content"] if item["type"] == "image"]

            first = page(0, 2, fps=10)
            self.assertEqual(len(launches), 1)
            self.assertEqual([item["time"] for item in first["inspected"]], [index / 10 for index in range(12)])
            self.assertAlmostEqual(first["next_start"], 1.2)
            self.assertEqual(images(first)[0], single(0))
            self.assertEqual(images(first)[7], single(0.7))
            self.assertEqual(len(set(images(first))), 12)
            self.assertEqual(page(0, 2, fps=10)["content"], first["content"])
            self.assertEqual(launches, [])
            second = page(first["next_start"], 2, fps=10)
            self.assertEqual(len(launches), 1)
            self.assertEqual(len(second["inspected"]), 8)
            self.assertIsNone(second["next_start"])
            self.assertEqual(images(second)[-1], single(1.9))
            seen = {item["time"]: data for result in (first, second)
                    for item, data in zip(result["inspected"], images(result))}
            overlap = page(0.5, 2, fps=4)
            fresh = [item["time"] for item in overlap["inspected"] if item["time"] not in seen]
            self.assertTrue(0 < len(fresh) < len(overlap["inspected"]))
            self.assertEqual(len(launches), 1)
            self.assertEqual(launches[0].count("-map"), len(fresh))
            self.assertEqual(images(overlap), [seen.get(item["time"]) or single(item["time"]) for item in overlap["inspected"]])
            cropped = page(0.35, 2, fps=1, crop=[0.25, 0, 0.5, 1])
            self.assertEqual(images(cropped), [single(0.35, [0.25, 0, 0.5, 1]), single(1.35, [0.25, 0, 0.5, 1])])

    def test_uncropped_frame_width_is_per_caller_and_crops_keep_detail(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "wide.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=10",
                            "-t", "1", "-c:v", "libx264", str(video)], check=True)
            asset = Asset("screen", str(video), video.name, 1, "10/1", "10/1", 10, 1920, 1080, 48000, 2, "wide")

            def frame(crop=None, **kwargs):
                image = inspect_frames(asset, 0, 0.5, root, crop=crop, **kwargs)["inspected"][0]["image_id"]
                return image, int(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width", "-of", "csv=p=0",
                                                  str(root / "frames" / f"{image}.jpg")], capture_output=True, text=True,
                                                 check=True).stdout)

            full_id, full_width = frame()
            small_id, small_width = frame(uncropped_width=512)
            self.assertEqual((full_width, small_width), (1280, 512))
            self.assertNotEqual(full_id, small_id)
            self.assertEqual(frame([0, 0, 0.5, 0.5], uncropped_width=512)[1], 960)
            boxed = inspect_frames(asset, 0.2, 0.2, root, crop=[0, 0, 0.5, 0.5], boxes=[[0.1, 0.1, 0.2, 0.2]])
            plain = inspect_frames(asset, 0.2, 0.2, root, crop=[0, 0, 0.5, 0.5])
            self.assertEqual(len(boxed["inspected"]), 1)
            self.assertNotEqual(boxed["inspected"][0]["image_id"], plain["inspected"][0]["image_id"])
            self.assertNotEqual(boxed["content"][1]["data"], plain["content"][1]["data"])

    def test_sparse_sampling_spreads_frames_and_crop_errors_name_the_format(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "long.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=10",
                            "-t", "240", "-c:v", "libx264", str(video)], check=True)
            asset = Asset("long", str(video), video.name, 240, "10/1", "10/1", 10, 64, 64, 48000, 2, "long")
            spread = inspect_frames(asset, 0, 238, root, fps=0.05)
            self.assertEqual(([f["time"] for f in spread["inspected"]], spread["next_start"]),
                             ([20.0 * index for index in range(12)], None))
            with self.assertRaisesRegex(ValueError, "between 0.05 and 10"):
                inspect_frames(asset, 0, 238, root, fps=0.04)
            for crop in ([0, 0.5, 1, 1], [640, 520, 640, 160], [0.5, 0.5]):
                with self.subTest(crop=crop), self.assertRaisesRegex(ValueError, r"\[x, y, width, height\] as fractions"):
                    inspect_frames(asset, 0, 1, root, crop=crop)
            with self.assertRaisesRegex(ValueError, "positive width and height"):
                inspect_frames(asset, 0, 1, root, crop=[0.2, 0.2, 0, 0.5])

    def test_sparse_samples_skip_decoding_the_frames_between_them(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "sparse.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=10",
                            "-t", "240", "-g", "10", "-c:v", "libx264", str(video)], check=True)
            asset = Asset("sparse", str(video), video.name, 240, "10/1", "10/1", 10, 64, 64, 48000, 2, "sparse")
            popen, reports = subprocess.Popen, []

            def report(cmd, **kwargs):
                reports.append(root / f"report{len(reports)}.log")
                return popen(cmd, env={**os.environ, "FFREPORT": f"file={reports[-1]}:level=40"}, **kwargs)

            def single(timestamp):
                output = root / "single.jpg"
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(timestamp), "-i", str(video), "-frames:v", "1",
                                "-vf", "scale='min(1280,iw)':-2", "-q:v", "3", str(output)], check=True)
                return base64.b64encode(output.read_bytes()).decode()

            with mock.patch("subprocess.Popen", report):
                spread = inspect_frames(asset, 0, 238, root, fps=0.05)
            times = [20.0 * index for index in range(12)]
            self.assertEqual([f["time"] for f in spread["inspected"]], times)
            self.assertEqual([item["data"] for item in spread["content"] if item["type"] == "image"],
                             [single(t) for t in times])
            decoded = sum(int(count) for path in reports
                          for count in re.findall(r"(\d+) frames decoded", path.read_text()))
            self.assertGreater(decoded, 0)
            self.assertLess(decoded, 600)

    def test_run_folders_get_cached_frames_on_drives_without_hard_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "short.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=10",
                            "-t", "1", "-c:v", "libx264", str(video)], check=True)
            asset = Asset("short", str(video), video.name, 1, "10/1", "10/1", 10, 64, 64, 48000, 2, "short",
                          mtime=video.stat().st_mtime, size=video.stat().st_size)
            with mock.patch("os.link", side_effect=OSError(45, "Operation not supported")):
                result = inspect_frames(asset, 0, 0.5, root / "run", fps=4, cache=root / "cache")
            for item in result["inspected"]:
                name = f"{item['image_id']}.jpg"
                self.assertEqual((root / "run" / "frames" / name).read_bytes(), (root / "cache" / "frames" / name).read_bytes())

    def test_frames_of_a_changed_source_stay_out_of_the_shared_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "short.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=10",
                            "-t", "1", "-c:v", "libx264", str(video)], check=True)
            asset = Asset("short", str(video), video.name, 1, "10/1", "10/1", 10, 64, 64, 48000, 2, "short",
                          mtime=video.stat().st_mtime - 60, size=video.stat().st_size)
            result = inspect_frames(asset, 0, 0.5, root / "run", fps=4, cache=root / "cache")
            self.assertEqual(len(result["inspected"]), 2)
            self.assertEqual(list((root / "cache" / "frames").glob("*.jpg")), [])
            self.assertEqual(len(list((root / "run" / "frames").glob("*.jpg"))), 2)

    def test_a_source_swapped_and_restored_during_extraction_cannot_poison_the_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video, other, aside = root / "short.mp4", root / "other.mp4", root / "aside.mp4"
            for path, pattern in ((video, "testsrc2"), (other, "smptebars")):
                subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"{pattern}=s=64x64:r=10",
                                "-t", "1", "-c:v", "libx264", str(path)], check=True)
            asset = Asset("short", str(video), video.name, 1, "10/1", "10/1", 10, 64, 64, 48000, 2, "short",
                          mtime=video.stat().st_mtime, size=video.stat().st_size)
            popen = subprocess.Popen

            def swapped(cmd, **kwargs):
                video.rename(aside)
                other.rename(video)
                try:
                    process = popen(cmd, **kwargs)
                    process.wait()
                finally:
                    video.rename(other)
                    aside.rename(video)
                return process

            with mock.patch("subprocess.Popen", swapped):
                cached = inspect_frames(asset, 0, 0, root / "run", cache=root / "cache")
            fresh = inspect_frames(asset, 0, 0, root / "fresh")
            self.assertEqual(cached["content"], fresh["content"])
            name = f"{cached['inspected'][0]['image_id']}.jpg"
            self.assertEqual((root / "cache" / "frames" / name).read_bytes(), (root / "fresh" / "frames" / name).read_bytes())

    def test_region_change_finds_scrolls_and_ignores_a_passing_pointer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            blocks = np.kron(np.random.default_rng(1).integers(0, 256, (45, 40), dtype=np.uint8), np.ones((16, 16), np.uint8))
            (root / "page.pgm").write_bytes(b"P5\n640 720\n255\n" + blocks.tobytes())

            def clip(name, y, pointer=False):
                subprocess.run(["ffmpeg", "-v", "error", "-loop", "1", "-framerate", "10", "-i", str(root / "page.pgm"),
                                "-f", "lavfi", "-i", "color=white:s=12x20:r=10", "-t", "3", "-filter_complex",
                                f"[0:v]crop=640:360:0:'{y}'[v];[v][1:v]overlay=x='{'t*200' if pointer else -20}':y=150,format=yuv420p", "-c:v", "libx264",
                                str(root / name)], check=True)
                return Asset(name, str(root / name), name, 3, "10/1", "10/1", 10, 640, 360, 48000, 2, name)

            box = [0.25, 0.25, 0.5, 0.5]
            self.assertIsNone(region_change(clip("still.mp4", "0"), box, 0.5, 2.5))
            self.assertIsNone(region_change(clip("pointer.mp4", "0", pointer=True), box, 0, 3))
            self.assertAlmostEqual(region_change(clip("scroll.mp4", "if(gte(t,1.5),80,0)"), box, 0.5, 2.5), 1.5, delta=0.25)

    def drawn(self, fitted):
        (x0, y0, x1, y1), (pad_x, pad_y) = fitted
        return slice(round(y0 - pad_y - 2.5), round(y1 + pad_y + 2.5)), slice(round(x0 - pad_x), round(x1 + pad_x))

    def test_the_box_stays_off_the_lines_above_and_below_on_dark_and_light_pages(self):
        for ink, paper in ((230, 30), (30, 255)):
            page = text_page(ink, paper)
            for lines, loose in product((1, 2, 3), (0, 6, 8, 10, 16, 22, -6)):
                with self.subTest(ink=ink, lines=lines, loose=loose):
                    (x0, y0, x1, y1), text = (*WORD[:3], WORD[3] + 71 * (lines - 1)), page != paper
                    fitted = fit_text_box(page, [x0 - loose, y0 - loose, x1 + loose, y1 + loose], 1)
                    rows, cols = self.drawn(fitted)
                    text[y0:y1] = False
                    self.assertFalse(text[rows, cols].any())
                    old_rows, old_cols = self.drawn((WORD, (40, 20)))
                    self.assertTrue(text[old_rows, old_cols].any())
                    self.assertTrue(rows.start < y0 and rows.stop > y1 and cols.start < x0 and cols.stop > x1)

    def test_a_target_that_starts_inside_a_word_grows_to_the_start_of_that_word(self):
        page, (x0, y0, x1, y1) = text_page(230, 30), WORD
        box, pad = fit_text_box(page, [x0 + 20, y0, x1, y1], 1)
        self.assertEqual((box, pad), ([x0, y0, x1, y1], [20, 7]))
        far, pad = fit_text_box(page, [x0 + 60, y0, x1, y1], 1)
        self.assertEqual((far, pad), ([x0 + 60, y0, x1, y1], [8, 7]))

    def test_a_letter_taller_than_the_rest_of_the_word_is_not_cut(self):
        page, (x0, y0, x1, y1) = text_page(230, 30), WORD
        page[y1 - 12:y1] = 30
        page[y0:y1, x0:x0 + 7] = 230
        for loose in (0, 3, 6, 8):
            with self.subTest(loose=loose):
                self.assertEqual(fit_text_box(page, [x0 + 8, y0, x1, y1 - loose], 1)[0], [x0, y0, x1, y1])

    def test_dots_and_underscores_stay_with_their_own_line(self):
        page, (x0, y0, x1, y1) = text_page(230, 30), WORD
        for top in range(80, 600, 71):
            for blank in (slice(top, top + 12), slice(top + 45, top + 57)):
                page[blank] = 30
            page[top:top + 7, 344:352] = page[top + 51:top + 57, 304:400] = 230
        for low, high in product((-16, -8, 0, 4, 8, 11), (-11, -8, -3, 0, 8, 16)):
            with self.subTest(low=low, high=high):
                self.assertEqual(fit_text_box(page, [x0, y0 + low, x1, y1 + high], 1), ([x0, y0, x1, y1], [20, 7]))
                self.assertEqual(fit_text_box(page[::2, ::2], [152, 147 + low // 2, 234, 175 + high // 2], 2),
                                 ([152, 147, 234, 175], [20, 7]))

    def test_a_small_line_beside_a_big_heading_stays_out_of_the_box(self):
        for scale, top in product((0.75, 1, 1.5, 2), (264, 432)):
            with self.subTest(scale=scale, top=top):
                page = np.full((1200, 1600), 30, np.uint8)
                heading, small = ([round(value / scale) for value in rows] for rows in ((300, 420), (top, top + 24)))
                for left in range(200, 700, 24):
                    page[slice(*heading), left:left + 8] = page[slice(*small), left:left + 8] = 230
                target = [200, heading[0], 688, heading[1]]
                box, pad = fit_text_box(page, target, scale)
                self.assertEqual((box, pad[1]), (target, 6))

    def test_padding_keeps_its_limits_on_the_finished_4k_frame(self):
        page, (x0, y0, x1, y1) = text_page(230, 30), WORD
        alone = np.full_like(page, 30)
        alone[y0:y1, x0:x1] = page[y0:y1, x0:x1]
        self.assertEqual(fit_text_box(alone, [x0, y0, x1, y1], 1), ([x0, y0, x1, y1], [40, 20]))
        tight = text_page(230, 30, pitch=63)
        self.assertEqual(fit_text_box(tight, [x0, y0 - 24, x1, y1 - 24], 1)[1], [20, 4])
        half = page[::2, ::2]
        for value, expected in zip(fit_text_box(half, [x0 // 2, y0 // 2, x1 // 2, y1 // 2], 2)[1], (20, 7)):
            self.assertAlmostEqual(value, expected, delta=1)

    def test_a_panel_border_beside_the_text_does_not_hide_the_gaps(self):
        page, (x0, y0, x1, y1) = text_page(230, 30), WORD
        page[:, x1 + 30:x1 + 33] = 200
        self.assertEqual(fit_text_box(page, [x0, y0, x1, y1], 1)[1][1], 7)

    def test_a_colored_row_behind_the_text_does_not_hide_the_gaps(self):
        (x0, y0, x1, y1), dark, light = WORD, (230, 30, 90), (30, 255, 200)
        for (ink, paper, bar), rows, ends in product((dark, light), ((0,), (-1, 0, 1)),
                                                    ((0, 1600), (x0 - 24, x1 + 24), (x0 - 4, 1600), (x0 - 4, x1 + 4))):
            with self.subTest(bar=bar, rows=rows, ends=ends):
                page = text_page(ink, paper)
                for row in rows:
                    band = page[y0 - 11 + 71 * row:y0 + 60 + 71 * row, slice(*ends)]
                    band[band == paper] = bar
                self.assertEqual(fit_text_box(page, [x0 + 20, y0, x1, y1], 1), ([x0, y0, x1, y1], [20, 7]))

    def test_a_picture_without_gaps_or_without_text_keeps_the_target_and_the_old_padding(self):
        noise = np.random.default_rng(1).integers(0, 256, (900, 1600), dtype=np.uint8)
        self.assertIsNone(fit_text_box(noise, WORD, 1))
        self.assertIsNone(fit_text_box(np.full((900, 1600), 30, np.uint8), WORD, 1))
        self.assertIsNone(fit_text_box(text_page(230, 30), [310, 293, 310, 350], 1))

    def highlight(self, asset, rect, zoom=None, sequence=(1600, 900)):
        effects = [{"id": "h", "kind": "highlight", "in_s": 1, "out_s": 3, "rect": rect, "enabled": True}]
        if zoom:
            effects.append({"id": "z", "kind": "zoom", "in_s": 0, "out_s": 4, "rect": zoom, "enabled": True, "stays_in": True})
        clip = OverlayClip("clip", asset.id, 0, 4, 30, 120, 1, effects=effects)
        return effects[0], fit_highlight(effects[0], placed_effects(clip, asset, sequence), clip, asset, sequence)

    def test_fit_highlight_reads_a_compressed_frame_inside_the_effect(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "page.mp4"
            first, page = np.full((900, 1600), 30, np.uint8), text_page(230, 30)
            subprocess.run(["ffmpeg", "-v", "error", "-f", "rawvideo", "-pix_fmt", "gray", "-s", "1600x900", "-r", "1", "-i", "pipe:0",
                            "-vf", "fps=30", "-c:v", "libx264", "-crf", "28", "-pix_fmt", "yuv420p", str(path)],
                           input=b"".join(frame.tobytes() for frame in (first, page, page, first)), check=True)
            asset = Asset("page", str(path), "page", 4, "30/1", "30/1", 30, 1600, 900, 0, 0, "page")
            x0, y0, x1, y1 = WORD
            rect = [(x0 + 20) / 1600, y0 / 900, (x1 - x0 - 20) / 1600, (y1 - y0) / 900]
            _, fitted = self.highlight(asset, rect)
            for value, edge in zip(fitted["rect"], (x0 / 1600, y0 / 900, (x1 - x0) / 1600, (y1 - y0) / 900)):
                self.assertAlmostEqual(value, edge, delta=2 / 900)
            self.assertAlmostEqual(fitted["pad"][1], 16.8, delta=2.4)
            left = (x0 + 8) / 1600
            _, zoomed = self.highlight(asset, rect, zoom=[left, left, .625, .625])
            self.assertAlmostEqual(zoomed["rect"][0], left)
            self.assertEqual(zoomed["pad"], fitted["pad"])
            path.unlink()
            effect, unreadable = self.highlight(asset, rect)
            self.assertEqual(unreadable, effect)


if __name__ == "__main__":
    unittest.main()
