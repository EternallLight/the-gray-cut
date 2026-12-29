"""Waveform envelope (UI lane): peak-per-bucket over a synthesized WAV. Pure
stdlib, no media/warm cache — runs on a bare checkout:

    uv run python tests/test_waveform.py
"""
from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch
import wave
from array import array
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.waveform import RATE, _stream_peaks, compute_peaks, decode_peaks, peaks_for_asset
from graycut.cancel import CancelToken, Cancelled
from graycut.models import Asset

FF = shutil.which("ffmpeg")


def _write_wav(path, seconds_silence: float, seconds_tone: float, amp: int = 30000):
    sr = 16000
    samples = array("h", [0] * int(sr * seconds_silence))
    for i in range(int(sr * seconds_tone)):
        samples.append(int(amp * math.sin(2 * math.pi * 440 * i / sr)))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(samples.tobytes())


def test_silence_then_tone():
    with tempfile.TemporaryDirectory() as d:
        wav = Path(d) / "s.wav"
        _write_wav(wav, 1.0, 1.0)                       # 1s silence + 1s tone -> 2s
        peaks = compute_peaks(str(wav))
        assert len(peaks) == math.ceil(2 * RATE), len(peaks)   # 40 buckets at 20/s
        assert max(peaks) == 1.0, "normalized to the file's global peak"
        assert all(p < 0.05 for p in peaks[:18]), ("silence buckets ~ 0", peaks[:18])
        assert all(p > 0.5 for p in peaks[22:]), ("tone buckets ~ 1", peaks[22:])


def test_all_silence_is_zero():
    with tempfile.TemporaryDirectory() as d:
        wav = Path(d) / "z.wav"
        _write_wav(wav, 0.5, 0.0)                       # pure silence -> no divide-by-zero
        peaks = compute_peaks(str(wav))
        assert len(peaks) == math.ceil(0.5 * RATE) and all(p == 0.0 for p in peaks), peaks


def test_peaks_for_asset_caches_by_hash():
    with tempfile.TemporaryDirectory() as d:
        cache = Path(d) / "cache"
        wav = cache / "audio" / "1.source-v3.16k.wav"
        wav.parent.mkdir(parents=True, exist_ok=True)
        _write_wav(wav, 0.0, 1.0)
        asset = Asset(id="1", path="/m/1.mp4", filename="1.mp4", duration_s=1.0,
                      r_frame_rate="30/1", avg_frame_rate="30/1", timebase=30, width=1920,
                      height=1080, audio_sample_rate=16000, audio_channels=1,
                      sha256="deadbeefcafef00d0000", wav_path=str(wav))
        r1 = peaks_for_asset(asset, cache)
        assert r1["rate"] == RATE and r1["peaks"], r1
        cached = cache / "waveform" / "deadbeefcafef00d.source-v3.json"
        assert cached.exists()
        # second call reads the cache (returns the same payload) even if the WAV is gone
        wav.unlink()
        assert peaks_for_asset(asset, cache) == r1, "did not read from cache"


def test_external_asset_decodes_on_demand():
    """An External Asset has no analysis WAV — its envelope is decoded straight
    from the source file, same rate/normalization, and cached like a take's."""
    if not FF:
        print("SKIP: ffmpeg not found")
        return
    with tempfile.TemporaryDirectory() as d:
        cache = Path(d) / "cache"
        src = Path(d) / "sting.m4a"
        subprocess.run([FF, "-y", "-v", "error", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=1", "-ac", "1", str(src)],
                       check=True)
        asset = Asset(id="ext-sting-abc12345", path=str(src), filename=src.name,
                      duration_s=1.0, r_frame_rate="30/1", avg_frame_rate="30/1",
                      timebase=30, width=1280, height=720, audio_sample_rate=44100,
                      audio_channels=1, sha256="ext0000000000000000", wav_path="")
        r = peaks_for_asset(asset, cache)
        assert r["rate"] == RATE, r
        # ~1s of tone; AAC priming/padding may add a bucket either side
        assert math.ceil(RATE * 0.9) <= len(r["peaks"]) <= math.ceil(RATE * 1.2), len(r["peaks"])
        assert max(r["peaks"]) == 1.0 and sum(p > 0.5 for p in r["peaks"]) >= RATE // 2, r["peaks"]
        assert (cache / "waveform" / f"{asset.sha256[:16]}.source-v3.json").exists(), "cached like a take"


def _reference(samples):
    peaks = [max(abs(s) for s in samples[i:i + 800]) for i in range(0, len(samples), 800)]
    top = max(peaks, default=0) or 1
    return [round(p / top, 4) for p in peaks]


def test_streaming_matches_whole_wav_for_channels_and_bucket_edges():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'audio.wav'
        for channels in (1, 2, 3):
            for frames in (0, 1, 799, 800, 801, 1603, 800 * 130 + 17):
                samples = array('h', ((i * 137) % 65536 - 32768 for i in range(frames * channels)))
                with wave.open(str(path), 'wb') as writer:
                    writer.setnchannels(channels)
                    writer.setsampwidth(2)
                    writer.setframerate(16000)
                    writer.writeframes(samples.tobytes())
                with wave.open(str(path), 'rb') as reader:
                    read = reader.readframes
                    requested = []

                    def bounded(count):
                        requested.append(count)
                        return read(count)

                    with patch('graycut.waveform.wave.open', return_value=reader), \
                            patch.object(reader, 'readframes', side_effect=bounded):
                        assert compute_peaks(str(path)) == _reference(samples), (channels, frames)
                    assert requested and max(requested) <= 800, requested


def test_stream_chunks_keep_bucket_boundaries():
    samples = array('h', ((i * 73) % 65536 - 32768 for i in range(800 * 4 + 27)))
    raw = samples.tobytes()
    for size in (1, 3, 127, 1599, 1600, 1601, 3207):
        chunks = (raw[i:i + size] for i in range(0, len(raw), size))
        assert _stream_peaks(chunks, CancelToken()) == _reference(samples), size


def test_external_channel_mixing_matches_full_decode():
    if not FF:
        print("SKIP: ffmpeg not found")
        return
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'audio.wav'
        for channels in (1, 2, 3):
            for frames in (0, 1, 801, 1603):
                samples = array('h', ((i * 137) % 65536 - 32768 for i in range(frames * channels)))
                with wave.open(str(path), 'wb') as writer:
                    writer.setnchannels(channels)
                    writer.setsampwidth(2)
                    writer.setframerate(16000)
                    writer.writeframes(samples.tobytes())
                raw = subprocess.check_output([FF, '-v', 'error', '-i', str(path), '-vn', '-ac', '1',
                                               '-ar', '16000', '-f', 's16le', '-'])
                mixed = array('h')
                mixed.frombytes(raw)
                assert decode_peaks(str(path)) == _reference(mixed), (channels, frames)


def test_cancelled_computation_does_not_publish_and_can_retry():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / 'audio.source-v3.16k.wav'
        _write_wav(path, 0.0, 0.1)
        asset = Asset('one', '/source', 'one', 1, '30/1', '30/1', 30, 1, 1, 16000, 1,
                      'abc', wav_path=str(path))
        token = CancelToken()
        original = token.commit

        def cancel_before_commit(action):
            token.cancel()
            return original(action)

        with patch.object(token, 'commit', side_effect=cancel_before_commit):
            try:
                peaks_for_asset(asset, root, token)
            except Cancelled:
                pass
            else:
                raise AssertionError('cancelled calculation succeeded')
        assert not (root / 'waveform' / 'abc.source-v3.json').exists()
        assert peaks_for_asset(asset, root)['peaks']


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
