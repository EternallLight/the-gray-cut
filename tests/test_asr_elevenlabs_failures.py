"""Hosted-engine failure reporting. Offline: no network, no real key.

Every HTTP call is intercepted at asr_elevenlabs._urlopen, and the two real
takes are fakes, so nothing here spends a transcription credit or touches the
ElevenLabs API.

What is pinned:

  - each distinct condition (no key, key rejected, no network, rate limited,
    service error, request rejected) maps to its OWN JSON-RPC error code, and
    the codes are all different from each other and from CANCELLED;
  - the retry loop does not blur the diagnosis: after the attempts are spent the
    error still says WHICH condition it was;
  - a rate limit is retried; a rejected key and a rejected request are not;
  - a transcription failure comes back as a JSON-RPC error, never as a result —
    no empty or partial cut is ever dressed up as a finished one;
  - a take transcribed and cached before a later take fails stays cached, so a
    retry does not re-transcribe (and re-bill) it;
  - nothing falls back to another engine behind the user's back;
  - no message on any of these paths contains the API key — with a planted-key
    negative control, so a scan that matches nothing cannot pass silently.

    uv run python tests/test_asr_elevenlabs_failures.py
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import urllib.error
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut import asr, credentials, server
from graycut import asr_elevenlabs as el
from graycut.cancel import Cancelled

SENTINEL = "sk_SENTINEL_KEY_bd4f19a7c0e2_DO_NOT_LEAK"


# --- stubs at the HTTP boundary ----------------------------------------------

class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def _wav() -> str:
    fd, path = tempfile.mkstemp(suffix=".wav")
    with os.fdopen(fd, "wb") as f:
        f.write(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32)
    return path


def _http(status: int, body: bytes = b"{}", calls: list | None = None):
    def fake(request, timeout):
        if calls is not None:
            calls.append(status)
        raise urllib.error.HTTPError(el.ENDPOINT, status, "err", {}, io.BytesIO(body))
    return fake


def _boom(exc, calls: list | None = None):
    def fake(request, timeout):
        if calls is not None:
            calls.append(exc)
        raise exc
    return fake


def _serve(body: bytes):
    def fake(request, timeout):
        return _Response(body)
    return fake


def _run(opener, key: str = SENTINEL, **kw):
    path = _wav()
    saved = el._urlopen
    el._urlopen = opener
    try:
        return el.transcribe_words(path, key, backoff=0.0, **kw)
    finally:
        el._urlopen = saved
        os.unlink(path)


def _failure(opener, key: str = SENTINEL, **kw) -> asr.EngineFailure:
    try:
        _run(opener, key, **kw)
    except asr.EngineFailure as e:
        return e
    raise AssertionError("this path was supposed to fail and did not")


# --- one condition, one code -------------------------------------------------

# condition -> (opener, expected wire code). The engine must be able to say
# WHICH of these happened; "transcription failed" is not an answer a user can
# act on.
CONDITIONS = {
    "no key supplied":  (_serve(b"{}"),  server.MISSING_API_KEY),
    "key rejected 401": (_http(401),     server.ENGINE_AUTH_REJECTED),
    "key rejected 403": (_http(403),     server.ENGINE_AUTH_REJECTED),
    "no network":       (_boom(urllib.error.URLError("nodename nor servname provided")),
                         server.ENGINE_UNREACHABLE),
    "timed out":        (_boom(TimeoutError("timed out")), server.ENGINE_UNREACHABLE),
    "rate limited":     (_http(429),     server.ENGINE_RATE_LIMITED),
    "service 500":      (_http(500),     server.ENGINE_SERVICE_ERROR),
    "service 503":      (_http(503),     server.ENGINE_SERVICE_ERROR),
    "unusable reply":   (_serve(b"not json"), server.ENGINE_SERVICE_ERROR),
    "empty transcript": (_serve(b'{"words": []}'), server.ENGINE_SERVICE_ERROR),
    "take refused 413": (_http(413),     server.ENGINE_REQUEST_REJECTED),
    "take refused 422": (_http(422),     server.ENGINE_REQUEST_REJECTED),
}


def test_each_condition_maps_to_its_own_code():
    for label, (opener, expected) in CONDITIONS.items():
        key = "" if label == "no key supplied" else SENTINEL
        e = _failure(opener, key, attempts=1)
        got = server.engine_failure_code(e)
        assert got == expected, f"{label}: expected code {expected}, got {got} ({e})"


def test_the_codes_are_actually_distinct():
    codes = {server.MISSING_API_KEY, server.ENGINE_AUTH_REJECTED,
             server.ENGINE_UNREACHABLE, server.ENGINE_RATE_LIMITED,
             server.ENGINE_SERVICE_ERROR, server.ENGINE_REQUEST_REJECTED}
    assert len(codes) == 6, "two conditions share a code — the app cannot word them apart"
    assert server.CANCELLED not in codes, "a cancel must never look like an engine failure"
    assert codes == set(server.ENGINE_FAILURE_CODES.values()), \
        "a condition exists that nothing maps to a code"


def test_messages_are_actionable_and_name_no_internal_class():
    banned = ("Error", "Exception", "Traceback", "urllib", "HTTPError", "None:")
    for label, (opener, _) in CONDITIONS.items():
        key = "" if label == "no key supplied" else SENTINEL
        msg = str(_failure(opener, key, attempts=1))
        assert len(msg) > 40, f"{label}: message says too little: {msg!r}"
        for word in banned:
            assert word not in msg, f"{label}: message names internals ({word!r}): {msg}"
        assert "ElevenLabs" in msg, f"{label}: message never says who failed: {msg}"


# --- the retries must not blur the diagnosis ---------------------------------

def test_retry_exhaustion_still_names_the_real_condition():
    for label, (opener, expected) in (
            ("rate limited", (_http(429), server.ENGINE_RATE_LIMITED)),
            ("service 503", (_http(503), server.ENGINE_SERVICE_ERROR)),
            ("no network", (_boom(urllib.error.URLError("down")),
                            server.ENGINE_UNREACHABLE))):
        e = _failure(opener, attempts=3)
        assert server.engine_failure_code(e) == expected, \
            f"{label} degraded into code {server.engine_failure_code(e)} after retries: {e}"
        assert "3 attempts" in str(e), f"{label}: retries are not reported: {e}"
        assert "never attempted" not in str(e), \
            f"{label}: exhausted retries reported as 'never attempted'"


def test_rate_limits_are_retried_and_rejections_are_not():
    calls: list = []
    _failure(_http(429, calls=calls), attempts=3)
    assert len(calls) == 3, f"a rate limit was not retried (attempts made: {len(calls)})"

    for status in (401, 403, 413, 422):
        calls = []
        _failure(_http(status, calls=calls), attempts=5)
        assert len(calls) == 1, \
            f"HTTP {status} was retried {len(calls)} times — a refusal must not be re-sent"

    calls = []
    _failure(_serve(b"not json"), attempts=5)   # a 200 that is unusable: no re-upload either


# --- a failed transcription fails the run ------------------------------------

class _Wire:
    """Collects whole JSON-RPC lines the way the app's pipe would see them."""

    def __init__(self):
        self.lines: list[str] = []

    def write(self, text):
        self.lines.append(text)

    def flush(self):
        pass

    def messages(self) -> list[dict]:
        return [json.loads(x) for x in "".join(self.lines).splitlines() if x.strip()]


