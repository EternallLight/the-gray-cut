"""The transcription-engine seam.

asr.transcribe owns everything engine independent — the sha-keyed cache, VAD
region gating, word-end clamping, the zero-duration hallucination drop and
SpokenToken numbering — and delegates only "audio -> raw words" to a registered
engine. What is pinned here:

  - "local" (MLX Whisper) is registered and is the default, so a caller that
    selects nothing gets exactly today's behaviour;
  - a second engine can be added by registration alone, with no edit to the
    pipeline or to the local code path, and it inherits the shared
    post-processing rather than reimplementing (and re-breaking) it;
  - an unknown engine name fails immediately — before any transcription or
    cache write — naming the unknown engine and the ones that exist.

    uv run python tests/test_asr_engine.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut import asr

# one region of speech, 0..2s; the words below sit inside, outside, and astride it
REGIONS = [(0.0, 2.0)]
RAW = {"segments": [{"words": [
    {"word": " hello", "start": 0.10, "end": 0.40, "probability": 0.91},
    {"word": " zero", "start": 0.50, "end": 0.50, "probability": 0.80},   # zero duration -> dropped
    {"word": " world", "start": 0.60, "end": 9.00, "probability": 0.77},  # clamped to region end
    {"word": " ghost", "start": 7.00, "end": 7.30, "probability": 0.10},  # outside speech -> dropped
]}]}
# what the shared post-processing must make of RAW, whatever engine produced it
EXPECTED = [
    (0, 0.10, 0.40, " hello", 0.91),
    (1, 0.60, 2.10, " world", 0.77),
]


def _install_fakes():
    """No MLX, no media: fake the raw call and the VAD."""
    asr._raw_transcribe = lambda wav_path, prompt, model, trim_to: RAW
    asr.speech_regions = lambda wav_path: REGIONS
    asr.last_speech_end = lambda regions, fallback=1e9: 2.0


def _tokens(spoken):
    return [(t.idx, round(t.start, 4), round(t.end, 4), t.text, round(t.confidence, 4))
            for t in spoken]


def test_local_is_registered_and_default():
    assert asr.DEFAULT_ENGINE == "local", asr.DEFAULT_ENGINE
    assert "local" in asr.engine_names(), asr.engine_names()
    assert asr.get_engine().name == "local"
    assert asr.get_engine("local").default_model == asr.TURBO


def test_default_engine_output_is_unchanged():
    """No engine selected -> the MLX Whisper path, with the shared gating/clamping
    applied exactly as before the seam existed."""
    _install_fakes()
    with tempfile.TemporaryDirectory() as d:
        cache = Path(d) / "cache"
        spoken, regions = asr.transcribe("1", "/m/1.wav", "shaA", "prompt", cache)
        assert _tokens(spoken) == EXPECTED, _tokens(spoken)
        assert regions == REGIONS, regions
        # the cache path and key format are untouched by the seam
        assert (cache / "asr" / "shaA.json").exists(), sorted((cache / "asr").iterdir())
        # explicitly asking for "local" is the same thing
        spoken2, _ = asr.transcribe("1", "/m/1.wav", "shaB", "prompt", cache, engine="local")
        assert _tokens(spoken2) == EXPECTED, _tokens(spoken2)


def test_second_engine_needs_no_pipeline_or_local_change():
    """Registration alone makes an engine usable, and it inherits the shared
    post-processing instead of reimplementing it."""
    _install_fakes()
    calls = []

    class FakeEngine:
        name = "fake"
        default_model = None

        def raw_transcribe(self, wav_path, *, prompt, model, trim_to, vocab=()):
            calls.append((wav_path, prompt, model, trim_to))
            return RAW

    asr.register_engine("fake", FakeEngine)
    try:
        assert "fake" in asr.engine_names(), asr.engine_names()
        with tempfile.TemporaryDirectory() as d:
            spoken, regions = asr.transcribe("1", "/m/1.wav", "shaC", "prompt",
                                             Path(d) / "cache", engine="fake")
        assert len(calls) == 1, calls
        assert calls[0][0] == "/m/1.wav" and calls[0][1] == "prompt", calls
        assert calls[0][3] == 2.5, calls          # VAD-derived trim_to, computed by the seam
        # gating, clamping, the zero-duration drop and idx numbering came for free
        assert _tokens(spoken) == EXPECTED, _tokens(spoken)
        assert regions == REGIONS, regions
    finally:
        asr._ENGINES.pop("fake", None)


def test_unknown_engine_fails_immediately():
    _install_fakes()
    with tempfile.TemporaryDirectory() as d:
        cache = Path(d) / "cache"
        try:
            asr.transcribe("1", "/m/1.wav", "shaD", "prompt", cache, engine="whisper.cpp")
        except asr.UnknownEngineError as e:
            msg = str(e)
        else:
            raise AssertionError("an unknown engine name was accepted")
        assert "whisper.cpp" in msg, msg                 # names the unknown engine
        assert "local" in msg, msg                       # …and the ones that exist
        assert not (cache / "asr").exists(), "an unknown engine still touched the cache"

    try:
        asr.get_engine("nope")
    except asr.UnknownEngineError as e:
        assert "nope" in str(e) and "local" in str(e), str(e)
    else:
        raise AssertionError("get_engine accepted an unknown engine")


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
