from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.edits import EditContext, apply_edit_log
from graycut.export_srt import word_cues, write_words_srt
from graycut.export_xmeml import TIMEBASE
from graycut.models import Asset, Attempt, EditSegment, Label, SpokenToken
from graycut.reconciler import reconcile, repair_heads
from graycut.script_norm import normalize_script
from graycut.words import WordStreamError, corrected_by_asset, output_words


def _asset(aid="1", duration=60.0):
    return Asset(id=aid, path=f"/m/{aid}.mp4", filename=f"{aid}.mp4", duration_s=duration,
                 r_frame_rate="30/1", avg_frame_rate="30/1", timebase=30, width=1920,
                 height=1080, audio_sample_rate=48000, audio_channels=1, sha256="x")


def _script(md):
    spans, tokens = normalize_script(md)
    return spans, tokens, {s.span_id: s for s in spans}


def _spoken(words, asset_id="1", step=0.5, start=0.0):
    out = []
    for i, text in enumerate(words):
        t = start + i * step
        out.append(SpokenToken(idx=i, asset_id=asset_id, start=t, end=t + 0.4,
                               text=text, confidence=0.9, label=Label.MATCH))
    return out


def _attempt(asset_id, span_id, pairs, spoken, **kw):
    idxs = [sp for _s, sp, _n in pairs]
    return Attempt(asset_id=asset_id, span_id=span_id,
                   spoken_lo=min(idxs), spoken_hi=max(sp + n for _s, sp, n in pairs),
                   mean_conf=0.9, coverage=kw.pop("coverage", 1.0),
                   matched_scr_idxs=[s for s, _sp, _n in pairs],
                   matched_idxs=idxs, matched_pairs=pairs,
                   selected=kw.pop("selected", True), **kw)


def _seg(asset_id="1", in_s=0.0, out_s=10.0, span_id=0, seg_id=None, external=False):
    return EditSegment(asset_id=asset_id, span_id=None if external else span_id,
                       source_in_s=in_s, source_out_s=out_s, handle_before_ms=0,
                       handle_after_ms=0, confidence=1.0,
                       kind="external" if external else "speech",
                       seg_id=seg_id or f"{asset_id}:{span_id}")


def _texts(records):
    return [r["text"] for r in records]


def test_script_wording_replaces_what_the_asr_heard():
    spans, tokens, by_id = _script("We shipped the grey cut today.\n")
    spoken = _spoken(["We", "shipped", "the", "gray", "cot", "today"])
    att = _attempt("1", 0, [(i, i, 1) for i in range(6)], spoken)
    corrected = corrected_by_asset([att], tokens, by_id, {"1": spoken})
    assert [w.text for w in corrected["1"]] == [
        "We", "shipped", "the", "grey", "cut", "today."], corrected["1"]

    assert corrected["1"][4].start == spoken[4].start


def test_head_repair_drops_the_weak_opening_match_from_the_word_stream():
    spans, tokens, by_id = _script("What I got was fine here.\n")
    spoken = _spoken(["I", "got", "was", "fine", "here"])
    attempts = reconcile(spans, tokens, spoken)
    assert repair_heads(attempts, tokens, by_id, {"1": spoken}) == 1
    words = corrected_by_asset(attempts, tokens, by_id, {"1": spoken})["1"]
    assert [(w.text, round(w.start, 2), round(w.end, 2)) for w in words] == [
        ("I", 0.0, 0.4), ("got", 0.5, 0.9), ("was", 0.9, 1.5), ("fine", 1.5, 1.9), ("here.", 2.0, 2.4)]


def test_one_to_many_becomes_one_word_over_the_consumed_interval():
    spans, tokens, by_id = _script("Headroom matters.\n")
    spoken = _spoken(["Head", "room", "matters"])
    att = _attempt("1", 0, [(0, 0, 2), (1, 2, 1)], spoken)
    words = corrected_by_asset([att], tokens, by_id, {"1": spoken})["1"]
    assert [w.text for w in words] == ["Headroom", "matters."], words
    assert words[0].start == spoken[0].start and words[0].end == spoken[1].end, words[0]


