"""Review-queue data assembly (Phase 7): the five human-eyes sources aggregate
into one keyed, seekable list; mark-as-reviewed keys are stable. Pure synthetic —
runs on a bare checkout:

    uv run python tests/test_review.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from dataclasses import asdict
from unittest.mock import patch

from graycut import reconciler
from graycut.autoscript import (clean_sentences, collapse_repeats,
                                drop_abandoned_takes, split_sentences)
from graycut.edits import EditContext
from graycut.models import Attempt, EditSegment, SpokenToken
from graycut.review import assemble
from graycut.script_norm import normalize_script
from graycut.words import corrected_by_asset
from test_tracks import NarrationTranscriptTests

SEGS = [
    {"span_id": 0, "confidence": 0.42, "markers": ["low-confidence"], "timeline_start": {"num": 0, "den": 30}},
    {"span_id": 1, "confidence": 0.97, "markers": ["ad-lib", "possible-retake"], "timeline_start": {"num": 300, "den": 30}},
    {"span_id": 2, "confidence": 0.9, "markers": ["trimmed-restart"], "timeline_start": {"num": 600, "den": 30}},
    {"span_id": 2, "seg_id": "2:p0", "confidence": 0.9, "markers": ["pause-tightened"],
     "timeline_start": {"num": 900, "den": 30}},                        # resumed-speech split part
    {"span_id": 4, "seg_id": "4", "confidence": 0.9, "markers": ["rescued-paraphrase"],
     "timeline_start": {"num": 1200, "den": 30}},                       # FIX 8 paraphrase rescue
]
SPANS = [{"span_id": i, "text": f"sentence {i}"} for i in range(5)]     # span 3 uncovered, span 4 rescued
EDIT_LOG = [{"id": 5, "kind": "adjust", "status": "orphaned", "note": "no segment 9"},
            {"id": 6, "kind": "mark", "status": "applied", "note": ""}]


def test_all_sources_all_appear():
    out = assemble(SEGS, SPANS, EDIT_LOG, reviewed=set())
    kinds = sorted(i["kind"] for i in out["items"])
    assert kinds == ["ad-lib", "low-confidence",
                     "orphaned-op", "pause-tightened", "possible-retake",
                     "rescued-paraphrase", "trimmed-restart", "uncovered"], kinds


def test_trimmed_restart_surfaces():
    out = assemble(SEGS, SPANS, EDIT_LOG, reviewed=set())
    tr = next(i for i in out["items"] if i["kind"] == "trimmed-restart")
    assert tr["key"] == "trimmed-restart:2" and tr["span_id"] == 2
    assert tr["at_s"] == 20.0                                          # 600/30 = 20.0s


def test_possible_retake_surfaces():
    out = assemble(SEGS, SPANS, EDIT_LOG, reviewed=set())
    item = next(i for i in out["items"] if i["kind"] == "possible-retake")
    assert item["key"] == "possible-retake:1" and item["at_s"] == 10.0


def test_pause_tightened_surfaces():
    """FIX 3: a split part carries pause-tightened; keyed by seg_id (a span may
    hold several), seek lands on the tightened join."""
    out = assemble(SEGS, SPANS, EDIT_LOG, reviewed=set())
    pt = next(i for i in out["items"] if i["kind"] == "pause-tightened")
    assert pt["key"] == "pause-tightened:2:p0" and pt["span_id"] == 2
    assert pt["at_s"] == 30.0                                          # 900/30 = 30.0s


def test_rescued_paraphrase_surfaces():
    """FIX 8: a rescued span rides the same review queue as uncovered (span-keyed,
    seekable) so the human still eyeballs the auto-recovered paraphrase."""
    out = assemble(SEGS, SPANS, EDIT_LOG, reviewed=set())
    rp = next(i for i in out["items"] if i["kind"] == "rescued-paraphrase")
    assert rp["key"] == "rescued-paraphrase:4" and rp["span_id"] == 4
    assert rp["at_s"] == 40.0                                          # 1200/30 = 40.0s
    assert not any(i["kind"] == "uncovered" and i["span_id"] == 4 for i in out["items"])


def test_seek_times_and_span_ids():
    out = assemble(SEGS, SPANS, EDIT_LOG, reviewed=set())
    lc = next(i for i in out["items"] if i["kind"] == "low-confidence")
    ad = next(i for i in out["items"] if i["kind"] == "ad-lib")
    unc = next(i for i in out["items"] if i["kind"] == "uncovered")
    assert lc["at_s"] == 0.0 and lc["span_id"] == 0
    assert ad["at_s"] == 10.0 and ad["span_id"] == 1                    # 300/30 = 10.0s
    assert unc["at_s"] is None and unc["span_id"] == 3                  # uncovered can't seek


def test_reviewed_key_is_stable_and_uncounted():
    key = "ad-lib:1"
    out = assemble(SEGS, SPANS, EDIT_LOG, reviewed={key})
    ad = next(i for i in out["items"] if i["key"] == key)
    assert ad["reviewed"] is True
    assert out["counts"].get("ad-lib", 0) == 0                          # reviewed -> not counted
    assert out["counts"]["total"] == 7


def test_qa_items_fresh():
    qa = {"timeline_sig": "SIG", "mp4": "/x/cut.mp4", "mp4_sha": "ab" * 32,
          "stamp_verified": True,
          "census": {"word-repeat": [{"t": 3.4, "word": "plan"}],
                     "phrase-repeat": [{"t": 12.5, "run": "the reconciliation can grind"}],
                     "silence": [[100.0, 2.3]]},
          "coverage": {"sentences": 5, "spoken_in_output": 4,
                       "missing": [{"span_id": 0, "text": "sentence 0", "best": 0.41}]}}
    out = assemble(SEGS, SPANS, [], reviewed=set(), qa_report=qa, qa_sig="SIG")
    kinds = {i["kind"] for i in out["items"]}
    assert {"qa-missing", "qa-repeat", "qa-silence"} <= kinds, kinds
    miss = next(i for i in out["items"] if i["kind"] == "qa-missing")
    assert miss["key"] == "qa-missing:0" and miss["span_id"] == 0
    assert miss["at_s"] == 0.0          # seeks to span 0's segment (SEGS[0] starts at 0)
    reps = [i for i in out["items"] if i["kind"] == "qa-repeat"]
    assert len(reps) == 2, reps         # BOTH repeat classes surface: phrase AND word
    phrase = next(i for i in reps if i["key"] == "qa-repeat:12.5")
    assert phrase["at_s"] == 12.5
    word = next(i for i in reps if i["key"] == "qa-repeat:w3.4")
    assert word["at_s"] == 3.4 and "plan" in word["text"]
    sil = next(i for i in out["items"] if i["kind"] == "qa-silence")
    assert sil["key"] == "qa-silence:100.0" and sil["at_s"] == 100.0 and "2.3" in sil["detail"]
    assert not any(i["kind"] == "qa-stale" for i in out["items"])


def test_qa_items_stale():
    qa = {"timeline_sig": "OLD", "mp4": "/x/cut.mp4", "mp4_sha": "ab" * 32,
          "stamp_verified": True,
          "census": {"word-repeat": [], "phrase-repeat": [{"t": 1.0, "run": "x y z w"}],
                     "silence": []},
          "coverage": {"sentences": 1, "spoken_in_output": 0,
                       "missing": [{"span_id": 0, "text": "s", "best": 0.1}]}}
    out = assemble(SEGS, SPANS, [], reviewed=set(), qa_report=qa, qa_sig="NEW")
    kinds = [i["kind"] for i in out["items"] if i["kind"].startswith("qa")]
    assert kinds == ["qa-stale"], kinds          # stale report -> ONE item, no stale detail rows


def test_qa_items_unverified():
    # a CLI --allow-unverified report: sig may even match, but nothing vouched the
    # MP4 -> collapse to one warning, never fresh-looking rows
    qa = {"timeline_sig": "SIG", "mp4": "/x/cut.mp4", "mp4_sha": "ab" * 32,
          "stamp_verified": False,
          "census": {"word-repeat": [], "phrase-repeat": [], "silence": [[1.0, 2.0]]},
          "coverage": {"sentences": 1, "spoken_in_output": 1, "missing": []}}
    out = assemble(SEGS, SPANS, [], reviewed=set(), qa_report=qa, qa_sig="SIG")
    kinds = [i["kind"] for i in out["items"] if i["kind"].startswith("qa")]
    assert kinds == ["qa-stale"], kinds
    detail = next(i for i in out["items"] if i["kind"] == "qa-stale")["detail"]
    assert "unverified" in detail, detail


def test_qa_absent_is_noop():
    out = assemble(SEGS, SPANS, [], reviewed=set())
    assert not any(i["kind"].startswith("qa") for i in out["items"])


def test_pacing_suggestion_surfaces_with_seek():
    out = assemble(SEGS, SPANS, EDIT_LOG, reviewed=set(),
                   pacing=[{"span_id": 1, "reason": "aside"},
                           {"span_id": 3, "reason": "aside"}])          # 3 is uncovered -> skipped
    ps = [i for i in out["items"] if i["kind"] == "pacing-suggestion"]
    assert len(ps) == 1 and ps[0]["key"] == "pacing:1" and ps[0]["at_s"] == 10.0  # 300/30
    assert "optional drop" in ps[0]["detail"]


def test_dropped_span_not_resurfaced_as_uncovered():
    out = assemble(SEGS, SPANS, EDIT_LOG, reviewed=set(),
                   dropped_spans=frozenset({3}))
    assert not any(i["kind"] == "uncovered" for i in out["items"])


def test_keep_exactly_span_never_suggested():
    segs = [dict(SEGS[1], markers=["keep-exactly"])]
    out = assemble(segs, SPANS, [], reviewed=set(),
                   pacing=[{"span_id": 1, "reason": "aside"}])
    assert not any(i["kind"] == "pacing-suggestion" for i in out["items"])


def test_reviewed_pacing_key_uncounted():
    out = assemble(SEGS, SPANS, [], reviewed={"pacing:1"},
                   pacing=[{"span_id": 1, "reason": "aside"}])
    assert out["counts"].get("pacing-suggestion", 0) == 0


# ---- derived-script notes (script-free mode): synthetic takes, no fixtures ----


def _spoken(text, t0, asset_id):
    return [SpokenToken(idx=i, asset_id=asset_id, start=t0 + i * 0.4,
                        end=t0 + i * 0.4 + 0.35, text=w, confidence=0.9)
            for i, w in enumerate(text.split())]


def _sentences(text, t0, asset_id):
    return clean_sentences(split_sentences(_spoken(text, t0, asset_id)))


def _ambiguous_note():
    """A pair scoring in the 65-75 band: both reads kept, one note raised."""
    sents = _sentences("The reconciliation can grind for hours. The reconciliation stalls.",
                       1.0, "A")
    kept, notes = collapse_repeats(sents)
    assert len(kept) == 2, "ambiguous pair must keep BOTH reads"
    assert [n.kind for n in notes] == ["ambiguous_repeat"], notes
    return asdict(notes[0])


def _abandoned_note():
    line = "The reconciliation can grind for hours."
    kept, notes = drop_abandoned_takes(_sentences(line, 2.0, "A") + _sentences(line, 40.0, "B"))
    assert len(kept) == 1 and [n.kind for n in notes] == ["abandoned_take"], notes
    return asdict(notes[0])


# take A's audio, 1.0s-3.5s of source, landing at 50.0s on the timeline
NOTE_SEGS = [{"span_id": 7, "seg_id": "7", "asset_id": "A", "confidence": 0.9, "markers": [],
              "source_in": {"num": 30, "den": 30}, "source_out": {"num": 105, "den": 30},
              "timeline_start": {"num": 1500, "den": 30}}]
NOTE_SPANS = [{"span_id": 7, "text": "The reconciliation can grind for hours."}]


def test_ambiguous_repeat_reaches_the_queue():
    out = assemble(NOTE_SEGS, NOTE_SPANS, [], reviewed=set(),
                   derived_notes=[_ambiguous_note()])
    item = next(i for i in out["items"] if i["kind"] == "ambiguous-repeat")
    assert item["key"] == "ambiguous-repeat:A:1.000"
    assert item["at_s"] == 50.0                                         # 1500/30, the kept read
    assert "below the 75 collapse threshold" in item["detail"]
    assert "A" in item["text"]
    assert out["counts"]["ambiguous-repeat"] == 1


def test_abandoned_take_is_one_item_naming_the_take():
    # the surviving segments come from take B; take A was dropped wholesale
    segs = [dict(NOTE_SEGS[0], asset_id="B")]
    out = assemble(segs, NOTE_SPANS, [], reviewed=set(),
                   derived_notes=[_abandoned_note()])
    items = [i for i in out["items"] if i["kind"] == "abandoned-take"]
    assert len(items) == 1, items
    assert items[0]["text"].startswith("take A")
    assert items[0]["at_s"] is None                                     # dropped: nothing to seek
    assert "dropped wholesale" in items[0]["detail"]


def test_derived_note_key_is_stable_and_uncounted_when_reviewed():
    note = _ambiguous_note()
    key = "ambiguous-repeat:A:1.000"
    out = assemble(NOTE_SEGS, NOTE_SPANS, [], reviewed={key}, derived_notes=[note])
    assert next(i for i in out["items"] if i["key"] == key)["reviewed"] is True
    assert out["counts"].get("ambiguous-repeat", 0) == 0


def test_scripted_project_gains_no_items():
    """A scripted project has no derived notes; the queue is byte-identical."""
    base = assemble(SEGS, SPANS, EDIT_LOG, reviewed=set())
    with_notes = assemble(SEGS, SPANS, EDIT_LOG, reviewed=set(), derived_notes=[])
    assert with_notes == base


def test_derived_note_outside_any_segment_has_no_seek():
    note = dict(_ambiguous_note(), asset_id="Z")
    out = assemble(NOTE_SEGS, NOTE_SPANS, [], reviewed=set(), derived_notes=[note])
    assert next(i for i in out["items"] if i["kind"] == "ambiguous-repeat")["at_s"] is None


def _story_keeping_first_line():
    case = NarrationTranscriptTests()
    case.setUp()
    spans, tokens = normalize_script("Open the door. Bring the cat.")
    words = [SpokenToken(i, "take", i + .1, i + .8, token.canonical, 1) for i, token in enumerate(tokens)]
    spoken = {"take": words}
    attempts = []
    for line in spans:
        window = reconciler._greedy_window(tokens[line.lo:line.hi], words, line.lo)
        attempts.append(Attempt("take", line.span_id, line.lo, line.hi, 1, 1,
                                matched_idxs=window.matched_idxs, matched_pairs=window.pairs))
    case.ctx = EditContext(spoken, {line.span_id: line for line in spans}, case.ctx.assets,
                           tokens=tokens, attempts=attempts)
    case.ctx.corrected = corrected_by_asset(attempts, tokens, case.ctx.span_by_id, spoken)
    case.base = [EditSegment("take", 0, 0, 3, 0, 0, 1, seg_id="story")]
    return case, case.open()


def _assert_second_line(server, read_inside_story):
    mapping = server.m_timeline_get({})["absorbed_spans"]
    uncovered = [item["key"] for item in server.m_review_get({})["items"] if item["kind"] == "uncovered"]
    assert mapping == ({"1": "story"} if read_inside_story else {}), mapping
    assert uncovered == ([] if read_inside_story else ["uncovered:1"]), uncovered


def _extend_story(server, delta_ms):
    server.m_edits_apply({"kind": "adjust", "seg_id": "story", "edge": "out", "delta_ms": delta_ms})


def test_dragging_a_clip_over_the_next_line_links_it_until_trimmed_or_corrected():
    case, server = _story_keeping_first_line()
    try:
        _assert_second_line(server, False)
        _extend_story(server, 3000)
        _assert_second_line(server, True)
        _extend_story(server, -3000)
        _assert_second_line(server, False)
        server._move_history(-1)
        _assert_second_line(server, True)
        cue = server.m_transcript_get({})["cues"][-1]
        assert cue["span_id"] == 1, cue
        server.m_transcript_correct({"id": cue["id"], "text": "Serve some tea.",
                                     "revision": server._session.history.revision})
        _assert_second_line(server, False)
        server._move_history(-1)
        _assert_second_line(server, True)
    finally:
        case.doCleanups()


def test_reads_inside_clips_are_matched_once_per_picture():
    case, server = _story_keeping_first_line()
    calls = []
    real = reconciler.reconcile

    def counted(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    try:
        _extend_story(server, 3000)
        with patch.object(reconciler, "reconcile", counted):
            server.m_timeline_get({})
            calls.clear()
            _assert_second_line(server, True)
            assert calls == [], len(calls)
            _extend_story(server, -1000)
            assert calls, "a clip edge that drops a word must match again"
            _assert_second_line(server, False)
            server._move_history(-1)
            _assert_second_line(server, True)
            words = server._last.st.spoken_by_asset["take"]
            words[3].text, words[5].text = "Fetch", "dog"
            _assert_second_line(server, False)
    finally:
        case.doCleanups()


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
