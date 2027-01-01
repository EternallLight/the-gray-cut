from __future__ import annotations

import io
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut import pipeline
from graycut.edits import EditContext, HistoryError, extra_line_op, load_history, replay_edits
from graycut.models import Asset, Sentence
from graycut.server import INVALID_EDIT, RpcError, Server
from graycut.trim import build_segment
from test_edits import _asset, _tok
from test_footprint import batch, group

PICK = "First, pick three good nap spots."
WRITE = "Write each spot down, so nobody else sits there by mistake."
FAVORITE = "By the way, the laundry basket is my personal favorite."
COUSIN = "By the way, the laundry basket belongs to my cousin."
SHA = "a" * 64


def _words(lines):
    at, words = 1.0, []
    for line in lines:
        if isinstance(line, int):
            at += line
            continue
        for word in line.split():
            words.append({"word": " " + word, "start": round(at, 3), "end": round(at + 0.25, 3), "probability": 0.95})
            at += 0.3
        at += 1.5
    return words


@contextmanager
def _project(*lines, script=(PICK, WRITE), copies=1):
    with tempfile.TemporaryDirectory(prefix="extra-lines-") as folder:
        proj, words, assets = Path(folder) / "project", _words(lines), []
        (proj / "cache" / "asr").mkdir(parents=True)
        for name, sha in list(zip("123", (SHA, "b" * 64, "c" * 64)))[:copies]:
            take = Path(folder) / f"{name}.mp4"
            take.write_bytes(b"stand-in take")
            (proj / "cache" / "asr" / f"{sha[:16]}.json").write_text(json.dumps({"segments": [{"words": words}]}))
            assets.append(Asset(name, str(take), take.name, words[-1]["end"] + 2, "30/1", "30/1", 30, 1920, 1080, 48000, 1, sha,
                                str(Path(folder) / "none.wav")))
        (proj / "script.md").write_text("\n\n".join(script) + "\n")
        server = Server(io.StringIO())

        def build(**changes):
            server.m_project_open({"project": str(proj), "script": str(proj / "script.md"), "inputs": [a.path for a in assets], **changes})
            return server._align()

        with patch("graycut.source._prepare_in_process", lambda prepare, args, engine, log, cancel: prepare(
                *args, log=log, cancel=cancel)), \
                patch.object(pipeline, "ingest", lambda inputs, cache, cancel=None: assets):
            build()
            yield SimpleNamespace(proj=proj, server=server, build=build, words=words)


def _rows(server):
    return [i for i in server.m_review_get({})["items"] if i["kind"] == "extra-line"]


def _row(words, start, clock):
    return {"key": f"extra-line:{SHA}:{start:.3f}", "kind": "extra-line", "span_id": None, "at_s": None, "text": words,
            "detail": f"Take 1, {clock}. Not in the script, so it was left out.", "reviewed": False,
            "asset_id": "1", "source_s": start, "can_put_back": True}


def _played(p):
    return [w["word"].strip() for s in p.server._last.segments for w in p.words
            if s.source_in_s <= (w["start"] + w["end"]) / 2 < s.source_out_s]


def _plays_nothing_twice(p):
    ranges = sorted((s.asset_id, s.source_in_s, s.source_out_s) for s in p.server._last.segments)
    return (all(end - start > 2 / 30 for _, start, end in ranges)
            and all(a[0] != b[0] or a[2] <= b[1] for a, b in pairwise(ranges)))


def _refused(p, key):
    try:
        p.server.m_edits_apply({"op": {"kind": "put_back", "key": key}})
    except RpcError as exc:
        assert exc.code == INVALID_EDIT, exc.code
        return exc.message
    raise AssertionError("the line was put back")


def _cut(server):
    timeline = server.m_timeline_get({})
    return timeline["segments"], timeline.get("track_layout")


def test_a_whole_line_between_two_sentences_is_listed():
    for line in (FAVORITE, COUSIN):
        with _project(PICK, line, WRITE) as p:
            assert _rows(p.server) == [_row(line, 4.3, "0:04 to 0:07")]
            assert p.server.m_review_get({})["counts"]["extra-line"] == 1
            assert _played(p) == f"{PICK} {WRITE}".split(), "the cut changed"


