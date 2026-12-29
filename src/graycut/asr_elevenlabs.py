"""ElevenLabs speech-to-text client.

This uploads take audio to a third party; the local MLX Whisper path never
leaves the machine.

Every error is rebuilt by hand from a scrubbed message and raised `from None`,
so no urllib frame carrying the xi-api-key header reaches a traceback.
"""
from __future__ import annotations

import json
import logging
import math
import mimetypes
import secrets
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import asr as _asr   # the seam's failure taxonomy; asr never imports this at module level

log = logging.getLogger(__name__)

ENDPOINT = "https://api.elevenlabs.io/v1/speech-to-text"
DEFAULT_MODEL = "scribe_v2"

KEYTERM_MAX_TERMS = 1000
KEYTERM_MAX_CHARS = 50
KEYTERM_MAX_WORDS = 5
KEYTERM_BANNED_CHARS = "<>{}[]\\"

DEFAULT_TIMEOUT_S = 600.0
DEFAULT_ATTEMPTS = 3
DEFAULT_BACKOFF_S = 2.0

REDACTED = "[redacted]"

_UNUSABLE = ("ElevenLabs returned a transcript this engine could not use — try "
             "again, or transcribe locally if it keeps happening. Detail: ")

# A missing logprob means "not reported", not "bad" — 0.0 would look uncertain
# to the scorer.
DEFAULT_CONFIDENCE = 1.0


class ElevenLabsError(_asr.EngineFailure):
    """Base for every failure this client raises. Never carries the API key."""


class ElevenLabsAuthError(ElevenLabsError):
    """401/403. Never retried: retrying a refused key can trip a lockout."""

    kind = _asr.AUTH_REJECTED


class ElevenLabsRequestError(ElevenLabsError):
    """Other 4xx, or audio we cannot read — retrying sends the same request."""

    kind = _asr.REQUEST_REJECTED


class ElevenLabsMissingKeyError(ElevenLabsRequestError):
    kind = _asr.MISSING_KEY


class ElevenLabsTransientError(ElevenLabsError):
    """Base for the retryable failures; a subclass is always raised instead, so
    the reason survives the retry loop."""

    kind = _asr.SERVICE_ERROR


class ElevenLabsUnreachableError(ElevenLabsTransientError):
    kind = _asr.UNREACHABLE


class ElevenLabsRateLimitError(ElevenLabsTransientError):
    kind = _asr.RATE_LIMITED


class ElevenLabsServiceError(ElevenLabsTransientError):
    kind = _asr.SERVICE_ERROR


class ElevenLabsResponseError(ElevenLabsError):
    """A 2xx body that was not the word list we require."""

    kind = _asr.SERVICE_ERROR


@dataclass(frozen=True)
class Word:
    """One spoken word. Times are seconds from the start of the submitted audio."""
    text: str
    start: float
    end: float
    confidence: float


def _scrub(text: str, api_key: str) -> str:
    """Remove any echo of the key from text that is about to become an exception
    message or a log line. Server error bodies quote the offending request."""
    if api_key and api_key in text:
        text = text.replace(api_key, REDACTED)
    return text


def _detail(detail: str) -> str:
    """The service's own words, appended to an actionable message — or nothing
    at all when the body was empty, so a message never trails a bare colon.
    Already scrubbed by the caller."""
    detail = " ".join(detail.split())
    return f" The service said: {detail}" if detail else ""


