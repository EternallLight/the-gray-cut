"""Sentence splitting, filler and false-start removal, on synthetic tokens and the real fixture. Run:
    uv run pytest tests/test_autoscript.py -q
or standalone (asserts, no framework needed):
    uv run python tests/test_autoscript.py
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut import autoscript
from graycut.asr import transcribe
from graycut.autoscript import (DerivedNote, clean_sentences, collapse_repeats,
                                derive_script, drop_abandoned_takes, drop_false_starts,
                                drop_fillers, split_sentences)
from graycut.models import Asset, SpokenToken
from graycut.reconciler import reconcile
from graycut.script_norm import normalize_script

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "fixtures" / "scriptless"

# census: 16 retakes total. Twelve are abandoned re-reads that clean_sentences already
# removes; the other four are whole-sentence re-reads that only collapse can see.
FIXTURE_COLLAPSED = 4
# the two truncated retakes in the [65, 75) band are take 3's, and the false-start rule
# consumes both before collapse runs -- so nothing on this fixture is left ambiguous
FIXTURE_NOTES = 0


def mk_spoken(words, asset_id="1"):
    return [SpokenToken(idx=i, asset_id=asset_id, start=float(i), end=i + 0.5,
                        text=w, confidence=0.9) for i, w in enumerate(words)]


def texts(sentences):
    return ["".join(t.text for t in s).strip() for s in sentences]


def mk_sentence(words, t0=0.0, asset_id="1", step=0.5):
    return [SpokenToken(idx=i, asset_id=asset_id, start=t0 + i * step,
                        end=t0 + i * step + 0.4, text=" " + w, confidence=0.9)
            for i, w in enumerate(words)]


def sentence_at(text, t0, asset_id="1"):
    return mk_sentence(text.split(), t0=t0, asset_id=asset_id)


def _cross(a, b):
    return autoscript._similarity(autoscript._content(a), autoscript._content(b))


def test_deliberate_retake_collapses_to_the_later_read():
    a = sentence_at("The Ralph loop is simple.", 0.0)
    b = sentence_at("The Ralph loop is really simple.", 6.0)
    kept, notes = collapse_repeats([a, b])
    assert texts(kept) == ["The Ralph loop is really simple."]
    assert notes == []


def test_identical_reads_collapse():
    a = sentence_at("We shipped the thing.", 0.0)
    b = sentence_at("We shipped the thing.", 4.0)
    kept, _ = collapse_repeats([a, b])
    assert len(kept) == 1 and kept[0][0].start == 4.0, "the later read survives"


def test_repeat_outside_the_window_survives():
    a = sentence_at("The Ralph loop is simple.", 0.0)
    b = sentence_at("The Ralph loop is simple.", 60.0)
    kept, notes = collapse_repeats([a, b])
    assert len(kept) == 2, "rhetorical repetition beyond REPEAT_WINDOW_S is deliberate"
    assert notes == []


def test_window_is_measured_end_of_first_to_start_of_second():
    a = sentence_at("The Ralph loop is simple.", 0.0)
    inside = sentence_at("The Ralph loop is simple.", a[-1].end + autoscript.REPEAT_WINDOW_S - 0.1)
    outside = sentence_at("The Ralph loop is simple.", a[-1].end + autoscript.REPEAT_WINDOW_S + 0.1)
    assert len(collapse_repeats([a, inside])[0]) == 1
    assert len(collapse_repeats([a, outside])[0]) == 2


def test_ambiguous_band_keeps_both_reads_and_notes_them():
    # census: this truncated retake scores 66.7, inside the measured [65, 75) band
    a = sentence_at("Green checkmarks everywhere.", 0.0)
    b = sentence_at("Green checkmarks everywhere, broken code in the browser.", 5.0)
    kept, notes = collapse_repeats([a, b])
    assert len(kept) == 2, "SPEC D5: ambiguous is kept, never dropped"
    assert len(notes) == 1
    note = notes[0]
    assert isinstance(note, DerivedNote)
    assert note.kind == "ambiguous_repeat"
    assert note.asset_id == "1" and note.start == a[0].start and note.end == a[-1].end
    assert "66.7" in note.reason and note.reason


def test_second_census_truncated_retake_is_ambiguous_too():
    a = sentence_at("And that worked, stories ran to completion on their own.", 0.0)
    b = sentence_at("And that worked, stories ran to completion on their own, basically "
                    "I duct taped an autonomous loop on top of BMAT.", 6.0)
    kept, notes = collapse_repeats([a, b])
    assert len(kept) == 2 and len(notes) == 1


def test_ambiguous_pair_outside_the_window_is_not_noted():
    a = sentence_at("Green checkmarks everywhere.", 0.0)
    b = sentence_at("Green checkmarks everywhere, broken code in the browser.", 90.0)
    kept, notes = collapse_repeats([a, b])
    assert len(kept) == 2 and notes == []


def test_ambiguous_note_is_dropped_when_the_earlier_read_later_collapses():
    a = sentence_at("Green checkmarks everywhere.", 0.0)
    b = sentence_at("Green checkmarks everywhere, broken code in the browser.", 5.0)
    c = sentence_at("Green checkmarks everywhere.", 10.0)
    kept, notes = collapse_repeats([a, b, c])
    assert texts(kept) == texts([b, c]), "the identical later read must still collapse a"
    assert [n.start for n in notes] == [b[0].start], \
        "a note claimed both reads were kept for a sentence the collapse removed"


def test_one_ambiguous_note_per_earlier_read():
    a = sentence_at("Green checkmarks everywhere.", 0.0)
    b = sentence_at("Green checkmarks everywhere, broken code in the browser.", 5.0)
    c = sentence_at("Green checkmarks everywhere, broken code in the terminal.", 10.0)
    kept, notes = collapse_repeats([a, b, c])
    assert texts(kept) == texts([a, c])
    assert len(notes) == 1, "duplicate notes collide on one review key"
    assert notes[0].start == a[0].start and "66.7" in notes[0].reason, \
        "the highest-scoring ambiguous pair is the one worth reviewing"


def test_unrelated_neighbours_neither_collapse_nor_note():
    a = sentence_at("We shipped the thing.", 0.0)
    b = sentence_at("Then we all went home.", 4.0)
    kept, notes = collapse_repeats([a, b])
    assert len(kept) == 2 and notes == []


def test_chain_of_retakes_keeps_only_the_last():
    a = sentence_at("The Ralph loop is simple.", 0.0)
    b = sentence_at("The Ralph loop is simple, really.", 5.0)
    c = sentence_at("The Ralph loop is simple, honestly.", 10.0)
    kept, _ = collapse_repeats([a, b, c])
    assert texts(kept) == ["The Ralph loop is simple, honestly."]


def test_repeats_in_different_assets_do_not_collapse():
    a = sentence_at("The Ralph loop is simple.", 0.0, asset_id="1")
    b = sentence_at("The Ralph loop is simple.", 0.0, asset_id="2")
    kept, notes = collapse_repeats([a, b])
    assert len(kept) == 2, "per-asset timestamps are not comparable across takes"
    assert notes == []


def test_one_word_sentences_are_not_comparable():
    kept, notes = collapse_repeats([sentence_at("Ahem.", 0.0), sentence_at("Ahem.", 3.0)])
    assert len(kept) == 2 and notes == []


def test_fillers_are_ignored_when_comparing():
    a = sentence_at("The um Ralph loop is simple.", 0.0)
    b = sentence_at("The Ralph uh loop is simple.", 5.0)
    assert len(collapse_repeats([a, b])[0]) == 1


def test_empty_input():
    assert collapse_repeats([]) == ([], [])


def test_collapse_preserves_order_and_timings():
    s = [sentence_at("We shipped the thing.", 0.0),
         sentence_at("The Ralph loop is simple.", 5.0),
         sentence_at("The Ralph loop is simple.", 10.0),
         sentence_at("Then we all went home.", 20.0)]
    kept, _ = collapse_repeats(s)
    starts = [k[0].start for k in kept]
    assert starts == sorted(starts) and starts == [0.0, 10.0, 20.0]


def test_real_fixture_collapse_counts():
    # pins docs/research/scriptless-retake-census.md against the committed ASR cache
    manifest = json.loads((FIXTURE / "manifest.json").read_text())
    collapsed = notes = 0
    for entry in manifest["media"]:
        words, _ = transcribe(Path(entry["path"]).stem, "", entry["sha256"], "", FIXTURE)
        cleaned = clean_sentences(split_sentences(words))
        kept, ns = collapse_repeats(cleaned)
        collapsed += len(cleaned) - len(kept)
        notes += len(ns)
        assert all(t.start == words[t.idx].start for s in kept for t in s)
    assert collapsed == FIXTURE_COLLAPSED, collapsed
    assert notes == FIXTURE_NOTES, notes


def test_real_fixture_collapses_keep_the_later_read():
    manifest = json.loads((FIXTURE / "manifest.json").read_text())
    entry = next(e for e in manifest["media"] if e["filename"] == "2.mp4")
    words, _ = transcribe(Path(entry["path"]).stem, "", entry["sha256"], "", FIXTURE)
    kept, _ = collapse_repeats(clean_sentences(split_sentences(words)))
    joined = texts(kept)
    assert any("calls that era the stone age of AI" in s for s in joined)
    assert not any("calls that era a stone age of AI" in s for s in joined)


def test_real_fixture_truncated_retakes_never_reach_collapse():
    # census routes these two to the false-start rule, not the [65, 75) ambiguity band
    manifest = json.loads((FIXTURE / "manifest.json").read_text())
    entry = next(e for e in manifest["media"] if e["filename"] == "3.mp4")
    words, _ = transcribe(Path(entry["path"]).stem, "", entry["sha256"], "", FIXTURE)
    raw = texts(split_sentences(words))
    assert any(s.startswith("Green checkmarks everywhere.") for s in raw)
    kept, notes = collapse_repeats(clean_sentences(split_sentences(words)))
    assert not any(s.startswith("Green checkmarks everywhere.") for s in texts(kept))
    assert notes == []


def test_elevenlabs_bare_words():
    spoken = mk_spoken(["I", "tested", "BMAD.", "It", "ate", "my", "weekend."])
    assert [[t.text for t in s] for s in split_sentences(spoken)] == [
        ["I", "tested", "BMAD."], ["It", "ate", "my", "weekend."]]


def test_mlx_leading_space_words():
    spoken = mk_spoken([" welcome", " to", " the", " channel.", " today", " we", " build."])
    assert texts(split_sentences(spoken)) == ["welcome to the channel.", "today we build."]


def test_initialism_does_not_split():
    # Whisper emits 'B.M.A.D.' as '.M' '.A' '.D.'; a naive period split makes four sentences
    spoken = mk_spoken([" B", ".M", ".A", ".D.", " every", " time."])
    assert texts(split_sentences(spoken)) == ["B.M.A.D. every time."]


def test_bare_period_token_uses_previous_token():
    assert len(split_sentences(mk_spoken(["done", ".", "next", "one", "."]))) == 2
    assert len(split_sentences(mk_spoken(["B", ".", "M", ".", "done."]))) == 1


def test_ellipsis_never_ends_a_sentence():
    for dots in ("...", "…"):
        spoken = mk_spoken([" Well" + dots, " I", " think", " so."])
        assert texts(split_sentences(spoken)) == ["Well" + dots + " I think so."]


def test_trailing_off_into_a_long_pause_ends_the_sentence():
    spoken = mk_sentence(["we", "will..."]) + mk_sentence(["we", "will", "run."], t0=2.0)
    assert texts(split_sentences(spoken)) == ["we will...", "we will run."]


def test_opener_the_speaker_paused_after_is_dropped():
    paused = mk_sentence(["So,"]) + mk_sentence(["uh,", "what", "I", "want."], t0=1.4)
    assert texts([autoscript.drop_opener(paused, 0.0)]) == ["what I want."]
    flowing = mk_sentence(["So", "what", "I", "want."])
    assert autoscript.drop_opener(flowing, 0.0) == flowing
    assert autoscript.drop_opener(mk_sentence(["Oh,", "fuck."]), 2.0) == []
    greeting = mk_sentence(["Hey!"])
    assert autoscript.drop_opener(greeting, 0.2) == greeting
    mean = mk_sentence(["I", "mean,"]) + mk_sentence(["it's", "fine."], t0=2.0)
    assert texts([autoscript.drop_opener(mean, 0.0)]) == ["it's fine."]


def test_bang_and_question_end_sentences():
    spoken = mk_spoken([" Ship", " it!", " Does", " it", " work?", " Yes."])
    assert texts(split_sentences(spoken)) == ["Ship it!", "Does it work?", "Yes."]


def test_single_letter_before_bang_still_ends():
    assert len(split_sentences(mk_spoken([" A!", " B."]))) == 2


def test_trailing_run_without_terminator_is_a_sentence():
    spoken = mk_spoken([" First", " one.", " and", " then", " I"])
    assert texts(split_sentences(spoken)) == ["First one.", "and then I"]


def test_closing_quote_after_terminator():
    spoken = mk_spoken(['He', 'said', '"done."', 'Then', 'left.'])
    assert len(split_sentences(spoken)) == 2


def test_empty_stream():
    assert split_sentences([]) == []


def test_real_fixture_sentence_counts():
    manifest = json.loads((FIXTURE / "manifest.json").read_text())
    expected = {"1.mp4": 9, "2.mp4": 18, "3.mp4": 11, "4.mp4": 62}
    total = 0
    for entry in manifest["media"]:
        words, _ = transcribe(Path(entry["path"]).stem, "", entry["sha256"], "", FIXTURE)
        sentences = split_sentences(words)
        assert len(sentences) == expected[entry["filename"]], entry["filename"]
        assert sum(len(s) for s in sentences) == len(words), "every word lands in one sentence"
        total += len(sentences)
    assert total == 100


def test_real_fixture_initialism_and_ellipsis():
    manifest = json.loads((FIXTURE / "manifest.json").read_text())
    by_file = {}
    for entry in manifest["media"]:
        words, _ = transcribe(Path(entry["path"]).stem, "", entry["sha256"], "", FIXTURE)
        by_file[entry["filename"]] = texts(split_sentences(words))
    assert any(s.startswith("B.M.A.D. Every time") for s in by_file["1.mp4"])
    trailed = [s for s in by_file["4.mp4"] if "if…" in s]
    assert len(trailed) == 1 and trailed[0].endswith("if…"), "trailing off into a long pause ends it"


def test_drop_fillers_strips_both_edges():
    sentence = mk_spoken([" Um", " uh", " ship", " it,", " uh", " today,", " um", " uh"])
    kept = drop_fillers(sentence)
    assert [t.text for t in kept] == [" ship", " it,", " uh", " today,"], "mid-sentence filler stays"


def test_drop_fillers_keeps_survivor_timings():
    sentence = mk_spoken([" um", " ship", " it.", " uh"])
    kept = drop_fillers(sentence)
    assert [(t.start, t.end) for t in kept] == [(1.0, 1.5), (2.0, 2.5)]


def test_all_filler_sentence_produces_nothing():
    assert drop_fillers(mk_spoken([" Um", " uh", " hmm."])) == []
    assert clean_sentences([mk_spoken([" Um", " uh", " hmm."])]) == []


def test_intra_sentence_restart_drops_the_abandoned_head():
    spoken = mk_spoken([" default", " mode", " runs", " one", " epic", " if\u2026",
                        " The", " default", " mode", " runs", " one", " epic", " at", " night."])
    assert texts(clean_sentences(split_sentences(spoken))) == [
        "The default mode runs one epic at night."]


def test_two_sentence_retake_drops_both_abandoned_sentences():
    spoken = mk_spoken([" The", " command", " paster", " has", " been", " automated.",
                        " That", " was", " my", " job.",
                        " The", " command", " paster", " has", " been", " automated,",
                        " that", " was", " my", " job."])
    assert texts(clean_sentences(split_sentences(spoken))) == [
        "The command paster has been automated, that was my job."]


def test_short_rhetorical_repeat_survives():
    spoken = mk_spoken([" This", " is", " very", " very", " early."])
    assert texts(clean_sentences(split_sentences(spoken))) == ["This is very very early."]


def test_unrelated_neighbours_are_never_dropped():
    spoken = mk_spoken([" We", " shipped", " the", " thing.", " Then", " we", " went", " home."])
    assert len(texts(clean_sentences(split_sentences(spoken)))) == 2


def test_false_start_needs_a_re_read_after_it():
    spoken = mk_spoken([" We", " shipped", " the", " thing", " and"])
    assert texts(drop_false_starts(split_sentences(spoken))) == ["We shipped the thing and"]


def test_real_fixture_false_starts():
    # the two cases docs/research/scriptless-retake-census.md flags as false-start territory
    manifest = json.loads((FIXTURE / "manifest.json").read_text())
    entry = next(e for e in manifest["media"] if e["filename"] == "4.mp4")
    words, _ = transcribe(Path(entry["path"]).stem, "", entry["sha256"], "", FIXTURE)
    cleaned = texts(clean_sentences(split_sentences(words)))
    assert not any(s.startswith("default mode runs one epic") for s in cleaned)
    assert ("The default mode runs one epic at a time, the intended use case is you "
            "kick it off and go to bed.") in cleaned
    assert "The command paster has been automated." not in cleaned
    assert "That was my job." not in cleaned
    assert "The command paster has been automated, that was my job." in cleaned


def test_real_fixture_clean_sentence_counts():
    manifest = json.loads((FIXTURE / "manifest.json").read_text())
    expected = {"1.mp4": 7, "2.mp4": 18, "3.mp4": 9, "4.mp4": 54}
    total = 0
    for entry in manifest["media"]:
        words, _ = transcribe(Path(entry["path"]).stem, "", entry["sha256"], "", FIXTURE)
        cleaned = clean_sentences(split_sentences(words))
        assert len(cleaned) == expected[entry["filename"]], entry["filename"]
        kept = [t for s in cleaned for t in s]
        assert kept == sorted(kept, key=lambda t: t.idx), "survivors stay in order"
        assert all(t.start == words[t.idx].start for t in kept), "survivor timings unchanged"
        total += len(cleaned)
    assert total == 88


def test_fully_superseded_take_is_dropped_wholesale():
    take1 = [sentence_at("The Ralph loop is simple.", 0.0, asset_id="1"),
             sentence_at("We shipped the thing.", 6.0, asset_id="1")]
    take2 = [sentence_at("The Ralph loop is simple.", 0.0, asset_id="2"),
             sentence_at("We shipped the thing.", 6.0, asset_id="2"),
             sentence_at("Then we all went home.", 12.0, asset_id="2")]
    kept, notes = drop_abandoned_takes(take1 + take2)
    assert kept == take2, "nothing from the abandoned take reaches the script"
    assert len(notes) == 1, "one note for the take, not one per sentence"
    note = notes[0]
    assert isinstance(note, DerivedNote)
    assert note.kind == "abandoned_take"
    assert note.asset_id == "1"
    assert note.start == take1[0][0].start and note.end == take1[-1][-1].end
    assert "2" in note.reason and note.reason


def test_one_later_sentence_cannot_supersede_a_whole_take():
    """Supersession is injective: two abandoned sentences need two later re-reads."""
    take1 = [sentence_at("The Ralph loop is simple.", 0.0, asset_id="1"),
             sentence_at("The Ralph loop is simple.", 6.0, asset_id="1")]
    take2 = [sentence_at("The Ralph loop is simple.", 0.0, asset_id="2")]
    kept, notes = drop_abandoned_takes(take1 + take2)
    assert kept == take1 + take2, "one later read dropped two earlier sentences"
    assert notes == []


def test_short_sentence_is_too_thin_to_abandon_a_take():
    take1 = [sentence_at("Right.", 0.0, asset_id="1"),
             sentence_at("The Ralph loop is simple.", 6.0, asset_id="1")]
    take2 = [sentence_at("Right.", 0.0, asset_id="2"),
             sentence_at("The Ralph loop is simple.", 6.0, asset_id="2")]
    kept, notes = drop_abandoned_takes(take1 + take2)
    assert kept == take1 + take2, "a one-word sentence carried a wholesale take drop"
    assert notes == []


def test_take_with_one_surviving_sentence_is_kept_whole():
    take1 = [sentence_at("The Ralph loop is simple.", 0.0, asset_id="1"),
             sentence_at("Nobody ever said that again.", 6.0, asset_id="1")]
    take2 = [sentence_at("The Ralph loop is simple.", 0.0, asset_id="2")]
    kept, notes = drop_abandoned_takes(take1 + take2)
    assert kept == take1 + take2, "SPEC Never: one unsuperseded sentence keeps the take"
    assert notes == []


def test_later_take_is_never_dropped_by_an_earlier_one():
    take1 = [sentence_at("The Ralph loop is simple.", 0.0, asset_id="1")]
    take2 = [sentence_at("The Ralph loop is simple.", 0.0, asset_id="2")]
    kept, notes = drop_abandoned_takes(take1 + take2)
    assert kept == take2 and len(notes) == 1
    assert notes[0].asset_id == "1", "only the earlier take can be abandoned"


def test_supersession_must_come_from_a_single_later_take():
    take1 = [sentence_at("The Ralph loop is simple.", 0.0, asset_id="1"),
             sentence_at("We shipped the thing.", 6.0, asset_id="1")]
    take2 = [sentence_at("The Ralph loop is simple.", 0.0, asset_id="2")]
    take3 = [sentence_at("We shipped the thing.", 0.0, asset_id="3")]
    kept, notes = drop_abandoned_takes(take1 + take2 + take3)
    assert kept == take1 + take2 + take3, "half a re-read in each later take is not confident"
    assert notes == []


def test_chain_of_abandoned_takes_each_gets_its_own_note():
    take1 = [sentence_at("The Ralph loop is simple.", 0.0, asset_id="1")]
    take2 = [sentence_at("The Ralph loop is simple, really.", 0.0, asset_id="2")]
    take3 = [sentence_at("The Ralph loop is simple, honestly.", 0.0, asset_id="3")]
    kept, notes = drop_abandoned_takes(take1 + take2 + take3)
    assert kept == take3
    assert [n.asset_id for n in notes] == ["1", "2"]


def test_cross_take_overlap_below_the_threshold_keeps_both_takes():
    # census: the one cross-take content overlap scores 61.8, well under REPEAT_SIMILARITY
    take1 = [sentence_at("We shipped the thing that Friday.", 0.0, asset_id="1")]
    take2 = [sentence_at("The thing shipped, eventually, on a Friday afternoon.",
                         0.0, asset_id="2")]
    assert _cross(take1[0], take2[0]) < autoscript.REPEAT_SIMILARITY
    kept, notes = drop_abandoned_takes(take1 + take2)
    assert kept == take1 + take2 and notes == []


def test_supersession_only_comes_from_a_surviving_take():
    take1 = [sentence_at("We shipped the thing on Friday.", 0.0, asset_id="1")]
    take2 = [sentence_at("We shipped the thing on Friday afternoon.", 0.0, asset_id="2")]
    take3 = [sentence_at("We shipped it on Friday afternoon, finally.", 0.0, asset_id="3")]
    assert _cross(take1[0], take3[0]) < autoscript.REPEAT_SIMILARITY
    kept, notes = drop_abandoned_takes(take1 + take2 + take3)
    assert kept == take1 + take3, "take 1 was dropped for a take that was itself dropped"
    assert [n.asset_id for n in notes] == ["2"]


def test_take_of_only_incomparable_sentences_is_kept():
    take1 = [sentence_at("Ahem.", 0.0, asset_id="1")]
    take2 = [sentence_at("Ahem.", 0.0, asset_id="2")]
    kept, notes = drop_abandoned_takes(take1 + take2)
    assert kept == take1 + take2, "a one-word take carries too little signal to drop"
    assert notes == []


def test_incomparable_sentence_still_blocks_the_drop():
    take1 = [sentence_at("The Ralph loop is simple.", 0.0, asset_id="1"),
             sentence_at("Ahem.", 6.0, asset_id="1")]
    take2 = [sentence_at("The Ralph loop is simple.", 0.0, asset_id="2")]
    kept, notes = drop_abandoned_takes(take1 + take2)
    assert kept == take1 + take2 and notes == []


def test_single_take_input_is_untouched():
    take = [sentence_at("The Ralph loop is simple.", 0.0),
            sentence_at("The Ralph loop is simple.", 6.0)]
    assert drop_abandoned_takes(take) == (take, [])


def test_abandoned_takes_empty_input():
    assert drop_abandoned_takes([]) == ([], [])


def test_abandoned_take_rule_leaves_within_take_repeats_alone():
    # collapse_repeats owns within-asset repeats; the two rules stay distinct
    take = [sentence_at("The Ralph loop is simple.", 0.0),
            sentence_at("The Ralph loop is simple.", 6.0)]
    later = [sentence_at("Then we all went home.", 0.0, asset_id="2")]
    kept, notes = drop_abandoned_takes(take + later)
    assert kept == take + later and notes == []


def test_abandoned_take_preserves_order_and_timings():
    take1 = [sentence_at("The Ralph loop is simple.", 0.0, asset_id="1")]
    take2 = [sentence_at("The Ralph loop is simple.", 0.0, asset_id="2"),
             sentence_at("Then we all went home.", 6.0, asset_id="2")]
    kept, _ = drop_abandoned_takes(take1 + take2)
    flat = [t for s in kept for t in s]
    assert [t.asset_id for t in flat] == ["2"] * len(flat)
    assert [t.start for t in flat] == sorted(t.start for t in flat)


def test_real_fixture_no_take_is_abandoned():
    # census: 1 cross-take content overlap at ratio 61.8 -- the rule must not fire here
    manifest = json.loads((FIXTURE / "manifest.json").read_text())
    sentences = []
    for entry in manifest["media"]:
        words, _ = transcribe(Path(entry["path"]).stem, "", entry["sha256"], "", FIXTURE)
        sentences += collapse_repeats(clean_sentences(split_sentences(words)))[0]
    kept, notes = drop_abandoned_takes(sentences)
    assert notes == [], notes
    assert kept == sentences, "all four real takes survive"


# 84 sentences survive derivation; normalize_script re-splits the 'B.M.A.D. Every time'
# initialism into two spans, which it would do to a hand-written script just the same.
FIXTURE_DERIVED_LINES = 84
FIXTURE_NORMALIZED_SPANS = 85


def mk_asset(asset_id, filename="a.mp4", sha=""):
    return Asset(id=asset_id, path=f"/tmp/{filename}", filename=filename, duration_s=0.0,
                 r_frame_rate="30/1", avg_frame_rate="30/1", timebase=30, width=1920,
                 height=1080, audio_sample_rate=48000, audio_channels=2, sha256=sha)


def fixture_inputs():
    manifest = json.loads((FIXTURE / "manifest.json").read_text())
    spoken_by_asset, assets = {}, []
    for i, entry in enumerate(manifest["media"], 1):
        words, _ = transcribe(Path(entry["path"]).stem, "", entry["sha256"], "", FIXTURE)
        asset_id = str(i)
        spoken_by_asset[asset_id] = [replace(t, asset_id=asset_id) for t in words]
        assets.append(mk_asset(asset_id, entry["filename"], entry["sha256"]))
    return spoken_by_asset, assets


def test_derive_script_empty_input():
    assert derive_script({}, []) == ("", [])


def test_derive_script_skips_assets_with_no_spoken_words():
    a = sentence_at("The Ralph loop is simple.", 0.0, asset_id="1")
    md, notes = derive_script({"1": a}, [mk_asset("1"), mk_asset("2")])
    assert md == "The Ralph loop is simple.\n" and notes == []


def test_derive_script_follows_asset_order_not_dict_order():
    first = sentence_at("One came first.", 0.0, asset_id="1")
    second = sentence_at("Two came second.", 0.0, asset_id="2")
    spoken = {"2": second, "1": first}
    md, _ = derive_script(spoken, [mk_asset("1"), mk_asset("2")])
    assert md == "One came first.\n\nTwo came second.\n", "asset boundaries break paragraphs"


def test_derive_script_breaks_a_paragraph_on_a_long_pause():
    a = sentence_at("The Ralph loop is simple.", 0.0)
    gap = autoscript.PARAGRAPH_PAUSE_S
    near = mk_sentence("Then we shipped it.".split(), t0=a[-1].end + gap - 0.1)
    far = mk_sentence("Then we went home.".split(), t0=near[-1].end + gap)
    md, _ = derive_script({"1": a + near + far}, [mk_asset("1")])
    assert md == ("The Ralph loop is simple.\nThen we shipped it.\n\n"
                  "Then we went home.\n")


def test_derive_script_composes_the_cleaning_rules():
    spoken = (mk_sentence(["Um", "we", "shipped", "the", "thing."], t0=0.0)
              + mk_sentence(["uh", "Then", "we", "all", "went", "home."], t0=20.0))
    md, notes = derive_script({"1": spoken}, [mk_asset("1")])
    assert md == "we shipped the thing.\n\nThen we all went home.\n", "edge fillers dropped"
    assert notes == []


def test_derive_script_reports_notes_in_call_order():
    take1 = (sentence_at("The Ralph loop is simple.", 0.0, asset_id="1")
             + sentence_at("We shipped the thing.", 6.0, asset_id="1"))
    take2 = (sentence_at("The Ralph loop is simple.", 0.0, asset_id="2")
             + sentence_at("We shipped the thing.", 6.0, asset_id="2")
             + sentence_at("Then we all went home.", 12.0, asset_id="2"))
    md, notes = derive_script({"1": take1, "2": take2}, [mk_asset("1"), mk_asset("2")])
    assert [n.kind for n in notes] == ["abandoned_take"]
    assert notes[0].asset_id == "1"
    assert "The Ralph loop is simple." in md and md.count("We shipped the thing.") == 1


def test_derive_script_real_fixture():
    spoken_by_asset, assets = fixture_inputs()
    md, notes = derive_script(spoken_by_asset, assets)
    lines = md.splitlines()
    assert md.endswith("\n") and "\n\n\n" not in md
    assert [l for l in lines if l.strip()] == [l for l in lines if l]
    assert len([l for l in lines if l]) == FIXTURE_DERIVED_LINES
    assert lines[0] == "Ok, so there are 4 letters that bring views to this channel."
    assert len(notes) == FIXTURE_NOTES
    assert not any(l[:1] in "#-*|>" for l in lines if l), "markdown prose only, no block syntax"


def test_derive_script_is_deterministic():
    spoken_by_asset, assets = fixture_inputs()
    first = derive_script(spoken_by_asset, assets)
    second = derive_script(dict(reversed(list(spoken_by_asset.items()))), assets)
    assert first[0].encode() == second[0].encode(), "byte-identical markdown"
    assert first[1] == second[1]


def test_derived_markdown_survives_normalize_script():
    spoken_by_asset, assets = fixture_inputs()
    md, _ = derive_script(spoken_by_asset, assets)
    spans, tokens = normalize_script(md)
    assert len(spans) == FIXTURE_NORMALIZED_SPANS
    assert tokens and all(s.lo < s.hi for s in spans), "every span carries tokens"
    lines = [l for l in md.splitlines() if l]
    assert " ".join(s.text for s in spans) == " ".join(lines), "no text lost or reordered"
    assert sum(1 for s in spans if s.para_end) == md.count("\n\n") + 1


def test_derived_markdown_paragraphs_match_take_and_pause_structure():
    spoken_by_asset, assets = fixture_inputs()
    md, _ = derive_script(spoken_by_asset, assets)
    paragraphs = md.strip().split("\n\n")
    assert len(paragraphs) == 34
    assert all(p.strip() for p in paragraphs)


def test_derived_markdown_escapes_lines_that_look_like_markdown():
    """normalize_script drops lines opening with # | > - *; a spoken one must survive."""
    spoken = (mk_sentence("- dash led sentence goes here.".split(), t0=0.0)
              + mk_sentence("A plain one follows it.".split(), t0=6.0))
    asset = Asset(id="1", path="/x/1.mp4", filename="1.mp4", duration_s=30.0,
                  r_frame_rate="30000/1001", avg_frame_rate="30000/1001", timebase=30,
                  width=1920, height=1080, audio_sample_rate=48000, audio_channels=2,
                  sha256="a" * 64, wav_path="/x/1.wav")
    markdown, _ = derive_script({"1": spoken}, [asset])
    assert markdown.splitlines()[0].startswith("\\-"), markdown
    spans, _ = normalize_script(markdown)
    assert [sp.text for sp in spans] == ["- dash led sentence goes here.",
                                         "A plain one follows it."], spans


