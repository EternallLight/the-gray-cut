"""Engine selection + readiness over the JSON-RPC interface.

The client tells the engine which transcription engine to use — `initialize`
params.engine over RPC, `graycut serve --engine` on the command line — and the
handshake answers with readiness FOR THAT ENGINE: whether it can transcribe now
and, if not, what is missing. A client on a hosted engine must never be told to
download a Whisper model; a client on the local engine must see exactly what it
saw before this task.

Readiness is proved here to cost nothing: no transcription is attempted (both
engines' raw_transcribe are booby-trapped) and no socket is opened for the
hosted check. The key used throughout is a sentinel string set through
credentials.set_api_key — never a real credential, never read from a file.

    uv run python tests/test_engine_select.py
"""
from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from graycut import asr, credentials  # noqa: E402
from graycut.server import INVALID_PARAMS, Server, engine_readiness  # noqa: E402

SENTINEL = "sk_sentinel_not_a_real_credential_0123456789"
ENV_VAR = credentials.ENV_VARS["elevenlabs"]


class _Wire:
    """Drive a Server in-process and read back its last response."""

    def __init__(self, **kwargs):
        self.out = io.StringIO()
        self.server = Server(self.out, **kwargs)

    def call(self, method, params=None, rid=1):
        self.server._dispatch({"jsonrpc": "2.0", "id": rid, "method": method,
                               "params": params or {}})
        return json.loads(self.out.getvalue().strip().splitlines()[-1])

    def text(self):
        return self.out.getvalue()


def _clean_env():
    """No ambient hosted credential, so 'not ready' is deterministic."""
    return os.environ.pop(ENV_VAR, None)


def _restore_env(saved):
    credentials.clear_all()
    if saved is None:
        os.environ.pop(ENV_VAR, None)
    else:
        os.environ[ENV_VAR] = saved


def test_local_handshake_is_unchanged():
    """with the local engine the handshake still carries the historical
    model_status object under `model` — the thing the app gates its Whisper
    download on — with exactly its old key set."""
    saved = _clean_env()
    try:
        r = _Wire().call("initialize")["result"]
        m = r["model"]
        assert set(m) >= {"repo", "present", "path", "size_bytes"}, m
        assert set(m) <= {"repo", "present", "path", "size_bytes", "error"}, m
        assert m["repo"].startswith("mlx-community/"), m
        e = r["engine"]
        assert e["selected"] == "local", e
        assert e["requiresModel"] is True and e["requiresApiKey"] is False, e
        assert e["model"] == m, e
        assert e["ready"] == m["present"], e
        assert e["missing"] == ([] if m["present"] else ["model"]), e
        assert "local" in e["available"] and "elevenlabs" in e["available"], e
    finally:
        _restore_env(saved)


def test_rpc_client_selects_the_engine_and_reads_its_readiness():
    """params.engine picks the engine; the handshake reports it not
    ready with `apiKey` missing, then ready once a credential is present — and
    reports NO Whisper model requirement either way."""
    saved = _clean_env()
    try:
        w = _Wire()
        r = w.call("initialize", {"engine": "elevenlabs"})["result"]
        e = r["engine"]
        assert e["selected"] == "elevenlabs", e
        assert e["requiresModel"] is False and e["model"] is None, e
        assert r["model"] is None, r  # nothing to download
        assert e["ready"] is False and e["missing"] == ["apiKey"], e
        assert "ElevenLabs" in e["message"], e

        # the app re-sends initialize when the user supplies a credential; the
        # choice made in the previous handshake sticks
        r = w.call("initialize", {"apiKeys": {"elevenlabs": SENTINEL}}, rid=2)["result"]
        e = r["engine"]
        assert e["selected"] == "elevenlabs", e
        assert e["ready"] is True and e["missing"] == [] and e["message"] == "", e
        assert r["apiKeys"]["elevenlabs"] is True, r

        # and back again: a client that switches to local sees the model gate
        r = w.call("initialize", {"engine": "local"}, rid=3)["result"]
        assert r["engine"]["selected"] == "local", r
        assert r["engine"]["requiresModel"] is True, r
        assert r["model"] is not None, r
    finally:
        _restore_env(saved)


