"""Audio envelope for the timeline waveform lane (UI, D8 serialization-only).

Abs-peak per 800-frame bucket over the cached 16 kHz mono analysis WAV = 20
peaks/second, normalized to the file's global peak (silence -> 0.0, loudest
bucket -> 1.0). Stdlib only (wave + array) for take WAVs, ffmpeg decode for
External Assets, no numpy. Cached per audio content hash like the ASR cache,
so it invalidates with the source content.

ponytail: assumes the ingest WAV format (16-bit mono, our own cache), so no
per-file sampwidth branching — a re-ingest refreshes it.
"""
from __future__ import annotations

import array
import subprocess
import threading
import wave
from pathlib import Path

from .cancel import CancelToken
from .ingest import AUDIO_CACHE_VERSION, AUDIO_TIMING_FILTER, audio_input
from .store import atomic_write, load_json

RATE = 20                        # peaks per second
_BUCKET = 16000 // RATE          # 800 frames/bucket at the 16 kHz analysis rate
DECODE_TIMEOUT_S = 300.0         # watchdog: a wedged ffmpeg must not hang the RPC


def _normalize(peaks: list[int]) -> list[float]:
    top = max(peaks, default=0) or 1
    return [round(p / top, 4) for p in peaks]


def _stream_peaks(chunks, cancel: CancelToken) -> list[float]:
    peaks: list[int] = []
    pending = bytearray()
    for chunk in chunks:
        cancel.check()
        pending.extend(chunk)
        while len(pending) >= _BUCKET * 2:
            samples = array.array("h")
            samples.frombytes(pending[:_BUCKET * 2])
            del pending[:_BUCKET * 2]
            peaks.append(max(abs(s) for s in samples))
    cancel.check()
    if pending:
        samples = array.array("h")
        samples.frombytes(pending)
        peaks.append(max(abs(s) for s in samples))
    return _normalize(peaks)


def compute_peaks(wav_path: str, cancel: CancelToken | None = None) -> list[float]:
    cancel = cancel or CancelToken()
    cancel.check()
    with wave.open(str(wav_path), "rb") as w:
        return _stream_peaks(iter(lambda: w.readframes(_BUCKET), b""), cancel)


def decode_peaks(src_path: str, timeout_s: float = DECODE_TIMEOUT_S,
                 cancel: CancelToken | None = None) -> list[float]:
    cancel = cancel or CancelToken()
    cancel.check()
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", *audio_input(src_path, cancel), "-vn", "-ac", "1",
         "-ar", "16000", "-af", AUDIO_TIMING_FILTER, "-f", "s16le", "-"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    watchdog = threading.Timer(timeout_s, proc.kill)
    with cancel.track(proc):
        watchdog.start()
        try:
            peaks = _stream_peaks(iter(lambda: proc.stdout.read(_BUCKET * 2), b""), cancel)
            returncode = proc.wait()
            cancel.check()
            if returncode != 0:
                raise RuntimeError(f"waveform decode failed (or timed out): {src_path}")
            return peaks
        finally:
            watchdog.cancel()
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdout.close()


def waveform_cache(asset, cache_dir: Path) -> Path:
    return Path(cache_dir) / "waveform" / f"{asset.sha256[:16]}.{AUDIO_CACHE_VERSION}.json"


def cached_peaks(asset, cache_dir: Path) -> dict | None:
    cached = load_json(waveform_cache(asset, cache_dir))
    return cached if isinstance(cached, dict) and "peaks" in cached else None


def peaks_for_asset(asset, cache_dir: Path, cancel: CancelToken | None = None) -> dict:
    cancel = cancel or CancelToken()
    cancel.check()
    if (cached := cached_peaks(asset, cache_dir)) is not None:
        return cached
    peaks = (compute_peaks(asset.wav_path, cancel)
             if asset.wav_path.endswith(f'.{AUDIO_CACHE_VERSION}.16k.wav') and Path(asset.wav_path).is_file()
             else decode_peaks(asset.path, cancel=cancel))
    result = {"rate": RATE, "peaks": peaks}
    cancel.commit(lambda: atomic_write(waveform_cache(asset, cache_dir), result))
    return result
