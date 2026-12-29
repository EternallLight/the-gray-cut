"""Benchmark math + xmeml parsing, on a tiny synthetic fixture (no media).

Pins the interval diff, take-choice agreement, and boundary-delta matching against
hand-computed answers so the scorer can't silently drift. The real cmux numbers are
an informational regression line (test_golden-style) and live in the report doc.

    uv run python tests/test_benchmark.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut import benchmark as B

# A minimal xmeml v4 video track: two clips of 1.mp4 and one of 2.mp4, timebase 30.
# in/out are SOURCE frames -> seconds = frame/30.
REF_XML = """<?xml version="1.0"?>
<xmeml version="4">
  <sequence>
    <rate><timebase>30</timebase><ntsc>TRUE</ntsc></rate>
    <media><video><track>
      <clipitem id="c1"><name>1.mp4</name><in>30</in><out>90</out></clipitem>
      <clipitem id="c2"><name>1.mp4</name><in>150</in><out>300</out></clipitem>
      <clipitem id="c3"><name>2.mp4</name><in>0</in><out>60</out></clipitem>
    </track></video></media>
  </sequence>
</xmeml>
"""


def _parse_ref():
    p = Path(tempfile.mkdtemp()) / "ref.xml"
    p.write_text(REF_XML)
    return B.parse_reference_xml(str(p))


def test_parse_reference_xml():
    clips = _parse_ref()
    assert len(clips) == 3
    assert clips[0].asset_id == "1" and abs(clips[0].in_s - 1.0) < 1e-9 and abs(clips[0].out_s - 3.0) < 1e-9
    assert clips[1].asset_id == "1" and abs(clips[1].in_s - 5.0) < 1e-9 and abs(clips[1].out_s - 10.0) < 1e-9
    assert clips[2].asset_id == "2" and abs(clips[2].out_s - 2.0) < 1e-9


def test_interval_math():
    assert B._union_len([(0, 2), (1, 3)]) == 3.0                 # overlap merged -> [0,3]
    assert B._union_len([(0, 1), (2, 3)]) == 2.0                 # disjoint
    assert B._subtract_len([(0, 4)], [(1, 2)]) == 3.0            # 4 - 1 overlap
    assert B._subtract_len([(0, 2)], [(3, 4)]) == 2.0            # no overlap
    assert B._subtract_len([(0, 2)], [(0, 5)]) == 0.0            # fully covered


def test_kept_source_diff():
    ref = _parse_ref()                          # 1:[1,3]+[5,10]=7s, 2:[0,2]=2s -> 9s
    # engine keeps 1:[0,3] (extends past ref start+end), 2:[0,1]; span_ids arbitrary
    eng = [("1", 0, 0.0, 3.0), ("2", 1, 0.0, 1.0)]
    k = B.kept_source_diff(ref, eng)
    assert k["reference_kept_s"] == 9.0
    assert k["engine_kept_s"] == 4.0
    # engine-only: 1:[0,1) not in ref (ref starts at 1) = 1.0s ; 2:[0,1] fully in ref = 0
    assert k["engine_only_s"] == 1.0
    # reference-only: 1:[5,10]=5 + 2:[1,2]=1 = 6.0 ; (1:[1,3] fully covered by eng[0,3])
    assert k["reference_only_s"] == 6.0


def test_take_choice_agreement():
    ref = _parse_ref()
    # engine covers ref clip0 (1:[1,3]) fully and ref clip2 (2:[0,2]) fully, but not clip1
    eng = [("1", 0, 0.5, 3.5), ("2", 1, 0.0, 2.0)]
    tc = B.take_choice_agreement(ref, eng)
    assert tc["reference_clips"] == 3
    assert tc["agree"] == 2                       # clip0 and clip2 covered >=50%, clip1 not
    assert abs(tc["agreement_frac"] - 2 / 3) < 1e-3


def test_boundary_deltas_and_class_split():
    ref = _parse_ref()                            # heads at 1.0, 5.0, 0.0 ; tails 3.0, 10.0, 2.0
    # engine: near clip0 head/tail (span 0 = sentence), near clip2 (span 1 = paragraph)
    eng = [("1", 0, 0.9, 3.2), ("2", 1, 0.1, 2.25)]
    cls = {0: False, 1: True}                     # span 0 sentence-end, span 1 paragraph-end
    bd = B.boundary_deltas(ref, eng, cls)
    # clip0 head: 0.9-1.0 = -0.1s ; clip0 tail: 3.2-3.0 = +0.2s (sentence)
    # clip2 head: 0.1-0.0 = +0.1s ; clip2 tail: 2.25-2.0 = +0.25s (paragraph)
    # clip1 (1:[5,10]) nearest eng edge is >1.5s away -> excluded
    assert bd["tail"]["all"]["n"] == 2
    assert bd["tail"]["sentence"]["n"] == 1 and abs(bd["tail"]["sentence"]["median_ms"] - 200) < 1
    assert bd["tail"]["paragraph"]["n"] == 1 and abs(bd["tail"]["paragraph"]["median_ms"] - 250) < 1
    assert bd["head"]["all"]["n"] == 2


def test_boundary_deltas_no_script_omits_class():
    ref = _parse_ref()
    eng = [("1", 0, 0.9, 3.2)]
    bd = B.boundary_deltas(ref, eng, None)
    assert "sentence" not in bd["tail"] and bd["tail"]["all"]["n"] == 1


def test_score_headline():
    ref = _parse_ref()
    eng = [("1", 0, 0.0, 3.0), ("2", 1, 0.0, 1.0)]
    rep = B.score(ref, eng)
    assert rep["mismatched_seconds"] == rep["kept_source"]["engine_only_s"] + rep["kept_source"]["reference_only_s"]


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
