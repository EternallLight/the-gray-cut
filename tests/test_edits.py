"""Manual edit log (Phase 5): validation, deterministic replay, orphan handling,
survive-reprocess, and export-reflects-edit. Pure synthetic fixtures — no ASR,
no warm cache, runs on a bare checkout:

    uv run python tests/test_edits.py
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.edits import EditContext, EditHistory, apply_edit_log, load_edits, load_history, save_edits
from graycut.export_xmeml import TIMEBASE, write_xmeml
from graycut.models import Asset, Sentence, SpokenToken
from graycut.trim import build_segment


def _asset(aid):
    return Asset(id=aid, path=f"/m/{aid}.mp4", filename=f"{aid}.mp4", duration_s=30.0,
                 r_frame_rate="30/1", avg_frame_rate="30/1", timebase=30, width=1920,
                 height=1080, audio_sample_rate=48000, audio_channels=1, sha256="x")


def _tok(aid, i, conf=0.9):
    return SpokenToken(idx=i, asset_id=aid, start=float(i), end=float(i) + 0.5, text="w", confidence=conf)


def _fixture():
    """Two takes, two script spans; base = span0 from take 1, span1 from take 1.
    Span 0 carries take 2 as an emitted alternate."""
    assets = {"1": _asset("1"), "2": _asset("2")}
    spoken = {"1": [_tok("1", i) for i in range(10)], "2": [_tok("2", i) for i in range(10)]}
    spans = {0: Sentence(0, 0, 0, 2, text="one"), 1: Sentence(1, 0, 2, 4, text="two")}
    base = [
        build_segment("1", spans[0], spoken["1"], 1, 3, 0.9, assets, alternates=[("2", 1, 3, 0.8)]),
        build_segment("1", spans[1], spoken["1"], 5, 7, 0.9, assets),
    ]
    ctx = EditContext(spoken, spans, assets, TIMEBASE)
    return base, ctx, assets, spans


def test_adjust_within_media():
    base, ctx, _, _ = _fixture()
    out0 = base[0].source_out_s
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "adjust", "seg_id": "0",
                                       "edge": "out", "delta_ms": 500}], ctx)
    assert log[0]["status"] == "applied", log
    assert abs(segs[0].source_out_s - (out0 + 0.5)) < 1e-6, segs[0].source_out_s


def test_adjust_clamps_and_reports():
    base, ctx, _, _ = _fixture()
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "adjust", "seg_id": "0",
                                       "edge": "out", "delta_ms": 10 ** 9}], ctx)
    assert log[0]["status"] == "clamped" and "clamped" in log[0]["note"], log
    assert abs(segs[0].source_out_s - 30.0) < 1e-6, "out must clamp to media duration"


def test_adjust_rejects_bad_edge():
    base, ctx, _, _ = _fixture()
    _, log, _ = apply_edit_log(base, [{"id": 1, "kind": "adjust", "seg_id": "0",
                                    "edge": "sideways", "delta_ms": 100}], ctx)
    assert log[0]["status"] == "rejected" and "edge" in log[0]["note"], log


def test_slip_shifts_window_preserving_length():
    base, ctx, _, _ = _fixture()
    in0, out0 = base[0].source_in_s, base[0].source_out_s
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "adjust", "seg_id": "0",
                                       "edge": "slip", "delta_ms": 500}], ctx)
    assert log[0]["status"] == "applied", log
    assert abs(segs[0].source_in_s - (in0 + 0.5)) < 1e-6, segs[0].source_in_s
    assert abs(segs[0].source_out_s - (out0 + 0.5)) < 1e-6, segs[0].source_out_s
    assert abs((segs[0].source_out_s - segs[0].source_in_s) - (out0 - in0)) < 1e-6, "slip changed length"


def test_slip_clamps_at_media_start():
    base, ctx, _, _ = _fixture()
    length = base[0].source_out_s - base[0].source_in_s
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "adjust", "seg_id": "0",
                                       "edge": "slip", "delta_ms": -10 ** 9}], ctx)
    assert log[0]["status"] == "clamped" and "clamped" in log[0]["note"], log
    assert abs(segs[0].source_in_s) < 1e-6, "in must clamp to 0"
    assert abs((segs[0].source_out_s - segs[0].source_in_s) - length) < 1e-6, "length preserved at clamp"


def test_slip_clamps_at_media_end():
    base, ctx, _, _ = _fixture()
    length = base[0].source_out_s - base[0].source_in_s
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "adjust", "seg_id": "0",
                                       "edge": "slip", "delta_ms": 10 ** 9}], ctx)
    assert log[0]["status"] == "clamped", log
    assert abs(segs[0].source_out_s - 30.0) < 1e-6, "out must clamp to media duration"
    assert abs((segs[0].source_out_s - segs[0].source_in_s) - length) < 1e-6, "length preserved at clamp"


def test_restore_pause_extends_out():
    base, ctx, _, _ = _fixture()
    out0 = base[0].source_out_s
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "restore_pause", "seg_id": "0",
                                       "edge": "out", "ms": 300}], ctx)
    assert log[0]["status"] in ("applied", "clamped")
    assert segs[0].source_out_s > out0, "restore_pause must give back trimmed time"


def _joined(gap=0.0):
    base, ctx, _, _ = _fixture()
    base[0].source_out_s, base[1].source_in_s = 2.44, 2.44 + gap
    return base, ctx


def test_restore_pause_on_a_joined_edge_never_replays_the_next_clip():
    base, ctx = _joined()
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "restore_pause", "seg_id": "0", "edge": "out", "ms": 240},
                                         {"id": 2, "kind": "restore_pause", "seg_id": "1", "edge": "in", "ms": 240}], ctx)
    assert (segs[0].source_out_s, segs[1].source_in_s) == (2.44, 2.44), segs
    assert [e["status"] for e in log] == ["clamped", "clamped"], log
    assert [e["note"] for e in log] == ["no trimmed pause left; the next clip from this take starts here",
                                        "no trimmed pause left; the previous clip from this take ends here"], log


def test_restore_pause_stops_at_the_next_clip_from_the_take():
    base, ctx = _joined(gap=0.1)
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "restore_pause", "seg_id": "0",
                                          "edge": "out", "ms": 300}], ctx)
    assert segs[0].source_out_s == segs[1].source_in_s == 2.54, segs
    assert log[0]["status"] == "clamped", log


def test_split_then_merge_roundtrip():
    base, ctx, _, _ = _fixture()
    in0, out0 = base[0].source_in_s, base[0].source_out_s
    mid = (in0 + out0) / 2
    segs, log, _ = apply_edit_log(base, [
        {"id": 1, "kind": "split", "seg_id": "0", "at_s": mid},
        {"id": 2, "kind": "merge", "seg_id": "0"},
    ], ctx)
    assert [e["status"] for e in log] == ["applied", "applied"], log
    assert abs(segs[0].source_in_s - in0) < 1e-6 and abs(segs[0].source_out_s - out0) < 1e-6

    # split alone leaves two clips sharing the span, second id minted from the op id
    segs2, _, _ = apply_edit_log(base, [{"id": 7, "kind": "split", "seg_id": "0", "at_s": mid}], ctx)
    assert len(segs2) == 3 and segs2[0].span_id == segs2[1].span_id == 0
    assert segs2[1].seg_id == "0:7", segs2[1].seg_id


def test_split_and_merge_ignore_a_take_fingerprint():
    base, ctx, _, _ = _fixture()
    mid = (base[0].source_in_s + base[0].source_out_s) / 2
    _, log, _ = apply_edit_log(base, [
        {"id": 1, "kind": "split", "seg_id": "0", "at_s": mid, "source_sha256": "stale"},
        {"id": 2, "kind": "merge", "seg_id": "0", "source_sha256": "stale"},
    ], ctx)
    assert [e["status"] for e in log] == ["applied", "applied"], log


def test_reject_split_outside_clip():
    base, ctx, _, _ = _fixture()
    _, log, _ = apply_edit_log(base, [{"id": 1, "kind": "split", "seg_id": "0", "at_s": 99.0}], ctx)
    assert log[0]["status"] == "rejected" and "inside" in log[0]["note"], log


def test_reject_merge_across_takes():
    base, ctx, _, _ = _fixture()          # base[0] take 1, base[1] take 1 -> same take, so make them differ
    base[1] = build_segment("2", Sentence(1, 0, 2, 4, text="two"),
                            [_tok("2", i) for i in range(10)], 5, 7, 0.9,
                            {"2": _asset("2")})
    ctx.spoken_by_asset["2"] = [_tok("2", i) for i in range(10)]
    _, log, _ = apply_edit_log(base, [{"id": 1, "kind": "merge", "seg_id": "0"}], ctx)
    assert log[0]["status"] == "rejected" and "different takes" in log[0]["note"], log


def test_reject_merge_across_script_spans():
    base, ctx, _, _ = _fixture()
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "merge", "seg_id": "0"}], ctx)
    assert log[0]["status"] == "rejected" and "different script sentences" in log[0]["note"], log
    assert segs == base


def test_merge_same_span_small_source_gap_applies():
    base, ctx, _, _ = _fixture()
    base[1] = replace(base[1], span_id=0, seg_id="0:split")
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "merge", "seg_id": "0"}], ctx)
    assert log[0]["status"] == "applied", log
    assert len(segs) == 1
    assert abs(segs[0].source_in_s - base[0].source_in_s) < 1e-6
    assert abs(segs[0].source_out_s - base[1].source_out_s) < 1e-6


def test_source_merge_small_gap_applies():
    base, ctx, _, _ = _fixture()
    base = [replace(s, span_id=None, kind="source", seg_id=str(i)) for i, s in enumerate(base)]
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "merge", "seg_id": "0"}], ctx)
    assert log[0]["status"] == "applied", log
    assert len(segs) == 1 and segs[0].kind == "source" and segs[0].span_id is None
    assert (segs[0].source_in_s, segs[0].source_out_s) == (0.7, 6.74)


def test_old_cross_span_merge_history_preserves_neighbor_after_alternate_or_drop():
    base, ctx, _, _ = _fixture()
    for change in ({"kind": "alternate", "span_id": 0, "asset_id": "2", "spoken_lo": 1, "spoken_hi": 3},
                   {"kind": "drop_span", "span_id": 0}):
        with tempfile.TemporaryDirectory() as project:
            path = Path(project) / "edits.json"
            path.write_text(json.dumps({"ops": [{"id": 1, "kind": "merge", "seg_id": "0"},
                                                {"id": 2, **change}], "next_id": 3}))
            history = load_history(project)
            segs, log, _ = apply_edit_log(base, history.active, ctx)
            assert [s["status"] for s in log] == ["rejected", "applied"], log
            assert "different script sentences" in log[0]["note"], log
            assert segs[-1] == base[1], segs
            assert [(s.asset_id, s.span_id) for s in segs] == (
                [("2", 0), ("1", 1)] if change["kind"] == "alternate" else [("1", 1)])
            undone, _, _ = apply_edit_log(base, history.move(-1).active, ctx)
            assert undone == base


def test_cross_span_merge_rpc_returns_reason_without_saving():
    from graycut.server import INVALID_EDIT, Server

    base, ctx, _, _ = _fixture()
    wire = io.StringIO()
    server = Server(wire)
    with tempfile.TemporaryDirectory() as project:
        server._session = SimpleNamespace(project=project, history=EditHistory())
        server._last = SimpleNamespace(base=base, ctx=ctx)
        server._dispatch({"jsonrpc": "2.0", "id": 1, "method": "edits.apply",
                          "params": {"op": {"kind": "merge", "seg_id": "0"}}})
        response = json.loads(wire.getvalue())
        assert response["error"] == {"code": INVALID_EDIT,
                                     "message": "cannot merge clips from different script sentences"}, response
        assert server._session.history == EditHistory()
        assert not (Path(project) / "edits.json").exists()
        assert [(s.span_id, s.source_in_s, s.source_out_s) for s in base] == [(0, 0.7, 2.74), (1, 4.7, 6.74)]


def test_reject_merge_out_of_source_order():
    """Neighbours on the timeline but reversed in source: merging would rewind the take."""
    base, ctx, _, spans = _fixture()
    toks = ctx.spoken_by_asset["1"]
    base[0] = build_segment("1", spans[0], toks, 5, 7, 0.9, {"1": _asset("1")})
    base[1] = build_segment("1", spans[1], toks, 1, 3, 0.9, {"1": _asset("1")})
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "merge", "seg_id": "0"}], ctx)
    assert log[0]["status"] == "rejected" and "source order" in log[0]["note"], log
    assert len(segs) == 2


def test_reject_merge_far_apart_in_source():
    """Same take, ~20s apart: min/max would splice in everything in between."""
    base, ctx, _, spans = _fixture()
    toks = [_tok("1", i) for i in range(30)]
    ctx.spoken_by_asset["1"] = toks
    base[0] = build_segment("1", spans[0], toks, 1, 3, 0.9, {"1": _asset("1")})
    base[1] = build_segment("1", spans[1], toks, 25, 27, 0.9, {"1": _asset("1")})
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "merge", "seg_id": "0"}], ctx)
    assert log[0]["status"] == "rejected" and "apart in the source" in log[0]["note"], log
    assert len(segs) == 2


def test_duplicate_base_seg_ids_disambiguated():
    """Two base segments sharing a seg_id would make ops silently target only the
    first — the replay suffixes the twin so each stays individually addressable."""
    base, ctx, _, spans = _fixture()
    twin = build_segment("1", spans[0], ctx.spoken_by_asset["1"], 5, 7, 0.9, {"1": _asset("1")})
    segs, log, _ = apply_edit_log(base + [twin], [{"id": 1, "kind": "adjust", "seg_id": "0~1",
                                                "edge": "out", "delta_ms": 500}], ctx)
    assert log[0]["status"] == "applied", log
    ids = [s.seg_id for s in segs]
    assert len(ids) == len(set(ids)), ids
    assert abs(segs[2].source_out_s - (twin.source_out_s + 0.5)) < 1e-6


def test_alternate_swaps_take():
    base, ctx, _, _ = _fixture()
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "alternate", "span_id": 0,
                                       "asset_id": "2", "spoken_lo": 1, "spoken_hi": 3}], ctx)
    assert log[0]["status"] == "applied", log
    assert segs[0].asset_id == "2" and segs[0].span_id == 0


def test_delete_removes_segment_and_sibling_applies():
    base, ctx, _, _ = _fixture()
    segs, log, _ = apply_edit_log(base, [
        {"id": 1, "kind": "delete", "seg_id": "0"},
        {"id": 2, "kind": "adjust", "seg_id": "1", "edge": "out", "delta_ms": 500},
    ], ctx)
    assert [e["status"] for e in log] == ["applied", "applied"], log
    assert [s.span_id for s in segs] == [1], "only the deleted clip is gone"
    assert segs[0].source_out_s > base[1].source_out_s, "later op on another clip still applies"


def test_delete_unknown_rejected():
    base, ctx, _, _ = _fixture()
    _, log, _ = apply_edit_log(base, [{"id": 1, "kind": "delete", "seg_id": "nope"}], ctx)
    assert log[0]["status"] == "rejected" and "delete" in log[0]["note"], log


def test_delete_last_segment_allowed():
    base, ctx, _, _ = _fixture()
    segs, log, _ = apply_edit_log(base, [
        {"id": 1, "kind": "delete", "seg_id": "0"},
        {"id": 2, "kind": "delete", "seg_id": "1"},
    ], ctx)
    assert [e["status"] for e in log] == ["applied", "applied"], log
    assert segs == [], "deleting the last remaining segment is allowed"


def test_delete_undo_restores_clip():
    """Undo = drop the op from the log and replay; the clip comes back (op-log-as-undo)."""
    base, ctx, _, _ = _fixture()
    with_delete, _, _ = apply_edit_log(base, [{"id": 1, "kind": "delete", "seg_id": "0"}], ctx)
    assert [s.span_id for s in with_delete] == [1]
    restored, _, _ = apply_edit_log(base, [], ctx)          # log with the delete op removed
    assert [s.span_id for s in restored] == [0, 1], "removing the delete op restores the clip"


def test_drop_span_removes_all_parts():
    base, ctx, _, _ = _fixture()
    ops = [{"id": 1, "kind": "split", "seg_id": "0", "at_s": base[0].source_in_s + 0.5},
           {"id": 2, "kind": "drop_span", "span_id": 0}]
    segs, log, _ = apply_edit_log(base, ops, ctx)
    assert [e["status"] for e in log] == ["applied", "applied"], log
    assert [s.span_id for s in segs] == [1], [s.span_id for s in segs]


def test_drop_span_missing_span_orphans():
    base, ctx, _, _ = _fixture()
    _, log, _ = apply_edit_log(base, [{"id": 1, "kind": "drop_span", "span_id": 42}], ctx)
    assert log[0]["status"] == "orphaned" and "42" in log[0]["note"], log


def test_drop_span_undo_restores():
    base, ctx, _, _ = _fixture()
    op = {"id": 1, "kind": "drop_span", "span_id": 0}
    segs, _, _ = apply_edit_log(base, [op], ctx)
    assert len(segs) == 1
    segs, _, _ = apply_edit_log(base, [], ctx)          # op removed from log = undo
    assert len(segs) == 2 and segs[0].span_id == 0


def test_reject_unknown_alternate():
    base, ctx, _, _ = _fixture()
    _, log, _ = apply_edit_log(base, [{"id": 1, "kind": "alternate", "span_id": 0,
                                    "asset_id": "2", "spoken_lo": 4, "spoken_hi": 6}], ctx)
    assert log[0]["status"] == "rejected" and "alternate" in log[0]["note"], log


def test_mark_becomes_marker_and_clears():
    base, ctx, _, _ = _fixture()
    segs, _, _ = apply_edit_log(base, [{"id": 1, "kind": "mark", "span_id": 1,
                                     "mark": "keep-exactly"}], ctx)
    assert "keep-exactly" in segs[1].markers
    # a later mark op replaces, not stacks; "" clears
    segs, _, _ = apply_edit_log(base, [
        {"id": 1, "kind": "mark", "span_id": 1, "mark": "needs-review"},
        {"id": 2, "kind": "mark", "span_id": 1, "mark": ""},
    ], ctx)
    assert not any(m in ("keep-exactly", "needs-review") for m in segs[1].markers)


def test_reject_bad_mark():
    base, ctx, _, _ = _fixture()
    _, log, _ = apply_edit_log(base, [{"id": 1, "kind": "mark", "span_id": 0, "mark": "delete-it"}], ctx)
    assert log[0]["status"] == "rejected", log


def test_orphan_surfaced_not_dropped():
    base, ctx, _, _ = _fixture()
    segs, log, _ = apply_edit_log(base, [
        {"id": 1, "kind": "adjust", "seg_id": "does-not-exist", "edge": "out", "delta_ms": 100},
        {"id": 2, "kind": "mark", "span_id": 0, "mark": "needs-review"},
    ], ctx)
    assert log[0]["status"] == "orphaned", "missing target must orphan, not crash"
    assert log[1]["status"] == "applied", "sibling op still applies"
    assert "needs-review" in segs[0].markers


def test_unknown_kind_is_rejected():
    base, ctx, _, _ = _fixture()
    _, log, _ = apply_edit_log(base, [{"id": 1, "kind": "teleport", "seg_id": "0"}], ctx)
    assert log[0]["status"] == "rejected" and "unknown" in log[0]["note"], log


def test_deterministic_replay():
    base, ctx, _, _ = _fixture()
    ops = [
        {"id": 1, "kind": "adjust", "seg_id": "0", "edge": "in", "delta_ms": -200},
        {"id": 2, "kind": "split", "seg_id": "1", "at_s": base[1].source_in_s + 0.3},
        {"id": 3, "kind": "mark", "span_id": 0, "mark": "keep-exactly"},
    ]
    a, la, _ = apply_edit_log(base, ops, ctx)
    b, lb, _ = apply_edit_log(base, ops, ctx)
    key = lambda segs: [(s.seg_id, s.asset_id, round(s.source_in_s, 6), round(s.source_out_s, 6),
                         tuple(s.markers)) for s in segs]
    assert key(a) == key(b), "replay must be byte-for-byte deterministic"
    assert [e["status"] for e in la] == [e["status"] for e in lb]


def test_edits_survive_reprocess():
    """A reprocess rebuilds base from scratch; re-applying the persisted log must
    reproduce the same post-edit geometry (manual work is never lost)."""
    with tempfile.TemporaryDirectory() as proj:
        ops = [{"id": 1, "kind": "adjust", "seg_id": "0", "edge": "out", "delta_ms": 700},
               {"id": 2, "kind": "adjust", "seg_id": "gone", "edge": "out", "delta_ms": 100}]
        save_edits(proj, ops, 3)
        loaded, next_id = load_edits(proj)
        assert next_id == 3 and len(loaded) == 2

        base1, ctx1, _, _ = _fixture()               # first process
        post1, log1, _ = apply_edit_log(base1, loaded, ctx1)
        base2, ctx2, _, _ = _fixture()               # a fresh reprocess (new objects)
        post2, log2, _ = apply_edit_log(base2, loaded, ctx2)
        assert abs(post1[0].source_out_s - post2[0].source_out_s) < 1e-6, "edit lost across reprocess"
        assert post1[0].source_out_s > base1[0].source_out_s, "the +700ms edit must show"
        assert log1[1]["status"] == "orphaned" and log2[1]["status"] == "orphaned", "orphan is stable"


def test_edits_survive_script_edit():
    """Editing the SCRIPT re-runs reconcile/select/trim (ASR reused) and rebuilds
    the base cut; the persisted op log re-applies on top — surviving targets apply,
    a target whose sentence was deleted orphans (never crashes, never dropped)."""
    with tempfile.TemporaryDirectory() as proj:
        ops = [{"id": 1, "kind": "adjust", "seg_id": "1", "edge": "out", "delta_ms": 500},
               {"id": 2, "kind": "mark", "span_id": 0, "mark": "keep-exactly"}]
        save_edits(proj, ops, 3)
        loaded, _ = load_edits(proj)

        # reprocess after a script edit that DELETES the first sentence: span 0 is
        # gone, the surviving sentence keeps its stable seg_id "1".
        assets = {"1": _asset("1")}
        spoken = {"1": [_tok("1", i) for i in range(10)]}
        span1 = Sentence(1, 0, 2, 4, text="two (edited)")
        edited_base = [build_segment("1", span1, spoken["1"], 5, 7, 0.9, assets)]
        ctx = EditContext(spoken, {1: span1}, assets, TIMEBASE)

        post, log, _ = apply_edit_log(edited_base, loaded, ctx)
        assert log[0]["status"] == "applied", ("adjust on surviving clip", log)
        assert log[1]["status"] == "orphaned", ("mark on deleted sentence", log)
        assert post[0].source_out_s > edited_base[0].source_out_s, "the +500ms edit must show"
        assert len(post) == 1, "orphaned op must not add/drop a clip"


def test_edits_made_before_a_take_is_reexported_are_orphaned_not_replayed():
    from graycut.pipeline import summarize
    from graycut.review import assemble
    from graycut.server import Server

    with tempfile.TemporaryDirectory() as project:
        files = {aid: Path(project) / f"{aid}.mp4" for aid in ("1", "2")}
        for aid, path in files.items():
            path.write_bytes(f"take {aid}".encode())

        def reprocess():
            assets = {aid: replace(_asset(aid), path=str(path), filename=path.name,
                                   sha256=hashlib.sha256(path.read_bytes()).hexdigest())
                      for aid, path in files.items()}
            spoken = {aid: [_tok(aid, i) for i in range(10)] for aid in files}
            spans = {k: Sentence(k, 0, 2 * k, 2 * k + 2, text=f"sentence {k}") for k in range(3)}
            base = [build_segment("1", spans[0], spoken["1"], 1, 3, 0.9, assets),
                    build_segment("1", spans[1], spoken["1"], 5, 7, 0.9, assets),
                    build_segment("2", spans[2], spoken["2"], 1, 3, 0.9, assets)]
            return base, EditContext(spoken, spans, assets, TIMEBASE)

        base, ctx = reprocess()
        st = SimpleNamespace(by_id=ctx.assets, spans=list(ctx.span_by_id.values()), attempts=[], tokens=[],
                             spoken_by_asset=ctx.spoken_by_asset, assets=list(ctx.assets.values()),
                             regions_by_asset={}, corrected={aid: [] for aid in files})
        ctx.corrected = st.corrected
        segments, edit_log, assets = apply_edit_log(base, [], ctx)
        server = Server(io.StringIO())
        server._session = SimpleNamespace(project=project, history=EditHistory(), vocabulary=())
        server._last = SimpleNamespace(st=st, base=base, ctx=ctx, segments=segments, assets=assets,
                                       span_by_id=ctx.span_by_id, mfa_stats={"used": False}, forces={},
                                       summary=summarize(st, segments, {}, {}, 0.0), edit_log=edit_log, pacing=[])
        for op in ({"kind": "adjust", "seg_id": "0", "edge": "in", "delta_ms": -30000},
                   {"kind": "restore_pause", "seg_id": "0", "edge": "out", "ms": 300},
                   {"kind": "delete", "seg_id": "1"},
                   {"kind": "adjust", "seg_id": "2", "edge": "out", "delta_ms": 500}):
            server.m_edits_apply({"op": op})
        saved_before_stamps = {"id": 5, "kind": "adjust", "seg_id": "0", "edge": "out", "delta_ms": 200}

        files["1"].write_bytes(b"take 1, exported again with a longer head")
        base, ctx = reprocess()
        segs, log, _ = apply_edit_log(base, load_history(project).active + [saved_before_stamps], ctx)

        assert [e["status"] for e in log] == ["orphaned", "orphaned", "orphaned", "applied", "applied"], log
        assert [(s.seg_id, s.source_in_s, s.source_out_s) for s in segs] == [
            ("0", base[0].source_in_s, base[0].source_out_s + 0.2),
            ("1", base[1].source_in_s, base[1].source_out_s),
            ("2", base[2].source_in_s, base[2].source_out_s + 0.5)], segs
        queue = assemble([], [], log, set())["items"]
        assert [(item["text"], item["detail"]) for item in queue] == [
            ("edit #1 · adjust", "the file for clip 0 changed since this edit (now 1.mp4)"),
            ("edit #2 · restore_pause", "the file for clip 0 changed since this edit (now 1.mp4)"),
            ("edit #3 · delete", "the file for clip 1 changed since this edit (now 1.mp4)")], queue


def test_export_reflects_edit():
    """An extended segment's longer duration must land in the exported xmeml."""
    base, ctx, assets, spans = _fixture()
    before = _clip_dur(base, assets, spans, 0)
    post, log, _ = apply_edit_log(base, [{"id": 1, "kind": "adjust", "seg_id": "0",
                                       "edge": "out", "delta_ms": 1000}], ctx)
    assert log[0]["status"] == "applied", log
    after = _clip_dur(post, assets, spans, 0)
    assert after - before == TIMEBASE, (before, after)   # +1.0s == +30 frames at 30fps


def _clip_dur(segs, assets, spans, clip_index):
    tmp = Path(tempfile.mkdtemp()) / "t.xml"
    write_xmeml(segs, assets, spans, str(tmp))
    clip = ET.parse(tmp).getroot().findall(".//video/track/clipitem")[clip_index]
    return int(clip.findtext("out")) - int(clip.findtext("in"))


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
