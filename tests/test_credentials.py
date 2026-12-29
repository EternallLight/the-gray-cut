"""The API key reaches the engine without touching disk or argv.

The load-bearing test here is test_sentinel_never_escapes_a_real_engine: it
hands a real `graycut serve` subprocess a known sentinel key over the JSON-RPC
handshake, then deliberately provokes every path that could echo it back —
an unknown method named after the key, an error body that quotes params, and an
unhandled exception whose traceback goes to stderr — and asserts the sentinel
appears in NONE of stdout, stderr, progress notifications, error responses,
tracebacks, the process command line or anything written into the project
bundle. It also asserts the redaction marker IS present, which is what keeps it
honest: without that the test would still pass if the leaks stopped happening
for unrelated reasons.

    uv run python tests/test_credentials.py
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut import credentials, server
from graycut.credentials import MissingAPIKey, Secret

REPO = Path(__file__).resolve().parent.parent
SENTINEL = "sk_tgc13_sentinel_0123456789abcdef0123456789abcdef"


# ---- Secret ----

def test_secret_never_renders_its_value():
    s = Secret(SENTINEL)
    assert s.reveal() == SENTINEL
    for text in (repr(s), str(s), f"{s}", f"{s!r}", "%s %r" % (s, s), format(s, ">40")):
        assert SENTINEL not in text, text
    assert repr(s) == "Secret(<redacted>)"
    try:
        json.dumps({"k": s})
        raise AssertionError("a Secret must not be JSON-serializable")
    except TypeError:
        pass


def test_redact_ignores_short_values_but_catches_the_key():
    credentials.clear_all()
    credentials.set_api_key("elevenlabs", "abc")          # below MIN_REDACTABLE
    assert credentials.redact("abc def") == "abc def"
    credentials.set_api_key("elevenlabs", SENTINEL)
    out = credentials.redact(f"failed for {SENTINEL} twice {SENTINEL}")
    assert SENTINEL not in out and out.count(credentials.REDACTED) == 2
    credentials.clear_all()


# ---- intake ----

def test_handshake_key_is_stored_in_memory_only_and_not_echoed():
    credentials.clear_all()
    env = os.environ.pop("ELEVENLABS_API_KEY", None)
    try:
        out = io.StringIO()
        srv = server.Server(out)
        params = {"apiKeys": {"elevenlabs": SENTINEL}}
        srv._dispatch({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params})
        wire = out.getvalue()
        assert SENTINEL not in wire, wire
        res = json.loads(wire.splitlines()[0])["result"]
        assert res["apiKeys"]["elevenlabs"] is True, res
        # the raw string is scrubbed out of the request object itself, so no later
        # traceback / debugger frame can still be holding it
        assert "apiKeys" not in params, params
        assert credentials.get_api_key("elevenlabs") == SENTINEL
    finally:
        credentials.clear_all()
        if env is not None:
            os.environ["ELEVENLABS_API_KEY"] = env


def test_empty_key_clears_and_bad_shapes_are_rejected():
    credentials.clear_all()
    env = os.environ.pop("ELEVENLABS_API_KEY", None)
    try:
        srv = server.Server(io.StringIO())
        srv.m_initialize({"apiKeys": {"elevenlabs": SENTINEL}})
        assert credentials.has_api_key("elevenlabs")
        res = srv.m_initialize({"apiKeys": {"elevenlabs": ""}})
        assert res["apiKeys"]["elevenlabs"] is False
        assert not credentials.has_api_key("elevenlabs")
        for bad in ({"apiKeys": "nope"}, {"apiKeys": {"elevenlabs": 7}}):
            try:
                srv.m_initialize(bad)
                raise AssertionError(f"expected INVALID_PARAMS for {bad}")
            except server.RpcError as e:
                assert e.code == server.INVALID_PARAMS
    finally:
        credentials.clear_all()
        if env is not None:
            os.environ["ELEVENLABS_API_KEY"] = env


def test_env_fallback_is_cli_only_and_never_reads_a_dotenv():
    """The headless CLI fallback is the process environment — nothing else. This
    module opens no file at all, so a .env in the repo root is never a key path."""
    credentials.clear_all()
    env = os.environ.pop("ELEVENLABS_API_KEY", None)
    try:
        os.environ["ELEVENLABS_API_KEY"] = SENTINEL
        assert credentials.has_api_key("elevenlabs")
        assert credentials.get_api_key("elevenlabs") == SENTINEL
        os.environ.pop("ELEVENLABS_API_KEY")
        assert not credentials.has_api_key("elevenlabs")
        src = Path(credentials.__file__).read_text()
        for forbidden in ("open(", "read_text", "dotenv", "load_dotenv", "Path("):
            assert forbidden not in src, f"credentials.py must not do file I/O ({forbidden})"
    finally:
        credentials.clear_all()
        if env is not None:
            os.environ["ELEVENLABS_API_KEY"] = env


def test_cli_offers_no_way_to_put_a_key_on_the_command_line():
    """there is no flag to pass a key, for any subcommand."""
    from graycut import cli
    src = Path(cli.__file__).read_text()
    flags = [ln for ln in src.splitlines() if "add_argument" in ln and "key" in ln.lower()]
    assert not flags, flags
    for cmd in ("align", "render", "serve", "qa", "benchmark"):
        r = subprocess.run(["uv", "run", "graycut", cmd, "--help"], cwd=str(REPO),
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        assert "key" not in r.stdout.lower(), (cmd, r.stdout)


# ---- missing-key condition ----

def test_missing_key_has_its_own_error_code():
    credentials.clear_all()
    env = os.environ.pop("ELEVENLABS_API_KEY", None)
    try:
        try:
            credentials.get_api_key("elevenlabs")
            raise AssertionError("expected MissingAPIKey")
        except MissingAPIKey as e:
            assert e.engine == "elevenlabs"
            assert "ElevenLabs" in str(e) and "Settings" in str(e), e
            assert "apiKeys" not in str(e) and "ELEVENLABS_API_KEY" not in str(e), e

        # the code is unique among every code the server can return
        codes = [v for k, v in vars(server).items()
                 if k.isupper() and isinstance(v, int) and v < 0 and k != "MISSING_API_KEY"]
        assert server.MISSING_API_KEY not in codes

        # both dispatch paths (sync and worker thread) map it to that code
        for is_async in (False, True):
            out = io.StringIO()
            srv = server.Server(out)
            srv._methods["needs.key"] = (
                lambda p: credentials.get_api_key("elevenlabs"), is_async)
            srv._dispatch({"jsonrpc": "2.0", "id": 9, "method": "needs.key"})
            if is_async:
                srv._worker.join(timeout=10)
            err = json.loads(out.getvalue().splitlines()[-1])["error"]
            assert err["code"] == server.MISSING_API_KEY, (is_async, err)
    finally:
        credentials.clear_all()
        if env is not None:
            os.environ["ELEVENLABS_API_KEY"] = env


# ---- the wire is redacted wholesale ----

def test_every_wire_message_is_redacted():
    credentials.clear_all()
    try:
        credentials.set_api_key("elevenlabs", SENTINEL)
        out = io.StringIO()
        srv = server.Server(out)
        srv._progress(f"uploading with {SENTINEL}")                 # progress notification
        srv._respond(1, error={"code": -1, "message": f"boom {SENTINEL}"})   # error body
        srv._respond(2, result={"echo": SENTINEL})                  # result body
        srv._dispatch({"jsonrpc": "2.0", "id": 3, "method": SENTINEL})  # method-not-found echo
        wire = out.getvalue()
        assert SENTINEL not in wire, wire
        assert wire.count(credentials.REDACTED) >= 4, wire
    finally:
        credentials.clear_all()


def test_redacting_stream_covers_stderr():
    credentials.clear_all()
    try:
        credentials.set_api_key("elevenlabs", SENTINEL)
        buf = io.StringIO()
        stream = credentials.RedactingStream(buf)
        stream.write(f"Traceback: NotADirectoryError: {SENTINEL}\n")
        stream.writelines([f"{SENTINEL}\n"])
        stream.flush()
        assert SENTINEL not in buf.getvalue(), buf.getvalue()
        assert buf.getvalue().count(credentials.REDACTED) == 2
    finally:
        credentials.clear_all()


# ---- the real thing: a live engine subprocess ----

def _child_env() -> dict:
    env = dict(os.environ)
    env.pop("ELEVENLABS_API_KEY", None)     # the handshake is the only way in here
    return env


def test_sentinel_never_escapes_a_real_engine():
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        script = tmp / "script.md"
        script.write_text("# Script\n\nHello.\n")
        take = tmp / "1.mp4"
        take.write_bytes(b"\0" * 16)
        project = tmp / "project"

        argv = ["uv", "run", "graycut", "serve"]
        assert not any(SENTINEL in a for a in argv)  # never on the command line
        p = subprocess.Popen(argv, cwd=str(REPO), env=_child_env(),
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, bufsize=1)
        try:
            cmdline = subprocess.run(["ps", "-o", "command=", "-p", str(p.pid)],
                                     capture_output=True, text=True).stdout
            assert SENTINEL not in cmdline, cmdline

            def send(method, params=None, id=None):
                msg = {"jsonrpc": "2.0", "method": method}
                if id is not None:
                    msg["id"] = id
                if params is not None:
                    msg["params"] = params
                p.stdin.write(json.dumps(msg) + "\n")
                p.stdin.flush()

            send("initialize", {"apiKeys": {"elevenlabs": SENTINEL}}, id=1)
            # every one of these provokes an echo of the sentinel back onto some
            # output channel if redaction is not doing its job
            send(SENTINEL, {}, id=2)                                  # method-not-found body
            send("project.open", {"script": str(script), "inputs": [SENTINEL],
                                  "project": str(project)}, id=3)     # INVALID_PARAMS body
            send("project.open", {"script": str(script), "inputs": [str(take)],
                                  "project": f"/dev/null/{SENTINEL}"}, id=4)  # traceback -> stderr
            send("project.open", {"script": str(script), "inputs": [str(take)],
                                  "project": str(project)}, id=5)     # a real bundle on disk
            # make the engine actually write into the bundle while it holds the key
            send("lexicon.save", {"lexicon": {"cmux": ["c mux"]}}, id=6)
            send("review.mark", {"key": "span:1", "reviewed": True}, id=7)
            send("shutdown", id=8)
            out, err = p.communicate(timeout=180)
        finally:
            if p.poll() is None:
                p.kill()

        blob = out + err
        assert SENTINEL not in blob, blob[-4000:]
        # the leak attempts really happened and were really neutralized
        assert blob.count(credentials.REDACTED) >= 3, blob[-4000:]
        by_id = {m.get("id"): m for m in
                 (json.loads(x) for x in out.splitlines() if x.strip()) if "id" in m}
        assert by_id[1]["result"]["apiKeys"]["elevenlabs"] is True, by_id[1]
        assert "error" in by_id[2] and "error" in by_id[3] and "error" in by_id[4]
        assert "result" in by_id[5] and "result" in by_id[6] and "result" in by_id[7]
        assert "Traceback" in err, err[-2000:]     # the traceback path was exercised

        # nothing the engine wrote into the bundle carries the key
        wrote = [f for f in project.rglob("*") if f.is_file()]
        assert wrote, "expected project.open to write into the bundle"
        for f in wrote:
            assert SENTINEL not in f.read_bytes().decode("utf-8", "replace"), f
        for f in tmp.rglob("*"):
            if f.is_file():
                assert SENTINEL not in f.read_bytes().decode("utf-8", "replace"), f


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
