"""Render + VFR + A/V-sync verification (PLAN Phase 3).

Synthesizes a genuinely-VFR clip (60fps source, irregular 3-of-5 frame keep,
vfr passthrough -> r=60/avg~36) and a CFR control, then checks the render path
end to end: VFR is detected and conformed to a CFR cache file (originals never
touched), the rendered MP4 is frame-exact against the snapped timeline, and
audio/video durations agree within a frame (AAC priming aside).

    uv run python tests/test_render.py        # needs ffmpeg + h264_videotoolbox
"""
from __future__ import annotations

from contextlib import chdir
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
os.environ.setdefault("GRAYCUT_MEDIA_FACTS_DIR", tempfile.mkdtemp(prefix="graycut-facts-"))

from graycut import render as render_mod
from graycut.ingest import external_asset, ingest
from graycut.models import EditSegment
from graycut.render import (MAX_VT_OUTPUTS, RenderError, SourceChangedError,
                            _clip_key, _clip_ok, _cut_source, render)
from graycut.timeutil import snap

FF = shutil.which("ffmpeg")
T = 30
_WORK: Path | None = None


def _synth(d: Path) -> None:
    # genuine VFR: keep 3 of every 5 frames of a 60fps source, keep original PTS
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=60:d=5",
         "-f", "lavfi", "-i", "sine=f=440:d=5", "-vf", "select='lt(mod(n,5),3)'",
         "-fps_mode:v", "vfr", "-map", "0:v", "-map", "1:a", "-c:v", "h264_videotoolbox",
         "-b:v", "2000k", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "1", "-ar", "48000",
         "-shortest", str(d / "vfr.mp4")], check=True)
    # CFR control at nominal 30 (5s so the 4.2s test segment stays in-bounds)
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=5",
         "-f", "lavfi", "-i", "sine=f=330:d=5", "-map", "0:v", "-map", "1:a",
         "-c:v", "h264_videotoolbox", "-b:v", "2000k", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-ac", "1", "-ar", "48000", "-shortest", str(d / "cfr.mp4")], check=True)
    # mismatched-format external: 640x360 @25, STEREO with channel 1 (c0) silent and
    # channel 2 carrying a tone — correct channel-1 selection renders near-silence
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=3",
         "-f", "lavfi", "-i", "aevalsrc=0|0.5*sin(440*2*PI*t):s=48000:d=3",
         "-c:v", "h264_videotoolbox", "-b:v", "2000k", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-ar", "48000", "-shortest", str(d / "ext.mp4")], check=True)
    # silent external: video only, no audio stream at all
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=3",
         "-an", "-c:v", "h264_videotoolbox", "-b:v", "2000k", "-pix_fmt", "yuv420p",
         str(d / "ext_silent.mp4")], check=True)
    # short-audio external: 3s of video but only 1.5s of audio
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=3",
         "-f", "lavfi", "-i", "sine=f=440:d=1.5",
         "-c:v", "h264_videotoolbox", "-b:v", "2000k", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-ac", "1", "-ar", "48000", str(d / "ext_shortaudio.mp4")], check=True)
    # rotated take: same CFR content remuxed with a 90° display matrix
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-display_rotation", "90", "-i", str(d / "cfr.mp4"),
         "-c", "copy", str(d / "rot.mp4")], check=True)


def _work() -> Path:
    global _WORK
    if _WORK is None:
        _WORK = Path(tempfile.mkdtemp(prefix="graycut-render-"))
        _synth(_WORK)
    return _WORK


def _segs(aid: str):
    return [
        EditSegment(asset_id=aid, span_id=0, source_in_s=0.5, source_out_s=2.0,
                    handle_before_ms=300, handle_after_ms=400, confidence=0.9),
        EditSegment(asset_id=aid, span_id=1, source_in_s=3.0, source_out_s=4.2,
                    handle_before_ms=300, handle_after_ms=400, confidence=0.9),
    ]


def _expected_frames(segs) -> int:
    return sum(o - i for i, o in (snap(s.source_in_s, s.source_out_s, T) for s in segs))


