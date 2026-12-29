"""VFR detection + handling (PLAN Phase 3, D12).

Policy: detect variable-frame-rate sources at ingest (ffprobe r vs avg fps).
Genuine VFR is conformed to CFR into the project cache before cutting — sources
are never touched. Mildly-nominal footage (cmux: r=30 vs avg=29.9996, ~0.08
frame over 200s) stays under tolerance and is NOT conformed; the renderer's
per-source `fps` normalization covers that residue."""
from __future__ import annotations

import subprocess
from pathlib import Path

from .timeutil import rate

VFR_TOL_FPS = 0.05          # r vs avg beyond this = conform; below = nominal, leave it


def is_vfr(r_frame_rate: str, avg_frame_rate: str) -> bool:
    return abs(rate(r_frame_rate) - rate(avg_frame_rate)) > VFR_TOL_FPS


def conform_to_cfr(src: str, sha256: str, cache_dir: Path, timebase: int, log=print,
                   cancel=None) -> str:
    """Re-encode a VFR source to a CFR-<timebase> intermediate in cache (keyed by
    source hash -> deterministic, reused on warm runs). Never touches the original."""
    dst = cache_dir / "render" / f"{sha256}.cfr{timebase}.mp4"
    if dst.exists():
        return str(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    log(f"      conform VFR -> CFR{timebase}: {Path(src).name}")
    tmp = dst.with_suffix(".partial.mp4")
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", src,
           "-vf", f"fps={timebase}", "-c:v", "h264_videotoolbox", "-b:v", "20000k",
           "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
           "-video_track_timescale", str(timebase), str(tmp)]
    if cancel is not None:
        cancel.run(cmd)         # killable so a mid-conform cancel aborts promptly
    else:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)
    tmp.rename(dst)          # atomic: a killed conform never leaves a half file cached
    return str(dst)
