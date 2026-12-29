"""ElevenLabs behind the transcription seam. Offline: no network, no
real API key — the client's `transcribe_words` is stubbed and MLX is never
importable on this path by construction.

What is pinned here:

  - selecting "elevenlabs" produces spoken words without loading MLX Whisper,
    and importing graycut.asr does not drag the ElevenLabs module in;
  - ElevenLabs words get the IDENTICAL downstream treatment as Whisper words
    (VAD gating, end clamping, the zero-duration drop, idx numbering) — proven
    by feeding both engines the same raw words and comparing tokens;
  - the caches are per engine: neither engine is ever served the other's
    transcript, and switching engines leaves the other's cache untouched;
  - the local cache path and output are bit-for-bit what they were;
  - the Whisper model default never leaks into a hosted engine;
  - the key reaches the client and nothing else — not the cache, not the tokens;
  - the qa cold-cache guard refuses for BOTH engines.

    uv run python tests/test_asr_elevenlabs_engine.py
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut import asr, credentials
from graycut import asr_elevenlabs as el

SENTINEL = "sk_SENTINEL_KEY_bd4f19a7c0e2_DO_NOT_LEAK"

REGIONS = [(0.0, 2.0)]
# the same four words as tests/test_asr_engine.py, in each engine's own dialect
WHISPER_RAW = {"segments": [{"words": [
    {"word": " hello", "start": 0.10, "end": 0.40, "probability": 0.91},
    {"word": " zero", "start": 0.50, "end": 0.50, "probability": 0.80},
    {"word": " world", "start": 0.60, "end": 9.00, "probability": 0.77},
    {"word": " ghost", "start": 7.00, "end": 7.30, "probability": 0.10},
]}]}
EL_WORDS = [
    el.Word(text="hello", start=0.10, end=0.40, confidence=0.91),
    el.Word(text="zero", start=0.50, end=0.50, confidence=0.80),
    el.Word(text="world", start=0.60, end=9.00, confidence=0.77),
    el.Word(text="ghost", start=7.00, end=7.30, confidence=0.10),
]
EXPECTED = [
    (0, 0.10, 0.40, " hello", 0.91),
    (1, 0.60, 2.10, " world", 0.77),
]


def _tokens(spoken):
    return [(t.idx, round(t.start, 4), round(t.end, 4), t.text, round(t.confidence, 4))
            for t in spoken]


def _no_mlx(*a, **k):
    raise AssertionError("the local MLX Whisper path ran for a hosted engine")


@contextmanager
def _stubbed(words=EL_WORDS, error=None):
    """No MLX, no media, no network, but a real key in the credential layer."""
    calls: list[dict] = []

    def fake_transcribe_words(wav_path, api_key, **kw):
        calls.append({"wav_path": str(wav_path), "api_key": api_key, **kw})
        if error is not None:
            raise error
        return list(words)

    saved = (asr._raw_transcribe, asr.speech_regions, asr.last_speech_end,
             el.transcribe_words)
    asr._raw_transcribe = _no_mlx
    asr.speech_regions = lambda wav_path: REGIONS
    asr.last_speech_end = lambda regions, fallback=1e9: 2.0
    el.transcribe_words = fake_transcribe_words
    credentials.set_api_key("elevenlabs", SENTINEL)
    try:
        yield calls
    finally:
        (asr._raw_transcribe, asr.speech_regions, asr.last_speech_end,
         el.transcribe_words) = saved
        credentials.set_api_key("elevenlabs", "")


def test_registration_is_lazy_but_reachable():
    """The identifier exists once something imports the module — and the local
    path never does."""
    assert "elevenlabs" in asr.engine_names(), asr.engine_names()
    eng = asr.get_engine("elevenlabs")
    assert eng.name == "elevenlabs"
    assert eng.default_model == el.DEFAULT_MODEL == "scribe_v2", eng.default_model

    probe = (
        "import sys; from graycut import asr;"
        "assert 'graycut.asr_elevenlabs' not in sys.modules, 'imported eagerly';"
        "asr.get_engine('local');"
        "assert 'graycut.asr_elevenlabs' not in sys.modules, 'local path imported it';"
        "asr.get_engine('elevenlabs');"
        "assert 'graycut.asr_elevenlabs' in sys.modules, 'not registered on demand';"
        "print('lazy-ok')")
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent.parent / "src"))
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True,
                         env=env)
    assert out.returncode == 0, out.stderr
    assert "lazy-ok" in out.stdout, out.stdout


def test_elevenlabs_run_produces_words_without_mlx():
    with _stubbed() as calls, tempfile.TemporaryDirectory() as d:
        cache = Path(d) / "cache"
        spoken, regions = asr.transcribe("1", "/m/1.wav", "sha1", "prompt", cache,
                                         engine="elevenlabs")
        assert _tokens(spoken) == EXPECTED, _tokens(spoken)
        assert regions == REGIONS, regions
        assert len(calls) == 1, calls
        assert calls[0]["wav_path"] == "/m/1.wav", calls
        assert "mlx_whisper" not in sys.modules, "an MLX model was loaded"


def test_same_downstream_treatment_as_whisper():
    """Identical raw words in, identical SpokenTokens out — the seam, not the
    engine, owns gating/clamping/numbering."""
    with _stubbed(), tempfile.TemporaryDirectory() as d:
        cache = Path(d) / "cache"
        hosted, _ = asr.transcribe("1", "/m/1.wav", "shaX", "prompt", cache,
                                   engine="elevenlabs")
        asr._raw_transcribe = lambda wav_path, prompt, model, trim_to: WHISPER_RAW
        local, _ = asr.transcribe("1", "/m/1.wav", "shaX", "prompt", cache)
        assert _tokens(hosted) == _tokens(local) == EXPECTED, (_tokens(hosted),
                                                               _tokens(local))


def test_caches_are_per_engine_and_never_crossed():
    with _stubbed() as calls, tempfile.TemporaryDirectory() as d:
        cache = Path(d) / "cache"
        sha = "abcdef0123456789deadbeef"
        local_path = asr.asr_cache_path(cache, sha, "local")
        hosted_path = asr.asr_cache_path(cache, sha, "elevenlabs")
        assert local_path == cache / "asr" / f"{sha[:16]}.json", local_path
        assert hosted_path == cache / "asr" / "elevenlabs" / f"{sha[:16]}.json", hosted_path
        assert asr.asr_cache_path(cache, sha) == local_path       # default is local

        # warm the local cache with words only Whisper would have produced
        asr._raw_transcribe = lambda wav_path, prompt, model, trim_to: {
            "segments": [{"words": [{"word": " whisperword", "start": 0.1,
                                     "end": 0.4, "probability": 0.5}]}]}
        local, _ = asr.transcribe("1", "/m/1.wav", sha, "p", cache)
        assert [t.text for t in local] == [" whisperword"]
        assert local_path.exists() and not hosted_path.exists()
        local_bytes = local_path.read_bytes()

        # the hosted run must NOT be served the local transcript
        hosted, _ = asr.transcribe("1", "/m/1.wav", sha, "p", cache, engine="elevenlabs")
        assert [t.text for t in hosted] == [" hello", " world"], [t.text for t in hosted]
        assert len(calls) == 1, "the hosted engine reused a local cache entry"
        assert hosted_path.exists(), "the hosted transcript was not cached"
        assert local_path.read_bytes() == local_bytes, "the local cache was rewritten"

        # …and switching back neither re-transcribes locally nor sees hosted words
        asr._raw_transcribe = _no_mlx     # a cold local read here would raise
        again, _ = asr.transcribe("1", "/m/1.wav", sha, "p", cache)
        assert [t.text for t in again] == [" whisperword"], [t.text for t in again]
        assert len(calls) == 1, calls     # and the hosted engine was not called again

        # the hosted entry survives the local round trip
        hosted2, _ = asr.transcribe("1", "/m/1.wav", sha, "p", cache, engine="elevenlabs")
        assert [t.text for t in hosted2] == [" hello", " world"]
        assert len(calls) == 1, "a warm hosted cache still hit the API"


def test_local_path_is_unchanged():
    """Byte-for-byte the behaviour before the seam existed: same path, same cached dict, same
    tokens, and no engine argument required anywhere."""
    asr_raw, regions_fn, end_fn = asr._raw_transcribe, asr.speech_regions, asr.last_speech_end
    asr._raw_transcribe = lambda wav_path, prompt, model, trim_to: WHISPER_RAW
    asr.speech_regions = lambda wav_path: REGIONS
    asr.last_speech_end = lambda regions, fallback=1e9: 2.0
    try:
        with tempfile.TemporaryDirectory() as d:
            cache = Path(d) / "cache"
            spoken, _ = asr.transcribe("1", "/m/1.wav", "shaA", "prompt", cache)
            assert _tokens(spoken) == EXPECTED, _tokens(spoken)
            written = cache / "asr" / "shaA.json"
            assert written.exists(), sorted((cache / "asr").iterdir())
            raw = json.loads(written.read_text())
            assert raw["segments"] == WHISPER_RAW["segments"]
            assert raw["_regions"] == [list(r) for r in REGIONS]
            assert not (cache / "asr" / "local").exists(), "local grew a subdirectory"
    finally:
        asr._raw_transcribe, asr.speech_regions, asr.last_speech_end = (
            asr_raw, regions_fn, end_fn)


def test_model_default_is_per_engine():
    """The Whisper repo id must never reach a hosted engine, but an explicit
    engine-specific model must."""
    with _stubbed() as calls, tempfile.TemporaryDirectory() as d:
        cache = Path(d) / "cache"
        asr.transcribe("1", "/m/1.wav", "shaM1", "p", cache, asr.TURBO, "elevenlabs")
        assert calls[-1]["model"] == "scribe_v2", calls[-1]["model"]
        asr.transcribe("1", "/m/1.wav", "shaM2", "p", cache, None, "elevenlabs")
        assert calls[-1]["model"] == "scribe_v2", calls[-1]["model"]
        asr.transcribe("1", "/m/1.wav", "shaM3", "p", cache, "scribe_v1", "elevenlabs")
        assert calls[-1]["model"] == "scribe_v1", calls[-1]["model"]

    local = asr.get_engine("local")
    assert asr.resolve_model(local, asr.TURBO) == asr.TURBO
    assert asr.resolve_model(local, None) == asr.TURBO
    assert asr.resolve_model(local, "mlx-community/whisper-large-v3") == \
        "mlx-community/whisper-large-v3"


def test_key_reaches_the_client_and_nothing_else():
    with _stubbed() as calls, tempfile.TemporaryDirectory() as d:
        cache = Path(d) / "cache"
        spoken, _ = asr.transcribe("1", "/m/1.wav", "shaK", "p", cache,
                                   engine="elevenlabs")
        assert calls[0]["api_key"] == SENTINEL, "the key never reached the client"
        blob = (cache / "asr" / "elevenlabs" / "shaK.json").read_text()
        assert SENTINEL not in blob, "the key was cached"
        assert SENTINEL not in json.dumps([t.text for t in spoken])
        for path in cache.rglob("*"):
            if path.is_file():
                assert SENTINEL not in path.read_bytes().decode("utf-8", "replace"), path
        # the engine holds no key between runs
        eng = asr.get_engine("elevenlabs")
        assert SENTINEL not in repr(vars(eng)), vars(eng)


def test_missing_key_propagates_before_any_cache_write():
    saved = (asr._raw_transcribe, asr.speech_regions, asr.last_speech_end)
    asr._raw_transcribe = _no_mlx
    asr.speech_regions = lambda wav_path: REGIONS
    asr.last_speech_end = lambda regions, fallback=1e9: 2.0
    env_key = os.environ.pop("ELEVENLABS_API_KEY", None)
    credentials.set_api_key("elevenlabs", "")
    try:
        with tempfile.TemporaryDirectory() as d:
            cache = Path(d) / "cache"
            try:
                asr.transcribe("1", "/m/1.wav", "shaN", "p", cache, engine="elevenlabs")
            except credentials.MissingAPIKey as e:
                assert "ElevenLabs" in str(e), str(e)
            else:
                raise AssertionError("a keyless hosted run was allowed")
            assert not (cache / "asr" / "elevenlabs").exists(), "a failed run left a cache"
    finally:
        asr._raw_transcribe, asr.speech_regions, asr.last_speech_end = saved
        if env_key is not None:
            os.environ["ELEVENLABS_API_KEY"] = env_key


def test_qa_cold_cache_guard_holds_for_both_engines():
    """qa must never transcribe source takes — and a locally warmed take is cold
    for the hosted engine, which would otherwise spend API credit under a qa
    banner."""
    from graycut import cli
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        take = root / "take1.mp4"
        take.write_bytes(b"not really an mp4, but hashable")
        script = root / "script.md"
        script.write_text("# s\n\nHello world.\n")
        mp4 = root / "cut.mp4"
        mp4.write_bytes(b"x")
        project = root / "proj"
        (project / "cache").mkdir(parents=True)
        sha = hashlib.sha256(take.read_bytes()).hexdigest()

        def run_qa(engine):
            argv = ["qa", "--script", str(script), "--inputs", str(take),
                    "--mp4", str(mp4), "--project", str(project), "--engine", engine]
            err = io.StringIO()
            with patch('graycut.ingest._probe', return_value={'audio_timing': ''}), \
                    redirect_stderr(err), redirect_stdout(io.StringIO()):
                code = cli.main(argv)
            return code, err.getvalue()

        for engine in ("local", "elevenlabs"):
            code, err = run_qa(engine)
            assert code == 2, (engine, code)
            assert "never transcribes source takes" in err, err

        # warm ONLY the local cache: local now runs on, elevenlabs must still refuse
        local_cache = asr.asr_cache_path(project / "cache", sha, "local")
        local_cache.parent.mkdir(parents=True, exist_ok=True)
        local_cache.write_text(json.dumps({"segments": [], "_regions": []}))
        code, err = run_qa("elevenlabs")
        assert code == 2, (code, err)
        assert "elevenlabs" in err, err

        # …and symmetrically, a hosted-only cache does not satisfy the local guard
        local_cache.unlink()
        hosted = asr.asr_cache_path(project / "cache", sha, "elevenlabs")
        hosted.parent.mkdir(parents=True, exist_ok=True)
        hosted.write_text(json.dumps({"segments": [], "_regions": []}))
        code, err = run_qa("local")
        assert code == 2, (code, err)


def test_unknown_engine_is_rejected_by_the_cli():
    from graycut import cli
    err = io.StringIO()
    with redirect_stderr(err), redirect_stdout(io.StringIO()):
        code = cli.main(["qa", "--script", "s.md", "--inputs", "a.mp4", "--mp4", "c.mp4",
                         "--project", "p", "--engine", "whisper.cpp"])
    assert code == 2, code
    assert "whisper.cpp" in err.getvalue() and "elevenlabs" in err.getvalue(), err.getvalue()


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