def test_vfr_detected_and_conformed_to_cache():
    d = _work()
    a = ingest([str(d / "vfr.mp4")], d / "cache")[0]
    assert a.is_vfr, "irregular-PTS clip must be detected as VFR"
    stats = render(_segs(a.id), {a.id: a}, str(d / "vfr_out.mp4"), str(d / "cache"))
    assert stats["vfr_conformed"] == [a.id]
    conformed = d / "cache" / "render" / f"{a.sha256}.cfr{T}.mp4"
    assert conformed.exists(), "VFR source conformed to a CFR cache file"
    assert Path(a.path).samefile(d / "vfr.mp4")           # original untouched


def test_render_is_frame_exact_against_timeline():
    d = _work()
    a = ingest([str(d / "vfr.mp4")], d / "cache")[0]
    segs = _segs(a.id)
    stats = render(segs, {a.id: a}, str(d / "vfr_out.mp4"), str(d / "cache"))
    # spot-check by frame-count math: rendered frames == sum of snapped segment durations
    assert stats["rendered_frames"] == _expected_frames(segs) == stats["expected_frames"]
    assert stats["frame_delta"] == 0, stats
    # rendered duration matches the OTIO timeline within 1 frame
    assert abs(stats["duration_delta_frames"]) <= 1.0, stats


def test_av_streams_agree_within_a_frame():
    d = _work()
    a = ingest([str(d / "vfr.mp4")], d / "cache")[0]
    stats = render(_segs(a.id), {a.id: a}, str(d / "vfr_out.mp4"), str(d / "cache"))
    # audio vs video duration: <= 2 timeline frames tolerates one AAC priming frame (~21ms)
    assert stats["av_sync_seconds"] <= 2.0 / T, stats


def test_cfr_source_not_conformed_but_still_frame_exact():
    d = _work()
    a = ingest([str(d / "cfr.mp4")], d / "cache")[0]
    assert not a.is_vfr
    segs = _segs(a.id)
    stats = render(segs, {a.id: a}, str(d / "cfr_out.mp4"), str(d / "cache"))
    assert stats["vfr_conformed"] == []               # nominal CFR -> no conform
    assert stats["frame_delta"] == 0 and stats["rendered_frames"] == _expected_frames(segs)


def test_paths_with_apostrophes_spaces_and_unicode():
    with tempfile.TemporaryDirectory(prefix="graycut-paths-") as directory:
        root = Path(directory)
        source = root / "Олег's recordings" / "take d'André.mp4"
        source.parent.mkdir()
        shutil.copyfile(_work() / "cfr.mp4", source)
        source.chmod(0o444)
        original = source.read_bytes(), source.stat().st_mtime_ns
        foreign = root / "unrelated working directory"
        foreign.mkdir()
        with chdir(foreign):
            for relative in (False, True):
                project = root / f"Cat's проєкт {relative}"
                cache = project / "cache"
                a = ingest([str(source)], cache)[0]
                segs = _segs(a.id)
                args_cache = os.path.relpath(cache) if relative else str(cache)
                clips = None
                for attempt in ("cold", "warm"):
                    out = project / "Éditor's exports" / f"відео d'André {attempt}.mp4"
                    args_out = os.path.relpath(out) if relative else str(out)
                    stats = render(segs, {a.id: a}, args_out, args_cache)
                    assert stats["rendered_frames"] == _expected_frames(segs), stats
                    assert abs(stats["video_seconds"] - _expected_frames(segs) / T) <= 1 / T, stats
                    assert stats["av_sync_seconds"] <= 2 / T, stats
                    manifest = cache / "render" / "concat.txt"
                    names = [line.removeprefix("file '").removesuffix("'")
                             for line in manifest.read_text().splitlines()]
                    assert len(names) == len(segs), names
                    assert all(re.fullmatch(r"[A-Za-z0-9_.-]+", name) for name in names), names
                    current = {name: (manifest.parent / name).stat().st_mtime_ns for name in names}
                    if clips is not None:
                        assert current == clips, "warm render must reuse the cached clips"
                    clips = current
                    stamp = json.loads((project / "render_stamp.json").read_text())
                    assert stamp["mp4"] == str(out.resolve()), stamp
                    assert not list(out.parent.glob(".*")), "temporary exports must be removed"
        assert (source.read_bytes(), source.stat().st_mtime_ns) == original, "source must stay unchanged"
        assert source.stat().st_mode & 0o222 == 0, "source must stay read-only"


