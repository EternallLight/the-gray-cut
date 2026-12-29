"""VAD adapter (Silero primary, ffmpeg silencedetect fallback) — D13.

VAD only gates ASR hallucinations and reports speech regions; it never edits
(Oracle findings §3C, top-risk mitigation). Silero is the plan's choice; the
silencedetect fallback keeps the engine runnable without the torch model."""
from __future__ import annotations

import re
import subprocess

_model = None


def _silero(wav_path: str) -> list[tuple[float, float]] | None:
    global _model
    try:
        from silero_vad import get_speech_timestamps, load_silero_vad, read_audio
        if _model is None:
            _model = load_silero_vad()
        audio = read_audio(wav_path, sampling_rate=16000)
        ts = get_speech_timestamps(audio, _model, sampling_rate=16000, return_seconds=True)
        return [(t["start"], t["end"]) for t in ts]
    except Exception:
        return None


def _silencedetect(wav_path: str, noise_db: int = -30, min_sil: float = 0.4) -> list[tuple[float, float]]:
    """Complement of ffmpeg silencedetect = speech regions."""
    r = subprocess.run(
        ["ffmpeg", "-i", wav_path, "-af", f"silencedetect=n={noise_db}dB:d={min_sil}",
         "-f", "null", "-"], capture_output=True, text=True)
    log = r.stderr
    dur = _duration(wav_path)
    starts = [float(m) for m in re.findall(r"silence_start: ([\d.]+)", log)]
    ends = [float(m) for m in re.findall(r"silence_end: ([\d.]+)", log)]
    dur = dur or max(starts + ends, default=0.0)   # ffprobe failed: best effort from the log
    speech, cur = [], 0.0
    for s, e in zip(starts, ends + [dur] * max(0, len(starts) - len(ends))):
        if s > cur:
            speech.append((cur, s))
        cur = e
    if cur < dur:
        speech.append((cur, dur))
    return speech


def _duration(wav_path: str) -> float:
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "csv=p=0", wav_path], capture_output=True, text=True, check=True)
        return float(r.stdout.strip())
    except (subprocess.CalledProcessError, ValueError):
        return 0.0                      # fallback path must degrade, not crash the align


def speech_regions(wav_path: str) -> list[tuple[float, float]]:
    regions = _silero(wav_path)
    return regions if regions is not None else _silencedetect(wav_path)


def last_speech_end(regions: list[tuple[float, float]], fallback: float) -> float:
    return regions[-1][1] if regions else fallback