def test_unmatched_fillers_and_ad_libs_are_omitted():
    spans, tokens, by_id = _script("We shipped it.\n")
    spoken = _spoken(["um", "We", "uh", "shipped", "honestly", "it"])
    att = _attempt("1", 0, [(0, 1, 1), (1, 3, 1), (2, 5, 1)], spoken)
    words = corrected_by_asset([att], tokens, by_id, {"1": spoken})["1"]
    assert [w.text for w in words] == ["We", "shipped", "it."], words


def test_missing_script_timing_is_interpolated_only_between_anchors():
    spans, tokens, by_id = _script("One two three four five.\n")
    spoken = _spoken(["One", "MUMBLE", "MUMBLE", "four"])
    att = _attempt("1", 0, [(0, 0, 1), (3, 3, 1)], spoken, coverage=0.4)
    words = corrected_by_asset([att], tokens, by_id, {"1": spoken})["1"]
    assert [w.text for w in words] == ["One", "two", "three", "four"], words
    assert "five." not in [w.text for w in words], "an unanchored tail must not be invented"
    filled = words[1], words[2]
    assert filled[0].start == words[0].end and filled[1].end == words[3].start
    assert abs(filled[0].end - filled[1].start) < 1e-9, "the gap is split, not overlapped"
    for w in words:
        assert w.end > w.start


def _assert_valid_cues(words, segments):
    cues = word_cues(segments, {"1": words})
    assert all(a < b for a, b, _ in cues), cues
    assert all(b <= c for (_, b, _), (c, _, _) in zip(cues, cues[1:])), cues
    return [text for _, _, text in cues]


def test_a_spoken_amount_keeps_the_script_words_it_stands_for():
    spans, tokens, by_id = _script("The new subscription budget was **ten dollars**.\n")
    spoken = _spoken(["The", "new", "subscription", "budget", "was", "$10."])
    words = corrected_by_asset(reconcile(spans, tokens, spoken), tokens, by_id, {"1": spoken})["1"]
    assert [w.text for w in words][-2:] == ["ten", "dollars"], words
    assert words[-2].start == spoken[5].start and words[-1].end == spoken[5].end
    assert _assert_valid_cues(words, [_seg(out_s=3.0)])[-2:] == ["ten", "dollars"]


def test_a_missing_trailing_word_takes_the_unmatched_speech_after_the_read():
    spans, tokens, by_id = _script("There were a hundred.\n")
    spoken = _spoken(["There", "were", "100.", "Next"])
    att = _attempt("1", 0, [(0, 0, 1), (1, 1, 1)], spoken)
    words = corrected_by_asset([att], tokens, by_id, {"1": spoken})["1"]
    assert [w.text for w in words] == ["There", "were", "a", "hundred."], words
    assert words[2].start == words[1].end and abs(words[3].end - spoken[2].end) < 1e-9
    assert _assert_valid_cues(words, [_seg(out_s=1.4)]) == ["There", "were", "a", "hundred."]


def test_a_missing_leading_word_takes_the_unmatched_speech_before_the_read():
    spans, tokens, by_id = _script("Okay we shipped it.\n")
    spoken = _spoken(["Okey-dokey", "we", "shipped", "it"])
    att = _attempt("1", 0, [(1, 1, 1), (2, 2, 1), (3, 3, 1)], spoken)
    words = corrected_by_asset([att], tokens, by_id, {"1": spoken})["1"]
    assert [w.text for w in words] == ["Okay", "we", "shipped", "it."], words
    assert words[0].start == spoken[0].start and words[0].end == words[1].start
    assert _assert_valid_cues(words, [_seg(out_s=2.0)]) == ["Okay", "we", "shipped", "it."]


