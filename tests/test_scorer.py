"""Weighted scorer + selection factor behaviour (Phase 2, mandated surface).

Proves the scorer's factors actually CHANGE the pick (fluency/filler penalty,
term-correctness dominance) and that near-ties surface as alternates. Run:
    uv run python tests/test_scorer.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.models import Asset, Attempt, Label, Sentence, ScriptToken, SpokenToken, normalize
from graycut.scorer import ScorerWeights, ScoringContext, score_attempt
from graycut.selection import select_weighted


def _asset(aid):
    return Asset(id=aid, path="", filename=f"{aid}.mp4", duration_s=60.0, r_frame_rate="30/1",
                avg_frame_rate="30/1", timebase=30, width=1920, height=1080,
                audio_sample_rate=16000, audio_channels=1, sha256="x", wav_path="")


def _ctx(spoken_by_asset, tokens, spans):
    return ScoringContext(spoken_by_asset, tokens, {s.span_id: s for s in spans},
                          {aid: _asset(aid) for aid in spoken_by_asset})


def _tokens(words, tech=()):
    toks = []
    for i, w in enumerate(words):
        toks.append(ScriptToken(idx=i, section_idx=0, sent_idx=0, original=w,
                                 canonical=normalize(w), display=w))
    return toks


def _spoken(aid, words, labels=None, dt=0.3):
    labels = labels or [Label.MATCH] * len(words)
    out = []
    for i, (w, lab) in enumerate(zip(words, labels)):
        out.append(SpokenToken(idx=i, asset_id=aid, start=i * dt, end=i * dt + dt * 0.8,
                               text=w, confidence=0.9, label=lab))
    return out


def test_filler_penalty_changes_pick():
    """Equal coverage/conf: the read carrying fillers must lose to the clean one."""
    words = ["let", "us", "look", "at", "config"]
    tokens = _tokens(words)
    spans = [Sentence(0, 0, 0, len(words))]
    clean = _spoken("1", words)
    filler = _spoken("2", words, labels=[Label.MATCH, Label.FILLER, Label.MATCH,
                                          Label.FILLER, Label.MATCH])
    ctx = _ctx({"1": clean, "2": filler}, tokens, spans)
    a1 = Attempt("1", 0, 0, 5, 0.9, 1.0, matched_scr_idxs=[0, 1, 2, 3, 4])
    a2 = Attempt("2", 0, 0, 5, 0.9, 1.0, matched_scr_idxs=[0, 1, 2, 3, 4])
    score_attempt(a1, ctx); score_attempt(a2, ctx)
    assert a1.score > a2.score, (a1.score, a2.score)


def test_term_correctness_dominates_equal_coverage():
    """Two reads, equal coverage; the one that matched the technical term wins."""
    words = ["open", "the", "cloud.md", "file"]           # cloud.md = technical
    tokens = _tokens(words)
    spans = [Sentence(0, 0, 0, 4)]
    sp = _spoken("1", words)
    ctx = _ctx({"1": sp, "2": _spoken("2", words)}, tokens, spans)
    got_term = Attempt("1", 0, 0, 4, 0.9, 0.75, matched_scr_idxs=[0, 1, 2])   # hit cloud.md (idx2)
    missed_term = Attempt("2", 0, 0, 4, 0.9, 0.75, matched_scr_idxs=[0, 1, 3])  # missed it
    score_attempt(got_term, ctx); score_attempt(missed_term, ctx)
    assert got_term.breakdown["term"] > missed_term.breakdown["term"]
    assert got_term.score > missed_term.score


def test_margin_based_alternates():
    words = ["now", "the", "orchestration"]
    tokens = _tokens(words)
    spans = [Sentence(0, 0, 0, 3)]
    ctx = _ctx({"1": _spoken("1", words), "2": _spoken("2", words)}, tokens, spans)
    a1 = Attempt("1", 0, 0, 3, 0.90, 1.0, matched_scr_idxs=[0, 1, 2])
    a2 = Attempt("2", 0, 0, 3, 0.89, 1.0, matched_scr_idxs=[0, 1, 2])   # near-tie
    chosen = select_weighted([a1, a2], ctx, ScorerWeights())
    assert len(chosen) == 1
    assert chosen[0].alternates, "a near-tie rival is emitted as an alternate, not dropped"


def test_clear_winner_has_no_alternates():
    words = ["now", "the", "orchestration"]
    tokens = _tokens(words)
    spans = [Sentence(0, 0, 0, 3)]
    ctx = _ctx({"1": _spoken("1", words), "2": _spoken("2", words)}, tokens, spans)
    full = Attempt("1", 0, 0, 3, 0.95, 1.0, matched_scr_idxs=[0, 1, 2])
    weak = Attempt("2", 0, 0, 2, 0.60, 0.5, matched_scr_idxs=[0, 1])     # far below
    chosen = select_weighted([full, weak], ctx, ScorerWeights())
    assert chosen[0].asset_id == "1" and not chosen[0].alternates


def test_forcetake_override():
    words = ["now", "the", "orchestration"]
    tokens = _tokens(words)
    spans = [Sentence(0, 0, 0, 3)]
    ctx = _ctx({"1": _spoken("1", words), "2": _spoken("2", words)}, tokens, spans)
    full = Attempt("1", 0, 0, 3, 0.95, 1.0, matched_scr_idxs=[0, 1, 2])   # would win
    weak = Attempt("2", 0, 0, 2, 0.60, 0.6, matched_scr_idxs=[0, 1])
    chosen = select_weighted([full, weak], ctx, ScorerWeights(), overrides={0: "2"})
    assert chosen[0].asset_id == "2" and chosen[0].forced


def test_delivery_factors_inert_at_default_weights():
    """energy/pace land at weight 0.0: their breakdown contribution is exactly 0."""
    words = ["a", "b", "c"]
    tokens = _tokens(words)
    spans = [Sentence(0, 0, 0, 3)]
    ctx = _ctx({"1": _spoken("1", words)}, tokens, spans)
    a = Attempt("1", 0, 0, 3, 0.9, 1.0, matched_scr_idxs=[0, 1, 2])
    score_attempt(a, ctx)
    assert a.breakdown["energy"] == 0.0 and a.breakdown["pace"] == 0.0


def test_pace_factor_direct():
    """_pace: neutral inside ±25% of the take norm, penalized beyond, neutral
    without a norm or with a degenerate window."""
    from graycut.scorer import _pace
    window = _spoken("1", ["a", "b", "c", "d", "e"])
    rate = len(window) / sum(t.end - t.start for t in window)
    assert _pace(window, None) == 1.0
    assert _pace(window, rate) == 1.0
    assert _pace(window, rate * 0.85) == 1.0          # dev ~17.6% -> inside the band
    assert _pace(window, rate * 2.0) < 1.0            # half the take's pace -> penalized
    assert _pace(window[:1], rate) == 1.0             # <2 words -> neutral


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
