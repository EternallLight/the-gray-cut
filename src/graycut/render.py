from __future__ import annotations

from contextlib import suppress
from functools import lru_cache
import hashlib
import json
import math
import os
import subprocess
import tempfile
import wave
from pathlib import Path

from .cancel import CancelToken
from .export_safety import validate_export_paths
from .export_xmeml import TIMEBASE, sequence_size
from .ingest import AUDIO_CACHE_VERSION, AUDIO_TIMING_FILTER, _sha256, audio_input, media_facts
from .models import Asset, EditSegment
from .timeutil import snap
from .vfr import conform_to_cfr

MICROFADE_FRAMES = 3         # 2-5 frame audio microfades at cut points (PLAN §3)
BITRATE = "12000k"           # rough-cut review quality at 1080p
DURATION_TOLERANCE_S = 0.5   # output vs. timeline drift that must FAIL, not slip through
MAX_VT_OUTPUTS = 16          # h264_videotoolbox sessions per ffmpeg call; macOS caps ~32


def audio_filter(kind):
    if kind == "source":
        return "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo"
    if kind not in {"speech", "external"}:
        raise ValueError("Unknown clip audio policy")
    channel = "pan=mono|c0=c0," if kind == "external" else ""
    return channel + "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=mono,pan=stereo|c0=c0|c1=c0"


def normalized_audio(asset, kind, cache_dir, cancel=None):
    if not asset.has_audio:
        return None
    _verify_sources([asset])
    policy = audio_filter(kind)
    frames = math.ceil((asset.duration_s + 1) * 48000)
    cache = Path(cache_dir) / "preview-audio"
    cache.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(f"{asset.sha256}:{AUDIO_CACHE_VERSION}:{policy}:{frames}:pcm_s16le".encode()).hexdigest()
    path = cache / f"{key}.wav"
    try:
        with wave.open(str(path), "rb") as audio:
            valid = (audio.getframerate(), audio.getnchannels(), audio.getsampwidth(), audio.getnframes()) == (48000, 2, 2, frames)
            if valid and path.stat().st_size >= frames * 4 + 44:
                return str(path.resolve())
    except (OSError, EOFError, wave.Error):
        pass
    with tempfile.NamedTemporaryFile(dir=cache, suffix=".wav", delete=False) as temporary:
        temp = Path(temporary.name)
    try:
        (cancel or CancelToken()).run([
            "ffmpeg", "-y", "-v", "error", *audio_input(asset.path, cancel), "-map", "0:a:0", "-vn",
            "-af", f"{policy},{AUDIO_TIMING_FILTER},apad,atrim=end_sample={frames}", "-c:a", "pcm_s16le", str(temp)])
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return str(path.resolve())


def prepared_gain(source, gain_db, cancel):
    source = Path(source)
    path = source.with_name(f'{source.stem}-gain-{gain_db:.6f}.wav')
    if path.exists():
        return str(path)
    with tempfile.NamedTemporaryFile(dir=source.parent, suffix='.wav', delete=False) as temporary:
        staged = Path(temporary.name)
    try:
        cancel.run(['ffmpeg', '-y', '-v', 'error', '-i', str(source), '-af', f'volume={gain_db:.6f}dB',
                    '-c:a', 'pcm_f32le', str(staged)])
        cancel.commit(lambda: os.replace(staged, path))
    finally:
        staged.unlink(missing_ok=True)
    return str(path)


class RenderError(RuntimeError):
    """A render that must not be trusted (corrupt cache, output duration mismatch)."""


class SourceChangedError(RenderError):
    """Used media no longer matches its probed content — replay before rendering."""


def _clip_key(asset: Asset, seg: EditSegment, timebase: int, width: int, height: int,
              bitrate: str, fade_frames: int, fades=None) -> str:
    """Chunk cache name. The spec tag versions the full output spec + render
    settings + the segment's audio-selection policy, so a spec change (or the same
    file used as both a Take and an External Asset) can never reuse an
    incompatible chunk."""
    in_f, out_f = snap(seg.source_in_s, seg.source_out_s, timebase)
    policy = audio_filter(seg.kind)
    fades = fades if fades is not None else audio_fades([seg], timebase, fade_frames)[0]
    tag = hashlib.sha1(f"{width}x{height}:{timebase}:48000-stereo-pcm16:{bitrate}:"
                       f"{fades}:{policy}:{AUDIO_CACHE_VERSION}".encode()).hexdigest()[:8]
    return f"seg_{asset.sha256[:12]}_{in_f}_{out_f}_{tag}.mov"


