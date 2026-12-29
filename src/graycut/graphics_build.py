from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Literal

from .ai_provider import _signal_groups, _worker_process_groups
from .credentials import redact
from .graphics_adapter import VERIFIER_FILE, Refused, WorkList, planned, set_holder
from .graphics_helper import RESULT_LIMIT, Worker, read_verifier, spawn
from .graphics_preview import free_port, started
from .graphics_run import GRACE_S, TAIL_LINES, Failed, Stopped, emit, stop_group
from .graphics_workspace import end_leftovers, in_use
from .store import atomic_write

PREPARE = ("current-video is empty:", "current-video holds ")
WORK = ("build:", "build again:", "read the new idea:", "check, no record:", "delete:")
OWNER = "not found in the cut, the owner decides:"
LIMIT_S = float(os.environ.get("GRAYCUT_BUILD_LIMIT_S") or 3 * 60 * 60)
PROGRESS_S = 5
CLOSE_S = 10
MARK = "build-unfinished"
SCRATCH = "build-scratch"
RESUME = ("An earlier run was stopped, so some scenes are on disk and some are not. Build every planned scene that "
          "has no file yet, then finish registration, the checks and the verification for all of them. Never "
          "unregister or delete a planned scene or section because its file is missing.")
RESULT = re.compile(r"^BUILD RESULT: (verified|findings|stopped)\s*$", re.M)
FIX_RUNNING = "A graphics fix is running or waiting for your answer in the chat. Generate when it ends."
BRIEF_DIFFERS = "The brief in the video folder differs from the project's brief. Press Generate again."
OWNER_DECIDES = "A scene's sentence is not in the cut, so you decide: keep the sentence in the script or delete the scene. "
TOO_LONG = "The build ran for more than 3 hours. The scenes built so far are kept; Generate again continues."
USAGE_LIMIT = "The build stopped at a usage limit. The scenes built so far are kept; Generate again continues."
NOT_FINISHED = "The build did not finish. Generate again continues it."


def decide(probe: WorkList, marked: bool, unbuilt: list[str], notes: list[str]) -> Literal["session", "skip"]:
    if probe.stop:
        if probe.stop.startswith(PREPARE):
            return "session"
        raise Refused(probe.stop)
    if marked or unbuilt or notes or any(line.startswith(WORK) for line in probe.lines):
        return "session"
    if owner := [line for line in probe.lines if line.startswith(OWNER)]:
        raise Refused(OWNER_DECIDES + " ".join(owner))
    return "skip"


def leftovers(adapter, brief: Path) -> str | None:
    probe = adapter.work_list()
    if probe.stop:
        return probe.stop
    names = adapter.unbuilt(brief)
    left = [line for line in probe.lines if line.startswith(("build again:", "delete:", OWNER))]
    if not names and not left:
        return None
    count = f"{len(names)} scene is" if len(names) == 1 else f"{len(names)} scenes are"
    return " ".join(([f"{count} not built: {', '.join(names)}."] if names else []) + left)


def build(adapter, args, state, log, run_id: str) -> None:
    brief, work = Path(args.plan), Path(args.build)
    active = adapter.check()
    if active.state == "other" and args.archive != active.slug:
        raise Refused(f"The video repo holds the graphics of “{active.slug}”. "
                      "Press Generate again and answer the question to archive them.")
    try:
        same = brief.read_bytes() == (adapter.folder / brief.name).read_bytes()
    except OSError:
        same = False
    if not same:
        raise Refused(BRIEF_DIFFERS)
    if in_use(adapter.repo):
        raise Refused(FIX_RUNNING)
    probe = adapter.work_list()
    write(log, "build: work list", *probe.lines, *filter(None, [probe.stop]))
    unbuilt = [] if probe.stop else adapter.unbuilt(brief)
    mark, notes = work / MARK, args.build_note or []
    marked = mark.exists()
    result, report = "skipped", None
    if decide(probe, marked, unbuilt, notes) == "session":
        message = session(adapter, work, brief, state, log, run_id, marked or bool(unbuilt), notes)
        result, report = outcome(message, mark, log)
    if text := leftovers(adapter, brief):
        raise Refused(text)
    set_holder(adapter.lock_file, "render", run_id)
    emit("built", result=result, **({"report": report} if report else {}))


