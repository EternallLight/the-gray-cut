"""Cooperative cancellation for long engine ops (align / render).

A `CancelToken` bundles a `threading.Event` with the subprocesses currently running
under it, so `cancel()` both flips the flag AND terminates every in-flight ffmpeg —
a render aborts within the frame it's on, not at the next chunk boundary. Heavy
subprocess calls go through `run()` (killable); cheap stage boundaries call
`check()`. Kept out of server.py so render.py can share it without importing the
RPC layer.
"""
from __future__ import annotations

from contextlib import contextmanager
import subprocess
import threading


class Cancelled(Exception):
    """Raised when a cancel has been requested (caught by the async op runner)."""


class CancelToken:
    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._procs: set[subprocess.Popen] = set()
        self._children: list[CancelToken] = []

    def reset(self) -> None:
        """Ready the token for a fresh op."""
        self._event.clear()
        with self._lock:
            self._procs = set()
            self._children = []

    def cancel(self) -> None:
        with self._lock:
            self._event.set()
            for proc in self._procs:
                if proc.poll() is None:
                    proc.terminate()          # ffmpeg exits; run() then raises Cancelled
            for child in self._children:
                child.cancel()

    def child(self) -> CancelToken:
        token = CancelToken()
        with self._lock:
            self._children.append(token)
            if self._event.is_set():
                token.cancel()
        return token

    def commit(self, action):
        with self._lock:
            self.check()
            return action()

    def cancelled(self) -> bool:
        return self._event.is_set()

    def check(self) -> None:
        if self._event.is_set():
            raise Cancelled()

    @contextmanager
    def track(self, proc):
        with self._lock:
            self._procs.add(proc)
            if self._event.is_set():
                proc.terminate()
        try:
            yield proc
        finally:
            with self._lock:
                self._procs.discard(proc)

    def run(self, cmd, **kwargs) -> None:
        """Run a subprocess a concurrent cancel() can kill. Raises Cancelled if the
        cancel flag is set, else CalledProcessError on non-zero exit (so callers get
        the same failure signal as subprocess.run(check=True))."""
        self.check()
        # serve() rebinds sys.stdout to stderr, which only covers Python-level
        # writes — a child still inherits fd 1, i.e. the JSON-RPC wire. Default
        # it away so a stray byte can never desync the app.
        kwargs.setdefault("stdout", subprocess.DEVNULL)
        proc = subprocess.Popen(cmd, **kwargs)
        with self.track(proc):
            proc.wait()
        if self._event.is_set():
            raise Cancelled()
        if proc.returncode:
            raise subprocess.CalledProcessError(proc.returncode, cmd)
