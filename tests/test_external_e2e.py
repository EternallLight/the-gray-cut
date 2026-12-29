"""External Clips end-to-end persistence contract: insert -> close -> reopen ->
re-export + re-render produce identical output (stable asset ids and seg_ids),
multi-drop ordering survives reopen, and a speechless timeline (External Clips
only) exports and renders without crashing. Real media, real replay from
edits.json on disk.

    uv run python tests/test_external_e2e.py    # needs ffmpeg + h264_videotoolbox
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.edits import EditContext, apply_edit_log, load_edits, save_edits
from graycut.export_otio import write_otio
from graycut.export_xmeml import write_xmeml
from graycut.ingest import ingest
from graycut.models import EditSegment
from graycut.qa import timeline_sig
from graycut.render import render

FF = shutil.which("ffmpeg")
T = 30
_WORK: Path | None = None


def _synth(d: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=5",
         "-f", "lavfi", "-i", "sine=f=330:d=5", "-map", "0:v", "-map", "1:a",
         "-c:v", "h264_videotoolbox", "-b:v", "2000k", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-ac", "1", "-ar", "48000", "-shortest", str(d / "take.mp4")],
        check=True)
    # mismatched-format external with audio, and a silent (video-only) one
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=2",
         "-f", "lavfi", "-i", "sine=f=440:d=2", "-c:v", "h264_videotoolbox",
         "-b:v", "2000k", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "1",
         "-ar", "48000", "-shortest", str(d / "a-first.mp4")], check=True)
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=2",
         "-an", "-c:v", "h264_videotoolbox", "-b:v", "2000k", "-pix_fmt", "yuv420p",
         str(d / "b-second.mp4")], check=True)


def _work() -> Path:
    global _WORK
    if _WORK is None:
        _WORK = Path(tempfile.mkdtemp(prefix="graycut-ext-e2e-"))
        _synth(_WORK)
    return _WORK


def _base(a):
    return [EditSegment(asset_id=a.id, span_id=0, source_in_s=0.5, source_out_s=2.0,
                        handle_before_ms=0, handle_after_ms=0, confidence=0.9, seg_id="0"),
            EditSegment(asset_id=a.id, span_id=1, source_in_s=3.0, source_out_s=4.2,
                        handle_before_ms=0, handle_after_ms=0, confidence=0.9, seg_id="1")]


def _insert(op_id, path, after):
    return {"id": op_id, "kind": "insert", "path": str(path), "after_seg_id": after,
            "insert_seg_id": f"ext:{op_id}"}


def test_insert_reopen_reexport_rerender_identical():
    d = _work()
    proj = d / "proj"
    proj.mkdir(exist_ok=True)
    a = ingest([str(d / "take.mp4")], proj / "cache")[0]
    base = _base(a)
    save_edits(str(proj), [_insert(1, d / "a-first.mp4", "0"),
                           _insert(2, d / "b-second.mp4", "ext:1")], 3)

    def open_and_replay():          # "reopen": fresh context, ops read from disk
        ops, _ = load_edits(str(proj))
        return apply_edit_log(base, ops, EditContext({}, {}, {a.id: a}, T))

    s1, log1, as1 = open_and_replay()
    s2, log2, as2 = open_and_replay()
    assert all(e["status"] == "applied" for e in log1 + log2), (log1, log2)
    # multi-drop ordering + identity stable across reopen
    assert [s.seg_id for s in s1] == [s.seg_id for s in s2] == ["0", "ext:1", "ext:2", "1"]
    assert [s.asset_id for s in s1] == [s.asset_id for s in s2]
    assert sorted(as1) == sorted(as2)

    x1, x2 = proj / "one.xml", proj / "two.xml"
    write_xmeml(s1, as1, {}, str(x1))
    write_xmeml(s2, as2, {}, str(x2))
    assert x1.read_bytes() == x2.read_bytes(), "re-export after reopen must be identical"

    r1 = render(s1, as1, str(proj / "out1.mp4"), str(proj / "cache"))
    r2 = render(s2, as2, str(proj / "out2.mp4"), str(proj / "cache"))
    assert r1["frame_delta"] == 0 and r2["frame_delta"] == 0, (r1, r2)
    assert r1["rendered_frames"] == r2["rendered_frames"], (r1, r2)
    assert timeline_sig(s1, T, as1) == timeline_sig(s2, T, as2)


def test_speechless_timeline_exports_and_renders():
    d = _work()
    proj = d / "proj-ext-only"
    proj.mkdir(exist_ok=True)
    ops = [_insert(1, d / "a-first.mp4", "start"),
           _insert(2, d / "b-second.mp4", "ext:1")]
    segs, log, assets = apply_edit_log([], ops, EditContext({}, {}, {}, T))
    assert [e["status"] for e in log] == ["applied", "applied"], log
    write_xmeml(segs, assets, {}, str(proj / "cut.xml"))
    write_otio(segs, assets, str(proj / "cut.otio"))
    stats = render(segs, assets, str(proj / "out.mp4"), str(proj / "cache"))
    assert stats["frame_delta"] == 0 and stats["segments"] == 2, stats


if __name__ == "__main__":
    if not FF:
        print("SKIP: ffmpeg not found")
        sys.exit(0)
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
