"""Pacing-suggestion detector: deterministic, script-derived, at most one
suggestion per span. Pure synthetic — runs on a bare checkout:

    uv run python tests/test_pacing.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.models import Sentence
from graycut.pacing import suggest


def _sp(i, text):
    return Sentence(span_id=i, section_idx=0, lo=0, hi=8, text=text)


def test_parenthetical_flagged():
    got = suggest([_sp(0, "(To be clear, I still use Premiere for color.)")])
    assert len(got) == 1 and got[0]["span_id"] == 0 and "parenthetical" in got[0]["reason"]


def test_aside_marker_flagged():
    got = suggest([_sp(0, "Side note: the engine never touches your sources.")])
    assert len(got) == 1 and "side note" in got[0]["reason"]


def test_near_duplicates_not_flagged():
    # removed class: 0/4 measured precision (evals/pacing_precision.py) —
    # scripted redundancy the human keeps must NOT be suggested for dropping
    a = _sp(0, "GSD comes out to about one hundred and three dollars per video.")
    b = _sp(7, "GSD comes out at about one hundred three dollars per video.")
    assert suggest([a, b]) == []


def test_short_and_plain_spans_untouched():
    assert suggest([_sp(0, "Same tool."), _sp(1, "Same tool."),
                    _sp(2, "A perfectly ordinary scripted sentence about caching.")]) == []


def test_one_suggestion_per_span():
    # parenthetical that also opens with an aside marker -> one item, parenthetical wins
    got = suggest([_sp(0, "(By the way, the hardest part was the alignment.)")])
    assert [d["span_id"] for d in got] == [0]
    assert "parenthetical" in got[0]["reason"]


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