def test_an_extra_line_with_the_words_of_a_short_sentence_is_listed_whole():
    line = "My cousin bought the same tool from that shady market yesterday."
    with _project(PICK, "Same tool.", line, WRITE, script=(PICK, "Same tool.", WRITE)) as p:
        assert _rows(p.server) == [_row(line, 6.4, "0:06 to 0:09")]


def test_the_same_line_said_again_gives_one_row():
    with _project(PICK, COUSIN, WRITE, 40, PICK, COUSIN, WRITE) as p:
        assert _rows(p.server) == [_row(COUSIN, 4.3, "0:04 to 0:07")]
    with _project(COUSIN, 40, PICK, COUSIN, WRITE) as p:
        assert [(i["text"], i["source_s"]) for i in _rows(p.server)] == [(COUSIN, 48.8)]
    with _project(PICK, COUSIN, WRITE, copies=3) as p:
        assert {s.asset_id for s in p.server._last.segments} == {"1"}
        assert _rows(p.server) == [_row(COUSIN, 4.3, "0:04 to 0:07")]
        p.server.m_edits_apply({"kind": "put_back", "key": _rows(p.server)[0]["key"]})
        assert _played(p) == f"{PICK} {COUSIN} {WRITE}".split() and _rows(p.server) == []


def test_two_different_lines_that_sound_alike_are_both_listed():
    first = "The first plan costs ten dollars every month and it comes with five seats."
    second = "The second plan costs twenty dollars every month and it comes with nine seats."
    with _project(PICK, first, second, WRITE, 40, second) as p:
        assert [i["text"] for i in _rows(p.server)] == [first, second]


def test_a_split_clip_keeps_one_row_for_its_marker():
    with _project(PICK, "Write each spot down, dear friends, so nobody else sits there by mistake.") as p:
        p.server.m_edits_apply({"kind": "split", "seg_id": "1", "at_s": 6.0})
        review = p.server.m_review_get({})
        assert [s.markers for s in p.server._last.segments] == [[], ["ad-lib"], ["ad-lib"]]
        assert [i["key"] for i in review["items"] if i["kind"] == "ad-lib"] == ["ad-lib:1"] and review["counts"]["ad-lib"] == 1


def test_two_extra_words_inside_a_sentence_stay_in_the_cut():
    said = "Write each spot down, dear friends, so nobody else sits there by mistake."
    with _project(PICK, said) as p:
        assert _rows(p.server) == []
        assert _played(p) == f"{PICK} {said}".split()
        assert [s.markers for s in p.server._last.segments] == [[], ["ad-lib"]]


def test_three_extra_words_inside_a_sentence_list_its_missing_end():
    with _project(PICK, "Write each spot down, so nobody else sits my dear friends, there by mistake.") as p:
        assert _played(p) == f"{PICK} Write each spot down, so nobody else sits".split()
        assert _rows(p.server) == [_row("my dear friends, there by mistake.", 6.7, "0:06 to 0:08")]


def test_five_extra_words_inside_a_sentence_list_what_was_said():
    said = "Write each spot down, and my cousin is funny, so nobody else sits there by mistake."
    with _project(PICK, said) as p:
        uncovered = lambda: [i["text"] for i in p.server.m_review_get({})["items"] if i["kind"] == "uncovered"]
        assert _rows(p.server) == [_row(said, 4.3, "0:04 to 0:09")] and uncovered() == [WRITE]
        p.server.m_edits_apply({"kind": "put_back", "key": _rows(p.server)[0]["key"]})
        assert _rows(p.server) == [] and _played(p) == f"{PICK} {said}".split()


def test_retakes_and_short_lines_are_not_listed():
    with _project(PICK, "Sorry. Let me do that again.", PICK, "My cousin.", WRITE, "Um, let me read it one more time.", WRITE, "Okay, one more time.", WRITE) as p:
        assert _rows(p.server) == []
    for line, clock in (("My cousin sleeps.", "0:04 to 0:05"), ("Let me go over the rules.", "0:04 to 0:06"),
                        ("Let me do that again, and by the way my cousin owns the laundry basket.", "0:04 to 0:08")):
        with _project(PICK, line, WRITE) as p:
            assert _rows(p.server) == [_row(line, 4.3, clock)]


