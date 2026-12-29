"""Runtime API-key intake and redaction.

A key arrives only as an `initialize` param (or, headless, the engine's
environment variable) — never argv, never the child environment the app sets
(ffmpeg and MFA inherit it), never a file.

`Secret` never renders its value, and `redact()` is applied at both egress
points, so a caller that echoes a key back at us cannot get it re-emitted.
"""
from __future__ import annotations

import os
import threading

REDACTED = "[redacted]"

ENV_VARS = {"elevenlabs": "ELEVENLABS_API_KEY"}
DISPLAY_NAMES = {"elevenlabs": "ElevenLabs"}

# shorter strings are not treated as secrets for redaction purposes: a 1-3 char
# "key" would rewrite unrelated output into nonsense, hiding real bugs
MIN_REDACTABLE = 8


class MissingAPIKey(Exception):
    """No key is available for an engine that needs one."""

    def __init__(self, engine: str, message: str | None = None):
        self.engine = engine
        super().__init__(message or f"{DISPLAY_NAMES.get(engine, engine)} needs an API key. "
                                    "Add it in Settings ▸ Application ▸ API key.")


class Secret:
    """A string that refuses to render itself; `reveal()` is the only way out."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        if not isinstance(value, str):
            raise TypeError("Secret takes a str")
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(<redacted>)"

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return repr(self)

    def __reduce__(self):
        raise TypeError("a Secret must not be serialized")


_lock = threading.Lock()
_keys: dict[str, Secret] = {}


def set_api_key(engine: str, value: str) -> None:
    """Record the key for `engine` in memory only. Empty clears it."""
    if not isinstance(value, str):
        raise TypeError("an API key must be a string")
    value = value.strip()
    with _lock:
        if value:
            _keys[str(engine)] = Secret(value)
        else:
            _keys.pop(str(engine), None)


def clear_all() -> None:
    with _lock:
        _keys.clear()


def _from_env(engine: str) -> str:
    """CLI fallback. Reads the process environment only — never a .env file."""
    var = ENV_VARS.get(engine)
    return (os.environ.get(var) or "").strip() if var else ""


def has_api_key(engine: str) -> bool:
    with _lock:
        if engine in _keys:
            return True
    return bool(_from_env(engine))


def get_api_key(engine: str) -> str:
    """The key for `engine`, or raise MissingAPIKey."""
    with _lock:
        secret = _keys.get(engine)
    if secret is not None:
        return secret.reveal()
    env = _from_env(engine)
    if env:
        return env
    raise MissingAPIKey(engine)


def _secret_values() -> list[str]:
    with _lock:
        values = [s.reveal() for s in _keys.values()]
    values.extend(os.environ.get(v, "") for v in ENV_VARS.values())
    return [v for v in values if len(v) >= MIN_REDACTABLE]


def redact(text: str) -> str:
    """Replace every known secret with `[redacted]`."""
    for value in _secret_values():
        if value in text:
            text = text.replace(value, REDACTED)
    return text


class RedactingStream:
    """Text stream wrapper that redacts on the way out (stderr, diagnostics).

    Redaction is per-write; a secret split across two write() calls would slip
    through, which does not happen for the callers here (json.dumps produces one
    string, traceback writes whole lines).
    """

    def __init__(self, stream):
        self._stream = stream

    def write(self, data):
        if isinstance(data, str):
            data = redact(data)
        return self._stream.write(data)

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def flush(self):
        self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)
