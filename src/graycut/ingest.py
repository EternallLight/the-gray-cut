"""Ingest (Oracle findings §3A): ffprobe metadata + 16k mono analysis WAV.

Sources are read-only. fps kept as an exact rational (D12); both r_frame_rate and
avg_frame_rate carried through (phase-0 VFR watch-item). Derived WAVs cached."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from fractions import Fraction
from pathlib import Path

from .models import Asset
from .store import atomic_write
from .timeutil import rate
from .vfr import is_vfr

AUDIO_TIMING_FILTER = "asetpts=N/SR/TB+STARTPTS,aresample=first_pts=0"
AUDIO_CACHE_VERSION = "source-v3"
FACTS_VERSION = 1
FACTS_DIR = Path(os.environ.get("GRAYCUT_MEDIA_FACTS_DIR") or Path.home() / "Library/Caches/thegraycut/media-facts")
SETTLE_NS = 1_000_000_000


def _sha256(path: Path, cancel=None) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            if cancel is not None:
                cancel.check()
            h.update(chunk)
    return h.hexdigest()


def _probe_data(path: Path, cancel=None) -> dict:
    command = ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)]
    if cancel is None:
        out = subprocess.run(command, capture_output=True, text=True, check=True, timeout=60).stdout
    else:
        with tempfile.TemporaryFile(mode="w+") as output, tempfile.TemporaryFile(mode="w+") as errors:
            try:
                cancel.run(command, stdout=output, stderr=errors)
            except subprocess.CalledProcessError as exc:
                output.seek(0)
                errors.seek(0)
                exc.stdout, exc.stderr = output.read(), errors.read()
                raise
            output.seek(0)
            out = output.read()
    return json.loads(out)


def _probe(path: Path, cancel=None) -> dict:
    data = _probe_data(path, cancel)
    v = next((s for s in data["streams"] if s["codec_type"] == "video"
              and not s.get("disposition", {}).get("attached_pic")), {})
    a = next((s for s in data["streams"] if s["codec_type"] == "audio"), {})
    start = float(data['format'].get('start_time', 0))
    timing = AUDIO_CACHE_VERSION if float(a.get('start_time', start)) != start else ''
    return {"duration": float(data["format"]["duration"]), "v": v, "a": a, 'audio_timing': timing}


class _StatFS(ctypes.Structure):
    _fields_ = [("head", ctypes.c_char * 72), ("fstypename", ctypes.c_char * 16), ("tail", ctypes.c_char * 2080)]


def _trusted_change_times(path: Path) -> bool:
    if sys.platform != "darwin":
        return False
    info = _StatFS()
    statfs = ctypes.CDLL(None)["statfs$INODE64" if platform.machine() == "x86_64" else "statfs"]
    return statfs(os.fsencode(path), ctypes.byref(info)) == 0 and info.fstypename == b"apfs"


def _identity(st: os.stat_result) -> list[int]:
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def _saved_facts(saved, src: Path, st: os.stat_result) -> dict:
    probe = saved.get("probe", {}) if isinstance(saved, dict) else None
    if (isinstance(saved, dict) and saved.get("version") == FACTS_VERSION and saved.get("path") == str(src)
            and saved.get("identity") == _identity(st) and re.fullmatch(r"[a-f0-9]{64}", str(saved.get("sha256")))
            and isinstance(probe, dict) and probe.keys() in ({"duration", "v", "a", "audio_timing"}, set())):
        return {"sha256": saved["sha256"], **({"probe": probe} if probe else {})}
    return {}


def media_facts(path: Path, cancel=None, *, probe=False) -> dict:
    src = Path(path).resolve()
    started = time.time_ns()
    before = src.stat()
    trusted = _trusted_change_times(src)
    record = FACTS_DIR / f"{hashlib.sha256(str(src).encode()).hexdigest()}.json"
    saved = None
    if trusted:
        with suppress(OSError, ValueError):
            saved = json.loads(record.read_text())
    facts = _saved_facts(saved, src, before)
    fresh = {}
    if probe and "probe" not in facts:
        fresh["probe"] = _probe(src, cancel)
    if "sha256" not in facts:
        fresh["sha256"] = _sha256(src, cancel)
    facts.update(fresh)
    if fresh and trusted and started - before.st_ctime_ns >= SETTLE_NS:
        with suppress(OSError):
            if _identity(src.stat()) == _identity(before):
                atomic_write(record, {"version": FACTS_VERSION, "path": str(src), "identity": _identity(before), **facts})
    return facts


def audio_input(path: Path | str, cancel=None) -> list[str]:
    start = float(_probe_data(Path(path), cancel)["format"].get("start_time", 0))
    return ["-copyts", "-itsoffset", str(-start), "-i", str(path)]


def _rotation(v: dict) -> int:
    for sd in v.get("side_data_list", []):
        if "rotation" in sd:
            return int(round(float(sd["rotation"]))) % 360
    return int(v.get("tags", {}).get("rotate", 0)) % 360


class ExternalMediaError(ValueError):
    """Trust-boundary rejection for a dropped external file (bad path, no video,
    sub-frame duration). Message is user-facing."""


# keyed by (path, timebase) — bounded by distinct files, not touch/copy churn,
# and a non-default timebase can't be served a duration snapped at the wrong
# grid. Freshness checks the live stat; render's benign-touch update mutates the
# SAME cached Asset in place, so the entry stays coherent instead of orphaning.
_external_cache: dict[tuple[str, int], Asset] = {}


def external_id(path: Path, used=()) -> str:
    key = str(path)
    while (found := f"ext-{path.stem}-{hashlib.sha1(key.encode()).hexdigest()[:8]}") in used:
        key += "+"
    return found


def external_asset(path_str: str, timebase: int = 30, *, allow_audio=False) -> Asset:
    """Probe-only Asset for an External Clip: never extracts an analysis WAV, so
    external media can never enter transcription/alignment. Raises
    ExternalMediaError on anything unplayable."""
    try:
        src = Path(path_str).expanduser().resolve(strict=True)
    except OSError:
        raise ExternalMediaError(f"not a readable file: {path_str}") from None
    if not src.is_file():
        raise ExternalMediaError(f"not a regular file: {src}")
    st = src.stat()
    cached = _external_cache.get((str(src), timebase))
    if cached is not None and (cached.mtime, cached.size) == (st.st_mtime, st.st_size):
        if cached.width == 0 and not allow_audio:
            raise ExternalMediaError(f"{src.name} has no video stream")
        return cached
    try:
        info = _probe(src)
    except Exception:
        raise ExternalMediaError(f"cannot read media metadata from {src.name}") from None
    v = info["v"]
    if not v and not (allow_audio and info["a"]):
        raise ExternalMediaError(f"{src.name} has no supported video or audio stream" if allow_audio else f"{src.name} has no video stream")
    # the video stream's own duration, not the container's (audio tails can pad it)
    dur = (int(v["duration_ts"]) * Fraction(v["time_base"]) if v.get("duration_ts") is not None and v.get("time_base")
           else float(v.get("duration") or info["duration"]))
    snapped = int(dur * timebase + 1e-6) / timebase   # floor to complete timeline frames
    if snapped < 1.0 / timebase:
        raise ExternalMediaError(f"{src.name} video is shorter than one timeline frame")
    r = v.get("r_frame_rate", "30/1")
    avg = v.get("avg_frame_rate", "30/1")
    a = info["a"]
    asset = Asset(
        id=external_id(src),
        path=str(src), filename=src.name, duration_s=snapped,
        r_frame_rate=r, avg_frame_rate=avg, timebase=round(rate(r)),
        width=int(v.get("width", 0)), height=int(v.get("height", 0)),
        audio_sample_rate=int(a.get("sample_rate", 48000)),
        audio_channels=int(a.get("channels", 0)),
        sha256=_sha256(src), is_vfr=is_vfr(r, avg),
        has_audio=bool(a), rotation=_rotation(v),
        mtime=st.st_mtime, size=st.st_size, is_external=True,
    )
    _external_cache[(str(src), timebase)] = asset
    return asset


def _extract_wav(src: Path, dst: Path, cancel=None) -> None:
    if cancel is not None:
        cancel.check()
    if dst.exists():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".audio-", dir=dst.parent) as directory:
        temporary = Path(directory) / "audio.wav"
        command = ["ffmpeg", "-y", "-v", "error", *audio_input(src, cancel), "-vn", "-ac", "1",
                   "-ar", "16000", "-af", AUDIO_TIMING_FILTER, "-sample_fmt", "s16",
                   "-c:a", "pcm_s16le", str(temporary)]
        if cancel:
            cancel.run(command)
            cancel.check()
        else:
            subprocess.run(command, check=True, stdout=subprocess.DEVNULL)
        if cancel is None:
            temporary.replace(dst)
        else:
            cancel.commit(lambda: temporary.replace(dst))


def validate_recording_ids(paths: list[str]) -> None:
    by_id = {}
    for path in paths:
        recording_id = Path(path).stem
        if recording_id in by_id:
            raise ValueError(
                f"Recording filenames must have distinct stems: {by_id[recording_id]} and {path} "
                f"both use the recording ID '{recording_id}'. Rename one recording.")
        by_id[recording_id] = path


def ingest(paths: list[str], cache_dir: Path, cancel=None) -> list[Asset]:
    if cancel is not None:
        cancel.check()
    validate_recording_ids(paths)
    assets = []
    for p in paths:
        src = Path(p)
        facts = media_facts(src, cancel, probe=True)
        info, sha = facts["probe"], facts["sha256"]
        timing = f".{info['audio_timing']}" if info.get('audio_timing') else ''
        wav = cache_dir / "audio" / f"{sha}{timing}.16k.wav"
        _extract_wav(src, wav, cancel)
        r = info["v"].get("r_frame_rate", "30/1")
        avg = info["v"].get("avg_frame_rate", "30/1")
        assets.append(Asset(
            id=src.stem, path=str(src), filename=src.name,
            duration_s=round(info["duration"], 3),
            r_frame_rate=r, avg_frame_rate=avg,
            timebase=round(rate(r)),
            width=int(info["v"].get("width", 1920)), height=int(info["v"].get("height", 1080)),
            audio_sample_rate=int(info["a"].get("sample_rate", 48000)),
            audio_channels=int(info["a"].get("channels", 1)),
            sha256=sha, wav_path=str(wav), is_vfr=is_vfr(r, avg),
            has_audio=bool(info["a"]), rotation=_rotation(info["v"]),
            mtime=src.stat().st_mtime, size=src.stat().st_size,
        ))
    return assets
