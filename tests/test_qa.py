"""Output QA (chunked-whisper defect census): pure functions + no-ASR run_qa
end-to-ends off a pre-seeded cache. Runs on a bare checkout:

    uv run python tests/test_qa.py
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.qa import (QAStaleRender, census, chunk_bounds, collapse_loops, coverage,
                        run_qa, script_adjacent_doubles, script_gram_counts,
                        timeline_sig)


def w(word, s, e):
    return {"w": word, "s": s, "e": e}


def test_chunk_bounds():
    # split at a VAD gap before hitting 45s; short tail region joins the last chunk
    regions = [(0.0, 30.0), (30.5, 60.0), (61.0, 70.0)]
    bounds = chunk_bounds(regions, duration=72.0, max_s=45.0)
    assert bounds[0][0] == 0.0 and bounds[-1][1] == 72.0
    assert all(b1 - b0 <= 45.0 + 1e-6 for b0, b1 in bounds), bounds
    assert all(abs(a1 - b0) < 1e-6 for (_, a1), (b0, _) in zip(bounds, bounds[1:])), bounds
    # one continuous speech region (or the silencedetect whole-file fallback,
    # vad.py:44) has NO gap to split at -> forced equal splits, never a 120s chunk
    forced = chunk_bounds([(0.0, 120.0)], 120.0, max_s=45.0)
    assert len(forced) == 3 and all(abs((b1 - b0) - 40.0) < 1e-6 for b0, b1 in forced), forced
    # no regions at all: still bounded chunks over the whole duration
    bare = chunk_bounds([], 100.0, max_s=45.0)
    assert bare[0][0] == 0.0 and bare[-1][1] == 100.0
    assert all(b1 - b0 <= 45.0 + 1e-6 for b0, b1 in bare), bare


def test_collapse_loops():
    # >3 consecutive reps of a 1-gram collapse to one, count reported
    words = [w("a", i * 0.2, i * 0.2 + 0.1) for i in range(6)] + [w("done", 2.0, 2.1)]
    out, dropped = collapse_loops(words)
    assert [x["w"] for x in out] == ["a", "done"] and dropped == 5
    # 3 reps or fewer survive (a real stutter is a defect, not a hallucination)
    words = [w("go", 0.0, 0.1), w("go", 0.2, 0.3), w("go", 0.4, 0.5)]
    out, dropped = collapse_loops(words)
    assert len(out) == 3 and dropped == 0


def test_census_repeats_and_silence():
    spans = [SimpleNamespace(span_id=0, text="if you want to trade if you want to caffeinate"),
             SimpleNamespace(span_id=1, text="It was very very good.")]
    counts = script_gram_counts(spans)
    assert counts[("if", "you", "want", "to")] == 2
    assert script_adjacent_doubles(spans) == {"very"}
    words = ([w(x, 1.0 + i * 0.3, 1.2 + i * 0.3) for i, x in
              enumerate("the reconciliation can grind".split())] +
             [w(x, 9.0 + i * 0.3, 9.2 + i * 0.3) for i, x in
              enumerate("the reconciliation can grind".split())] +
             [w(x, 20.0 + i * 0.3, 20.2 + i * 0.3) for i, x in
              enumerate("if you want to trade if you want to caffeinate".split())])
    regions = [(1.0, 2.4), (9.0, 10.4), (20.0, 23.5)]
    cen = census(words, regions, counts, script_doubles=frozenset(), duration=30.0)
    assert any(r["run"].startswith("the reconciliation") for r in cen["phrase-repeat"]), cen
    assert not any("if you want" in r["run"] for r in cen["phrase-repeat"]), cen  # scripted x2
    assert [2.4, 6.6] in cen["silence"], cen                 # gap before the 9.0 region
    assert [23.5, 6.5] in cen["silence"], cen                # TRAILING silence to duration
    # a repeat whose second occurrence is the transcript's FINAL gram is still seen
    tail = ([w(x, i * 0.3, i * 0.3 + 0.2) for i, x in
             enumerate("alpha beta gamma delta stop".split())] +
            [w(x, 3.0 + i * 0.3, 3.2 + i * 0.3) for i, x in
             enumerate("alpha beta gamma delta".split())])
    cen_tail = census(tail, [(0.0, 5.0)], {}, frozenset(), 5.0)
    assert any(r["run"].startswith("alpha beta") for r in cen_tail["phrase-repeat"]), cen_tail
    # consecutive duplicated word inside 1s = word-repeat, UNLESS the script doubles it;
    # entries carry the word so the review row can show it
    dup = [w("plan", 0.0, 0.2), w("plan", 0.5, 0.7), w("very", 2.0, 2.2), w("very", 2.4, 2.6)]
    cen2 = census(dup, [(0.0, 3.0)], {}, script_doubles={"very"}, duration=3.0)
    assert cen2["word-repeat"] == [{"t": 0.0, "word": "plan"}], cen2   # "very very" scripted


def test_coverage_fuzzy_and_uncovered_skip():
    spans = [
        SimpleNamespace(span_id=0, text="It costs thirty dollars today and nothing else happened after that."),
        SimpleNamespace(span_id=1, text="This sentence was recorded and then lost entirely."),
        SimpleNamespace(span_id=2, text="Never recorded at all by anyone speaking."),
        SimpleNamespace(span_id=3, text="Too short."),
    ]
    # span 0 spoken with the numeral as digits ("$30") — one divergent token in a
    # long sentence; the fuzzy ratio (2*9 common / 21 total = 0.857) must count it
    # as spoken. (A sentence that is MOSTLY a rewritten number phrase can still read
    # as missing — the human verifies; QA never edits.)
    words = [w(x, i * 0.3, i * 0.3 + 0.2) for i, x in
             enumerate("it costs $30 today and nothing else happened after that".split())]
    cov = coverage(spans, words, covered_span_ids={0, 1})
    assert cov["sentences"] == 2, cov            # span 2 uncovered (skipped), span 3 <4 tokens
    assert cov["spoken_in_output"] == 1, cov
    assert cov["missing"][0]["span_id"] == 1 and 0.0 <= cov["missing"][0]["best"] < 0.66


def test_census_masks_external_ranges():
    # a silent external at [2,5] must not read as a qa-silence defect, while an
    # equally long unmasked silence elsewhere still does
    regions = [(0.0, 2.0), (5.0, 6.0), (9.0, 10.0)]
    iss = census([], regions, {}, duration=10.0, masked=[(2.0, 5.0)])
    assert iss["silence"] == [[6.0, 3.0]], iss
    un = census([], regions, {}, duration=10.0)
    assert [2.0, 3.0] in un["silence"] and [6.0, 3.0] in un["silence"], un
    # a silence straddling the mask flags only its outside pieces
    strad = census([], [(0.0, 1.0), (7.0, 10.0)], {}, duration=10.0, masked=[(2.0, 5.0)])
    assert strad["silence"] == [[1.0, 1.0], [5.0, 2.0]], strad
    # sub-threshold leftovers after masking are dropped
    tiny = census([], [(0.0, 1.8), (5.2, 10.0)], {}, duration=10.0, masked=[(2.0, 5.0)])
    assert tiny["silence"] == [], tiny


def test_census_masks_external_words():
    # a word the external clip happens to carry must not pair into a repeat
    ws = [w("go", 1.0, 1.2), w("go", 2.1, 2.3)]
    assert census(ws, [(0.0, 6.0)], {}, masked=[(2.0, 5.0)])["word-repeat"] == []
    assert census(ws, [(0.0, 6.0)], {})["word-repeat"] != []


def test_run_qa_masks_silent_external():
    with tempfile.TemporaryDirectory() as td:
        proj, mp4, sha, spans, segs = _seeded_project(td)
        # splice a silent 3s external after the speech: output is now 6s with a
        # speechless tail; the masked census must stay clean and the external's
        # null span must never enter coverage
        segs = segs + [SimpleNamespace(seg_id="ext:1", span_id=None, kind="external",
                                       asset_id="ext-logo-aa", source_in_s=0.0,
                                       source_out_s=3.0)]
        (proj / "cache" / "qa" / f"{sha[:16]}.json").write_text(json.dumps(
            {"regions": [[0.0, 3.0]],
             "words": [w(x, i * 0.3, i * 0.3 + 0.2) for i, x in
                       enumerate("hello world this is the whole rendered cut".split())],
             "duration": 6.0}))
        rep = run_qa(str(mp4), spans, segs, str(proj), log=lambda *a: None,
                     require_stamp=False)
        assert rep["census"]["silence"] == [], rep["census"]
        assert rep["coverage"] == {"sentences": 1, "spoken_in_output": 1, "missing": []}


def test_timeline_sig_includes_asset_content():
    segs = [SimpleNamespace(seg_id="ext:1", span_id=None, asset_id="e",
                            source_in_s=0.0, source_out_s=3.0)]
    old = timeline_sig(segs, 30, {"e": SimpleNamespace(sha256="aaa")})
    new = timeline_sig(segs, 30, {"e": SimpleNamespace(sha256="bbb")})
    assert old != new, "an in-place content swap must invalidate the signature"
    assert old == timeline_sig(segs, 30, {"e": SimpleNamespace(sha256="aaa")})


def test_timeline_sig_stability():
    segs = [SimpleNamespace(seg_id="0", span_id=0, asset_id="1",
                            source_in_s=1.0, source_out_s=2.0)]
    a = timeline_sig(segs)
    assert a == timeline_sig(list(segs)) and len(a) == 64
    assert a != timeline_sig([SimpleNamespace(seg_id="0", span_id=0, asset_id="1",
                                              source_in_s=1.0, source_out_s=2.5)])


def _seeded_project(td):
    """A project dir with a fake mp4 + pre-seeded QA transcript cache, so run_qa
    never imports mlx / calls ffmpeg. Returns (proj, mp4, sha, spans, segs)."""
    proj = Path(td)
    mp4 = proj / "cut.mp4"
    mp4.write_bytes(b"not really an mp4 - cache hit means nobody probes it")
    sha = hashlib.sha256(mp4.read_bytes()).hexdigest()
    qa_cache = proj / "cache" / "qa"
    qa_cache.mkdir(parents=True)
    words = [w(x, i * 0.3, i * 0.3 + 0.2) for i, x in
             enumerate("hello world this is the whole rendered cut".split())]
    (qa_cache / f"{sha[:16]}.json").write_text(
        json.dumps({"regions": [[0.0, 3.0]], "words": words, "duration": 3.2}))
    spans = [SimpleNamespace(span_id=0, text="Hello world this is the whole rendered cut.")]
    segs = [SimpleNamespace(seg_id="0", span_id=0, asset_id="1", kind="speech",
                            source_in_s=0.0, source_out_s=3.0)]
    return proj, mp4, sha, spans, segs


def test_run_qa_cache_hit_no_asr():
    with tempfile.TemporaryDirectory() as td:
        proj, mp4, sha, spans, segs = _seeded_project(td)
        # no render_stamp.json in this bundle -> the explicit opt-out is required
        rep = run_qa(str(mp4), spans, segs, str(proj), log=lambda *a: None,
                     require_stamp=False)
        assert rep["coverage"] == {"sentences": 1, "spoken_in_output": 1, "missing": []}
        assert rep["census"]["phrase-repeat"] == [] and rep["census"]["word-repeat"] == []
        assert rep["timeline_sig"] == timeline_sig(segs) and rep["mp4_sha"] == sha
        assert rep["stamp_verified"] is False
        saved = json.loads((proj / "qa_report.json").read_text())
        assert saved == rep                                  # atomic_write persisted it


def test_run_qa_render_stamp():
    with tempfile.TemporaryDirectory() as td:
        proj, mp4, sha, spans, segs = _seeded_project(td)
        # no stamp at all + default require_stamp -> refuse (the app/RPC path must
        # never QA a file nothing vouches for)
        try:
            run_qa(str(mp4), spans, segs, str(proj), log=lambda *a: None)
            raise AssertionError("unstamped mp4 must raise under require_stamp")
        except QAStaleRender as e:
            assert "no render stamp" in str(e)
        # stamp matches the mp4 AND the current timeline -> verified report
        (proj / "render_stamp.json").write_text(json.dumps(
            {"mp4": str(mp4), "mp4_sha": sha, "timeline_sig": timeline_sig(segs)}))
        rep = run_qa(str(mp4), spans, segs, str(proj), log=lambda *a: None)
        assert rep["stamp_verified"] is True
        # stamp matches the mp4 but the timeline moved on (an edit) -> refuse, cheaply,
        # BEFORE any transcription would start — regardless of require_stamp
        (proj / "render_stamp.json").write_text(json.dumps(
            {"mp4": str(mp4), "mp4_sha": sha, "timeline_sig": "an-older-geometry"}))
        for strict in (True, False):
            try:
                run_qa(str(mp4), spans, segs, str(proj), log=lambda *a: None,
                       require_stamp=strict)
                raise AssertionError("stale render must raise QAStaleRender")
            except QAStaleRender as e:
                assert "re-render" in str(e)
        # stamp for a DIFFERENT mp4 (external/legacy render): refused by default,
        # allowed unverified with the explicit opt-out
        (proj / "render_stamp.json").write_text(json.dumps(
            {"mp4": "/elsewhere/other.mp4", "mp4_sha": "0" * 64,
             "timeline_sig": "whatever"}))
        try:
            run_qa(str(mp4), spans, segs, str(proj), log=lambda *a: None)
            raise AssertionError("foreign stamp must raise under require_stamp")
        except QAStaleRender:
            pass
        rep = run_qa(str(mp4), spans, segs, str(proj), log=lambda *a: None,
                     require_stamp=False)
        assert rep["stamp_verified"] is False


if __name__ == "__main__":
    test_chunk_bounds()
    test_collapse_loops()
    test_census_repeats_and_silence()
    test_census_masks_external_ranges()
    test_census_masks_external_words()
    test_coverage_fuzzy_and_uncovered_skip()
    test_timeline_sig_stability()
    test_timeline_sig_includes_asset_content()
    test_run_qa_cache_hit_no_asr()
    test_run_qa_render_stamp()
    test_run_qa_masks_silent_external()
    print("test_qa ok")