def test_lines_said_in_one_breath_share_a_row():
    with _project(PICK, f"{COUSIN} Um, my neighbour naps there every afternoon.", "Dogs never understand good furniture.", WRITE) as p:
        both = f"{COUSIN} my neighbour naps there every afternoon."
        dogs = _row("Dogs never understand good furniture.", 10.9, "0:10 to 0:12")
        assert _rows(p.server) == [_row(both, 4.3, "0:04 to 0:09"), dogs]
        p.server.m_edits_apply({"kind": "put_back", "key": _rows(p.server)[0]["key"]})
        assert _rows(p.server) == [dogs]
        assert _played(p) == f"{PICK} {COUSIN} Um, my neighbour naps there every afternoon. {WRITE}".split()


def test_an_extra_line_is_found_when_the_transcript_has_no_full_stops():
    first, extra, second = (line.rstrip(".") for line in (PICK, COUSIN, WRITE))
    with _project(f"{first} {second}.", 40, f"{first} {second}.") as p:
        assert _rows(p.server) == [] and _played(p) == f"{first} {second}.".split()
    with _project(f"{first} {extra} {second}.") as p:
        assert _rows(p.server) == [_row(extra, 2.8, "0:02 to 0:05")]


def test_put_back_plays_the_line_once_and_undo_takes_it_out():
    for gaps in (("Sorry.", "Sorry. Lunch first. Sorry."), ("Sorry. Lunch first. Sorry.", "Sorry."), ("Sorry.", "")):
        with _project(*filter(None, (PICK, gaps[0], COUSIN, gaps[1], WRITE))) as p:
            rows, before = _rows(p.server), _cut(p.server)
            assert [i["text"] for i in rows] == [COUSIN]
            p.server.m_review_mark({"key": rows[0]["key"]})
            p.build()
            ticked = [{**rows[0], "reviewed": True}]
            assert _rows(p.server) == ticked and _cut(p.server) == before

            p.server.m_edits_apply({"op": {"kind": "put_back", "key": rows[0]["key"]}})
            after = _cut(p.server)
            assert _played(p) == f"{PICK} {COUSIN} {WRITE}".split(), _played(p)
            assert _rows(p.server) == []
            assert _refused(p, rows[0]["key"]) == "This line already plays in the cut."
            saved = json.loads((p.proj / "edits.json").read_text())["ops"]
            assert [op["kind"] for op in saved] == ["put_back"]
            p.build()
            assert _cut(p.server) == after and _rows(p.server) == []

            p.server._move_history(-1)
            assert _cut(p.server) == before and _rows(p.server) == ticked
            p.server._move_history(1)
            assert _cut(p.server) == after

            (p.proj / "script.md").write_text(f"{PICK}\n\n{COUSIN}\n\n{WRITE}\n")
            p.build()
            assert _played(p) == f"{PICK} {COUSIN} {WRITE}".split() and _rows(p.server) == []
            assert _plays_nothing_twice(p) and len(p.server._last.segments) == 3
            assert [(e["status"], e["note"]) for e in p.server._last.edit_log] == [("applied", "This line already plays in the cut.")]


def test_a_line_finds_its_place_again_when_an_earlier_sentence_gets_longer():
    hello, sleep = "Welcome to my cat channel,", "It is about sleeping well."
    with _project(hello, sleep, PICK, COUSIN, WRITE, script=("Welcome to my cat channel.", PICK, WRITE)) as p:
        row = next(i for i in _rows(p.server) if i["text"] == COUSIN)
        p.server.m_edits_apply({"kind": "put_back", "key": row["key"]})
        assert _played(p) == f"{hello} {PICK} {COUSIN} {WRITE}".split()
        (p.proj / "script.md").write_text(f"Welcome to my cat channel, it is about sleeping well.\n\n{PICK}\n\n{WRITE}\n")
        p.build()
        assert _played(p) == f"{hello} {sleep} {PICK} {COUSIN} {WRITE}".split(), _played(p)
        assert _plays_nothing_twice(p) and _rows(p.server) == []


def test_a_line_next_to_a_trimmed_clip_adds_no_review_row():
    hello, sleep = "Welcome to my cat channel,", "it is about sleeping well."
    with _project(hello, sleep, COUSIN, 20, PICK, WRITE, script=(f"{hello} {sleep}", PICK, WRITE)) as p:
        others = lambda: [i for i in p.server.m_review_get({})["items"] if i["kind"] != "extra-line"]
        before = others()
        assert "retake-trimmed" in [i["kind"] for i in before]
        p.server.m_edits_apply({"kind": "put_back", "key": _rows(p.server)[0]["key"]})
        assert _rows(p.server) == [] and others() == before