def test_an_edge_fill_never_takes_speech_another_read_matched():
    spans, tokens, by_id = _script("There were a hundred.\nNext one.\n")
    spoken = _spoken(["There", "were", "Next", "one"])
    first = _attempt("1", 0, [(0, 0, 1), (1, 1, 1)], spoken, coverage=0.5)
    second = _attempt("1", 1, [(4, 2, 1), (5, 3, 1)], spoken)
    words = corrected_by_asset([first, second], tokens, by_id, {"1": spoken})["1"]
    assert [w.text for w in words] == ["There", "were", "Next", "one."], words


def test_an_edge_fill_stops_at_the_end_of_a_spoken_sentence():
    spans, tokens, by_id = _script("There were a hundred apples.\n")
    spoken = _spoken(["There", "were", "a", "hundred.", "Moving", "on"])
    att = _attempt("1", 0, [(0, 0, 1), (1, 1, 1), (2, 2, 1), (3, 3, 1)], spoken)
    words = corrected_by_asset([att], tokens, by_id, {"1": spoken})["1"]
    assert "apples." not in [w.text for w in words], words


def test_a_rejected_read_cannot_take_the_selected_reads_opening_speech():
    spans, tokens, by_id = _script("Okay we shipped it.\n")
    spoken = _spoken(["we", "shipped", "Okey-dokey", "we", "shipped", "it."])
    rejected = _attempt("1", 0, [(1, 0, 1), (2, 1, 1)], spoken, selected=False, coverage=0.5)
    chosen = _attempt("1", 0, [(1, 3, 1), (2, 4, 1), (3, 5, 1)], spoken, coverage=0.75)
    words = corrected_by_asset([rejected, chosen], tokens, by_id, {"1": spoken})["1"]
    assert [(w.text, w.start) for w in words if w.start >= spoken[2].start][0] == ("Okay", spoken[2].start)


def test_a_gap_with_no_room_interpolates_nothing():
    spans, tokens, by_id = _script("One two three.\n")
    spoken = [SpokenToken(idx=0, asset_id="1", start=0.0, end=1.0, text="One", confidence=0.9),
              SpokenToken(idx=1, asset_id="1", start=0.9, end=1.5, text="three", confidence=0.9)]
    att = _attempt("1", 0, [(0, 0, 1), (2, 1, 1)], spoken, coverage=0.66)
    words = corrected_by_asset([att], tokens, by_id, {"1": spoken})["1"]
    assert [w.text for w in words] == ["One", "three."], words


def test_a_rival_read_still_contributes_words_for_an_alternate_swap():
    spans, tokens, by_id = _script("Take one here.\n")
    spoken = _spoken(["Take", "one", "here", "Take", "one", "here"])
    chosen = _attempt("1", 0, [(0, 0, 1), (1, 1, 1), (2, 2, 1)], spoken)
    rival = _attempt("1", 0, [(0, 3, 1), (1, 4, 1), (2, 5, 1)], spoken, selected=False)
    words = corrected_by_asset([chosen, rival], tokens, by_id, {"1": spoken})["1"]
    assert [w.text for w in words] == ["Take", "one", "here."] * 2, words
    assert words[3].start == spoken[3].start, "the rival read keeps its own timing"


def test_a_selected_read_wins_every_spoken_word_it_claims():
    spans, tokens, by_id = _script("Alpha beta.\n")
    spoken = _spoken(["Alpha", "beta"])
    rival = _attempt("1", 0, [(1, 0, 1)], spoken, selected=False, coverage=0.5)
    chosen = _attempt("1", 0, [(0, 0, 1), (1, 1, 1)], spoken)
    words = corrected_by_asset([rival, chosen], tokens, by_id, {"1": spoken})["1"]
    assert [(w.idx, w.text) for w in words] == [(0, "Alpha"), (1, "beta.")], words


