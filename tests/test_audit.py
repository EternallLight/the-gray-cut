"""FIX 4 item 3 — the two output-audit detectors, in isolation (no engine).

overlapping_source: same-asset clips whose VOICED extents overlap play the same
source audio twice. boundary_echoes: an adjacent clip pair whose shared boundary
word the script does not double. Both surface as `possible-repeat` review items.

    uv run python tests/test_audit.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.audit import boundary_echoes, contained_reads, overlapping_source, repeated_runs
from graycut.edits import EditContext, replay_edits
from graycut.models import Asset, Attempt, SpokenToken
from graycut.script_norm import normalize_script
from graycut.trim import make_segments


def test_overlap_flags_contained_clip():
    """A short mis-selected read sitting inside a longer one (span 35 in 39)."""
    clips = [
        {"id": "39", "asset": "3", "vin": 85.6, "vout": 96.4, "span": 39},
        {"id": "35", "asset": "3", "vin": 89.0, "vout": 90.6, "span": 35},
    ]
    ov = overlapping_source(clips)
    assert ("35", 39) in ov and ("39", 35) in ov, ov


def test_overlap_ignores_disjoint_and_other_assets():
    clips = [
        {"id": "a", "asset": "1", "vin": 0.0, "vout": 2.0, "span": 1},
        {"id": "b", "asset": "1", "vin": 2.0, "vout": 4.0, "span": 2},   # butts, no voiced overlap
        {"id": "c", "asset": "2", "vin": 1.0, "vout": 3.0, "span": 3},   # other asset, no clash
    ]
    assert overlapping_source(clips) == []


def test_overlap_ignores_same_span_pause_splits():
    """Two parts of one read (pause-tightened split) share a span — never a repeat."""
    clips = [
        {"id": "7", "asset": "1", "vin": 0.0, "vout": 3.0, "span": 7},
        {"id": "7:p0", "asset": "1", "vin": 2.5, "vout": 5.0, "span": 7},
    ]
    assert overlapping_source(clips) == []


def test_overlap_sub_frame_touch_not_flagged():
    clips = [
        {"id": "a", "asset": "1", "vin": 0.0, "vout": 2.02, "span": 1},
        {"id": "b", "asset": "1", "vin": 2.0, "vout": 4.0, "span": 2},   # 20ms touch < eps
    ]
    assert overlapping_source(clips) == []


def test_echo_flags_unscripted_repeat():
    seq = [
        {"id": "90", "span": 90, "head": "the", "tail": "plan"},
        {"id": "91", "span": 91, "head": "plan", "tail": "done"},        # 'plan' echoed, unscripted
    ]
    assert boundary_echoes(seq, legit=set()) == [("91", 90, "plan")]


def test_echo_suppressed_when_scripted():
    """'…orchestrate skill.' | 'That skill…' — script doubles 'skill' across the join."""
    seq = [
        {"id": "77", "span": 77, "head": "i", "tail": "skill"},
        {"id": "78", "span": 78, "head": "skill", "tail": "effort"},
    ]
    assert boundary_echoes(seq, legit={frozenset((77, 78))}) == []


def test_echo_ignores_same_span_and_no_match():
    seq = [
        {"id": "7", "span": 7, "head": "a", "tail": "x"},
        {"id": "7:p0", "span": 7, "head": "x", "tail": "y"},            # same span -> skip
        {"id": "8", "span": 8, "head": "z", "tail": "q"},               # z != y -> no echo
    ]
    assert boundary_echoes(seq, legit=set()) == []


# ── FIX 6: repeated_runs — same script sentence from two DIFFERENT reads ──

def _cta():
    """Script counts for the real CTA: 'if you want to' occurs twice in span 74."""
    return {("if", "you", "want"): 2, ("you", "want", "to"): 2}


def test_repeat_flags_cross_clip_run():
    """'the reconciliation can grind' plays in two clips ~9s apart (different reads)."""
    clips = [
        {"id": "53", "span": 53, "at_s": 327.6, "toks": ["the", "reconciliation", "can", "grind"]},
        {"id": "54", "span": 54, "at_s": 336.7, "toks": ["the", "reconciliation", "can", "grind"]},
    ]
    rr = repeated_runs(clips, script_counts={})
    assert ("54", 53, "the reconciliation can") in rr, rr


def test_repeat_flags_in_clip_retake():
    """A retake Whisper tokenized inside ONE clip ('managing is light … managing is
    light') is a same-clip repeat -> flagged on that clip."""
    clips = [{"id": "95", "span": 95, "at_s": 610.0,
              "toks": ["but", "managing", "is", "light", "enough", "but", "managing", "is", "light"]}]
    rr = repeated_runs(clips, script_counts={})
    assert any(cid == "95" and "managing is light" in run for cid, _sp, run in rr), rr


def test_repeat_cta_scripted_double_not_flagged():
    """'if you want to' IS in the script twice (CTA) -> never flagged (D1)."""
    clips = [{"id": "74", "span": 74, "at_s": 490.0,
              "toks": ["if", "you", "want", "to", "trade", "workflows",
                       "if", "you", "want", "to", "caffeinate", "the", "cat"]}]
    assert repeated_runs(clips, script_counts=_cta()) == []


def test_repeat_ignores_far_apart_and_short_runs():
    """A run outside the 15s window is not flagged; a <3 token echo is below min_run."""
    clips = [
        {"id": "a", "span": 1, "at_s": 10.0, "toks": ["one", "two", "three"]},
        {"id": "b", "span": 2, "at_s": 40.0, "toks": ["one", "two", "three"]},   # 30s apart
        {"id": "c", "span": 3, "at_s": 42.0, "toks": ["hot", "hot"]},            # 2-gram double
    ]
    assert repeated_runs(clips, script_counts={}) == []


def test_contained_reads_pairs_shorter_inside_longer():
    clips = [
        {"id": "76", "asset": "4", "vin": 104.9, "vout": 109.9, "span": 76},
        {"id": "74", "asset": "4", "vin": 106.1, "vout": 109.3, "span": 74},
        {"id": "75", "asset": "4", "vin": 109.0, "vout": 111.0, "span": 75},
        {"id": "x", "asset": "9", "vin": 106.1, "vout": 109.3, "span": 99},
    ]
    assert contained_reads(clips) == [("74", "76")], contained_reads(clips)


def test_contained_reads_tolerates_sub_frame_edges():
    clips = [
        {"id": "a", "asset": "1", "vin": 1.0, "vout": 5.0, "span": 1},
        {"id": "b", "asset": "1", "vin": 0.97, "vout": 3.0, "span": 2},
        {"id": "c", "asset": "1", "vin": 0.9, "vout": 2.5, "span": 3},
    ]
    assert contained_reads(clips) == [("b", "a")], contained_reads(clips)


SCRIPT = "Alpha beta gamma delta. Gamma delta. Epsilon zeta eta theta."
WORDS = [("alpha", 0.5, 0.9), ("beta", 1.0, 1.4), ("gamma", 1.5, 1.9), ("delta", 2.0, 2.4),
         ("epsilon", 4.0, 4.4), ("zeta", 4.5, 4.9), ("eta", 5.0, 5.4), ("theta", 5.5, 5.9)]
ASSET = Asset(id="1", path="/m/1.mp4", filename="1.mp4", duration_s=10.0, r_frame_rate="30/1",
              avg_frame_rate="30/1", timebase=30, width=1920, height=1080, audio_sample_rate=48000,
              audio_channels=1, sha256="x", wav_path="/nonexistent.wav")


def _cut(reads, words=WORDS):
    spans, tokens = normalize_script(SCRIPT)
    spoken = {"1": [SpokenToken(idx=i, asset_id="1", start=s, end=e, text=t, confidence=1.0)
                    for i, (t, s, e) in enumerate(words)]}
    chosen = [Attempt("1", span, lo, hi, 1.0, 1.0, selected=True, matched_idxs=list(range(lo, hi)))
              for span, lo, hi in reads]
    out = make_segments(chosen, spoken, spans, {"1": ASSET}, regions_by_asset={"1": [(0.0, 10.0)]}, tokens=tokens)
    return out, spoken, spans


def test_base_cut_drops_a_read_inside_another_and_names_its_sentence():
    out, _, _ = _cut([(0, 0, 4), (1, 2, 4), (2, 4, 8)])
    assert sorted({s.span_id for s in out}) == [0, 2], [(s.seg_id, s.span_id) for s in out]
    kept = [s for s in out if s.span_id == 0]
    assert all("possible-repeat" in s.markers for s in kept), kept
    assert any("Gamma delta" in r for s in kept for r in s.reasons), [s.reasons for s in kept]
    assert not any("possible-repeat" in s.markers for s in out if s.span_id == 2), out


def test_base_cut_keeps_and_flags_partial_overlaps():
    words = WORDS[:2] + [("gamma", 1.5, 1.9), ("delta", 2.0, 2.8), ("gamma", 2.2, 2.6), ("delta", 2.7, 3.1)] + WORDS[4:]
    out, _, _ = _cut([(0, 0, 4), (1, 4, 6), (2, 6, 10)], words)
    assert sorted({s.span_id for s in out}) == [0, 1, 2], [(s.seg_id, s.span_id) for s in out]
    for span in (0, 1):
        assert any("possible-repeat" in s.markers for s in out if s.span_id == span), (span, out)


def test_edits_on_a_dropped_segment_replay_without_raising():
    out, sp, spans = _cut([(0, 0, 4), (1, 2, 4), (2, 4, 8)])
    assert [s.seg_id for s in out if s.span_id == 2][0] == "2", [s.seg_id for s in out]
    ctx = EditContext(sp, {s.span_id: s for s in spans}, {"1": ASSET})
    ops = [{"id": 1, "kind": "adjust", "seg_id": "1", "edge": "out", "delta_ms": 100},
           {"id": 2, "kind": "timeline_edit", "action": "move", "clip_id": "segment:1", "track_id": "v1",
            "start_frame": 0},
           {"id": 3, "kind": "adjust", "seg_id": "2", "edge": "out", "delta_ms": -100}]
    state = replay_edits(out, ops, ctx)
    assert [e["status"] for e in state.log] == ["orphaned", "rejected", "applied"], state.log


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