def test_swapping_the_read_next_to_the_line_takes_the_line_out():
    with _project(PICK, 20, COUSIN, WRITE, 20, WRITE) as p:
        rows, near = _rows(p.server), p.server._last.segments[1]
        p.server.m_edits_apply({"kind": "put_back", "key": rows[0]["key"]})
        assert [s.seg_id for s in p.server._last.segments] == ["0", "back:1", "1"]
        asset_id, lo, hi, _ = near.alternates[0]
        p.server.m_edits_apply(group(0, kind="alternate", span_id=near.span_id, asset_id=asset_id, spoken_lo=lo, spoken_hi=hi))
        assert _played(p) == f"{PICK} {WRITE}".split() and _rows(p.server) == rows


def test_a_saved_put_back_needs_its_take_and_a_valid_range():
    with _project(PICK, COUSIN, WRITE) as p:
        rows, before = _rows(p.server), _cut(p.server)
        p.server.m_edits_apply({"kind": "put_back", "key": rows[0]["key"]})
        saved = json.loads((p.proj / "edits.json").read_text())

        def save(**changes):
            (p.proj / "edits.json").write_text(json.dumps({**saved, "ops": [{**saved["ops"][0], **changes}]}))

        for changes in ({"source_sha256": "f" * 64}, {"asset_id": "2"}):
            save(**changes)
            p.build()
            assert [e["status"] for e in p.server._last.edit_log] == ["orphaned"]
            assert (_rows(p.server), _cut(p.server)) == (rows, before)
        for changes in ({"asset_id": 1}, {"source_sha256": None}, {"source_in_s": -1}, {"source_in_s": "4"}, {"source_out_s": 0},
                        {"speed": None}, {"speed": 0}):
            save(**changes)
            try:
                load_history(p.proj)
            except HistoryError as exc:
                assert "Invalid put back edit" in str(exc), exc
            else:
                raise AssertionError(f"{changes} was loaded")


def test_put_back_needs_a_listed_line_and_a_clip_of_its_take():
    with _project(PICK, COUSIN, WRITE) as p:
        lock = lambda locked: p.server.m_edits_apply({"kind": "timeline_edit", "action": "track_settings", "track_id": "v1", "locked": locked})
        lock(True)
        assert "is locked" in _refused(p, _rows(p.server)[0]["key"])
        lock(False)
        assert _refused(p, "extra-line:gone:1.000") == "This line is not in the Review list any more."
        for clip in ("0", "1"):
            p.server.m_edits_apply({"kind": "delete", "seg_id": clip})
        rows = _rows(p.server)
        assert rows == [{**_row(COUSIN, 4.3, "0:04 to 0:07"), "can_put_back": False}]
        assert _refused(p, rows[0]["key"]) == "No clip of this take is left on V1."


def _put_back(clips, line, *ops, regions=None):
    assets = {aid: replace(_asset(aid), duration_s=200.0) for aid in "123"}
    spoken = {aid: [_tok(aid, i) for i in range(100)] for aid in assets}
    spans = {n: Sentence(n, 0, 3 * n, 3 * n + 3) for n in range(len(clips))}
    base = [build_segment("1", spans[n], spoken["1"], *words, 0.9, assets) for n, words in enumerate(clips)]
    ctx = EditContext(spoken, spans, assets, 30, {"1": regions})
    before = replay_edits(base, ops, deepcopy(ctx))
    op = extra_line_op({"asset_id": "1", "lo": line[0], "hi": line[1]}, ctx)
    after = replay_edits(base, [*ops, {**op, "id": 9}], deepcopy(ctx))
    assert [entry["status"] for entry in after.log] == ["applied"] * (len(ops) + 1), after.log
    return before, after


def _heard(state):
    return [i for s in state.segments for i in range(100) if s.source_in_s <= i + 0.25 < s.source_out_s]


def _added(before, after):
    return sum(s.timeline_duration_frames for s in after.segments) - sum(s.timeline_duration_frames for s in before.segments)