def test_every_word_carries_its_place_in_the_sentence_text():
    spans, tokens, by_id = _script("We shipped the grey cut today.\n")
    spoken = _spoken(["We", "shipped", "the", "grey", "cut", "today"])
    att = _attempt("1", 0, [(i, i, 1) for i in range(6)], spoken)
    for w in corrected_by_asset([att], tokens, by_id, {"1": spoken})["1"]:
        assert spans[0].text[w.char_lo:w.char_hi] == w.text, (w, spans[0].text)


def _fixture():
    spans, tokens, by_id = _script("We shipped the grey cut.\n\nIt works today.\n")
    spoken = _spoken(["We", "shipped", "the", "gray", "cot", "It", "works", "today"])
    atts = [_attempt("1", 0, [(i, i, 1) for i in range(5)], spoken),
            _attempt("1", 1, [(5, 5, 1), (6, 6, 1), (7, 7, 1)], spoken)]
    corrected = corrected_by_asset(atts, tokens, by_id, {"1": spoken})
    segs = [_seg("1", 0.0, 2.4, span_id=0), _seg("1", 2.4, 4.4, span_id=1)]
    return corrected, segs, spans, tokens, by_id


def test_output_records_carry_the_span_and_the_clip_they_play_in():
    corrected, segs, _spans, _t, _b = _fixture()
    recs = output_words(segs, corrected, TIMEBASE)
    assert _texts(recs) == ["We", "shipped", "the", "grey", "cut.", "It", "works", "today."], recs
    assert [r["span_id"] for r in recs] == [0] * 5 + [1] * 3
    assert [r["seg_id"] for r in recs[:5]] == ["1:0"] * 5
    assert [r["script_idx"] for r in recs] == list(range(8))
    for r in recs:
        assert r["start_ms"] < r["end_ms"]


def test_trimming_a_clip_drops_words_and_pulls_later_words_earlier():
    corrected, segs, _spans, _t, _b = _fixture()
    full = output_words(segs, corrected, TIMEBASE)
    trimmed_segs = [_seg("1", 0.0, 1.2, span_id=0), _seg("1", 2.4, 4.4, span_id=1)]
    trimmed = output_words(trimmed_segs, corrected, TIMEBASE)
    assert _texts(trimmed)[:2] == ["We", "shipped"], trimmed
    assert _texts(trimmed)[2:] == ["It", "works", "today."], trimmed
    assert full[5]["start_ms"] - trimmed[2]["start_ms"] == 1200


def test_a_word_at_a_split_is_owned_by_exactly_one_side():
    corrected, segs, _spans, _t, _b = _fixture()
    ctx_segs = [_seg("1", 0.0, 1.2, span_id=0, seg_id="left"),
                _seg("1", 1.2, 2.4, span_id=0, seg_id="right")]
    recs = output_words(ctx_segs, corrected, TIMEBASE)
    assert _texts(recs) == ["We", "shipped", "the", "grey", "cut."], recs
    assert len({(r["script_idx"], r["span_id"]) for r in recs}) == len(recs), "a word appeared twice"
    owners = {r["text"]: r["seg_id"] for r in recs}
    assert owners["the"] == "right" and owners["shipped"] == "left", owners


def test_an_external_insert_emits_no_words_but_shifts_later_ones():
    corrected, segs, _spans, _t, _b = _fixture()
    plain = output_words(segs, corrected, TIMEBASE)
    ext = _seg("ext-logo", 0.0, 3.0, seg_id="ext:1", external=True)
    with_ext = output_words([segs[0], ext, segs[1]], corrected, TIMEBASE)
    assert _texts(with_ext) == _texts(plain), "an external clip contributes no words"
    assert with_ext[:5] == plain[:5], "words before the insert do not move"
    for before, after in zip(plain[5:], with_ext[5:]):
        assert after["start_ms"] - before["start_ms"] == 3000


