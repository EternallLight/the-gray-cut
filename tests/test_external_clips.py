"""External Clips (drag-and-drop insert): trust-boundary validation, the insert
op, op gating on externals, replay purity, undo/redo identity. Pure synthetic
fixtures — ffprobe is stubbed, no media; runs on a bare checkout:

    uv run python tests/test_external_clips.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import graycut.ingest as ingest
from graycut.edits import EditContext, EditHistory, apply_edit_log
from graycut.ingest import ExternalMediaError, external_asset
from graycut.models import Asset, Sentence, SpokenToken
from graycut.trim import build_segment

TB = 30
TMP = Path(tempfile.mkdtemp())


def _file(name, sub=""):
    d = TMP / sub
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_bytes(b"x")
    return p


def _stub(container=3.0, vdur="3.0", video=True, audio=True, side_data=None):
    """A canned ffprobe result: container/format duration plus video/audio streams."""
    v = {}
    if video:
        v = {"r_frame_rate": "30/1", "avg_frame_rate": "30/1", "width": 1280, "height": 720}
        if vdur is not None:
            v["duration"] = str(vdur)
        if side_data is not None:
            v["side_data_list"] = side_data
    a = {"sample_rate": "44100", "channels": 2} if audio else {}
    return {"duration": container, "v": v, "a": a}


def _use_probe(info):
    ingest._external_cache.clear()
    ingest._probe = lambda p: info


_REAL_PROBE = ingest._probe


def teardown_function(_fn=None):
    """Un-patch ingest after EVERY test (pytest hook; the __main__ runner calls it
    too) — a leaked stub probe poisons other test modules in a one-process run."""
    ingest._probe = _REAL_PROBE
    ingest._external_cache.clear()


def _asset(aid):
    return Asset(id=aid, path=f"/m/{aid}.mp4", filename=f"{aid}.mp4", duration_s=30.0,
                 r_frame_rate="30/1", avg_frame_rate="30/1", timebase=30, width=1920,
                 height=1080, audio_sample_rate=48000, audio_channels=1, sha256="x")


def _tok(aid, i):
    return SpokenToken(idx=i, asset_id=aid, start=float(i), end=float(i) + 0.5, text="w",
                       confidence=0.9)


def _fixture():
    assets = {"1": _asset("1")}
    spoken = {"1": [_tok("1", i) for i in range(10)]}
    spans = {0: Sentence(0, 0, 0, 2, text="one"), 1: Sentence(1, 0, 2, 4, text="two")}
    base = [build_segment("1", spans[0], spoken["1"], 1, 3, 0.9, assets),
            build_segment("1", spans[1], spoken["1"], 5, 7, 0.9, assets)]
    return base, EditContext(spoken, spans, assets, TB)


def _insert(op_id, path, after):
    return {"id": op_id, "kind": "insert", "path": str(path), "after_seg_id": after,
            "insert_seg_id": f"ext:{op_id}"}


# ---- trust boundary (ingest.external_asset) ----

def test_reject_missing_file():
    _use_probe(_stub())
    try:
        external_asset(str(TMP / "nope.mp4"), TB)
        assert False, "missing file must reject"
    except ExternalMediaError as e:
        assert "readable" in str(e), e


def test_reject_directory():
    _use_probe(_stub())
    try:
        external_asset(str(TMP), TB)
        assert False, "a directory must reject"
    except ExternalMediaError as e:
        assert "regular file" in str(e), e


def test_reject_no_video_stream():
    p = _file("song.mp4")
    _use_probe(_stub(video=False))
    try:
        external_asset(str(p), TB)
        assert False, "audio-only media must reject"
    except ExternalMediaError as e:
        assert "no video stream" in str(e), e


def test_reject_subframe_and_zero_duration():
    p = _file("blip.mp4")
    for vdur in ("0.02", "0.0"):
        _use_probe(_stub(container=10.0, vdur=vdur))
        try:
            external_asset(str(p), TB)
            assert False, f"{vdur}s video must reject (under one timeline frame)"
        except ExternalMediaError as e:
            assert "one timeline frame" in str(e), e


def test_reject_unprobeable_file():
    p = _file("garbage.mp4")
    ingest._external_cache.clear()
    def _boom(_):
        raise RuntimeError("moov atom not found")
    ingest._probe = _boom
    try:
        external_asset(str(p), TB)
        assert False, "an ffprobe failure must reject, not crash"
    except ExternalMediaError as e:
        assert "metadata" in str(e), e


def test_duration_from_video_stream_not_container():
    p = _file("padded.mp4")
    _use_probe(_stub(container=10.0, vdur="2.512"))       # audio tail pads the container
    a = external_asset(str(p), TB)
    assert abs(a.duration_s - 2.5) < 1e-9, a.duration_s    # 75 complete frames, not 10.0


def test_duration_uses_exact_stream_ticks_before_snapping():
    p = _file("effect.mov")
    for ticks, expected_frames in [(3560, 178), (3559, 177)]:
        info = _stub(container=10.0, vdur="5.933333")
        info['v'].update(duration_ts=ticks, time_base='1/600')
        _use_probe(info)
        a = external_asset(str(p), TB)
        assert a.duration_s == expected_frames / TB, a.duration_s


def test_probe_only_metadata():
    p = _file("sting.mp4")
    _use_probe(_stub(side_data=[{"rotation": -90}]))
    a = external_asset(str(p), TB)
    assert a.wav_path == "", "external media must never get an analysis WAV"
    assert a.has_audio and a.audio_channels == 2
    assert a.rotation == 270, a.rotation
    _use_probe(_stub(audio=False))
    b = external_asset(str(p), TB)
    assert not b.has_audio and b.rotation == 0


def test_asset_ids_deterministic_and_distinct():
    p1, p2 = _file("logo.mp4", "a"), _file("logo.mp4", "b")
    _use_probe(_stub())
    a1, a2 = external_asset(str(p1), TB), external_asset(str(p2), TB)
    assert a1.id.startswith("ext-logo-") and a2.id.startswith("ext-logo-")
    assert a1.id != a2.id, "same stem in different folders must not collide"
    assert external_asset(str(p1), TB).id == a1.id, "same path must reuse the same id"


# ---- insert op replay ----

def test_insert_after_anchor():
    p = _file("logo.mp4")
    _use_probe(_stub())
    base, ctx = _fixture()
    segs, log, assets = apply_edit_log(base, [_insert(1, p, "0")], ctx)
    assert log[0]["status"] == "applied", log
    assert [s.seg_id for s in segs] == ["0", "ext:1", "1"]
    ext = segs[1]
    assert ext.kind == "external" and ext.span_id is None
    assert ext.source_in_s == 0.0 and abs(ext.source_out_s - 3.0) < 1e-9
    assert ext.asset_id in assets and assets[ext.asset_id].filename == "logo.mp4"


def test_insert_at_start():
    p = _file("logo.mp4")
    _use_probe(_stub())
    base, ctx = _fixture()
    segs, log, _ = apply_edit_log(base, [_insert(1, p, "start")], ctx)
    assert log[0]["status"] == "applied", log
    assert [s.seg_id for s in segs] == ["ext:1", "0", "1"]


def test_insert_missing_anchor_orphans():
    p = _file("logo.mp4")
    _use_probe(_stub())
    base, ctx = _fixture()
    segs, log, assets = apply_edit_log(base, [_insert(1, p, "ghost")], ctx)
    assert log[0]["status"] == "orphaned" and "anchor" in log[0]["note"], log
    assert len(segs) == 2, "an orphaned insert must not add a clip"
    assert not any(k.startswith("ext-") for k in assets), "orphaned insert must not register an asset"


def test_insert_requires_minted_id():
    p = _file("logo.mp4")
    _use_probe(_stub())
    base, ctx = _fixture()
    op = {"id": 1, "kind": "insert", "path": str(p), "after_seg_id": "0"}
    _, log, _ = apply_edit_log(base, [op], ctx)
    assert log[0]["status"] == "rejected" and "insert_seg_id" in log[0]["note"], log


def test_insert_duplicate_seg_id_rejected():
    p = _file("logo.mp4")
    _use_probe(_stub())
    base, ctx = _fixture()
    dup = {**_insert(2, p, "1"), "insert_seg_id": "ext:1"}
    _, log, _ = apply_edit_log(base, [_insert(1, p, "0"), dup], ctx)
    assert log[0]["status"] == "applied" and log[1]["status"] == "rejected", log
    assert "already exists" in log[1]["note"], log


def test_multi_drop_chains_in_order():
    p1, p2 = _file("a-first.mp4"), _file("b-second.mp4")
    _use_probe(_stub())
    base, ctx = _fixture()
    ops = [_insert(1, p1, "0"), _insert(2, p2, "ext:1")]   # each drop anchors to the previous
    segs, log, _ = apply_edit_log(base, ops, ctx)
    assert [e["status"] for e in log] == ["applied", "applied"], log
    assert [s.seg_id for s in segs] == ["0", "ext:1", "ext:2", "1"]


def test_same_file_dropped_twice_reuses_one_asset():
    p = _file("logo.mp4")
    _use_probe(_stub())
    base, ctx = _fixture()
    segs, log, assets = apply_edit_log(base, [_insert(1, p, "0"), _insert(2, p, "1")], ctx)
    assert [e["status"] for e in log] == ["applied", "applied"], log
    ext = [s for s in segs if s.kind == "external"]
    assert len(ext) == 2 and ext[0].asset_id == ext[1].asset_id
    assert sum(1 for k in assets if k.startswith("ext-")) == 1


def test_replay_purity_no_asset_leaks():
    p = _file("logo.mp4")
    _use_probe(_stub())
    base, ctx = _fixture()
    before = dict(ctx.assets)
    _, log, assets = apply_edit_log(base, [_insert(1, p, "0")], ctx)
    assert log[0]["status"] == "applied"
    assert ctx.assets == before, "replay must never mutate the caller's registry"
    # a rejected trial (bad media) registers nothing in the returned registry either
    _use_probe(_stub(video=False))
    _, log, assets = apply_edit_log(base, [_insert(1, p, "0")], ctx)
    assert log[0]["status"] == "rejected"
    assert not any(k.startswith("ext-") for k in assets)


def test_undo_redo_keeps_identity():
    p = _file("logo.mp4")
    _use_probe(_stub())
    base, ctx = _fixture()
    ops = [_insert(1, p, "0"),
           {"id": 2, "kind": "adjust", "seg_id": "ext:1", "edge": "in", "delta_ms": 200}]
    first, log, _ = apply_edit_log(base, ops, ctx)
    assert [e["status"] for e in log] == ["applied", "applied"], log
    undone, _, assets = apply_edit_log(base, [], ctx)      # undo-all = empty log
    assert [s.seg_id for s in undone] == ["0", "1"] and not any(k.startswith("ext-") for k in assets)
    redone, log, _ = apply_edit_log(base, ops, ctx)        # redo-all replays verbatim
    assert [e["status"] for e in log] == ["applied", "applied"], log
    key = lambda segs: [(s.seg_id, s.asset_id, round(s.source_in_s, 6), round(s.source_out_s, 6))
                        for s in segs]
    assert key(first) == key(redone), "redo must reproduce identity and geometry"
    assert abs(redone[1].source_in_s - 0.2) < 1e-6, "the trim must stay attached to the insert"


def test_multi_drop_redo_stable():
    p1, p2 = _file("a-first.mp4"), _file("b-second.mp4")
    _use_probe(_stub())
    base, ctx = _fixture()
    ops = [_insert(1, p1, "0"), _insert(2, p2, "ext:1")]
    a, _, _ = apply_edit_log(base, ops, ctx)
    b, _, _ = apply_edit_log(base, ops, ctx)
    assert [s.seg_id for s in a] == [s.seg_id for s in b] == ["0", "ext:1", "ext:2", "1"]


# ---- op gating on externals ----

def _with_external():
    p = _file("logo.mp4")
    _use_probe(_stub())
    base, ctx = _fixture()
    return base, ctx, _insert(1, p, "0")


def test_span_addressed_ops_reject_null_span():
    base, ctx, ins = _with_external()
    for op in ({"id": 2, "kind": "drop_span", "span_id": None},
               {"id": 2, "kind": "alternate", "span_id": None, "asset_id": "1",
                "spoken_lo": 1, "spoken_hi": 3},
               {"id": 2, "kind": "mark", "span_id": None, "mark": "needs-review"}):
        segs, log, _ = apply_edit_log(base, [ins, op], ctx)
        assert log[1]["status"] == "rejected", (op["kind"], log)
        assert len(segs) == 3, f"a null-span {op['kind']} must not fan out across externals"


def test_mark_by_seg_id_on_external():
    base, ctx, ins = _with_external()
    segs, log, _ = apply_edit_log(base, [ins, {"id": 2, "kind": "mark", "seg_id": "ext:1",
                                               "mark": "needs-review"}], ctx)
    assert log[1]["status"] == "applied", log
    assert "needs-review" in segs[1].markers
    _, log, _ = apply_edit_log(base, [{"id": 1, "kind": "mark", "seg_id": "ghost",
                                       "mark": "needs-review"}], ctx)
    assert log[0]["status"] == "orphaned", log


def test_span_mark_still_works_for_speech():
    base, ctx, ins = _with_external()
    segs, log, _ = apply_edit_log(base, [ins, {"id": 2, "kind": "mark", "span_id": 0,
                                               "mark": "keep-exactly"}], ctx)
    assert log[1]["status"] == "applied", log
    assert "keep-exactly" in segs[0].markers and not segs[1].markers


def test_restore_pause_rejected_only_on_external():
    base, ctx, ins = _with_external()
    _, log, _ = apply_edit_log(base, [ins, {"id": 2, "kind": "restore_pause",
                                            "seg_id": "ext:1", "ms": 300}], ctx)
    assert log[1]["status"] == "rejected" and "external" in log[1]["note"], log
    _, log, _ = apply_edit_log(base, [ins, {"id": 2, "kind": "restore_pause",
                                            "seg_id": "0", "ms": 300}], ctx)
    assert log[1]["status"] in ("applied", "clamped"), log


def test_adjust_split_merge_roundtrip_on_external():
    base, ctx, ins = _with_external()
    ops = [ins,
           {"id": 2, "kind": "adjust", "seg_id": "ext:1", "edge": "out", "delta_ms": -500},
           {"id": 3, "kind": "split", "seg_id": "ext:1", "at_s": 1.0},
           {"id": 4, "kind": "merge", "seg_id": "ext:1"}]
    segs, log, _ = apply_edit_log(base, ops, ctx)
    assert [e["status"] for e in log] == ["applied"] * 4, log
    ext = segs[1]
    assert ext.kind == "external" and abs(ext.source_out_s - 2.5) < 1e-6


def test_merge_noncontiguous_external_rejected():
    base, ctx, ins = _with_external()
    ops = [ins,
           {"id": 2, "kind": "split", "seg_id": "ext:1", "at_s": 1.0},
           # trimming the right part's head opens a source gap; merging would re-include it
           {"id": 3, "kind": "adjust", "seg_id": "ext:1:2", "edge": "in", "delta_ms": 300},
           {"id": 4, "kind": "merge", "seg_id": "ext:1"}]
    _, log, _ = apply_edit_log(base, ops, ctx)
    assert [e["status"] for e in log[:3]] == ["applied"] * 3, log
    assert log[3]["status"] == "rejected" and "contiguous" in log[3]["note"], log


def test_merge_external_with_speech_rejected():
    base, ctx, ins = _with_external()
    _, log, _ = apply_edit_log(base, [ins, {"id": 2, "kind": "merge", "seg_id": "ext:1"}], ctx)
    assert log[1]["status"] == "rejected", log


def test_delete_external():
    base, ctx, ins = _with_external()
    segs, log, _ = apply_edit_log(base, [ins, {"id": 2, "kind": "delete", "seg_id": "ext:1"}], ctx)
    assert log[1]["status"] == "applied", log
    assert [s.seg_id for s in segs] == ["0", "1"]


# ---- wire (server RPC surface, in-process) ----

def _server():
    import io

    from types import SimpleNamespace

    from graycut.pipeline import summarize
    from graycut.server import Server

    base, ctx = _fixture()
    srv = Server(io.StringIO())
    segments, edit_log, assets = apply_edit_log(base, [], ctx)
    st = SimpleNamespace(by_id=ctx.assets, spans=list(ctx.span_by_id.values()),
                         attempts=[], tokens=[], spoken_by_asset=ctx.spoken_by_asset,
                         assets=list(ctx.assets.values()), regions_by_asset={},
                         corrected={aid: [] for aid in ctx.spoken_by_asset})
    ctx.corrected = st.corrected
    proj = Path(tempfile.mkdtemp(dir=TMP))
    srv._session = SimpleNamespace(project=str(proj), history=EditHistory(), vocabulary=())
    srv._last = SimpleNamespace(st=st, base=base, ctx=ctx, segments=segments,
                                span_by_id=ctx.span_by_id, mfa_stats={"used": False},
                                forces={}, summary=summarize(st, segments, {}, {}, 0.0),
                                edit_log=edit_log, pacing=[], assets=assets)
    return srv


def test_apply_insert_rpc_returns_seg_id_and_fresh_summary():
    p = _file("logo.mp4")
    _use_probe(_stub())
    srv = _server()
    res = srv.m_edits_apply({"op": {"kind": "insert", "path": str(p),
                                    "after_seg_id": "0"}})
    assert res["seg_id"] == "ext:1", res
    assert res["summary"]["segments"] == 3, res["summary"]
    assert res["summary"]["spans_covered"] == 2, "a null-span external must not count as covered"
    segs = res["timeline"]["segments"]
    assert [s["kind"] for s in segs] == ["speech", "external", "speech"]
    ext = segs[1]
    assert ext["span_id"] is None and ext["seg_id"] == "ext:1"
    wire_assets = res["timeline"]["assets"]
    assert any(k.startswith("ext-") and wire_assets[k]["has_audio"] for k in wire_assets)
    assert res["timeline"]["sequence_format"] == {"width": 1920, "height": 1080, "fps": 30}


def test_undo_redo_rpc_keeps_insert_seg_id():
    from graycut.server import RpcError
    p = _file("logo.mp4")
    _use_probe(_stub())
    srv = _server()
    ins = srv.m_edits_apply({"op": {"kind": "insert", "path": str(p), "after_seg_id": "0"}})
    assert ins["seg_id"] == "ext:1", "a fresh insert (no id) must get one minted"
    srv.m_edits_apply({"op": {"kind": "adjust", "seg_id": "ext:1", "edge": "in",
                              "delta_ms": 200}})
    srv._move_history(-1)
    srv._move_history(-1)
    redo = srv._move_history(1)
    assert redo["timeline"]["segments"][1]["seg_id"] == "ext:1", "redo must preserve the occurrence ID"
    trim = srv._move_history(1)
    ext = next(s for s in trim["timeline"]["segments"] if s["kind"] == "external")
    assert ext["seg_id"] == "ext:1" and ext["source_in"]["num"] == 6, ext
    try:
        srv.m_edits_apply({"op": {"kind": "insert", "path": str(p),
                                  "after_seg_id": "0", "insert_seg_id": "ext:1"}})
        assert False, "a colliding client-supplied id must reject in the trial replay"
    except RpcError as e:
        assert "already exists" in str(e), e


def test_trim_applies_right_after_the_inserted_clip_file_changes():
    p = _file("broll.mp4")
    _use_probe(_stub())
    srv = _server()
    srv.m_edits_apply({"op": {"kind": "insert", "path": str(p), "after_seg_id": "0"}})
    p.write_bytes(b"exported again")
    res = srv.m_edits_apply({"op": {"kind": "adjust", "seg_id": "ext:1", "edge": "in",
                                    "delta_ms": 200}})
    assert res["log"][-1]["status"] == "applied", res["log"]


def test_waveform_rpc_empty_for_silent_external():
    from graycut.server import RpcError
    p = _file("logo.mp4")
    _use_probe(_stub(audio=False))
    srv = _server()
    res = srv.m_edits_apply({"op": {"kind": "insert", "path": str(p),
                                    "after_seg_id": "0"}})
    ext_id = next(k for k in res["timeline"]["assets"] if k.startswith("ext-"))
    wf = srv.m_waveform_get({"asset_id": ext_id})
    assert wf["peaks"] == [] and wf["regions"] == [] and wf["rate"] > 0, wf
    try:
        srv.m_waveform_get({"asset_id": "ghost"})
        assert False, "unknown asset must still raise"
    except RpcError:
        pass


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        teardown_function()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