def _clip_name(cache: Path, a, seg, w=320, h=240) -> Path:
    return cache / "render" / _clip_key(a, seg, T, w, h, render_mod.BITRATE,
                                        render_mod.MICROFADE_FRAMES)


def test_stale_cached_clip_is_detected_and_recut():
    """The exact real-world poison: a truncated clip sits under a VALID cache key.
    Existence alone must NOT count as a hit — it is re-cut and the output is whole."""
    d = _work()
    cache = Path(tempfile.mkdtemp(prefix="graycut-stale-"))
    a = ingest([str(d / "cfr.mp4")], cache)[0]
    segs = _segs(a.id)
    poisoned = _clip_name(cache, a, segs[0])          # 45 expected frames (0.5-2.0s @30)
    poisoned.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(                                    # fabricate a 5-frame stub at the key
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=1",
         "-f", "lavfi", "-i", "sine=f=200:d=1", "-frames:v", "5", "-c:v", "h264_videotoolbox",
         "-b:v", "2000k", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "1", "-ar", "48000",
         "-shortest", str(poisoned)], check=True)
    assert not _clip_ok(poisoned, 45)              # 5 frames != 45 -> rejected
    stats = render(segs, {a.id: a}, str(cache / "out.mp4"), str(cache))
    assert stats["frame_delta"] == 0, stats           # whole output despite the poison
    assert stats["rendered_frames"] == _expected_frames(segs)
    assert _clip_ok(poisoned, 45)                  # the key now holds a real 45-frame clip


