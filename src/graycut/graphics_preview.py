from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import threading
import time
from contextlib import suppress

from .graphics_adapter import Busy, Refused, inactive, take_lock
from .graphics_records import records_dir
from .graphics_run import stop_group
from .store import atomic_write

READY_S = 20
QUIET_S = 2
SOURCE_CHANGE = re.compile(r"hmr update|page reload")
ERROR = re.compile(r"\berror\b", re.IGNORECASE)


def started(pid: int) -> str | None:
    found = subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                           env={**os.environ, "LC_ALL": "C"})
    return found.stdout.strip() or None


def end_leftover(record) -> None:
    try:
        found = json.loads(record.read_text())
        if found["started"] and started(found["pid"]) == found["started"]:
            end_group(found["pgid"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    record.unlink(missing_ok=True)


def end_group(pgid: int) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError):
                return
            time.sleep(0.1)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def accepts(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
    except OSError:
        return False
    return True


class DevServer:
    def __init__(self, adapter, notify, on_change):
        self.adapter, self.notify, self.on_change = adapter, notify, on_change
        self.record = records_dir(adapter.repo) / "preview.json"
        self.lock = threading.Lock()
        self.proc = self.timer = None
        self.crashes = 0
        self.stopping = False

    def start(self) -> dict:
        if problem := inactive(self.adapter):
            raise Refused(problem.message)
        if busy := self._building():
            raise busy
        spec = self.adapter.preview_spec()
        if spec.missing:
            raise Refused(spec.missing)
        with self.lock:
            if self.proc is None:
                end_leftover(self.record)
                self._spawn(spec)
            return self.reply

    def _building(self) -> Busy | None:
        try:
            take_lock(self.adapter.lock_file, hold=False)
        except Busy as busy:
            return busy if busy.holder["kind"] == "build" else None
        return None

    def _spawn(self, spec) -> None:
        port = free_port()
        proc = subprocess.Popen(spec.command(port), cwd=spec.cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True)
        self.proc, self.reply = proc, {"url": f"http://127.0.0.1:{port}/", "hosts": list(spec.hosts)}
        self.record.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.record, {"pid": proc.pid, "pgid": proc.pid, "started": started(proc.pid), "port": port})
        threading.Thread(target=self._watch, args=(proc, port, spec, self.reply), daemon=True).start()

    def _watch(self, proc, port, spec, reply) -> None:
        if ready := self._ready(proc, port):
            self.notify("graphics.preview", reply)
        else:
            self._end(proc)
        error = None
        for line in proc.stdout:
            if ERROR.search(line):
                error = line.strip()
            if ready and SOURCE_CHANGE.search(line):
                self._changed()
        proc.wait()
        self._ended(proc, spec, error or "The preview server stopped.")

    @staticmethod
    def _end(proc) -> None:
        if proc.poll() is None:
            with suppress(PermissionError):
                stop_group(proc)

    @staticmethod
    def _ready(proc, port) -> bool:
        deadline = time.monotonic() + READY_S
        while proc.poll() is None and time.monotonic() < deadline:
            if accepts(port):
                return True
            time.sleep(0.1)
        return False

    def _changed(self) -> None:
        with self.lock:
            if self.timer:
                self.timer.cancel()
            self.timer = threading.Timer(QUIET_S, self.on_change)
            self.timer.daemon = True
            self.timer.start()

    def _ended(self, proc, spec, reason: str) -> None:
        with self.lock:
            if self.stopping or proc is not self.proc:
                return
            self.crashes += 1
            busy = self._building()
            if self.crashes == 1 and not busy:
                self._spawn(spec)
                return
            self.proc = None
            self.record.unlink(missing_ok=True)
        self.notify("graphics.preview", {"stopped": True, "reason": str(busy) if busy else reason})

    def stop(self) -> None:
        with self.lock:
            self.stopping, proc = True, self.proc
            if self.timer:
                self.timer.cancel()
        if proc is not None:
            self._end(proc)
            self.record.unlink(missing_ok=True)