def audio_fades(segments, timebase=TIMEBASE, fade_frames=None):
    frames = MICROFADE_FRAMES if fade_frames is None else fade_frames
    bounds = [snap(s.source_in_s, s.source_out_s, timebase) for s in segments]
    starts, cursor = [], 0
    for s, (lo, hi) in zip(segments, bounds):
        starts.append(getattr(s, 'timeline_start_frame', cursor))
        cursor += hi - lo
    fades = []
    for s, (lo, hi) in zip(segments, bounds):
        length = max(0, min(frames, (hi - lo) // 2))
        if s.kind == "source":
            length = min(length, 3)
            fades.append([length if s.quiet_in_s == lo / timebase else 0,
                          length if s.quiet_out_s == hi / timebase else 0])
        else:
            fades.append([length, length])
    for i in range(1, len(segments)):
        if (segments[i - 1].asset_id == segments[i].asset_id and bounds[i - 1][1] == bounds[i][0]
                and starts[i - 1] + bounds[i - 1][1] - bounds[i - 1][0] == starts[i]):
            fades[i - 1][1] = fades[i][0] = 0
    return [tuple(pair) for pair in fades]


def _verify_sources(used: list[Asset], cancel: CancelToken | None = None, *, verify_content: bool = False) -> None:
    """Chunk cache keys embed each source's probe-time hash — rendering after an
    in-place file swap would silently serve stale chunks. Re-stat every used
    file; on mtime/size drift re-hash, and refuse if the content changed."""
    missing, changed = [], []
    for a in used:
        if cancel is not None:
            cancel.check()
        p = Path(a.path)
        try:
            st = p.stat()
            if not verify_content and (st.st_mtime, st.st_size) == (a.mtime, a.size):
                continue
            facts = media_facts(p, cancel)
        except OSError:
            missing.append(a.filename)
            continue
        if facts['sha256'] != a.sha256:
            changed.append(a.filename)
        else:
            # touched/copied, content intact — in-place so ingest's path-keyed
            # external cache (same object) stays fresh instead of re-hashing
            a.mtime, a.size = st.st_mtime, st.st_size
    if missing or changed:
        raise SourceChangedError(lost_files_text(missing, changed))


def lost_files_text(missing, changed):
    lines = [f"These files {what}: {', '.join(sorted(names))}."
             for what, names in (('are missing', missing), ('have changed', changed)) if names]
    return ' '.join(['Cannot export.', *lines, f"Put {'the old files' if changed else 'them'} back, or delete their clips."])


def render(segments: list[EditSegment], assets: dict[str, Asset], out_path: str,
           cache_dir: str, timebase: int = TIMEBASE, fade_frames: int | None = None,
           bitrate: str = BITRATE, log=print, cancel: CancelToken | None = None, size=None) -> dict:
    if any(hasattr(segment, 'timeline_start_frame') for segment in segments):
        raise ValueError('MP4 rendering does not support this track arrangement or audio mix. Use Premiere XML.')
    if not segments:
        raise ValueError("no segments to render")
    if cancel is None:
        cancel = CancelToken()               # never-cancelled default (CLI / tests)
    cancel.check()
    out = Path(out_path)
    try:
        validate_export_paths([out_path], assets)
    except ValueError as e:
        raise RenderError(str(e)) from e
    cache = Path(cache_dir) / "render"
    cache.mkdir(parents=True, exist_ok=True)
    width, height = sequence_size(assets, stored=size)
    fade_frames = MICROFADE_FRAMES if fade_frames is None else fade_frames
    fades = {id(s): pair for s, pair in zip(segments, audio_fades(segments, timebase, fade_frames))}

    # per-segment cached clip path, keyed so unchanged cuts are reused
    def clip_path(seg: EditSegment) -> Path:
        return cache / _clip_key(assets[seg.asset_id], seg, timebase, width, height,
                                 bitrate, fade_frames, fades[id(seg)])

    # snapped-frame total (== OTIO timeline) and per-source grouping in one pass
    total_frames = 0
    by_source: dict[tuple[str, str], list[EditSegment]] = {}
    for seg in segments:
        in_f, out_f = snap(seg.source_in_s, seg.source_out_s, timebase)
        total_frames += out_f - in_f
        by_source.setdefault((seg.asset_id, seg.kind), []).append(seg)

    used = {aid for aid, _ in by_source}
    _verify_sources([assets[aid] for aid in used], cancel=cancel, verify_content=True)

    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=out.parent, prefix=f".{out.stem}-", suffix=out.suffix,
                                     delete=False) as temporary:
        temp = Path(temporary.name)
    stamp_temp = None
    try:
        # base clip per source: conform genuine VFR to CFR cache; nominal uses the original.
        bases: dict[str, str] = {}
        conformed = []
        for aid in used:
            a = assets[aid]
            if a.is_vfr:
                bases[aid] = conform_to_cfr(a.path, a.sha256, Path(cache_dir), timebase, log, cancel)
                conformed.append(aid)
            else:
                bases[aid] = a.path

        # plan the cut work up front so progress is an honest fraction: clips cut of
        # clips-to-cut, plus one final unit for the concat stream-copy. A cached clip
        # is a HIT only if ffprobe reads it AND its frame count matches the range in
        # its name (±1); a stale/truncated clip from an interrupted run is re-cut,
        # self-healing a poisoned cache.
        plans = []
        for (aid, kind), segs in by_source.items():
            missing, stale = [], 0
            scheduled = set()
            for s in segs:
                p = clip_path(s)
                if p in scheduled:
                    continue
                scheduled.add(p)
                in_f, out_f = snap(s.source_in_s, s.source_out_s, timebase)
                if p.exists() and _clip_ok(p, out_f - in_f):
                    continue
                if p.exists():
                    p.unlink()
                    stale += 1
                missing.append(s)
            if missing:
                plans.append((aid, kind, missing, stale))

        steps = sum(len(m) for _, _, m, _ in plans) + 1
        done = 0
        for aid, kind, missing, stale in plans:
            log(f"[{done}/{steps}]       cut {len(missing)} clip(s) from take {aid}"
                f"{' (CFR-conformed)' if aid in conformed else ''}"
                f"{f' — {stale} stale re-cut' if stale else ''}…")
            _cut_source(bases[aid], missing, clip_path, timebase, fade_frames, bitrate,
                        (width, height), kind == "external", assets[aid].has_audio, cancel, fades,
                        normalized_audio(assets[aid], kind, cache_dir, cancel))
            done += len(missing)

        lst = cache / "concat.txt"
        lst.write_text("".join(f"file '{clip_path(s).name}'\n" for s in segments))
        log(f"[{done}/{steps}]       concat {len(segments)} clip(s) -> {Path(out_path).name}…")
        cancel.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
             "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
             "-movflags", "+faststart", str(temp)])

        probe = _probe_av(str(temp))
        expected_s = total_frames / timebase
        if probe["v_frames"] <= 0 or any(not math.isfinite(probe[key]) or probe[key] <= 0
                                        for key in ("v_dur", "a_dur")):
            raise RenderError("Export has invalid audio or video duration")
        for stream, duration in (("video", probe["v_dur"]), ("audio", probe["a_dur"])):
            drift = abs(duration - expected_s)
            if drift > DURATION_TOLERANCE_S:
                raise RenderError(
                    f"Export {stream} is {duration:.1f}s but the timeline is {expected_s:.1f}s "
                    f"({'short' if duration < expected_s else 'long'} by {drift:.1f}s). "
                    "The render cache may be corrupt — re-run the export to rebuild it.")
        if Path(cache_dir).name == "cache":
            from .qa import timeline_sig
            stamp = Path(cache_dir).parent / "render_stamp.json"
            data = {"mp4": str(out.parent.resolve() / out.name), "mp4_sha": _sha256(temp), "timebase": timebase,
                    "timeline_sig": timeline_sig(segments, timebase, assets)}
            with tempfile.NamedTemporaryFile("w", dir=stamp.parent, prefix=".render-stamp-",
                                             suffix=".json", delete=False, encoding="utf-8") as temporary:
                stamp_temp = Path(temporary.name)
                json.dump(data, temporary, indent=2)
                temporary.flush()
                os.fsync(temporary.fileno())
        cancel.commit(lambda: os.replace(temp, out))
        if stamp_temp is not None:
            try:
                os.replace(stamp_temp, stamp)
            except OSError as error:
                raise RenderError("Export saved, but its verification stamp could not be saved; re-export to verify it") from error
    finally:
        for temporary in (temp, stamp_temp):
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)
    return {
        "out": out_path, "timebase": timebase, "segments": len(segments),
        "sources": len(used), "vfr_conformed": conformed,
        "expected_frames": total_frames, "expected_seconds": round(expected_s, 3),
        "rendered_frames": probe["v_frames"],
        "video_seconds": probe["v_dur"], "audio_seconds": probe["a_dur"],
        "frame_delta": probe["v_frames"] - total_frames,
        "av_sync_seconds": round(abs(probe["v_dur"] - probe["a_dur"]), 4),
        "duration_delta_frames": round((probe["v_dur"] - expected_s) * timebase, 3),
    }