def test_rejected_cross_span_merge_keeps_both_sentences_words():
    corrected, segs, _spans, _t, by_id = _fixture()
    ctx = EditContext({"1": []}, by_id, {"1": _asset()}, TIMEBASE)
    merged, log, _assets = apply_edit_log(segs, [{"id": 1, "kind": "merge", "seg_id": "1:0"}], ctx)
    assert [e["status"] for e in log] == ["rejected"], log
    recs = output_words(merged, corrected, TIMEBASE)
    assert merged == segs
    assert _texts(recs) == ["We", "shipped", "the", "grey", "cut.", "It", "works", "today."], recs
    assert {r["span_id"] for r in recs} == {0, 1}


def test_deleting_and_undoing_a_clip_restores_the_words_exactly():
    corrected, segs, _spans, _t, by_id = _fixture()
    ctx = EditContext({"1": []}, by_id, {"1": _asset()}, TIMEBASE)
    before = output_words(segs, corrected, TIMEBASE)
    ops = [{"id": 1, "kind": "delete", "seg_id": "1:0"}]
    edited, _log, _a = apply_edit_log(segs, ops, ctx)
    assert _texts(output_words(edited, corrected, TIMEBASE)) == ["It", "works", "today."]
    undone, _log, _a = apply_edit_log(segs, [], ctx)
    assert output_words(undone, corrected, TIMEBASE) == before


def test_a_gap_between_words_owns_no_word():
    corrected, segs, _spans, _t, _b = _fixture()
    recs = output_words(segs, corrected, TIMEBASE)
    quiet = (recs[0]["end_ms"] + recs[1]["start_ms"]) // 2
    assert not [r for r in recs if r["start_ms"] <= quiet < r["end_ms"]], recs[:2]


def test_intervals_are_half_open_so_a_playhead_matches_one_word():
    corrected, segs, _spans, _t, _b = _fixture()
    recs = output_words(segs, corrected, TIMEBASE)
    for probe in range(0, recs[-1]["end_ms"], 7):
        hits = [r for r in recs if r["start_ms"] <= probe < r["end_ms"]]
        assert len(hits) <= 1, (probe, hits)


def test_the_word_stream_reads_only_cached_state():
    import graycut.words as mod
    src = Path(mod.__file__).read_text()
    for forbidden in ("import asr", "from .asr", "assist", "whisper", "mfa", "align(",
                      "urllib", "requests", "subprocess"):
        assert forbidden not in src, f"words.py must not reach {forbidden!r}"


def test_trimmed_anchors_remove_their_estimates_and_undo_restores_export():
    spans, tokens, by_id = _script("One two three four five.\n")
    spoken = _spoken(["One", "mumble", "mumble", "four"])
    att = _attempt("1", 0, [(0, 0, 1), (3, 3, 1)], spoken)
    corrected = corrected_by_asset([att], tokens, by_id, {"1": spoken})
    base = [_seg(out_s=2)]
    ctx = EditContext({"1": spoken}, by_id, {"1": _asset()}, TIMEBASE)
    assert word_cues(base, corrected) == [
        (0, 400, "One"), (400, 950, "two"), (950, 1500, "three"), (1500, 1900, "four")]
    cases = [
        ({"kind": "adjust", "edge": "in", "delta_ms": 500}, [(1000, 1400, "four")]),
        ({"kind": "adjust", "edge": "out", "delta_ms": -500}, [(0, 400, "One")]),
        ({"kind": "split", "at_s": 1}, [(0, 400, "One"), (1500, 1900, "four")]),
    ]
    with tempfile.TemporaryDirectory() as d:
        dest = Path(d) / "words.srt"
        write_words_srt(base, corrected, str(dest))
        original = dest.read_bytes()
        for op, expected in cases:
            edited, log, _ = apply_edit_log(base, [{"id": 1, "seg_id": "1:0", **op}], ctx)
            assert log[0]["status"] == "applied", log
            assert word_cues(edited, corrected) == expected
            write_words_srt(edited, corrected, str(dest))
            assert dest.read_bytes() != original
            undone, _, _ = apply_edit_log(base, [], ctx)
            write_words_srt(undone, corrected, str(dest))
            assert dest.read_bytes() == original
    assert word_cues([_seg(in_s=0.1, out_s=1.8)], corrected) == [
        (0, 300, "One"), (300, 850, "two"), (850, 1400, "three"), (1400, 1700, "four")]


