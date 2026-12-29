"""Cooperative cancellation + wire safety of killable subprocesses (cancel.py).

serve() hands stdout to the JSON-RPC wire and rebinds sys.stdout to stderr, but
that only covers Python-level writes — a child process still inherits fd 1. These
tests drive real children with the parent's fd 1 redirected to a file, so a leak
shows up as bytes on disk rather than as a desync nobody notices until the app
stops responding.
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from graycut.cancel import CancelToken, Cancelled  # noqa: E402

CHATTY = [sys.executable, "-c", "import sys; sys.stdout.write('LEAK'); sys.stdout.flush()"]


def _fd1_capture(fn):
    """Run fn() with the process's real fd 1 pointed at a temp file; return what
    landed there. Redirecting sys.stdout would not do — the whole point is that a
    child inherits the descriptor, not the Python object."""
    saved = os.dup(1)
    with tempfile.TemporaryFile() as tmp:
        try:
            os.dup2(tmp.fileno(), 1)
            fn()
        finally:
            os.dup2(saved, 1)
            os.close(saved)
        tmp.seek(0)
        return tmp.read()


def test_run_never_lets_a_child_reach_fd1(tmp_path=None):
    tok = CancelToken()
    assert _fd1_capture(lambda: tok.run(CHATTY)) == b""


def test_explicit_stdout_still_wins(tmp_path=None):
    """The default must be a default, not a policy — a caller that genuinely
    wants the child's output still gets it."""
    tok = CancelToken()
    with tempfile.TemporaryFile() as sink:
        tok.run(CHATTY, stdout=sink)
        sink.seek(0)
        assert sink.read() == b"LEAK"


def test_nonzero_exit_raises_calledprocesserror(tmp_path=None):
    tok = CancelToken()
    try:
        tok.run([sys.executable, "-c", "raise SystemExit(3)"])
    except subprocess.CalledProcessError as e:
        assert e.returncode == 3
    else:
        raise AssertionError("expected CalledProcessError")


def test_cancel_before_run_raises(tmp_path=None):
    tok = CancelToken()
    tok.cancel()
    try:
        tok.run(CHATTY)
    except Cancelled:
        pass
    else:
        raise AssertionError("expected Cancelled")


def test_cancel_stops_every_concurrent_child(tmp_path=None):
    import threading
    import time
    tok = CancelToken()
    outcomes = []

    def sleep(seconds):
        try:
            tok.run([sys.executable, "-c", f"import time; time.sleep({seconds})"])
            outcomes.append("finished")
        except Cancelled:
            outcomes.append("cancelled")

    threads = [threading.Thread(target=sleep, args=(seconds,)) for seconds in (5, 5, 0.2)]
    for thread in threads:
        thread.start()
    time.sleep(1)
    started = time.monotonic()
    tok.cancel()
    for thread in threads:
        thread.join(3)
    assert time.monotonic() - started < 2, "a concurrent child outlived cancel()"
    assert sorted(outcomes) == ["cancelled", "cancelled", "finished"]


def test_child_follows_its_parent_but_never_cancels_it(tmp_path=None):
    parent = CancelToken()
    first, second = parent.child(), parent.child()
    first.cancel()
    assert first.cancelled() and not parent.cancelled() and not second.cancelled()
    parent.cancel()
    assert second.cancelled() and parent.child().cancelled()
    parent.reset()
    assert not parent.child().cancelled()


def test_reset_clears_the_flag(tmp_path=None):
    tok = CancelToken()
    tok.cancel()
    assert tok.cancelled()
    tok.reset()
    assert not tok.cancelled()
    assert _fd1_capture(lambda: tok.run(CHATTY)) == b""


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