def write(log, *lines: str) -> None:
    log.write("".join(f"{line}\n" for line in lines))
    log.flush()


def session(adapter, work: Path, brief: Path, state, log, run_id: str, resume: bool, notes: list[str]) -> dict:
    slug, scratch = adapter.folder.name, work / SCRATCH
    emit("step", step="build")
    write(log, f"build: session started (continuing an earlier run: {'yes' if resume else 'no'})")
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True)
    atomic_write(work / MARK, {"run": run_id, "slug": slug})
    config = {"workspace": str(adapter.repo), "prompt": f"/video-builder {slug}",
              "instructions": adapter.build_rules(scratch, free_port(), ([RESUME] if resume else []) + notes),
              "environment": {**adapter.workspace_spec().environment, "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}}
    began = datetime.now().astimezone().isoformat()
    state.shielded = True
    try:
        worker = Worker(spawn(config))
    finally:
        state.shielded = False
    try:
        message = wait(adapter, worker, planned(brief), state, log)
        worker.proc.stdin.close()
        with suppress(subprocess.TimeoutExpired):
            worker.proc.wait(CLOSE_S)
    finally:
        state.shielded = True
        end_session(worker.proc, began, scratch, adapter.repo, log)
        state.shielded = False
    return message


def wait(adapter, worker: Worker, ids: list[str], state, log) -> dict:
    deadline, tick, last = time.monotonic() + LIMIT_S, time.monotonic(), None

    def status(line: str) -> None:
        write(log, line)
        emit("status", line=line)

    while (message := worker.wait(status, lambda: state.stopping or time.monotonic() >= min(tick, deadline))) is None:
        if state.stopping:
            raise Stopped()
        if time.monotonic() >= deadline:
            raise Failed("build", TOO_LONG, [])
        facts = adapter.tree_facts(adapter.repo).scenes
        if (built := [id for id in ids if id in facts]) != last:
            emit("build", built=built, total=len(ids))
            last = built
        tick = time.monotonic() + PROGRESS_S
    return message


def outcome(message: dict, mark: Path, log) -> tuple[str, str | None]:
    write(log, "build: result", message.get("text") or message.get("message") or "")
    if message["type"] == "error":
        raise Failed("build", USAGE_LIMIT if message.get("kind") == "usage_limit"
                     else f"The build session stopped: {message.get('message')}", [])
    if message["type"] == "choice":
        raise Failed("build", f"The build asked a question instead of finishing: {message.get('question')}", [])
    text = message.get("text") or ""
    found = RESULT.findall(text)
    if not found or found[-1] == "stopped":
        raise Failed("build", NOT_FINISHED, text.splitlines()[-TAIL_LINES:])
    mark.unlink(missing_ok=True)
    return found[-1], redact(text)[:RESULT_LIMIT] if found[-1] == "findings" else None


def end_session(proc: subprocess.Popen, began: str, scratch: Path, repo: Path, log) -> None:
    groups = _worker_process_groups(proc.pid) - {0, 1, os.getpgrp()}
    _signal_groups(groups, signal.SIGINT)
    deadline = time.monotonic() + GRACE_S
    while (groups := {group for group in groups if alive(group)}) and time.monotonic() < deadline:
        time.sleep(0.1)
    _signal_groups(groups, signal.SIGKILL)
    left = end_leftovers({"started_at": began, "worker": {"pid": proc.pid, "started": started(proc.pid)},
                          "verifier": read_verifier(scratch / VERIFIER_FILE)}, repo)
    stop_group(proc)
    if left:
        write(log, "build: left running: " + "; ".join(f"{entry['pid']} {entry['command']}" for entry in left))


def alive(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True