def test_nested_overlaps_keep_every_word_and_the_full_retained_interval():
    spans, tokens, by_id = _script("Alpha beta gamma.\n")
    spoken = [SpokenToken(idx=i, asset_id="1", start=a, end=b, text=t, confidence=0.9)
              for i, (a, b, t) in enumerate([
                  (0, 1, "Alpha"), (0.1, 0.2, "beta"), (0.3, 0.4, "gamma")])]
    att = _attempt("1", 0, [(i, i, 1) for i in range(3)], spoken)
    corrected = corrected_by_asset([att], tokens, by_id, {"1": spoken})
    assert word_cues([_seg(out_s=1)], corrected) == [
        (0, 100, "Alpha"), (100, 300, "beta"), (300, 1000, "gamma.")]
    assert word_cues([_seg(out_s=0.5)], corrected) == [
        (100, 200, "beta"), (300, 400, "gamma.")]
    assert [(w.start, w.end) for w in corrected["1"]] == [(0, 1), (0.1, 0.2), (0.3, 0.4)]


def test_coincident_words_stay_inside_both_edges_of_a_one_frame_clip():
    for start, end, expected, shifted in [
        (0, 0.00001, [(0, 1, "a"), (1, 2, "b"), (2, 3, "c")],
         [(33, 34, "a"), (34, 35, "b"), (35, 36, "c")]),
        (0.03330, 0.03332, [(30, 31, "a"), (31, 32, "b"), (32, 33, "c")],
         [(64, 65, "a"), (65, 66, "b"), (66, 67, "c")]),
    ]:
        stream = {"1": [SpokenToken(idx=i, asset_id="1", start=start, end=end,
                                    text=t, confidence=0.9) for i, t in enumerate("abc")]}
        clips = [_seg(out_s=1 / 30), _seg("ext", out_s=1 / 30, external=True)]
        assert word_cues(clips, stream) == expected
        assert word_cues(list(reversed(clips)), stream) == shifted
    crowded = {"1": [SpokenToken(idx=i, asset_id="1", start=0, end=0.001,
                                 text=str(i), confidence=0.9) for i in range(34)]}
    try:
        word_cues([_seg(out_s=1 / 30)], crowded)
    except WordStreamError as e:
        assert "too many words" in str(e)
    else:
        raise AssertionError("an unrepresentable clip must fail without dropping words")


def test_one_to_many_membership_uses_the_original_interval_across_a_cut():
    spans, tokens, by_id = _script("Headroom matters.\n")
    spoken = _spoken(["Head", "room", "matters"])
    att = _attempt("1", 0, [(0, 0, 2), (1, 2, 1)], spoken)
    corrected = corrected_by_asset([att], tokens, by_id, {"1": spoken})
    for cut, expected, owner in [
        (0.3, [(300, 900, "Headroom"), (1000, 1400, "matters.")], "right"),
        (0.6, [(0, 600, "Headroom"), (1000, 1400, "matters.")], "left"),
    ]:
        clips = [_seg(out_s=cut, seg_id="left"), _seg(in_s=cut, out_s=1.5, seg_id="right")]
        assert word_cues(clips, corrected) == expected
        assert output_words(clips, corrected, TIMEBASE)[0]["seg_id"] == owner
    assert word_cues([_seg(in_s=0.6, out_s=1.5)], corrected) == [(400, 800, "matters.")]


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