def test_repeat_render_probes_only_changed_saved_clips():
    d = _work()
    cache = Path(tempfile.mkdtemp(prefix="graycut-reuse-"))
    a = ingest([str(d / "cfr.mp4")], cache)[0]
    segs = _segs(a.id)
    for warm in ("out0.mp4", "out1.mp4"):
        render(segs, {a.id: a}, str(cache / warm), str(cache))
    probed = []
    real_run = subprocess.run

    def counting_run(command, *args, **kwargs):
        if "-count_packets" in command and Path(command[-1]).parent == cache / "render":
            probed.append(Path(command[-1]))
        return real_run(command, *args, **kwargs)

    with patch.object(subprocess, "run", counting_run):
        render(segs, {a.id: a}, str(cache / "out2.mp4"), str(cache))
        assert probed == [], probed
        damaged = _clip_name(cache, a, segs[0])
        os.truncate(damaged, damaged.stat().st_size // 2)
        stats = render(segs, {a.id: a}, str(cache / "out3.mp4"), str(cache))
    assert probed == [damaged], probed
    assert stats["frame_delta"] == 0, stats
    assert _clip_ok(damaged, 45)


def test_atomic_write_leaves_no_partial_on_ffmpeg_failure():
    """Simulated ffmpeg failure (bad base): the finished clip key must not exist, and
    no .tmp remains — an interrupted cut can never poison the cache."""
    cache = Path(tempfile.mkdtemp(prefix="graycut-atomic-"))
    (cache / "render").mkdir(parents=True)
    seg = EditSegment(asset_id="x", span_id=0, source_in_s=0.5, source_out_s=2.0,
                      handle_before_ms=0, handle_after_ms=0, confidence=1.0)
    final = cache / "render" / "seg_deadbeef0000_15_60.mp4"
    try:
        _cut_source("/no/such/source.mp4", [seg], lambda s: final, T, 3, "2000k",
                    (320, 240), False, True)
        assert False, "expected ffmpeg to fail on a missing input"
    except subprocess.CalledProcessError:
        pass
    assert not final.exists()                          # no clip under the valid key
    assert not final.with_name(final.name + ".tmp").exists()   # no leftover partial


def test_chunks_many_clips_past_vt_cap():
    """>MAX_VT_OUTPUTS clips from ONE take must ALL land. The single-invocation path
    opened one h264_videotoolbox session per output; macOS refused past ~32 (err
    -12903) and killed 57-clip takes. Chunking caps outputs per ffmpeg call — every
    clip is still cut, exactly once, whole. Tiny 320x240 clips keep this fast."""
    d = _work()
    cache = Path(tempfile.mkdtemp(prefix="graycut-chunk-"))
    a = ingest([str(d / "cfr.mp4")], cache)[0]         # 5s @30 = 150 frames
    n = MAX_VT_OUTPUTS + 4                              # 20 -> 2 chunks (16 + 4)
    segs = [EditSegment(asset_id=a.id, span_id=j, source_in_s=(j * 3) / T,
                        source_out_s=(j * 3 + 6) / T, handle_before_ms=0,
                        handle_after_ms=0, confidence=1.0) for j in range(n)]
    stats = render(segs, {a.id: a}, str(cache / "out.mp4"), str(cache))
    for s in segs:                                      # every clip present under its key, whole
        in_f, out_f = snap(s.source_in_s, s.source_out_s, T)
        clip = _clip_name(cache, a, s)
        assert clip.exists() and _clip_ok(clip, out_f - in_f), clip
    assert stats["frame_delta"] == 0 and stats["rendered_frames"] == _expected_frames(segs), stats


def test_chunk_math_covers_missing_list_exactly():
    """The chunk loop must PARTITION the missing list: each seg once, in order, no
    duplicate, no gap, every chunk <= MAX_VT_OUTPUTS. Pure math — no ffmpeg."""
    segs = [EditSegment(asset_id="x", span_id=j, source_in_s=float(j), source_out_s=j + 0.1,
                        handle_before_ms=0, handle_after_ms=0, confidence=1.0)
            for j in range(MAX_VT_OUTPUTS * 2 + 1)]    # 33 -> 16 + 16 + 1
    seen: list[list] = []
    orig = render_mod._cut_chunk
    render_mod._cut_chunk = lambda base, chunk, *rest: seen.append(list(chunk))
    try:
        _cut_source("base", segs, lambda s: Path("x"), T, 3, "2000k", (320, 240), False, True)
    finally:
        render_mod._cut_chunk = orig
    assert all(len(c) <= MAX_VT_OUTPUTS for c in seen), [len(c) for c in seen]
    flat = [s for c in seen for s in c]
    assert flat == segs                                # exact cover, in order, no gap
    assert len({id(s) for s in flat}) == len(segs)     # no duplicates


def test_cancel_leaves_no_partial_output_and_engine_reusable():
    """A canceled render writes NO output file but keeps the finished per-clip cache
    (so the retry is fast), and a subsequent render completes — the engine/cache stay
    usable without a restart. Deterministic: a token that trips cancel exactly when the
    concat step begins, so every clip is cut first, then the final write is aborted."""
    from graycut.cancel import Cancelled, CancelToken

    d = _work()
    cache = Path(tempfile.mkdtemp(prefix="graycut-cancel-"))
    a = ingest([str(d / "cfr.mp4")], cache)[0]
    segs = _segs(a.id)
    out = cache / "out.mp4"

    class CancelAtConcat(CancelToken):
        def run(self, cmd, **kw):
            if "concat" in " ".join(str(x) for x in cmd):
                self.cancel()              # flag set -> super().run raises before concat writes
            return super().run(cmd, **kw)

    try:
        render(segs, {a.id: a}, str(out), str(cache), cancel=CancelAtConcat())
        assert False, "expected Cancelled"
    except Cancelled:
        pass
    assert not out.exists(), "a canceled render must leave no partial output file"
    for s in segs:                          # finished clips survive under their keys
        in_f, out_f = snap(s.source_in_s, s.source_out_s, T)
        clip = _clip_name(cache, a, s)
        assert clip.exists() and _clip_ok(clip, out_f - in_f), clip

    stats = render(segs, {a.id: a}, str(out), str(cache))   # fresh, uncancelled token
    assert out.exists() and stats["frame_delta"] == 0, stats
    assert stats["rendered_frames"] == _expected_frames(segs)


def test_output_duration_mismatch_raises():
    """render() must FAIL loudly (not return numbers) when the muxed output drifts
    from the timeline beyond tolerance — the check that would have caught 447s vs 886s."""
    d = _work()
    cache = Path(tempfile.mkdtemp(prefix="graycut-drift-"))
    a = ingest([str(d / "cfr.mp4")], cache)[0]
    orig = render_mod._probe_av
    render_mod._probe_av = lambda p: {"v_frames": 10, "v_dur": 1.0, "a_dur": 1.0}
    try:
        render(_segs(a.id), {a.id: a}, str(cache / "out.mp4"), str(cache))
        assert False, "expected RenderError on duration mismatch"
    except RenderError as e:
        assert "timeline" in str(e) and "corrupt" in str(e), str(e)
    finally:
        render_mod._probe_av = orig


def _ext_seg(a, out_s=None, seg_id="ext:1"):
    return EditSegment(asset_id=a.id, span_id=None, source_in_s=0.0,
                       source_out_s=out_s if out_s is not None else a.duration_s,
                       handle_before_ms=0, handle_after_ms=0, confidence=1.0,
                       kind="external", seg_id=seg_id)


def _out_dims(path) -> tuple[int, int]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True).stdout.strip()
    w, h = out.split(",")
    return int(w), int(h)


