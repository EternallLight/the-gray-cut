"""A repeated read that the whole-take pass skips is transcribed on its own.

    uv run python tests/test_asr_unheard.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import wave
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut import asr

REGIONS = [(1.0, 3.0), (5.0, 9.0)]
WHOLE = {"segments": [{"words": [
    {"word": " AI", "start": 1.1, "end": 1.4, "probability": 0.9},
    {"word": " works.", "start": 2.2, "end": 2.6, "probability": 0.9},
    {"word": " macOS.", "start": 8.2, "end": 8.8, "probability": 0.9},
]}]}
CLIP = {"segments": [{"words": [
    {"word": " AI", "start": 0.3, "end": 0.6, "probability": 0.8},
    {"word": " works.", "start": 1.5, "end": 1.9, "probability": 0.8},
    {"word": " That's", "start": 2.2, "end": 2.5, "probability": 0.8},
    {"word": " macOS.", "start": 3.4, "end": 3.9, "probability": 0.8},
]}]}
ONE_SENTENCE = {"segments": [{"words": [
    {"word": " app", "start": 1.5, "end": 1.9, "probability": 0.8},
    {"word": " works.", "start": 2.2, "end": 2.5, "probability": 0.8},
]}]}


def _wav(path: Path, seconds: float) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\0\0" * int(seconds * 16000))


class Engine:
    name = "unheard-fake"
    default_model = None

    def __init__(self, clip=CLIP, fail_clip=False):
        self.calls = []
        self.clip = clip
        self.fail_clip = fail_clip

    def raw_transcribe(self, wav_path, *, prompt, model, trim_to, vocab=()):
        with wave.open(wav_path) as w:
            seconds = w.getnframes() / w.getframerate()
        self.calls.append(round(seconds, 2))
        if len(self.calls) == 1:
            return WHOLE
        if self.fail_clip:
            raise asr.EngineFailure("no words")
        return self.clip


def _run(engine):
    asr.speech_regions = lambda wav_path: REGIONS
    asr.register_engine(engine.name, lambda: engine)
    try:
        with tempfile.TemporaryDirectory() as d:
            wav = Path(d) / "take.16k.wav"
            _wav(wav, 10.0)
            cache = Path(d) / "cache"
            spoken, _ = asr.transcribe("1", str(wav), "sha", "", cache, engine=engine.name)
            again, _ = asr.transcribe("1", str(wav), "sha", "", cache, engine=engine.name)
        assert [(t.text, t.start) for t in again] == [(t.text, t.start) for t in spoken]
        return [(t.idx, t.text, round(t.start, 2)) for t in spoken]
    finally:
        asr._ENGINES.pop(engine.name, None)


def test_skipped_passage_is_heard_in_order():
    engine = Engine()
    assert _run(engine) == [
        (0, " AI", 1.1), (1, " works.", 2.2),
        (2, " AI", 5.0), (3, " works.", 6.2), (4, " That's", 6.9), (5, " macOS.", 8.2),
    ]
    assert engine.calls == [10.0, 3.8], engine.calls


def test_skipped_single_sentence_is_left_to_the_restart_trim():
    engine = Engine(clip=ONE_SENTENCE)
    assert _run(engine) == [(0, " AI", 1.1), (1, " works.", 2.2), (2, " macOS.", 8.2)]
    assert engine.calls == [10.0, 3.8], engine.calls


def test_failed_clip_keeps_the_whole_take_words():
    engine = Engine(fail_clip=True)
    assert _run(engine) == [(0, " AI", 1.1), (1, " works.", 2.2), (2, " macOS.", 8.2)]
    assert engine.calls == [10.0, 3.8], engine.calls


def test_blank_word_is_not_a_sentence_end():
    words = [{"word": w} for w in (" one", " ", " two")]
    assert not asr._crosses_sentence(words)


def test_fully_heard_take_is_not_sent_again():
    words = [{"word": " w", "start": t / 2, "end": t / 2 + 0.4, "probability": 1.0}
             for t in range(2, 18)]
    assert asr.unheard_spans({"segments": [{"words": words}]}, REGIONS) == []


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