def test_put_back_moves_other_tracks_and_keeps_speed_and_sound_fades():
    screencast = batch(1, action="place", asset_id="2", track_id="v2", start_frame=230, source_in_s=10, source_out_s=11)

    def start(state, clip):
        return next(c["start_frame"] for c in state.layout["clips"] if c["id"] == clip)

    for lo, hi, clip, grown, kept in ((4, 7, "0", 0, []), (8, 11, "1", 0, []), (4, 7, "0", 860, [3]), (4, 7, "0", 2000, [3])):
        for speed in (1, 1.37, 12):
            before, after = _put_back([(0, 3), (12, 15)], (lo, hi), screencast,
                                      batch(2, action="speed", clip_id=f"segment:{clip}", speed=speed),
                                      group(3, kind="adjust", seg_id="0", edge="out", delta_ms=grown))
            case, added = (lo, clip, grown, speed, _heard(after)), _added(before, after)
            assert _heard(after) == sorted([0, 1, 2, *kept, *range(lo, hi), 12, 13, 14]), case
            near, line = (next(s.timeline_speed for s in after.segments if s.seg_id == seg_id) for seg_id in (clip, "back:9"))
            assert abs(line - near) < speed / 20, case
            assert added > 0 and start(after, "placed:1.0") == start(before, "placed:1.0") + added, case
            sound = sorted((c for c in after.layout["clips"] if c["track_id"] == "a1"), key=lambda c: c["start_frame"])
            for left, right in pairwise(sound):
                seamless = speed == 1 and left["source_out_s"] == right["source_in_s"]
                assert [bool(left["audio_fade_out_frames"]), bool(right["audio_fade_in_frames"])] == [not seamless] * 2, case


def test_clips_that_cross_the_join_play_on_and_grow_by_the_line():
    def others(state):
        return {c["id"]: (c["start_frame"], c["duration_frames"], round(c["source_in_s"], 3), round(c["source_out_s"], 3))
                for c in state.layout["clips"] if c["origin_kind"] != "segment"}

    for line in ((30, 35), (50, 55)):
        before, after = _put_back(
            [(0, 6), (60, 66)], line,
            batch(1, action="place", asset_id="2", track_id="v2", start_frame=100, source_in_s=2, source_out_s=10, policy="screencast"),
            batch(2, action="place", asset_id="3", track_id="a3", start_frame=0, source_in_s=0, source_out_s=11))
        added = _added(before, after)
        assert _heard(after) == [*range(6), *range(*line), *range(60, 66)] and 130 < added < 170
        assert others(after) == {clip: (start, frames + added, lo, round(hi + added / 30, 3))
                                 for clip, (start, frames, lo, hi) in others(before).items()}


def test_only_the_missing_part_of_a_line_is_put_back():
    for clip, heard in (((4, 9), [*range(4, 9)]), ((5, 10), [*range(5, 10)]), ((4, 6), [*range(4, 10)]), ((8, 10), [*range(4, 10)])):
        _, after = _put_back([(0, 3), clip, (20, 23)], (4, 10))
        assert _heard(after) == [0, 1, 2, *heard, 20, 21, 22], clip


def test_a_video_fade_moves_to_the_far_end_of_the_line():
    fades = {"id": 1, "kind": "timeline_edit", "action": "default_fades", "clip_ids": ["segment:0", "segment:1"]}
    fast = batch(2, action="speed", clip_id="segment:1", speed=4)
    for line, near, edge in (((22, 23), "segment:1", 1), ((2, 6), "segment:0", 0)):
        before, after = _put_back([(10, 13), (14, 20)], line, fades, fast)
        old, new = ({c["id"]: (c.get("video_fade_in_frames", 0), c.get("video_fade_out_frames", 0))
                     for c in state.layout["clips"] if c["kind"] == "video"} for state in (before, after))
        assert old[near][edge] == 30 and new[near] == (0, 0) and new["segment:back:9"][1 - edge] == 0
        assert new["segment:back:9"][edge] == min(30, _added(before, after)), new


def test_the_line_looks_and_sounds_like_the_clip_next_to_it():
    _, after = _put_back([(0, 3), (20, 23)], (4, 7),
                         batch(1, action="clip_motion", clip_id="segment:0", motion={"offset_x": 5, "offset_y": 0, "scale": 1.2}),
                         batch(2, action="clip_opacity", clip_id="segment:0", opacity=0.5),
                         batch(3, action="clip_props", clip_id="segment:0", visible=False),
                         batch(4, action="audio_enabled", clip_id="audio:segment:0", enabled=False))
    clips = {c["id"]: [c.get(key) for key in ("visible", "opacity", "motion", "suppressed")] for c in after.layout["clips"]}
    assert clips["segment:back:9"] == clips["segment:0"] != clips["segment:1"]
    assert clips["audio:segment:back:9"] == clips["audio:segment:0"] != clips["audio:segment:1"]


