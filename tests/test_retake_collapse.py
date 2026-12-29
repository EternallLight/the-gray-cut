"""FIX 6 — collapse a superseded in-read retake the same script sentence was read
across. Two script-aligned shapes: a large gap between two spoken-consecutive matched
tokens (Whisper de-stuttered the retake between them), and an interior single-word
redo ('immediately. Immediately.'). Every matched word is kept; only re-said / dead
audio between kept words is dropped.

    uv run python tests/test_retake_collapse.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.models import Asset, Sentence, ScriptToken, SpokenToken, normalize
from graycut.trim import (PAUSE_KEEP_S, RETAKE_GAP_S, _retake_cut_intervals,
                          build_segment, tighten_pauses)


def _spoken(rows):
    return [SpokenToken(idx=i, asset_id="1", start=s, end=e, text=t, confidence=0.9)
            for i, (t, s, e) in enumerate(rows)]


def _assets():
    return {"1": Asset(id="1", path="/m/1.mp4", filename="1.mp4", duration_s=60.0,
                       r_frame_rate="30/1", avg_frame_rate="30/1", timebase=30, width=1920,
                       height=1080, audio_sample_rate=48000, audio_channels=1, sha256="x")}


def test_gap_between_matched_tokens_collapses():
    """'The reconciliation can … [9s de-stuttered retake] … grind' -> the voiced gap
    between two spoken-consecutive matched words is removed (keep a breath)."""
    spoken = _spoken([("can", 2.00, 2.60), ("grind", 11.60, 12.00)])   # 9.0s gap
    cuts = _retake_cut_intervals(spoken, 0, 2, matched_idxs=[0, 1], claimed=set(), keep=PAUSE_KEEP_S)
    assert cuts == [(2.60, 11.60 - PAUSE_KEEP_S)], cuts


def test_normal_gap_not_collapsed():
    """A within-read hesitation (< RETAKE_GAP_S) is never a retake."""
    spoken = _spoken([("can", 2.00, 2.60), ("grind", 2.60 + RETAKE_GAP_S - 0.1, 3.90)])
    assert _retake_cut_intervals(spoken, 0, 2, [0, 1], set(), PAUSE_KEEP_S) == []


def test_single_word_redo_excised():
    """'immediately. Immediately.' -> the unmatched period-separated redo is cut out;
    the matched copy and the rest of the sentence stay."""
    spoken = _spoken([("immediately.", 1.00, 1.40), ("Immediately.", 1.90, 2.30),
                      ("round", 2.80, 3.10)])
    cuts = _retake_cut_intervals(spoken, 0, 3, matched_idxs=[0, 2], claimed=set(), keep=PAUSE_KEEP_S)
    assert cuts == [(1.90, 2.30)], cuts                     # excise the redo token only


def test_scripted_double_not_a_redo():
    """Script genuinely says 'very very' -> both copies matched -> never a redo cut."""
    spoken = _spoken([("very", 1.00, 1.30), ("very", 1.30, 1.60), ("good", 1.60, 1.90)])
    assert _retake_cut_intervals(spoken, 0, 3, matched_idxs=[0, 1, 2], claimed=set(), keep=PAUSE_KEEP_S) == []


def test_redo_claimed_by_neighbour_survives():
    """A boundary word owned by the next selected clip is not excised as a redo."""
    spoken = _spoken([("it.", 1.00, 1.30), ("It", 1.80, 2.10), ("was", 2.10, 2.40)])
    assert _retake_cut_intervals(spoken, 0, 3, matched_idxs=[0, 2], claimed={1}, keep=PAUSE_KEEP_S) == []


def test_redo_continuous_delivery_not_excised():
    """No period and no pause between the copies -> ordinary delivery, not a redo."""
    spoken = _spoken([("go", 1.00, 1.20), ("go", 1.22, 1.42), ("now", 1.42, 1.70)])
    assert _retake_cut_intervals(spoken, 0, 3, matched_idxs=[0, 2], claimed=set(), keep=PAUSE_KEEP_S) == []


def test_gap_next_to_unmatched_token_collapses():
    """FIX 9 (Edwin-restart regression, test recording): the de-stuttered restart
    leaves a wordless gap between a matched word and a reconciler-labelled
    repeated-read token ('have … [1.98s: "There's a fear I" unheard] … that').
    The old matched-consecutive rule skipped it; any window adjacency now fires."""
    spoken = _spoken([("have", 27.20, 27.76), ("that", 29.74, 29.94), ("designing", 29.94, 30.44)])
    cuts = _retake_cut_intervals(spoken, 0, 3, matched_idxs=[0], claimed=set(), keep=PAUSE_KEEP_S)
    assert cuts == [(27.76, 29.74 - PAUSE_KEEP_S)], cuts


def test_midread_voiced_hang_collapses():
    """FIX 9: a ~1.8s voiced mumble Whisper heard as nothing ('Claude … Code')
    now collapses — silent gaps this long are already compressed by the pause
    rule, so a surviving wordless gap over RETAKE_GAP_S is never clean delivery."""
    spoken = _spoken([("Claude", 49.30, 49.81), ("Code,", 51.58, 52.00)])   # 1.77s gap
    cuts = _retake_cut_intervals(spoken, 0, 2, matched_idxs=[0, 1], claimed=set(), keep=PAUSE_KEEP_S)
    assert cuts == [(49.81, 51.58 - PAUSE_KEEP_S)], cuts


def test_contiguous_mislabelled_run_untouched():
    """FIX 9 safety: a chosen later reading carries repeated-read labels on its own
    words ('knows it can't win on generation') with NO time gaps — labels alone must
    never cut; only the gap fires."""
    spoken = _spoken([("knows", 74.62, 74.94), ("it", 74.94, 75.18), ("can't", 75.18, 75.52),
                      ("win", 75.52, 75.72), ("betting", 75.72, 76.10)])
    assert _retake_cut_intervals(spoken, 0, 5, matched_idxs=[0, 4], claimed=set(), keep=PAUSE_KEEP_S) == []


def test_collapse_splits_segment_and_keeps_both_reads():
    """End-to-end: a gap-bridged window renders as two butted parts marked
    retake-trimmed, and every matched word survives across the two parts."""
    tokens = [ScriptToken(idx=i, section_idx=0, sent_idx=0, original=w, canonical=normalize(w),
                          display=w) for i, w in enumerate(["the", "can", "grind", "on"])]
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=4, text="the can grind on")
    spoken = _spoken([("the", 1.00, 1.30), ("can", 1.30, 1.70),
                      ("grind", 11.00, 11.40), ("on", 11.40, 11.80)])   # retake gap after 'can'
    seg = build_segment("1", span, spoken, 0, 4, 0.9, _assets(), script_tokens=tokens)
    cuts = _retake_cut_intervals(spoken, 0, 4, [0, 1, 2, 3], set(), PAUSE_KEEP_S)
    parts = tighten_pauses(seg, span, spoken, 0, 4, regions=None, retake_cuts=cuts)
    assert len(parts) == 2, parts
    assert parts[1].markers == ["retake-trimmed"], parts[1].markers
    # every matched word's midpoint lands inside one of the two parts (nothing lost)
    for w in spoken:
        mid = (w.start + w.end) / 2
        assert any(p.source_in_s <= mid <= p.source_out_s for p in parts), w.text
    # the ~9s dead/ retake stretch between 'can' and 'grind' is gone
    assert sum(p.source_out_s - p.source_in_s for p in parts) < 3.0


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