def _cut_source(base: str, segs: list[EditSegment], clip_path, timebase: int,
                fade_frames: int, bitrate: str, size: tuple[int, int], external: bool,
                has_audio: bool, cancel: CancelToken | None = None, fades=None, audio_path=None) -> None:
    """Cut every segment of `base` to its cached clip. Chunked at MAX_VT_OUTPUTS
    outputs per ffmpeg call: one VideoToolbox encoder session opens per output, and
    macOS refuses new sessions past ~32 (err=-12903), which killed 57-clip takes.
    Chunks run sequentially; ≤MAX_VT_OUTPUTS segments stay a single invocation."""
    cancel = cancel or CancelToken()
    seek_input = False
    try:
        with tempfile.TemporaryFile() as probe:
            cancel.run(["ffprobe", "-v", "error", "-show_entries", "format=format_name",
                        "-of", "default=noprint_wrappers=1:nokey=1", base],
                       stdout=probe, stderr=subprocess.DEVNULL)
            probe.seek(0)
            seek_input = probe.read().strip().split(b",")[0] == b"mov"
    except (OSError, subprocess.CalledProcessError):
        pass
    for i in range(0, len(segs), MAX_VT_OUTPUTS):
        _cut_chunk(base, segs[i:i + MAX_VT_OUTPUTS], clip_path, timebase, fade_frames,
                   bitrate, size, external, has_audio, cancel, fades, audio_path, seek_input)


