"""ElevenLabs speech-to-text client. Offline: no network, no API key.

Every HTTP call is intercepted at the module's `_urlopen` seam and answered from
tests/fixtures/elevenlabs_stt_response.json. Run:
    uv run python tests/test_asr_elevenlabs.py
"""
from __future__ import annotations

import ast
import io
import json
import logging
import os
import socket
import sys
import tempfile
import traceback
import urllib.error
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut import asr_elevenlabs as el

# A REAL captured 200 response: 5 s of a project take POSTed verbatim to
# https://api.elevenlabs.io/v1/speech-to-text with model_id=scribe_v2,
# timestamps_granularity=word, tag_audio_events=false, language_code=eng.
# Stored byte-for-byte, checked to contain no credentials (transcript text,
# times, logprobs, an opaque transcription_id and the duration — nothing else).
# NOTE the observed word item carries ONLY text/start/end/type/logprob: no
# speaker_id, no characters, no channel_index, though the docs list them. Any
# reader of those fields must treat them as optional. The docs-only shapes the
# live capture does not contain (audio_event items, an absent logprob) are
# covered inline by test_audio_event_and_absent_logprob.
FIXTURE = Path(__file__).parent / "fixtures" / "elevenlabs_stt_response.json"
SENTINEL = "sk_SENTINEL_KEY_bd4f19a7c0e2_DO_NOT_LEAK"


def _wav() -> str:
    fd, path = tempfile.mkstemp(suffix=".wav")
    with os.fdopen(fd, "wb") as f:
        f.write(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32)
    return path


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def _serve(body: bytes, captured: list | None = None):
    def fake(request, timeout):
        if captured is not None:
            captured.append((request, timeout))
        return _Response(body)
    return fake


def _http_error(status: int, body: bytes = b"{}"):
    def fake(request, timeout):
        raise urllib.error.HTTPError(el.ENDPOINT, status, "err", {}, io.BytesIO(body))
    return fake


def _run(opener, **kw):
    """Call transcribe_words with `opener` installed and retries made instant."""
    path = _wav()
    saved = el._urlopen
    el._urlopen = opener
    try:
        return el.transcribe_words(path, SENTINEL, backoff=0.0, **kw)
    finally:
        el._urlopen = saved
        os.unlink(path)


# --- word records, in audio order, seconds ------------------------------------

def test_words_from_recorded_response():
    body = FIXTURE.read_bytes()
    raw = json.loads(body)
    words = _run(_serve(body))
    assert len(raw["words"]) == 23 and len(words) == 12, \
        "the 11 interleaved spacing items are dropped"
    assert [w.text for w in words] == [
        "I", "kicked", "off", "the", "implementation", "step",
        "the", "way", "to", "play", "video", "games"], \
        "words in audio order, matching the response's own transcript text"
    assert " ".join(w.text for w in words) == raw["text"]
    first, last = words[0], words[-1]
    assert (first.start, first.end) == (1.539, 1.659), "seconds, verbatim from the API"
    assert (last.start, last.end) == (4.619, 4.94)
    assert last.end <= raw["audio_duration_secs"], "times are within the submitted audio"
    assert all(w.start < w.end for w in words)
    assert all(a.start <= b.start for a, b in zip(words, words[1:])), "audio order"
    assert all(0.0 < w.confidence <= 1.0 for w in words), "logprob -> exp() in (0, 1]"
    assert first.confidence > 0.999, "logprob -7.49e-05 -> exp() ~= 0.99993"
    step = next(w for w in words if w.text == "step")
    assert 0.55 < step.confidence < 0.56, \
        "the least certain word in the capture: logprob -0.587 -> exp() ~= 0.556"


def test_audio_event_and_absent_logprob():
    """Shapes the docs describe but the live capture does not contain, plus the
    documented-but-absent speaker_id/characters keys, which must be ignored."""
    words = el.parse_words({"words": [
        {"text": "and", "start": 1.0, "end": 1.2, "type": "word", "logprob": -0.6931,
         "speaker_id": "speaker_0", "characters": None, "channel_index": None},
        {"text": "(laughter)", "start": 1.2, "end": 1.5, "type": "audio_event",
         "logprob": -1.2},
        {"text": "soft", "start": 1.5, "end": 2.0, "type": "word"},
    ]})
    assert [w.text for w in words] == ["and", "soft"], "audio_event items are dropped"
    assert 0.49 < words[0].confidence < 0.51, "logprob -0.6931 -> exp() ~= 0.5"
    assert words[1].confidence == el.DEFAULT_CONFIDENCE, \
        "an absent logprob is 'not reported', not 'certainly wrong'"


def test_request_shape():
    captured: list = []
    _run(_serve(FIXTURE.read_bytes(), captured))
    request, timeout = captured[0]
    assert request.full_url == "https://api.elevenlabs.io/v1/speech-to-text"
    assert request.get_method() == "POST"
    assert request.get_header("Xi-api-key") == SENTINEL
    body = request.data.decode("utf-8", "replace")
    assert 'name="model_id"' in body and el.DEFAULT_MODEL in body
    assert 'name="timestamps_granularity"' in body and "word" in body
    assert 'name="file"; filename=' in body
    assert timeout == el.DEFAULT_TIMEOUT_S and timeout < float("inf"), "finite timeout"


def test_multichannel_body_is_understood():
    payload = json.loads(FIXTURE.read_text())
    words = el.parse_words({"transcripts": [payload]})
    assert len(words) == 12


# --- every failure is a distinguishable error, never a short word list ---

