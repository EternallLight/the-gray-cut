import copy
import json
import math
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from graycut import asr, vad


RAW = {"segments": [{"words": [{"word": "invented speech", "start": 0.5, "end": 1.0}]}]}


class SilentAudioTests(unittest.TestCase):
    def test_ffmpeg_distinguishes_silence_from_audio(self):
        with tempfile.TemporaryDirectory() as directory:
            wav = Path(directory) / "audio.wav"
            for silent in (True, False):
                with self.subTest(silent=silent):
                    with wave.open(str(wav), "wb") as out:
                        out.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                        out.writeframes(b"".join(struct.pack("<h", 0 if silent else
                                        int(16000 * math.sin(2 * math.pi * 440 * i / 16000)))
                                        for i in range(32000)))
                    expected = [] if silent else [(0.0, 2.0)]
                    self.assertEqual(vad._silencedetect(str(wav)), expected)
                    with patch.object(vad, "_silero", return_value=None), \
                            patch.object(asr, "_raw_transcribe", side_effect=lambda *args: copy.deepcopy(RAW)):
                        self.assertEqual(vad.speech_regions(str(wav)), expected)
                        words, regions = asr.transcribe("take", str(wav), str(silent), "", Path(directory))
                        self.assertEqual([word.text for word in words], [] if silent else ["invented speech"])
                        self.assertEqual(regions, expected)

    def test_successful_silero_results_do_not_use_fallback(self):
        for regions in ([], [(0.25, 1.5)]):
            with self.subTest(regions=regions), \
                    patch.object(vad, "_silero", return_value=regions), \
                    patch.object(vad, "_silencedetect", return_value=[(0.0, 2.0)]) as fallback:
                self.assertEqual(vad.speech_regions("unused.wav"), regions)
                fallback.assert_not_called()

    def test_transcribe_filters_silent_audio_on_cold_and_warm_cache(self):
        for prompt in ("", "script words"):
            for regions, expected in (([], []), ([[0.25, 1.5]], ["invented speech"])):
                with self.subTest(prompt=prompt, regions=regions), \
                        tempfile.TemporaryDirectory() as directory, \
                        patch.object(asr, "speech_regions", return_value=regions) as detector, \
                        patch.object(asr, "_raw_transcribe", side_effect=lambda *args: copy.deepcopy(RAW)) as raw:
                    for _ in range(2):
                        words, actual_regions = asr.transcribe("take", "unused.wav", "sha", prompt, Path(directory))
                        self.assertEqual([word.text for word in words], expected)
                        self.assertEqual(actual_regions, regions)
                    self.assertEqual(detector.call_count, 1)
                    self.assertEqual(raw.call_count, 1)

    def test_legacy_cache_without_vad_evidence_keeps_words(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = asr.asr_cache_path(Path(directory), "sha")
            cache.parent.mkdir(parents=True)
            cache.write_text(json.dumps(RAW))
            with patch.object(asr, "speech_regions") as detector, \
                    patch.object(asr, "_raw_transcribe") as raw:
                words, regions = asr.transcribe("take", "unused.wav", "sha", "", Path(directory))
            self.assertEqual([word.text for word in words], ["invented speech"])
            self.assertEqual(regions, [])
            detector.assert_not_called()
            raw.assert_not_called()
            self.assertEqual(json.loads(cache.read_text()), RAW)

    def test_full_source_intentionally_keeps_words_without_speech_regions(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(asr, "speech_regions", return_value=[]), \
                patch.object(asr, "_raw_transcribe", side_effect=lambda *args: copy.deepcopy(RAW)) as raw:
            words, regions = asr.transcribe("take", "unused.wav", "sha", "", Path(directory), full_source=True)
            self.assertEqual([word.text for word in words], ["invented speech"])
            self.assertEqual(regions, [])
            self.assertIsNone(raw.call_args.args[3])
            self.assertTrue(asr.asr_cache_path(Path(directory) / "full-source", "sha").exists())


if __name__ == "__main__":
    unittest.main()