def _mean_volume(path, ss: float) -> float:
    err = subprocess.run(
        ["ffmpeg", "-v", "info", "-ss", str(ss), "-i", str(path),
         "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True, text=True, check=True).stderr
    for line in err.splitlines():
        if "mean_volume:" in line:
            return float(line.split("mean_volume:")[1].split("dB")[0])
    raise AssertionError(f"no volumedetect output for {path}")


def test_mismatched_external_conforms_and_plays_channel_1():
    """A 640x360@25 stereo external concats frame-exact into a 320x240@30 take
    timeline, and its audio is CHANNEL 1 of the file (silent in the fixture; a
    downmix would leak the channel-2 tone)."""
    d = _work()
    cache = Path(tempfile.mkdtemp(prefix="graycut-ext-"))
    take = ingest([str(d / "cfr.mp4")], cache)[0]
    ext = external_asset(str(d / "ext.mp4"), T)
    segs = [_segs(take.id)[0], _ext_seg(ext)]          # speech 1.5s then external 3s
    out = cache / "out.mp4"
    stats = render(segs, {take.id: take, ext.id: ext}, str(out), str(cache))
    assert stats["frame_delta"] == 0 and stats["rendered_frames"] == _expected_frames(segs)
    assert _out_dims(out) == (320, 240), "external must not redefine the sequence"
    assert stats["av_sync_seconds"] <= 2.0 / T, stats
    assert _mean_volume(out, ss=1.6) < -50, "channel 1 is silent; a downmix would be loud"


def test_silent_external_renders_exact_silence():
    d = _work()
    cache = Path(tempfile.mkdtemp(prefix="graycut-extsilent-"))
    take = ingest([str(d / "cfr.mp4")], cache)[0]
    ext = external_asset(str(d / "ext_silent.mp4"), T)
    assert not ext.has_audio
    segs = [_segs(take.id)[0], _ext_seg(ext)]
    out = cache / "out.mp4"
    stats = render(segs, {take.id: take, ext.id: ext}, str(out), str(cache))
    assert stats["frame_delta"] == 0 and stats["av_sync_seconds"] <= 2.0 / T, stats
    assert _mean_volume(out, ss=1.6) < -50, "anullsrc stretch must be silent"


def test_short_audio_external_pads_without_drift():
    """Audio stream (1.5s) shorter than video (3s): the chunk pads silence to the
    exact snapped duration, so the concat cannot drift A/V."""
    d = _work()
    cache = Path(tempfile.mkdtemp(prefix="graycut-extshort-"))
    take = ingest([str(d / "cfr.mp4")], cache)[0]
    ext = external_asset(str(d / "ext_shortaudio.mp4"), T)
    segs = [_ext_seg(ext), _segs(take.id)[0]]
    stats = render(segs, {take.id: take, ext.id: ext}, str(cache / "out.mp4"), str(cache))
    assert stats["frame_delta"] == 0 and stats["rendered_frames"] == _expected_frames(segs)
    assert stats["av_sync_seconds"] <= 2.0 / T, stats


def test_short_video_external_clones_final_frame():
    """Segment extends past the end of the video stream (container/duration
    over-report): tpad clones the last frame to the snapped duration instead of
    coming up short and failing the duration check. Also the speechless case —
    an external-only registry falls back to its own dimensions."""
    d = _work()
    cache = Path(tempfile.mkdtemp(prefix="graycut-exttpad-"))
    ext = external_asset(str(d / "ext.mp4"), T)
    segs = [_ext_seg(ext, out_s=ext.duration_s + 0.5)]   # 15 frames past the stream
    out = cache / "out.mp4"
    stats = render(segs, {ext.id: ext}, str(out), str(cache))
    assert stats["frame_delta"] == 0 and stats["rendered_frames"] == _expected_frames(segs)
    assert _out_dims(out) == (640, 360)


def test_external_first_keeps_canonical_spec():
    d = _work()
    cache = Path(tempfile.mkdtemp(prefix="graycut-extfirst-"))
    take = ingest([str(d / "cfr.mp4")], cache)[0]
    ext = external_asset(str(d / "ext.mp4"), T)
    segs = [_ext_seg(ext), _segs(take.id)[0]]
    out = cache / "out.mp4"
    # external listed first in the registry AND first on the timeline
    stats = render(segs, {ext.id: ext, take.id: take}, str(out), str(cache))
    assert stats["frame_delta"] == 0, stats
    assert _out_dims(out) == (320, 240), "spec must come from the Take, not timeline order"


def test_rotated_take_defines_portrait_spec():
    d = _work()
    cache = Path(tempfile.mkdtemp(prefix="graycut-rot-"))
    a = ingest([str(d / "rot.mp4")], cache)[0]
    assert a.rotation % 180 == 90, a.rotation
    segs = _segs(a.id)
    out = cache / "out.mp4"
    stats = render(segs, {a.id: a}, str(out), str(cache))
    assert stats["frame_delta"] == 0, stats
    assert _out_dims(out) == (240, 320), "rotation metadata must swap the canonical dims"


def test_changed_source_refuses_render_touched_source_ok():
    """In-place media swap after probe: mtime/size drift triggers a re-hash and a
    content change refuses the render (stale chunk keys). A bare touch (content
    intact) re-hashes and proceeds."""
    d = _work()
    cache = Path(tempfile.mkdtemp(prefix="graycut-swap-"))
    src = cache / "take.mp4"
    shutil.copy(d / "cfr.mp4", src)
    a = ingest([str(src)], cache)[0]
    segs = _segs(a.id)
    render(segs, {a.id: a}, str(cache / "out1.mp4"), str(cache))
    os.utime(src)                                       # touch only
    render(segs, {a.id: a}, str(cache / "out2.mp4"), str(cache))
    with src.open("ab") as f:                           # content actually changes
        f.write(b"\0")
    try:
        render(segs, {a.id: a}, str(cache / "out3.mp4"), str(cache))
        assert False, "expected SourceChangedError"
    except SourceChangedError as e:
        assert "These files have changed: take.mp4." in str(e), str(e)


if __name__ == "__main__":
    if not FF:
        print("SKIP: ffmpeg not found")
        sys.exit(0)
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