def _multipart(fields: dict[str, str | list[str]], filename: str, data: bytes,
               content_type: str) -> tuple[bytes, str]:
    """A list value becomes one repeated part per item, as `keyterms` needs."""
    boundary = "----graycut" + secrets.token_hex(16)
    sep = f"--{boundary}\r\n".encode()
    out = bytearray()
    for name, value in fields.items():
        for item in (value if isinstance(value, list) else [value]):
            out += sep
            out += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            out += item.encode() + b"\r\n"
    out += sep
    out += (f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n").encode()
    out += data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def _urlopen(request, timeout):
    """Single seam for the network call — tests replace this attribute."""
    return urllib.request.urlopen(request, timeout=timeout)


def _post(body: bytes, content_type: str, api_key: str, timeout: float) -> bytes:
    """One HTTP attempt, translated into our own exception types. Raised `from
    None` throughout: a chained urllib exception carries the Request and its
    xi-api-key header."""
    request = urllib.request.Request(ENDPOINT, data=body, method="POST")
    request.add_header("Content-Type", content_type)
    request.add_header("Accept", "application/json")
    request.add_header("xi-api-key", api_key)
    try:
        with _urlopen(request, timeout) as response:
            return response.read()
    except urllib.error.HTTPError as e:
        status = e.code
        try:
            detail = e.read().decode("utf-8", "replace")[:500]
        except Exception:                                     # noqa: BLE001
            detail = ""
        detail = _detail(_scrub(detail, api_key))
        if status in (401, 403):
            raise ElevenLabsAuthError(
                f"ElevenLabs rejected the API key (HTTP {status}). Check that the key "
                f"in Settings is correct, still active and permitted to use "
                f"speech-to-text, then try again.{detail}") from None
        if status == 429:
            raise ElevenLabsRateLimitError(
                "ElevenLabs is rate limiting this key or the account has no "
                "transcription credit left (HTTP 429). Wait a few minutes and try "
                f"again, or check the plan's remaining credits.{detail}") from None
        if status >= 500:
            raise ElevenLabsServiceError(
                f"the ElevenLabs service failed (HTTP {status}). This is on their "
                f"side — wait a few minutes and try again.{detail}") from None
        raise ElevenLabsRequestError(
            f"ElevenLabs refused this take (HTTP {status}). The audio may be too "
            f"long, too large or in a format it does not accept — try a shorter "
            f"take, or transcribe locally instead.{detail}") from None
    except urllib.error.URLError as e:
        raise ElevenLabsUnreachableError(
            "could not reach ElevenLabs. Check the internet connection (and any "
            "VPN or proxy) and try again. "
            f"Cause: {_scrub(str(e.reason), api_key)}") from None
    except Exception as e:                                    # noqa: BLE001
        # socket.timeout, TimeoutError, OSError, a broken opener… never let the
        # original propagate: its traceback frames hold the Request object. The
        # exception's class name stays out of the message (it means nothing to a
        # human) and goes to the debug log instead.
        log.debug("ElevenLabs request raised %s", type(e).__name__)
        raise ElevenLabsUnreachableError(
            "could not reach ElevenLabs, or the request timed out. Check the "
            "internet connection and try again. "
            f"Cause: {_scrub(str(e), api_key) or 'the connection ended'}") from None


def _confidence(item: dict) -> float:
    """`logprob` is a natural-log probability; exp() puts it back in [0, 1]."""
    logprob = item.get("logprob")
    if logprob is None:
        return DEFAULT_CONFIDENCE
    try:
        value = math.exp(float(logprob))
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_CONFIDENCE
    if not math.isfinite(value):
        return DEFAULT_CONFIDENCE
    return min(1.0, max(0.0, value))


def _start_of(item) -> float:
    """Sort key only; a bad start sorts first and the parse loop rejects it."""
    try:
        return float(item["start"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return 0.0


def parse_words(payload: dict) -> list[Word]:
    """Word records from a decoded response body, in audio order.

    Keeps `type == "word"` items and drops `spacing` / `audio_event` ones. A
    body without a usable words array is an error, not an empty transcript —
    silently returning [] would look like a silent take.
    """
    if not isinstance(payload, dict):
        raise ElevenLabsResponseError(_UNUSABLE + "the reply was not a JSON object.")
    items = payload.get("words")
    if items is None:
        # multichannel form: {"transcripts": [{"words": [...]}, ...]}
        transcripts = payload.get("transcripts")
        if isinstance(transcripts, list):
            channels = [t["words"] for t in transcripts
                        if isinstance(t, dict) and isinstance(t.get("words"), list)]
            if channels:
                items = sorted((w for c in channels for w in c), key=_start_of)
    if not isinstance(items, list):
        raise ElevenLabsResponseError(
            _UNUSABLE + "the reply carried no list of words "
            f"(it had: {', '.join(sorted(map(str, payload))[:10]) or 'nothing'}).")

    words: list[Word] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            raise ElevenLabsResponseError(_UNUSABLE + f"word {i} was not an object.")
        if item.get("type", "word") != "word":
            continue
        try:
            text = item["text"]
            start = float(item["start"])
            end = float(item["end"])
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ElevenLabsResponseError(
                _UNUSABLE + f"word {i} had no usable text or timings.") from None
        if not isinstance(text, str):
            raise ElevenLabsResponseError(_UNUSABLE + f"word {i} had non-text content.")
        if not (math.isfinite(start) and math.isfinite(end)):
            raise ElevenLabsResponseError(_UNUSABLE + f"word {i} had non-finite times.")
        words.append(Word(text=text, start=start, end=end, confidence=_confidence(item)))

    if not words:
        raise ElevenLabsResponseError(
            _UNUSABLE + "the reply contained no words at all. If the take really "
            "is silent, drop it; otherwise try again.")
    return words


def keyterms_for(vocab: list[str]) -> list[str]:
    """Scribe rejects the whole request over one bad term, so drop them here.

    Its length bound is exclusive: a term must be shorter than 50 characters."""
    return [t for t in vocab
            if len(t) < KEYTERM_MAX_CHARS
            and len(t.split()) <= KEYTERM_MAX_WORDS
            and not any(c in t for c in KEYTERM_BANNED_CHARS)][:KEYTERM_MAX_TERMS]


def transcribe_words(wav_path: str | Path, api_key: str, *,
                     model: str = DEFAULT_MODEL,
                     language: str | None = "eng",
                     keyterms: list[str] = (),
                     timeout: float = DEFAULT_TIMEOUT_S,
                     attempts: int = DEFAULT_ATTEMPTS,
                     backoff: float = DEFAULT_BACKOFF_S) -> list[Word]:
    """Transcribe one audio file, returning word records in audio order.

    `api_key` is a parameter only — never read from env, file or module state.
    On exhausted retries the LAST attempt's subclass is what escapes, so "rate
    limited" never degrades into a generic transient failure."""
    path = Path(wav_path)
    if not api_key:
        raise ElevenLabsMissingKeyError(
            "no ElevenLabs API key is available. Add your key in Settings, or "
            "switch transcription back to the local engine.")
    try:
        data = path.read_bytes()
    except OSError as e:
        raise ElevenLabsRequestError(
            f"the take's audio could not be read, so nothing could be sent to "
            f"ElevenLabs: {path} ({e.strerror}). Check the file is still there "
            f"and readable, then try again.") from None
    if not data:
        raise ElevenLabsRequestError(
            f"the take's audio is empty, so there is nothing to transcribe: {path}. "
            f"Re-import the take and try again.")

    fields = {"model_id": model, "timestamps_granularity": "word",
              "tag_audio_events": "false"}   # we want words, not "(laughter)" items
    if language:
        fields["language_code"] = language     # ISO-639-1 or -3; the engine is English-only
    terms = keyterms_for(keyterms)
    if terms:
        fields["keyterms"] = terms
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    body, body_content_type = _multipart(fields, path.name, data, content_type)

    attempts = max(1, int(attempts))
    for attempt in range(1, attempts + 1):
        try:
            raw = _post(body, body_content_type, api_key, timeout)
        except ElevenLabsTransientError as e:
            if attempt >= attempts:
                # Same type on re-raise: retries must not blur rate-limit vs
                # unreachable vs 5xx, which the app words differently.
                raise type(e)(
                    f"{e} (tried {attempts} attempts)") from None
            delay = backoff * (2 ** (attempt - 1))
            log.warning("ElevenLabs attempt %d/%d failed (%s); retrying in %.1fs",
                        attempt, attempts, e, delay)
            if delay > 0:
                time.sleep(delay)
            continue
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            raise ElevenLabsResponseError(
                "ElevenLabs returned a response this engine could not read "
                "(it was not JSON). Try again; if it keeps happening the "
                "service is misbehaving and the local engine will still work.") from None
        return parse_words(payload)

    # unreachable: the loop above always returns or raises. Kept as a hard
    # failure rather than a `return []`, which would be an empty transcript.
    raise ElevenLabsServiceError(
        "the ElevenLabs request was never attempted. Try again.")


ENGINE_NAME = "elevenlabs"


def words_to_segments(words: list[Word]) -> dict:
    """Word records -> the whisper-shaped dict the seam caches verbatim.

    A leading space is Whisper's word convention and anything that re-joins word
    texts (diagnostics, QA) depends on it; Scribe returns bare words, so the
    space is added here rather than teaching every consumer about two dialects.
    `confidence` is already a probability, so it goes straight into
    "probability"."""
    return {"segments": [{"words": [
        {"word": " " + w.text.strip(), "start": w.start, "end": w.end,
         "probability": w.confidence}
        for w in words]}]}


class ElevenLabsEngine:
    """Hosted transcription via ElevenLabs; the key is fetched at the point of
    use and never stored on the instance or in the cached dict.

    `prompt` and `trim_to` have no Scribe counterpart and are ignored — the
    seam's VAD gating drops anything past the last speech region. `vocab` does
    have one: Scribe's keyterm biasing."""

    name = ENGINE_NAME
    default_model = DEFAULT_MODEL

    def raw_transcribe(self, wav_path: str, *, prompt: str, model: str | None,
                       trim_to: float | None, vocab: list[str] = ()) -> dict:
        from . import credentials
        api_key = credentials.get_api_key(ENGINE_NAME)
        words = transcribe_words(wav_path, api_key, model=model or DEFAULT_MODEL,
                                 keyterms=vocab)
        return words_to_segments(words)


def _register() -> None:
    from . import asr
    asr.register_engine(ENGINE_NAME, ElevenLabsEngine)


_register()
