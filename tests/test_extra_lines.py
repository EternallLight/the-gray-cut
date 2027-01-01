from __future__ import annotations

import io
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut import pipeline
from graycut.edits import EditContext, put_back_op, replay_edits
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
    line = "My cousin Boris bought the same tool from that shady market yesterday."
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
            assert "already plays" in _refused(p, rows[0]["key"])
            saved = json.loads((p.proj / "edits.json").read_text())["ops"]
            assert [(op["kind"], {inner["kind"] for inner in op["ops"]}) for op in saved] == [("group", {"adjust", "timeline_edit"})]
            p.build()
            assert _cut(p.server) == after and _rows(p.server) == []

            p.server._move_history(-1)
            assert _cut(p.server) == before and _rows(p.server) == ticked
            p.server._move_history(1)
            assert _cut(p.server) == after

            (p.proj / "script.md").write_text(f"{PICK}\n\n{COUSIN}\n\n{WRITE}\n")
            p.build()
            assert _played(p) == f"{PICK} {COUSIN} {WRITE}".split() and _rows(p.server) == []


def test_put_back_needs_a_listed_line_and_a_clip_of_its_take():
    with _project(PICK, COUSIN, WRITE) as p:
        assert _refused(p, "extra-line:gone:1.000") == "This line is not in the Review list any more."
        for clip in ("0", "1"):
            p.server.m_edits_apply({"kind": "delete", "seg_id": clip})
        rows = _rows(p.server)
        assert rows == [{**_row(COUSIN, 4.3, "0:04 to 0:07"), "can_put_back": False}]
        assert "no clip of its take is left" in _refused(p, rows[0]["key"])


def _put_back(clips, line, *ops, regions=None):
    assets = {aid: replace(_asset(aid), duration_s=200.0) for aid in "123"}
    spoken = {aid: [_tok(aid, i) for i in range(100)] for aid in assets}
    spans = {n: Sentence(n, 0, 3 * n, 3 * n + 3) for n in range(len(clips))}
    base = [build_segment("1", spans[n], spoken["1"], *words, 0.9, assets) for n, words in enumerate(clips)]
    ctx = EditContext(spoken, spans, assets, 30, {"1": regions})
    before = replay_edits(base, ops, deepcopy(ctx))
    op = put_back_op({"asset_id": "1", "lo": line[0], "hi": line[1]}, before.layout, ctx, 9)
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
            assert len({round(s.timeline_speed, 1) for s in after.segments if s.seg_id.startswith(clip)}) == 1, case
            assert added > 0 and start(after, "placed:1.0") == start(before, "placed:1.0") + added, case
            assert all(c["audio_fade_in_frames"] and c["audio_fade_out_frames"] for c in after.layout["clips"] if c["track_id"] == "a1"), case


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