def _serve_op(fn, cancelled: bool = False) -> dict:
    """Run `fn` through the server's async op runner and return the one wire
    message it produced — exactly what the app would receive for `align`."""
    wire = _Wire()
    srv = server.Server(wire)
    if cancelled:
        srv._cancel.cancel()
    srv._run_async(7, fn)
    msgs = wire.messages()
    assert len(msgs) == 1, f"expected exactly one response, got {msgs}"
    return msgs[0]


def test_a_transcription_failure_is_reported_as_a_failure():
    for label, (opener, expected) in CONDITIONS.items():
        key = "" if label == "no key supplied" else SENTINEL
        exc = _failure(opener, key, attempts=1)
        msg = _serve_op(lambda e=exc: (_ for _ in ()).throw(e))
        assert "result" not in msg, \
            f"{label}: a failed transcription came back as a RESULT: {msg}"
        assert msg["error"]["code"] == expected, f"{label}: wrong code: {msg}"
        assert msg["error"]["message"] == str(exc)


def test_a_failed_take_stops_the_whole_align():
    """The real pipeline, with only ingest and the ASR call faked: prove the
    failure propagates out of build_segments rather than yielding a short cut."""
    from graycut import pipeline
    from graycut.models import Asset

    project = tempfile.mkdtemp()
    script = Path(project) / "script.md"
    script.write_text("# One\n\nHello there. This is a script.\n")
    assets = [Asset(id=f"t{i}", path=f"/fake/{i}.mp4", filename=f"{i}.mp4",
                    duration_s=5.0, r_frame_rate="30/1", avg_frame_rate="30/1",
                    timebase=30, width=1920, height=1080, audio_sample_rate=48000,
                    audio_channels=1, sha256=f"{i}" * 64, wav_path=f"/fake/{i}.wav")
              for i in (1, 2)]
    boom = el.ElevenLabsRateLimitError("rate limited, and this must reach the caller")

    saved_ingest, saved_transcribe = pipeline.ingest, pipeline.transcribe
    pipeline.ingest = lambda inputs, cache: assets
    pipeline.transcribe = lambda *a, **kw: (_ for _ in ()).throw(boom)
    try:
        try:
            pipeline.build_segments(str(script), ["/fake/1.mp4"], project,
                                    log=lambda *a: None, engine=el.ENGINE_NAME)
        except el.ElevenLabsRateLimitError as e:
            assert e is boom, "the failure was replaced on the way out"
        else:
            raise AssertionError("build_segments returned a cut despite a failed take")
    finally:
        pipeline.ingest, pipeline.transcribe = saved_ingest, saved_transcribe


