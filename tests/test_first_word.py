from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import wave
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut import asr, trim
from graycut.models import Asset, EditSegment, SpokenToken
from graycut.pipeline import build_segments
from graycut.source import save_generation, source_state
from graycut.transcript import cues

RATE = 16000
HARBOR = [("Boats", 1.0, 1.3), ("wave", 1.3, 1.6), ("to", 1.6, 1.8), ("their", 1.8, 2.0), ("friends.", 2.0, 2.5)]
EVENING = [("the", 10.56, 10.68), ("evening", 10.68, 10.96), ("everybody", 10.96, 11.38), ("comes", 11.38, 11.94),
           ("home.", 11.94, 12.3)]


def _shift(words, by):
    return [(text, start + by, end + by) for text, start, end in words]


LONG_PAUSE = ([*HARBOR, ("In", 9.92, 10.56), *EVENING], [(0.97, 2.52), (10.43, 12.35)], (10.43, 10.56))
SHORT_PAUSE = ([*HARBOR, ("In", 2.64, 3.16), *_shift(EVENING, -7.4)], [(0.97, 2.52), (3.03, 4.95)], (3.03, 3.16))
STARTS_IN_LAST_WORD = ([*HARBOR, ("In", 2.46, 3.16), *_shift(EVENING, -7.4)], [(0.97, 2.52), (3.03, 4.95)],
                       (3.03, 3.16))
ONE_WORD_LINE = ([*HARBOR, ("Yes.", 2.6, 3.18), ("In", 3.9, 4.16), *_shift(EVENING, -6.4)],
                 [(0.97, 2.52), (2.85, 3.2), (3.97, 5.95)], (2.85, 3.18))
PAUSE_AFTER_IT = ([*HARBOR, ("So,", 2.6, 3.5), *_shift(EVENING, -6.84)], [(0.97, 2.52), (3.1, 3.52), (3.7, 5.52)],
                  (3.1, 3.5))


def _take(folder, regions):
    length = regions[-1][1] + 1.5
    sound = np.zeros(int(length * RATE))
    for start, end in regions:
        at = np.arange(int(start * RATE), int(end * RATE))
        sound[at] = 0.3 * np.sin(2 * np.pi * 220 * at / RATE)
    with wave.open(str(folder / "sound.wav"), "wb") as out:
        out.setparams((1, 2, RATE, 0, "NONE", ""))
        out.writeframes((sound * 32767).astype("<i2").tobytes())
    take = folder / "take.mov"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=green:s=64x36:r=30",
                    "-i", str(folder / "sound.wav"), "-shortest", "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "pcm_s16le", str(take)], check=True)
    return take


def _cut(case, scripted):
    words, regions, _ = case
    raw = {"segments": [{"words": [{"word": f" {text}", "start": start, "end": end, "probability": 0.99}
                                   for text, start, end in words]}]}
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        take = _take(folder, regions)
        script = folder / "script.md"
        script.write_text(" ".join(text for text, _, _ in words).replace(". ", ".\n\n") + "\n")
        with patch.object(asr, "_raw_transcribe", lambda *a, **k: json.loads(json.dumps(raw))), \
                patch.object(asr, "speech_regions", lambda path: regions), redirect_stdout(StringIO()):
            state, segments, *_ = build_segments(str(script) if scripted else None, [str(take)], str(folder / "p"))
        return segments, [row["text"] for row in cues(segments, state.corrected)]


def _check(case):
    words, _, (start, end) = case
    for scripted in (True, False):
        segments, rows = _cut(case, scripted)
        ranges = [(s.source_in_s, s.source_out_s) for s in segments]
        assert any(lo <= start and end <= hi for lo, hi in ranges), (scripted, "sound lost", start, end, ranges)
        assert rows == " ".join(text for text, _, _ in words).replace(". ", ".\n").split("\n"), (scripted, rows)


def test_first_word_after_a_long_pause():
    _check(LONG_PAUSE)


def test_first_word_after_a_short_pause():
    _check(SHORT_PAUSE)


def test_first_word_that_seems_to_start_inside_the_last_line():
    _check(STARTS_IN_LAST_WORD)


def test_line_of_one_word():
    _check(ONE_WORD_LINE)


def test_first_word_with_a_pause_after_it():
    _check(PAUSE_AFTER_IT)


def test_a_cut_that_lost_nothing_stays_where_it_was():
    segments, _ = _cut(SHORT_PAUSE, True)
    assert [(round(s.source_in_s, 2), round(s.source_out_s, 2)) for s in segments] == [(0.87, 2.83), (2.83, 6.45)]


def test_a_dropped_first_try_stays_out():
    words = [("If", 2.62, 2.72), ("the", 3.24, 3.38), ("project", 3.38, 3.78), ("matters,", 12.3, 12.68)]
    spoken = [SpokenToken(i, "1", start, end, text, 0.99) for i, (text, start, end) in enumerate(words)]
    spoken[0].voiced = (3.17, 3.24)
    for cut, kept in ((3.24, 3.07), (9.47, 9.47)):
        clip = EditSegment("1", 1, cut, 13.0, 100, 250, 0.9, [], [], [], "1")
        trim._keep_edge_words([clip], [(clip, 0, 4, spoken)], {"1": SimpleNamespace(duration_s=20.0)})
        assert round(clip.source_in_s, 2) == kept, (cut, clip.source_in_s)


def test_word_that_really_ends_before_the_pause_stays_there():
    regions = [(0.97, 2.52), (3.03, 4.95)]
    assert asr.voiced_part(2.4, 3.1, regions, " their") is None
    assert asr.voiced_part(1.6, 1.8, regions, " wave") is None
    assert asr.voiced_part(2.6, 9.0, regions, " friends.") is None


def test_a_click_in_the_pause_is_not_the_voice():
    assert asr.voiced_part(2.6, 3.16, [(0.97, 2.52), (2.7, 2.7), (3.03, 4.95)], " friends.") == (3.03, 3.16)


def test_first_word_of_a_clip_in_a_project_cut_by_hand():
    words, regions, _ = LONG_PAUSE
    with tempfile.TemporaryDirectory() as tmp:
        take = Asset(id="1", path="/m/1.mp4", filename="1.mp4", duration_s=14.0, r_frame_rate="30/1",
                     avg_frame_rate="30/1", timebase=30, width=64, height=36, audio_sample_rate=RATE,
                     audio_channels=1, sha256="x")
        spoken = [SpokenToken(i, "1", start, end, f" {text}", 0.99) for i, (text, start, end) in enumerate(words)]
        generation = save_generation(tmp, [take], {"1": spoken}, {"1": regions}, "local", "m", [])
        saved = json.loads((Path(tmp) / "sources" / f"{generation}.json").read_text())
        assert "voiced" not in saved["words"]["1"][0], "an older app cannot open this project"
        state, (whole,) = source_state(tmp, generation)
        whole.source_in_s, whole.source_out_s = 10.33, 12.6
        assert [row["text"] for row in cues([whole], state.corrected)] == ["In the evening everybody comes home."]


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