def _cut_chunk(base: str, segs: list[EditSegment], clip_path, timebase: int,
               fade_frames: int, bitrate: str, size: tuple[int, int], external: bool,
               has_audio: bool, cancel: CancelToken | None = None, fades=None, audio_path=None,
               seek_input: bool = False) -> None:
    cancel = cancel or CancelToken()
    n = len(segs)
    bounds = [snap(seg.source_in_s, seg.source_out_s, timebase) for seg in segs]
    seek = max(0, math.floor(min(lo for lo, _ in bounds) / timebase) - 1)
    w, h = size
    vpads = "".join(f"[v{j}]" for j in range(n))
    apads = "".join(f"[a{j}]" for j in range(n))
    parts = [
        f"[0:v]fps={timebase},scale={w}:{h}:force_original_aspect_ratio=decrease,"
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p,setsar=1,split={n}{vpads}",
    ]
    if not has_audio:
        parts.append(f"anullsrc=r=48000:cl=stereo,asplit={n}{apads}")
    else:
        audio_input = "1:a" if audio_path else "0:a"
        policy = audio_filter("source" if audio_path else segs[0].kind)
        parts.append(f"[{audio_input}]{policy},asplit={n}{apads}")
    durs = []
    for j, seg in enumerate(segs):
        in_f, out_f = bounds[j]
        dur = out_f - in_f
        durs.append(dur)
        in_s, out_s = in_f / timebase, out_f / timebase
        dur_s = dur / timebase
        end_slack = (out_f + 1) / timebase          # >= dur frames; -frames:v truncates to exact
        # tpad clones the last frame when the video stream falls short of the
        # snapped duration (container longer than video); -frames:v caps the excess
        parts.append(f"[v{j}]trim=start={in_s:.6f}:end={end_slack:.6f},setpts=PTS-STARTPTS,"
                     f"tpad=stop_mode=clone:stop={dur}[cv{j}]")
        # apad+atrim pin the audio to the exact snapped duration: a short audio
        # stream pads with silence instead of drifting A/V through the concat
        af = (f"[a{j}]atrim=start={in_s:.6f}:end={out_s:.6f},asetpts=PTS-STARTPTS,"
              f"apad=whole_dur={dur_s:.6f},atrim=end={dur_s:.6f}")
        fade_in, fade_out = fades[id(seg)] if fades is not None else audio_fades([seg], timebase, fade_frames)[0]
        if fade_in > 0:
            af += f",afade=t=in:st=0:d={fade_in / timebase:.6f}:curve=tri"
        if fade_out > 0:
            af += f",afade=t=out:st={dur_s - fade_out / timebase:.6f}:d={fade_out / timebase:.6f}:curve=tri"
        parts.append(af + f"[ca{j}]")

    # Atomic publish: ffmpeg writes each clip to a temp sibling, renamed into place
    # only on success. An interrupted run can never leave a half-written file under a
    # valid cache key (a leftover .tmp isn't one) — the poisoned-cache class is closed.
    finals = [clip_path(seg) for seg in segs]
    tmps = [f.with_name(f.name + ".tmp") for f in finals]
    for t in tmps:
        t.unlink(missing_ok=True)          # clear any partial from an earlier aborted run
    cmd = ["ffmpeg", "-y", "-v", "error"]
    if seek_input:
        cmd += ["-copyts", "-start_at_zero"]
    input_options = ["-ss", str(seek), "-noaccurate_seek"] if seek_input else []
    cmd += input_options + ["-i", base]
    if audio_path:
        cmd += input_options + ["-i", audio_path]
    cmd += ["-filter_complex", ";".join(parts)]
    for j, tmp in enumerate(tmps):
        cmd += ["-map", f"[cv{j}]", "-map", f"[ca{j}]", "-frames:v", str(durs[j]),
                "-c:v", "h264_videotoolbox", "-b:v", bitrate, "-tag:v", "avc1",
                "-c:a", "pcm_s16le", "-ar", "48000",
                "-video_track_timescale", str(timebase),
                "-f", "mov", str(tmp)]
    try:
        cancel.run(cmd)                    # killable: a mid-cut cancel aborts this ffmpeg
        for tmp, final in zip(tmps, finals):
            os.replace(tmp, final)         # atomic on the cache filesystem
    finally:
        for t in tmps:
            t.unlink(missing_ok=True)      # renamed on success (no-op); removes partials on failure