# --- partial progress survives; nothing falls back ---------------------------

def _fake_engine(behaviour: dict, seen: list):
    """A registered engine whose per-take behaviour the test dictates."""
    class Fake:
        name = "fake-hosted"
        default_model = None

        def raw_transcribe(self, wav_path, *, prompt, model, trim_to, vocab=()):
            sha = Path(wav_path).stem
            seen.append(sha)
            outcome = behaviour[sha]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
    return Fake


WORDS = {"segments": [{"words": [
    {"word": " hello", "start": 0.1, "end": 0.4, "probability": 0.9}]}]}


def test_a_cached_take_survives_a_later_takes_failure():
    """Take 1 transcribed, take 2 failed: take 1's cache entry must still be
    there and must still be used, so a retry does not re-bill it."""
    seen: list[str] = []
    behaviour = {"aaa": WORDS,
                 "bbb": el.ElevenLabsServiceError("the service failed mid-run")}
    asr.register_engine("fake-hosted", _fake_engine(behaviour, seen))
    cache = Path(tempfile.mkdtemp())
    saved_regions = asr.speech_regions
    asr.speech_regions = lambda wav: [(0.0, 2.0)]
    try:
        spoken, _ = asr.transcribe("t1", "aaa.wav", "aaa", "", cache, None, "fake-hosted")
        assert len(spoken) == 1
        try:
            asr.transcribe("t2", "bbb.wav", "bbb", "", cache, None, "fake-hosted")
        except el.ElevenLabsServiceError:
            pass
        else:
            raise AssertionError("the failing take did not raise")

        entry = asr.asr_cache_path(cache, "aaa", "fake-hosted")
        assert entry.exists(), "take 1's cached transcript was lost when take 2 failed"
        assert json.loads(entry.read_text())["segments"], "the cached entry is unusable"
        failed = asr.asr_cache_path(cache, "bbb", "fake-hosted")
        assert not failed.exists(), "a failed take left a cache entry behind"

        seen.clear()
        again, _ = asr.transcribe("t1", "aaa.wav", "aaa", "", cache, None, "fake-hosted")
        assert seen == [], "the retry re-transcribed (and would re-bill) a cached take"
        assert [t.text for t in again] == [t.text for t in spoken]
    finally:
        asr.speech_regions = saved_regions
        asr._ENGINES.pop("fake-hosted", None)


