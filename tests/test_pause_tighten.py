"""FIX 3 — compress long silences INSIDE a kept clip (pause tightening).

Synthetic words + explicit VAD regions, no media. build_segment gives the base
clip; tighten_pauses splits it at any long interior silence. The last case runs
the real edit log so restore_pause proves it gives a tightened pause back.

    uv run python tests/test_pause_tighten.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.asr import asr_cache_path, transcribe
from graycut.edits import EditContext, apply_edit_log
from graycut.models import Asset, Sentence, SpokenToken
from graycut.store import atomic_write
from graycut.trim import (PAUSE_KEEP_PARA_S, PAUSE_KEEP_S, build_segment,
                          tighten_pauses)


def _assets():
    return {"1": Asset(id="1", path="/m/1.mp4", filename="1.mp4", duration_s=30.0,
                       r_frame_rate="30/1", avg_frame_rate="30/1", timebase=30, width=1920,
                       height=1080, audio_sample_rate=48000, audio_channels=1, sha256="x")}


def _spoken(rows):
    return [SpokenToken(idx=i, asset_id="1", start=s, end=e, text=t, confidence=0.9)
            for i, (t, s, e) in enumerate(rows)]


# Two words, a long silence, two more words. Regions bracket each speech burst.
WORDS = _spoken([("a", 1.0, 1.2), ("b", 1.2, 1.4), ("c", 3.0, 3.2), ("d", 3.2, 3.4)])
REGIONS = [(1.0, 1.4), (3.0, 3.4)]            # gap [1.4, 3.0] = 1.6s > PAUSE_MAX_S
GAP0, GAP1 = 1.4, 3.0


def _span(para_end=False):
    return Sentence(span_id=0, section_idx=0, lo=0, hi=4, text="a b c d", para_end=para_end)


def _seg(regions, para_end=False):
    span = _span(para_end)
    seg = build_segment("1", span, WORDS, 0, 4, 0.9, _assets(), regions=regions)
    return span, seg


def _kept_pause(left, right):
    """Silence heard across the butt: left's tail + right's lead-in."""
    return (left.source_out_s - GAP0) + (GAP1 - right.source_in_s)


def test_long_pause_splits_and_butts():
    span, seg = _seg(REGIONS)
    parts = tighten_pauses(seg, span, WORDS, 0, 4, REGIONS)
    assert len(parts) == 2, len(parts)
    left, right = parts
    assert abs(left.source_out_s - GAP0) < 1e-6, left.source_out_s        # ends at prior speech
    assert abs(right.source_in_s - (GAP1 - PAUSE_KEEP_S)) < 1e-6, right.source_in_s
    assert abs(_kept_pause(left, right) - PAUSE_KEEP_S) < 1e-6            # ~0.5s survives
    assert "pause-tightened" in right.markers and "pause-tightened" not in left.markers
    assert left.seg_id == "0" and right.seg_id == "0:p0"                 # edits.py id scheme


def test_paragraph_end_keeps_longer():
    span, seg = _seg(REGIONS, para_end=True)
    parts = tighten_pauses(seg, span, WORDS, 0, 4, REGIONS)
    assert abs(_kept_pause(*parts) - PAUSE_KEEP_PARA_S) < 1e-6           # 0.7s, not 0.5s


def test_short_pause_untouched():
    words = _spoken([("a", 1.0, 1.2), ("b", 1.2, 1.4), ("c", 2.0, 2.2), ("d", 2.2, 2.4)])
    regions = [(1.0, 1.4), (2.0, 2.4)]        # gap 0.6s <= PAUSE_MAX_S (0.8)
    span = _span()
    seg = build_segment("1", span, words, 0, 4, 0.9, _assets(), regions=regions)
    assert tighten_pauses(seg, span, words, 0, 4, regions) == [seg]


def test_missing_regions_untouched():
    span, seg = _seg(None)                     # older cache: no VAD regions
    assert tighten_pauses(seg, span, WORDS, 0, 4, None) == [seg]


def test_restore_pause_gives_it_back():
    """restore_pause on the tightened (resumed-speech) part moves its in-edge back
    out, recovering the compressed silence — the split ids compose with the log."""
    span, seg = _seg(REGIONS)
    parts = tighten_pauses(seg, span, WORDS, 0, 4, REGIONS)
    right_before = parts[1].source_in_s
    ctx = EditContext({"1": WORDS}, {0: span}, _assets(), 30)
    post, log, _ = apply_edit_log(parts, [{"id": 1, "kind": "restore_pause",
                                        "seg_id": "0:p0", "edge": "in", "ms": 400}], ctx)
    assert log[0]["status"] == "applied", log
    right_after = next(s for s in post if s.seg_id == "0:p0").source_in_s
    assert right_after < right_before - 1e-6, (right_after, right_before)   # pause given back
    assert abs(right_after - (right_before - 0.4)) < 1e-6, right_after


def test_drifted_word_shrinks_gap_instead_of_veto():
    """A selected word drifting into a long gap must shrink the usable silence,
    not veto the compression."""
    words = _spoken([("a", 1.0, 1.4), ("drift", 5.8, 6.4), ("b", 6.5, 7.5)])
    regions = [(1.0, 1.4), (6.0, 8.0)]        # raw gap [1.4, 6.0] = 4.6s
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=3, text="a drift b", para_end=False)
    seg = build_segment("1", span, words, 0, 3, 0.9, _assets(), regions=regions)
    parts = tighten_pauses(seg, span, words, 0, 3, regions)
    assert len(parts) == 2, parts
    assert abs(parts[0].source_out_s - 1.4) < 1e-6, parts[0].source_out_s
    assert abs(parts[1].source_in_s - (5.8 - PAUSE_KEEP_S)) < 1e-6, parts[1].source_in_s


def test_monster_word_end_clamped_at_asr():
    """Whisper's pathological word ends (an 8.8s 'it' spanning a pause) are capped
    at the word's own VAD region, so they cannot veto pause compression."""
    from graycut.asr import clamp_word_end
    regions = [(10.0, 11.2), (14.8, 20.0)]
    assert clamp_word_end(11.08, 19.9, regions) <= 11.3
    assert clamp_word_end(15.0, 15.4, regions) == 15.4


def test_words_starting_just_after_their_region_are_kept():
    raw = {"segments": [{"words": [
        {"word": " I", "start": 20.30, "end": 20.66},
        {"word": " Here's", "start": 25.72, "end": 26.36}]}],
        "_regions": [[16.398, 20.190], [20.608, 22.013], [22.49, 25.44]]}
    with tempfile.TemporaryDirectory() as directory:
        atomic_write(asr_cache_path(Path(directory), "sha"), raw)
        spoken, _ = transcribe("1", "unused.wav", "sha", "", Path(directory))
    assert [w.text for w in spoken] == [" I", " Here's"], spoken


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