def test_a_clip_on_another_track_does_not_block_the_line():
    for moved, line in (("1", (12, 16)), ("0", (12, 16)), ("1", (50, 54)), ("2", (50, 54))):
        both = [f"segment:{moved}", f"audio:segment:{moved}"]
        before, after = _put_back([(0, 3), (3, 6), (60, 63), (63, 66)], line, batch(
            1, action="move_clips", clip_ids=both, delta_frames=0, track_targets=dict(zip(both, ("v2", "a3")))))
        new = next(s for s in after.segments if s.source_in_s <= line[0] + 0.25 < s.source_out_s)
        assert sorted(_heard(after)) == sorted([*range(6), *range(*line), *range(60, 66)]), (moved, line, _heard(after))
        assert next(c["track_id"] for c in after.layout["clips"] if c["id"] == f"segment:{new.seg_id}") == "v1"


def test_put_back_plays_a_first_word_that_the_transcript_puts_too_early():
    regions = [(0.0, 2.5), (10.4, 13.5), (20.0, 22.5)]
    _, after = _put_back([(0, 3), (20, 23)], (10, 13), batch(1, action="speed", clip_id="segment:0", speed=1), regions=regions)
    assert _heard(after) == [0, 1, 2, 10, 11, 12, 20, 21, 22]


def _rewritten(lines, script, edits, clip):
    with _project(*lines, script=script) as p:
        for op in edits:
            p.server.m_edits_apply({"op": {**op, "key": _rows(p.server)[0]["key"]} if op["kind"] == "put_back" else op})
        (p.proj / "script.md").write_text(script[1] + "\n")
        p.build()
        line = next(s for s in p.server._last.segments if s.seg_id == clip)
        return round(line.source_out_s, 3), round(line.timeline_speed, 3)


def test_a_new_script_keeps_the_edits_and_the_speed_of_a_line_that_was_put_back():
    nudge = {"kind": "adjust", "seg_id": "back:2", "edge": "out", "delta_ms": -33}
    drag = batch(3, action="trim", clip_id="segment:back:2", source_in_s=9.0, source_out_s=12.1)
    for edit, out in ((nudge, 12.467), (drag, 12.1)):
        fast = batch(1, action="speed", clip_id="segment:0", speed=1.25)
        assert _rewritten((PICK, 5, COUSIN, WRITE), (PICK, WRITE), (fast, {"kind": "put_back"}, edit), "back:2") == (out, 1)


def test_a_nudged_clip_opens_when_a_new_script_changes_its_length():
    sun = "Then wait for the sun to move across the kitchen floor."
    speed = lambda value: batch(1, action="speed", clip_id="segment:0", speed=value)
    nudge = {"kind": "adjust", "seg_id": "0", "edge": "out", "delta_ms": -33}
    assert _rewritten((PICK, WRITE, sun), (PICK, sun), (speed(1.25), speed(1), nudge), "0") == (13.967, 1)


def test_only_the_first_cut_of_a_written_script_lists_extra_lines():
    with _project(PICK, COUSIN, WRITE) as p:
        listed = _rows(p.server)
        copy = p.server.m_sequences_duplicate({"id": "main"})["sequence"]["id"]
        p.server.m_sequences_open({"id": copy})
        assert listed and _rows(p.server) == []
        p.server.m_sequences_open({"id": "main"})
        assert _rows(p.server) == listed

        p.build(script=None)
        assert _rows(p.server) == [] and COUSIN.split()[-1] in _played(p)

        retold = p.proj / "script.retold.md"
        retold.write_text(f"<!-- graycut:retold 0 2 -->\n{PICK}\n\n{WRITE}\n")
        p.build(retell={"provider": "claude", "model": "fake-model"})
        kinds = lambda: [i["kind"] for i in p.server.m_review_get({})["items"] if i["kind"] in ("extra-line", "left-out")]
        assert p.server._session.script == str(retold) and kinds() == ["left-out"]
        retold.write_text(retold.read_text() + "\nA line I added.\n")
        p.build(retell={"provider": "claude", "model": "fake-model"})
        assert kinds() == []


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