def test_nothing_falls_back_to_another_engine():
    seen: list[str] = []
    behaviour = {"ccc": el.ElevenLabsAuthError("the key was refused")}
    asr.register_engine("fake-hosted", _fake_engine(behaviour, seen))
    local: list = []
    saved_raw, saved_regions = asr._raw_transcribe, asr.speech_regions
    asr._raw_transcribe = lambda *a, **kw: local.append(a) or WORDS
    asr.speech_regions = lambda wav: [(0.0, 2.0)]
    cache = Path(tempfile.mkdtemp())
    try:
        try:
            asr.transcribe("t1", "ccc.wav", "ccc", "", cache, None, "fake-hosted")
        except el.ElevenLabsAuthError:
            pass
        else:
            raise AssertionError("the refused key did not raise")
        assert local == [], "the local engine ran as a silent fallback for a hosted failure"
        assert not asr.asr_cache_path(cache, "ccc", "fake-hosted").exists()
        assert not asr.asr_cache_path(cache, "ccc", asr.LOCAL_ENGINE).exists(), \
            "a fallback transcript was written under the local engine's cache key"
    finally:
        asr._raw_transcribe, asr.speech_regions = saved_raw, saved_regions
        asr._ENGINES.pop("fake-hosted", None)

    try:
        asr.get_engine("no-such-engine")
    except asr.UnknownEngineError:
        pass
    else:
        raise AssertionError("an unknown engine silently resolved to something")


# --- cancellation is not a service failure -----------------------------------

def test_cancel_wins_over_a_hosted_engine_failure():
    exc = _failure(_http(500), attempts=1)
    msg = _serve_op(lambda: (_ for _ in ()).throw(exc), cancelled=True)
    assert msg["error"]["code"] == server.CANCELLED, \
        f"a user cancel was reported as an engine failure: {msg}"

    msg = _serve_op(lambda: (_ for _ in ()).throw(Cancelled()), cancelled=True)
    assert msg["error"]["code"] == server.CANCELLED
    # and without a cancel the same failure keeps its own code
    assert _serve_op(lambda: (_ for _ in ()).throw(exc))["error"]["code"] == \
        server.ENGINE_SERVICE_ERROR


# --- no message anywhere carries the key -------------------------------------

def _scan(text: str, where: str) -> None:
    assert SENTINEL not in text, f"the API key leaked into {where}:\n{text}"
    for n in (24, 16, 12):
        assert SENTINEL[:n] not in text, f"a {n}-char prefix of the key leaked into {where}"


def test_no_failure_message_contains_the_key_with_a_negative_control():
    """The scan below must be able to fail. Prove it on a planted secret first:
    a leak test that silently matches nothing is worse than no test."""
    caught = False
    try:
        _scan(f"authorization failed for {SENTINEL}", "the negative control")
    except AssertionError:
        caught = True
    assert caught, "the leak scan does not detect a planted key — it proves nothing"
    caught = False
    try:
        _scan(f"key {SENTINEL[:16]}… was rejected", "the truncated negative control")
    except AssertionError:
        caught = True
    assert caught, "the leak scan misses a PARTIAL key"

    # a service that quotes the offending key straight back at us, on every path
    echo = json.dumps({"detail": f"the api key {SENTINEL} is not valid"}).encode()
    openers = [_http(s, echo) for s in (401, 403, 413, 422, 429, 500, 503)]
    openers += [_boom(urllib.error.URLError(f"proxy CONNECT failed, key={SENTINEL}")),
                _boom(RuntimeError(f"opener exploded holding {SENTINEL}")),
                _serve(json.dumps({"words": SENTINEL}).encode()),
                _serve(b"not json " + SENTINEL.encode())]
    for opener in openers:
        e = _failure(opener, attempts=2)
        _scan(str(e), "an exception message")
        _scan(repr(e), "an exception repr")
        _scan(repr(e.__context__), "an exception context")
        assert e.__cause__ is None, "a chained cause can carry the Request and its header"
        # and the same message once it is on the JSON-RPC wire
        credentials.set_api_key(el.ENGINE_NAME, SENTINEL)
        try:
            wire = _Wire()
            server.Server(wire)._run_async(1, lambda x=e: (_ for _ in ()).throw(x))
            _scan("".join(wire.lines), "the JSON-RPC wire")
        finally:
            credentials.set_api_key(el.ENGINE_NAME, "")


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
