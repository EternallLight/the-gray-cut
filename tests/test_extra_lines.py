from __future__ import annotations

import io
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from copy import deepcopy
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
def _project(*lines):
    with tempfile.TemporaryDirectory(prefix="extra-lines-") as folder:
        proj, words = Path(folder) / "project", _words(lines)
        take = Path(folder) / "1.mp4"
        take.write_bytes(b"stand-in take")
        (proj / "cache" / "asr").mkdir(parents=True)
        (proj / "cache" / "asr" / f"{SHA[:16]}.json").write_text(json.dumps({"segments": [{"words": words}]}))
        (proj / "script.md").write_text(f"{PICK}\n\n{WRITE}\n")
        asset = Asset("1", str(take), "1.mp4", words[-1]["end"] + 2, "30/1", "30/1", 30, 1920, 1080, 48000, 1, SHA,
                      str(Path(folder) / "none.wav"))
        server = Server(io.StringIO())

        def build(**changes):
            server.m_project_open({"project": str(proj), "script": str(proj / "script.md"), "inputs": [str(take)], **changes})
            return server._align()

        with patch("graycut.source._prepare_in_process", lambda prepare, args, engine, log, cancel: prepare(
                *args, log=log, cancel=cancel)), \
                patch.object(pipeline, "ingest", lambda inputs, cache, cancel=None: [asset]):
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


def test_two_extra_words_inside_a_sentence_stay_in_the_cut():
    said = "Write each spot down, dear friends, so nobody else sits there by mistake."
    with _project(PICK, said) as p:
        assert _rows(p.server) == []
        assert _played(p) == f"{PICK} {said}".split()
        assert [s.markers for s in p.server._last.segments] == [[], ["ad-lib"]]


def test_five_extra_words_inside_a_sentence_list_what_was_said():
    said = "Write each spot down, and my cousin is funny, so nobody else sits there by mistake."
    with _project(PICK, said) as p:
        uncovered = lambda: [i["text"] for i in p.server.m_review_get({})["items"] if i["kind"] == "uncovered"]
        assert _rows(p.server) == [_row(said, 4.3, "0:04 to 0:09")] and uncovered() == [WRITE]
        p.server.m_edits_apply({"kind": "put_back", "key": _rows(p.server)[0]["key"]})
        assert _rows(p.server) == [] and _played(p) == f"{PICK} {said}".split()


def test_retakes_and_short_lines_are_not_listed():
    with _project(PICK, "Sorry. Let me do that again.", PICK, "My cousin sleeps.", WRITE, "Um, let me read it one more time.", WRITE) as p:
        assert _rows(p.server) == []
    for line, clock in (("My funny cousin sleeps.", "0:04 to 0:05"), ("Let me show you my favorite laundry basket.", "0:04 to 0:06")):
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
    for gaps in (("Sorry.", "Sorry. Lunch first. Sorry."), ("Sorry. Lunch first. Sorry.", "Sorry.")):
        with _project(PICK, gaps[0], COUSIN, gaps[1], WRITE) as p:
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
            assert [(op["kind"], [inner["kind"] for inner in op["ops"]]) for op in saved] == [("group", ["adjust", "timeline_edit"])]
            p.build()
            assert _cut(p.server) == after and _rows(p.server) == []

            p.server._move_history(-1)
            assert _cut(p.server) == before and _rows(p.server) == ticked


def test_put_back_needs_a_listed_line_and_a_clip_of_its_take():
    with _project(PICK, COUSIN, WRITE) as p:
        assert _refused(p, "extra-line:gone:1.000") == "This line is not in the Review list any more."
        for clip in ("0", "1"):
            p.server.m_edits_apply({"kind": "delete", "seg_id": clip})
        rows = _rows(p.server)
        assert rows == [{**_row(COUSIN, 4.3, "0:04 to 0:07"), "can_put_back": False}]
        assert "no clip of its take is left" in _refused(p, rows[0]["key"])


def test_put_back_moves_other_tracks_and_keeps_speed():
    assets = {"1": _asset("1"), "2": _asset("2")}
    spoken = {aid: [_tok(aid, i) for i in range(20)] for aid in assets}
    spans = {0: Sentence(0, 0, 0, 3), 1: Sentence(1, 0, 3, 6)}
    base = [build_segment("1", spans[0], spoken["1"], 0, 3, 0.9, assets), build_segment("1", spans[1], spoken["1"], 12, 15, 0.9, assets)]
    ctx = EditContext(spoken, spans, assets, 30)
    screencast = batch(1, action="place", asset_id="2", track_id="v2", start_frame=230, source_in_s=10, source_out_s=11)

    def heard(state):
        return [i for s in state.segments for i in range(20) if s.source_in_s <= i + 0.25 < s.source_out_s]

    def start(state, clip):
        return next(c["start_frame"] for c in state.layout["clips"] if c["id"] == clip)

    for lo, hi, clip, grown, kept in ((4, 7, "0", 0, []), (8, 11, "1", 0, []), (4, 7, "0", 860, [3]), (4, 7, "0", 2000, [3])):
        for speed in (1, 1.37, 12):
            ops = [screencast, batch(2, action="speed", clip_id=f"segment:{clip}", speed=speed),
                   group(3, kind="adjust", seg_id="0", edge="out", delta_ms=grown)]
            before = replay_edits(base, ops, deepcopy(ctx))
            op = put_back_op({"asset_id": "1", "lo": lo, "hi": hi}, before.segments, ctx)
            after = replay_edits(base, [*ops, {**op, "id": 9}], deepcopy(ctx))
            case = (lo, clip, grown, speed, after.log, heard(after))
            assert [entry["status"] for entry in after.log] == ["applied"] * (len(ops) + 1), case
            assert heard(after) == sorted([0, 1, 2, *kept, *range(lo, hi), 12, 13, 14]), case
            assert len({round(s.timeline_speed, 1) for s in after.segments if s.seg_id.startswith(clip)}) == 1, case
            added = sum(s.timeline_duration_frames for s in after.segments) - sum(s.timeline_duration_frames for s in before.segments)
            assert added > 0 and start(after, "placed:1.0") == start(before, "placed:1.0") + added, case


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