def test_unknown_engine_is_refused_by_name():
    """a bogus identifier fails clearly, naming what was asked for and
    what exists, instead of being silently accepted."""
    saved = _clean_env()
    try:
        r = _Wire().call("initialize", {"engine": "wisper"})
        assert r["error"]["code"] == INVALID_PARAMS, r
        msg = r["error"]["message"]
        assert "wisper" in msg and "local" in msg and "elevenlabs" in msg, msg
    finally:
        _restore_env(saved)


def test_readiness_transcribes_nothing_and_opens_no_socket():
    """readiness must cost no credit and must not be able to hang the
    handshake. Both engines' transcription entry points are replaced with traps,
    and the hosted check runs with sockets disabled."""
    saved = _clean_env()
    real_raw, real_socket = asr._raw_transcribe, socket.socket
    asr.engine_names()                           # force the lazy import first
    factory = asr._ENGINES["elevenlabs"]

    def trap(*a, **k):
        raise AssertionError("readiness must never transcribe")

    class Trap:
        name, default_model = "elevenlabs", "scribe_v2"
        raw_transcribe = staticmethod(trap)

    try:
        asr._raw_transcribe = trap
        asr.register_engine("elevenlabs", Trap)
        credentials.set_api_key("elevenlabs", SENTINEL)

        socket.socket = trap                     # any network use now raises
        try:
            hosted = engine_readiness("elevenlabs")
        finally:
            socket.socket = real_socket
        assert hosted["ready"] is True and hosted["model"] is None, hosted

        local = engine_readiness("local")        # local_files_only, no network
        assert local["requiresModel"] is True, local
    finally:
        asr._raw_transcribe = real_raw
        asr.register_engine("elevenlabs", factory)
        _restore_env(saved)


def test_no_response_carries_the_credential():
    """not the handshake result, not the capability list, not an error
    body — even when the client echoes the credential back in another field."""
    saved = _clean_env()
    try:
        w = _Wire()
        w.call("initialize", {"engine": "elevenlabs",
                              "apiKeys": {"elevenlabs": SENTINEL}})
        w.call("initialize", {"engine": SENTINEL}, rid=2)      # unknown engine, quoted back
        w.call("project.open", {"project": SENTINEL, "script": SENTINEL,
                                "inputs": [SENTINEL]}, rid=3)
        assert SENTINEL not in w.text(), w.text()
        assert credentials.REDACTED in w.text(), w.text()
    finally:
        _restore_env(saved)


def test_serve_flag_selects_the_engine():
    """`graycut serve --engine …` starts on that
    engine, and an unknown one fails before the protocol wire is hijacked."""
    env = {**os.environ}
    env.pop(ENV_VAR, None)
    p = subprocess.run(["uv", "run", "graycut", "serve", "--engine", "wisper"],
                       cwd=str(REPO), input="", capture_output=True, text=True, env=env)
    assert p.returncode == 2, (p.returncode, p.stdout, p.stderr)
    assert "wisper" in p.stderr and "elevenlabs" in p.stderr, p.stderr

    req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}) + "\n"
    p = subprocess.run(["uv", "run", "graycut", "serve", "--engine", "elevenlabs"],
                       cwd=str(REPO), input=req, capture_output=True, text=True, env=env)
    assert p.returncode == 0, p.stderr
    r = json.loads(p.stdout.strip().splitlines()[-1])["result"]
    assert r["engine"]["selected"] == "elevenlabs", r
    assert r["model"] is None and r["engine"]["requiresModel"] is False, r
    assert r["engine"]["ready"] is False and r["engine"]["missing"] == ["apiKey"], r


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
