"""Tuner determinism + abort coverage — needs no Premiere references.

The plan's end-to-end determinism proof (run twice, byte-identical stdout) needs
the human re-export. These exercise the two pure cores directly instead:
coordinate_search on a synthetic contested span (identical result every run, no
RNG) and _require's hard abort on a reference-less fixture. Run:
    uv run python tests/test_tuner.py
"""
from __future__ import annotations

import os
import sys
from dataclasses import asdict
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "evals"))

from graycut.models import Asset, Attempt, Sentence, ScriptToken, SpokenToken, normalize
from graycut.scorer import ScorerWeights, ScoringContext
from tune_weights import _require, contested_pct, coordinate_search


def _asset(aid):
    return Asset(id=aid, path="", filename=f"{aid}.mp4", duration_s=60.0, r_frame_rate="30/1",
                avg_frame_rate="30/1", timebase=30, width=1920, height=1080,
                audio_sample_rate=16000, audio_channels=1, sha256="x", wav_path="")


def _spoken(aid, words, dt=0.3):
    return [SpokenToken(idx=i, asset_id=aid, start=i * dt, end=i * dt + dt * 0.8,
                        text=w, confidence=0.9) for i, w in enumerate(words)]


def _contested_video():
    """One span, two identical takes — the only asymmetry is recency, so a recency
    change flips the pick. Human kept the EARLIER take, which default recency (0.3,
    later-take bias) disagrees with, so baseline contested is 0% and recency=0.0 is
    the reachable improvement."""
    words = ["now", "the", "orchestration"]
    tokens = [ScriptToken(idx=i, section_idx=0, sent_idx=0, original=w,
                          canonical=normalize(w), display=w) for i, w in enumerate(words)]
    spans = [Sentence(0, 0, 0, 3)]
    spoken = {"1": _spoken("1", words), "2": _spoken("2", words)}
    ctx = ScoringContext(spoken, tokens, {s.span_id: s for s in spans},
                         {aid: _asset(aid) for aid in spoken})
    attempts = [Attempt("1", 0, 0, 3, 0.9, 1.0, matched_scr_idxs=[0, 1, 2]),
                Attempt("2", 0, 0, 3, 0.9, 1.0, matched_scr_idxs=[0, 1, 2])]
    return (SimpleNamespace(attempts=attempts, ctx=ctx), {0: "1"})


def test_coordinate_search_is_deterministic():
    """Same train set -> identical tuned weights and pct every run (no RNG, fixed
    grid/sweep order); coordinate ascent never regresses below baseline."""
    train = [_contested_video()]
    baseline_pct, _, _ = contested_pct(train, ScorerWeights())
    best1, pct1 = coordinate_search(train)
    best2, pct2 = coordinate_search(train)
    assert asdict(best1) == asdict(best2) and pct1 == pct2, (asdict(best1), asdict(best2))
    assert pct1 >= baseline_pct
    assert pct1 == 100.0 and best1.recency == 0.0


def test_require_aborts_on_missing_reference():
    """_require hard-exits (not warns) when a video can't load — proven on the
    reference-less grill-me-codex fixture, so it needs no Premiere export."""
    try:
        _require("grill-me-codex", "training")
    except SystemExit as e:
        assert "grill-me-codex" in str(e) and "ABORT" in str(e), str(e)
    else:
        raise AssertionError("_require did not abort on a reference-less fixture")


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