def _clip_ok(path: Path, expected_frames: int) -> bool:
    """A cached clip is reusable only if ffprobe reads its video stream and the packet
    count matches the frame range in its name (±1). Rejects truncated / no-moov files."""
    try:
        st = path.stat()
    except OSError:
        return False
    frames = _clip_frames(str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    return frames is not None and abs(frames - expected_frames) <= 1


@lru_cache(maxsize=4096)
def _clip_frames(path: str, *_identity: int) -> int | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
             "-show_entries", "stream=nb_read_packets", "-of", "json", path],
            capture_output=True, text=True, check=True).stdout
        return int(json.loads(out)["streams"][0]["nb_read_packets"])
    except (subprocess.CalledProcessError, KeyError, IndexError, ValueError, json.JSONDecodeError):
        return None


def _probe_av(path: str) -> dict:
    # count_packets (demux only) == frame count for h264, without a full re-decode
    v = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
         "-show_entries", "stream=nb_read_packets,duration", "-of", "json", path],
        capture_output=True, text=True, check=True).stdout
    a = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=duration", "-of", "json", path],
        capture_output=True, text=True, check=True).stdout
    vs = json.loads(v)["streams"][0]
    as_ = json.loads(a)["streams"][0]
    return {"v_frames": int(vs["nb_read_packets"]), "v_dur": float(vs["duration"]),
            "a_dur": float(as_["duration"])}
