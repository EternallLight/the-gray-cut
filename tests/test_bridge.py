"""FIX 11 — bridge a short uncovered sentence between same-take neighbours.

Whisper routinely eats a 2-3 word sentence at a fast transition ('Same tool.' →
'tool,'), leaving too little for any coverage gate. The words are still on the
take, in the gap between the neighbouring clips — keep that gap as a butted,
review-marked bridge segment instead of cutting the sentence out mid-thought.

    uv run python tests/test_bridge.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.models import EditSegment, Sentence
from graycut.trim import _bridge_uncovered


def _seg(span_id, a, i, o, seg_id=None):
    return EditSegment(asset_id=a, span_id=span_id, source_in_s=i, source_out_s=o,
                       handle_before_ms=100, handle_after_ms=240, confidence=0.9,
                       reasons=[], markers=[], alternates=[],
                       seg_id=seg_id or str(span_id))


def _spans():
    # span 10 = "Same tool." (2 tokens) sits uncovered between covered 9 and 11
    return [Sentence(9, 0, 0, 8, text="…scared of what it meant for his creativity."),
            Sentence(10, 0, 8, 10, text="Same tool."),
            Sentence(11, 0, 10, 14, text="Two completely different experiences.")]


def test_short_uncovered_span_is_bridged():
    out = [_seg(9, "1", 60.0, 65.06), _seg(11, "1", 67.08, 70.0)]
    regions = {"1": [(58.0, 65.2), (66.3, 68.4)]}          # voice in the gap (the eaten read)
    got = _bridge_uncovered(out, _spans(), regions)
    assert [s.span_id for s in got] == [9, 10, 11]
    b = got[1]
    assert (b.source_in_s, b.source_out_s) == (65.06, 67.08)   # butted: no re-cut inside the gap
    assert b.markers == ["bridged-gap"] and b.seg_id == "10"
    assert "Same tool." in b.reasons[0]


def test_gap_too_long_not_bridged():
    out = [_seg(9, "1", 60.0, 65.0), _seg(11, "1", 69.5, 72.0)]    # 4.5s > BRIDGE_MAX_S
    got = _bridge_uncovered(out, _spans(), {"1": [(58.0, 71.0)]})
    assert [s.span_id for s in got] == [9, 11]


def test_cross_asset_neighbours_not_bridged():
    out = [_seg(9, "1", 60.0, 65.0), _seg(11, "2", 66.0, 70.0)]
    got = _bridge_uncovered(out, _spans(), {"1": [(58.0, 70.0)], "2": [(58.0, 70.0)]})
    assert [s.span_id for s in got] == [9, 11]


def test_silent_gap_not_bridged():
    """No VAD speech in the gap -> the sentence was not read there; don't keep dead air."""
    out = [_seg(9, "1", 60.0, 65.0), _seg(11, "1", 67.0, 70.0)]
    got = _bridge_uncovered(out, _spans(), {"1": [(58.0, 65.1), (66.95, 70.0)]})
    assert [s.span_id for s in got] == [9, 11]


def test_long_uncovered_sentence_not_bridged():
    """A long sentence missing is a real coverage failure — surface it, don't paper over."""
    spans = [Sentence(9, 0, 0, 8, text="a"), Sentence(10, 0, 8, 20, text="a long sentence"),
             Sentence(11, 0, 20, 24, text="b")]
    out = [_seg(9, "1", 60.0, 65.0), _seg(11, "1", 66.5, 70.0)]
    got = _bridge_uncovered(out, spans, {"1": [(58.0, 70.0)]})
    assert [s.span_id for s in got] == [9, 11]


def test_bridge_lands_after_last_part_of_prev_span():
    """Neighbour split into pause parts -> the bridge butts against the LAST part."""
    out = [_seg(9, "1", 60.0, 62.0), _seg(9, "1", 63.0, 65.06, seg_id="9:p0"),
           _seg(11, "1", 67.08, 70.0)]
    got = _bridge_uncovered(out, _spans(), {"1": [(58.0, 70.0)]})
    assert [s.seg_id for s in got] == ["9", "9:p0", "10", "11"]
    assert got[2].source_in_s == 65.06


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