def test_empty_sentence_is_not_written_as_a_bare_backslash():
    blank = [SpokenToken(idx=0, asset_id="1", start=0.0, end=0.1, text="  ", confidence=0.9)]
    assert autoscript._text(blank) == ""


def test_anchors_keep_a_short_sentence_on_its_own_read():
    spoken = mk_sentence(("All right. We start with the setup today. The setup is simple. "
                          "The setup is simple. All right. That wraps up the setup.").split(), step=3.0)
    asset = mk_asset("1")
    markdown, _ = derive_script({"1": spoken}, [asset])
    spans, tokens = normalize_script(markdown)
    anchors = autoscript.anchor_spans(markdown, tokens, {"1": spoken}, [asset])
    assert [sp.text for sp in spans] == [
        "All right.", "We start with the setup today.", "The setup is simple.",
        "All right.", "That wraps up the setup."], spans

    loose = reconcile(spans, tokens, spoken)
    assert sorted(a.spoken_lo for a in loose if a.span_id == 0) == [0, 16], loose

    pinned = {(a.span_id, a.spoken_lo) for a in reconcile(spans, tokens, spoken, anchors)}
    assert {lo for sid, lo in pinned if sid == 0} == {0}, pinned
    assert {lo for sid, lo in pinned if sid == 3} == {16}, pinned
    assert {lo for sid, lo in pinned if sid == 2} == {8, 12}, "the superseded read still competes"

    assert autoscript.anchor_spans(markdown + "An edit.\n", tokens, {"1": spoken}, [asset]) == {}


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