def test_malformed_bodies_raise():
    for body in (b"not json", b"{}", b'{"words": "nope"}', b'{"words": []}',
                 b'{"words": [{"text": "hi"}]}',
                 b'{"words": [{"text": "hi", "start": "x", "end": 1}]}'):
        try:
            _run(_serve(body))
        except el.ElevenLabsResponseError:
            continue
        raise AssertionError(f"malformed body accepted: {body!r}")


def test_transport_failures_raise_transient():
    for opener in (_http_error(500), _http_error(429),
                   lambda r, t: (_ for _ in ()).throw(urllib.error.URLError("down")),
                   lambda r, t: (_ for _ in ()).throw(socket.timeout("timed out")),
                   lambda r, t: (_ for _ in ()).throw(TimeoutError("timed out"))):
        try:
            _run(opener, attempts=1)
        except el.ElevenLabsTransientError:
            continue
        raise AssertionError("transport failure did not raise ElevenLabsTransientError")


def test_bad_request_is_permanent_error():
    try:
        _run(_http_error(422, b'{"detail": "bad model_id"}'), attempts=3)
    except el.ElevenLabsRequestError as e:
        assert "422" in str(e)
    else:
        raise AssertionError("422 did not raise ElevenLabsRequestError")


def test_missing_key_and_missing_file_raise():
    for call in (lambda: el.transcribe_words(_wav(), ""),
                 lambda: el.transcribe_words("/no/such/file.wav", SENTINEL)):
        try:
            call()
        except el.ElevenLabsRequestError:
            continue
        raise AssertionError("expected ElevenLabsRequestError")


def test_no_message_says_to_run_the_cut_again():
    assert "run the cut again" not in ast.dump(ast.parse(Path(el.__file__).read_text())).lower()


# --- bounded retries; permanent failures are not retried ---------------

def test_transient_failure_is_retried_a_bounded_number_of_times():
    calls = []

    def flaky(request, timeout):
        calls.append(1)
        raise urllib.error.HTTPError(el.ENDPOINT, 503, "busy", {}, io.BytesIO(b""))

    try:
        _run(flaky, attempts=3)
    except el.ElevenLabsTransientError as e:
        assert "3 attempts" in str(e)
    else:
        raise AssertionError("exhausted retries did not raise")
    assert len(calls) == 3, f"expected exactly 3 attempts, made {len(calls)}"


def test_retry_then_success():
    calls = []
    body = FIXTURE.read_bytes()

    def flaky(request, timeout):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.HTTPError(el.ENDPOINT, 502, "bad gw", {}, io.BytesIO(b""))
        return _Response(body)

    words = _run(flaky, attempts=3)
    assert len(calls) == 2 and len(words) == 12


def test_rejected_key_is_not_retried():
    for status in (401, 403):
        calls = []

        def reject(request, timeout, _s=status):
            calls.append(1)
            raise urllib.error.HTTPError(el.ENDPOINT, _s, "nope", {}, io.BytesIO(b""))

        try:
            _run(reject, attempts=5)
        except el.ElevenLabsAuthError:
            pass
        else:
            raise AssertionError(f"HTTP {status} did not raise ElevenLabsAuthError")
        assert len(calls) == 1, f"HTTP {status} was retried {len(calls)} times"


# --- the key cannot surface anywhere ----------------------------------

def _assert_clean(text: str, where: str):
    assert SENTINEL not in text, f"API key leaked into {where}:\n{text}"


def test_key_never_appears_in_errors_logs_or_tracebacks():
    """Force each failure path with a sentinel key and prove the sentinel appears
    in no exception message, repr, chained cause, traceback or log line."""
    records = io.StringIO()
    handler = logging.StreamHandler(records)
    handler.setFormatter(logging.Formatter("%(message)s"))
    el.log.addHandler(handler)
    el.log.setLevel(logging.DEBUG)

    # a server that echoes the offending key straight back in its error body,
    # plus a transport error that quotes it, plus urllib's own HTTPError path.
    echo = json.dumps({"detail": f"invalid api key {SENTINEL}"}).encode()
    openers = [
        _http_error(401, echo),
        _http_error(422, echo),
        _http_error(500, echo),
        lambda r, t: (_ for _ in ()).throw(
            urllib.error.URLError(f"tunnel failed for key {SENTINEL}")),
        lambda r, t: (_ for _ in ()).throw(RuntimeError(f"boom {SENTINEL}")),
        # urllib's real machinery: no handler for this scheme, exception raised
        # from inside urlopen while the Request (with its header) is live.
        lambda r, t: __import__("urllib.request", fromlist=["x"]).urlopen(
            __import__("urllib.request", fromlist=["x"]).Request(
                "unsupported://x", headers=dict(r.header_items())), timeout=t),
        _serve(b"not json"),
        _serve(b'{"words": []}'),
    ]
    try:
        for opener in openers:
            try:
                _run(opener, attempts=2)
            except el.ElevenLabsError as e:
                _assert_clean(str(e), "exception message")
                _assert_clean(repr(e), "exception repr")
                _assert_clean("".join(traceback.format_exception(
                    type(e), e, e.__traceback__)), "traceback")
                assert e.__cause__ is None, "a chained cause can carry the Request"
                _assert_clean(repr(e.__context__), "exception context")
            else:
                raise AssertionError("failure path did not raise")
    finally:
        el.log.removeHandler(handler)
    _assert_clean(records.getvalue(), "log output")
    assert "retrying" in records.getvalue(), "the retry path really did log"


def test_key_is_not_module_state():
    _run(_serve(FIXTURE.read_bytes()))
    for name in dir(el):
        _assert_clean(repr(getattr(el, name, None)), f"module attribute {name}")


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
