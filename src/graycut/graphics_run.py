from __future__ import annotations

import collections
import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from .graphics_adapter import Busy, Refused, RenderRequest, inactive, open_adapter, release_holder, take_lock
from .graphics_publish import check_staged, publish, recover
from .graphics_records import reconcile, records_dir, timing_dir
from .broll_media import load_bin
from .export_xmeml import TIMEBASE
from .motion_graphics import load_record, numbered_files, update_record

ERROR_LINE = re.compile(r"error|not found|✗|problem", re.IGNORECASE)
TAIL_LINES = 40
DETAIL_LINES = 3
GRACE_S = 5
DRAFTS_NEED_BRIEF = "Drafts need a video that uses the motion-graphics brief."
DRAFTS_NEED_UPDATE = "The render script in this repository cannot render drafts yet. Update the video repo first."
GENERATE_NEEDS_BRIEF = "Generate needs the motion-graphics brief. This video folder still holds visual-plan.md."


class Stopped(Exception):
    pass


class Failed(Exception):
    def __init__(self, step, message, tail, detail=()):
        super().__init__(message)
        self.step, self.message, self.tail = step, message, list(tail)
        self.detail = list(detail) or [line for line in self.tail if line.strip()][-DETAIL_LINES:]


class Run:
    proc = None
    shielded = False
    stopping = False
    staged = False


def emit(event, **fields):
    try:
        os.write(1, (json.dumps({"event": event, **fields}, ensure_ascii=False) + "\n").encode())
    except OSError:
        pass


def stop_group(proc):
    for sig in (signal.SIGINT, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            proc.wait(GRACE_S)
        except subprocess.TimeoutExpired:
            pass


class Steps:
    def __init__(self, state, log, tmp, emit=emit):
        self.state, self.log, self.tmp, self.emit = state, log, tmp, emit
        self.tail, self.planned, self.rendered = [], {}, 0

    def run(self, name, cmd, *, cwd, failure, env=None, on_line=None, refuse_on=None):
        state, log = self.state, self.log
        self.emit("step", step=name)
        log.write(f"$ {shlex.join(cmd)}\n")
        log.flush()
        tail, detail = collections.deque(maxlen=TAIL_LINES), []
        state.shielded = True
        try:
            state.proc = subprocess.Popen(cmd, cwd=cwd, env={**os.environ, **(env or {}), "TMPDIR": self.tmp},
                                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                          text=True, encoding="utf-8", errors="replace", start_new_session=True)
        except OSError as error:
            raise Failed(name, failure, [str(error)]) from None
        finally:
            state.shielded = False
        if state.stopping:
            raise Stopped()
        for line in state.proc.stdout:
            log.write(line)
            log.flush()
            line = line.rstrip("\n")
            tail.append(line)
            if len(detail) < DETAIL_LINES and ERROR_LINE.search(line):
                detail.append(line)
            if on_line:
                on_line(line)
        if code := state.proc.wait():
            refusal = next((line for line in reversed(tail) if line.startswith("✗ ")), None)
            if code == refuse_on and refusal:
                raise Refused(refusal[2:])
            raise Failed(name, failure, tail, detail)
        self.tail = list(tail)

    def plan(self, to_render, reused, segments):
        self.planned = {"to_render": to_render, "reused": reused, "segments": segments}
        self.emit("plan", **self.planned)

    def segment(self, number, file):
        self.rendered += 1
        self.emit("segment", rendered=self.rendered, number=number, file=file)


def complete(staging, plan):
    if not plan or not staging.is_dir():
        return False
    try:
        check_staged(staging)
    except ValueError:
        return False
    return sum(not entry.name.startswith(".") for entry in staging.iterdir()) == plan["segments"]


def refuse_unsafe(folder, published, srt, log, plan):
    if Path(f"{published}.previous").exists():
        raise Refused("The last graphics publish did not finish. Open the project in The Gray Cut first.")
    if srt is not None and not Path(srt).is_file():
        raise Refused(f"The words file {srt} was not found.")
    if log is not None:
        log = Path(log).resolve()
        inputs = [Path(srt), folder / "visual-plan.md", *([Path(plan)] if plan else []), *published.glob("*")]
        if log.suffix != ".log" or log.exists() and (not log.is_file() or log.stat().st_nlink > 1 or any(
                path.exists() and os.path.samefile(path, log) for path in inputs)):
            raise Refused(f"The log {log} must be a .log file of its own.")


def publish_now(project, published, staging):
    try:
        recover(project)
        known = [entry for entry in load_bin(project).entries.values() if entry.role == "motion_graphics"]
        record, _ = update_record(load_record(project), published.resolve(), numbered_files(staging), known, TIMEBASE)
        publish(project, published, staging, record)
    except (OSError, ValueError) as error:
        shutil.rmtree(staging, ignore_errors=True)
        raise Failed("publish", f"The graphics could not be published: {error}", [str(error)]) from None


def lock(adapter, preflight, run_id, kind):
    waiting = False
    while True:
        try:
            if not preflight and applying(adapter.repo):
                raise Busy({"kind": "job"})
            return take_lock(adapter.lock_file, hold=not preflight, run=run_id, kind=kind)
        except Busy as busy:
            if busy.holder["kind"] != "job":
                raise
            if preflight:
                return
        if not waiting:
            waiting = True
            emit("step", step="waiting")
        time.sleep(1)


def applying(repo) -> bool:
    try:
        os.kill(json.loads((records_dir(repo) / "apply-waiting.json").read_text())["pid"], 0)
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return True


def run(args) -> int:
    state = Run()
    commands = queue.SimpleQueue()
    staging = held = record = None
    code, final, done = 0, {}, False

    def on_signal(signum, frame):
        if not state.stopping:
            state.stopping = True
            if not state.shielded:
                raise Stopped()

    def watch_stdin():
        pending = b""
        while True:
            try:
                chunk = os.read(0, 1024)
            except OSError:
                chunk = b""
            if not chunk:
                break
            *lines, pending = (pending + chunk).split(b"\n")
            for line in lines:
                commands.put(line.decode(errors="replace").strip())
        commands.put(None)
        if not state.staged and not state.stopping:
            signal.pthread_kill(threading.main_thread().ident, signal.SIGTERM)

    try:
        if args.publish is not None and not (Path(args.publish) / "project.json").is_file():
            raise Refused(f"{args.publish} is not a Gray Cut project folder with a project.json.")
        adapter = open_adapter(args.video_folder)
        folder = adapter.folder
        run_id = uuid.uuid4().hex
        if not args.preflight:
            signal.signal(signal.SIGTERM, on_signal)
            signal.signal(signal.SIGINT, on_signal)
            if args.publish is None:
                threading.Thread(target=watch_stdin, daemon=True).start()
        lock(adapter, args.preflight, run_id, "build" if args.build else "render")
        held = None if args.preflight else adapter.lock_file
        if not args.preflight:
            record = timing_dir(adapter.repo, run_id)
            state.shielded = True
            found = reconcile(adapter.repo, adapter.check().slug,
                              lambda slug, sections: adapter.workspace_spec().write_set(slug, sections), locked=True)
            state.shielded = False
            if state.stopping:
                raise Stopped()
            if found.refused:
                raise Refused(found.refused)
        if not args.build and (problem := inactive(adapter)):
            raise Refused(problem.message)
        uses_brief = not (folder / "visual-plan.md").is_file()
        if args.build and not uses_brief:
            raise Refused(GENERATE_NEEDS_BRIEF)
        if uses_brief and (not args.plan or not Path(args.plan).is_file()):
            raise Refused("This video has no motion-graphics brief yet. Plan coverage first.")
        adapter.prepare_render(uses_brief)
        if args.draft and not uses_brief:
            raise Refused(DRAFTS_NEED_BRIEF)
        if args.draft and not getattr(adapter, "drafts", False):
            raise Refused(DRAFTS_NEED_UPDATE)
        published = adapter.published
        refuse_unsafe(folder, published, *((None, None) if args.preflight else (args.srt, args.log)), args.plan)
        if args.preflight:
            final = {"event": "ok", **({"active": adapter.check().slug} if args.build else {})}
            return 0
        staging = Path(f"{published}.staging")
        if staging.is_symlink():
            staging.unlink()
        shutil.rmtree(staging, ignore_errors=True)
        if os.path.lexists(staging):
            raise Refused(f"The old staging folder {staging} could not be deleted.")
        request = RenderRequest(Path(args.srt).resolve(), Path(args.plan).resolve() if uses_brief else None, args.all,
                                args.only, tuple(filter(None, (args.placed or "").split(","))), args.draft)
        if args.log:
            Path(args.log).parent.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.mkdtemp(prefix="graycut-graphics-")
        try:
            with (open(args.log, "w", encoding="utf-8") if args.log else os.fdopen(os.dup(2), "w")) as log:
                steps = Steps(state, log, tmp)
                if args.build:
                    from .graphics_build import build
                    build(adapter, args, state, log, run_id)
                    if problem := inactive(adapter):
                        raise Refused(problem.message)
                if frozen := getattr(adapter, "frozen", False):
                    adapter.freeze(record)
                adapter.render(request, staging, steps)
        finally:
            state.shielded = True
            if state.proc is not None:
                stop_group(state.proc)
            subprocess.run(["pkill", "-9", "-f", os.path.basename(tmp)], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            shutil.rmtree(tmp, ignore_errors=True)
            state.shielded = False
        if state.stopping:
            raise Stopped()
        plan = steps.planned
        if not complete(staging, plan):
            raise Failed("render", "The render ended without the complete set of files.", steps.tail)
        state.staged = True
        emit("staged", staged=str(staging), published=str(published), **plan)
        if args.publish is not None:
            state.shielded = True
            publish_now(Path(args.publish), published, staging)
            done = True
            final = {"event": "done", "published": str(published),
                     **({"note": adapter.after_publish(record)} if frozen else {})}
        else:
            final = {"event": "closed"}
            while (command := commands.get()) is not None:
                if command == "done":
                    done = state.shielded = True
                    final = {"event": "done", **({"note": adapter.after_publish(record)} if frozen else {})}
                    break
                if command == "discard":
                    shutil.rmtree(staging, ignore_errors=True)
                    final = {"event": "discarded"}
                    break
    except Refused as error:
        code, final = 2, {"event": "error", "kind": "refused", "message": str(error)}
    except Failed as error:
        code, final = 1, {"event": "error", "kind": "failed", "step": error.step, "message": error.message,
                          "detail": error.detail, "tail": error.tail}
    except Stopped:
        code, final = 130, {"event": "error", "kind": "cancelled", "message": "The graphics render was cancelled."}
    except Exception as error:
        code, final = 1, {"event": "error", "kind": "failed", "step": None,
                          "message": f"The graphics render stopped: {error}", "detail": [str(error)], "tail": []}
    finally:
        state.stopping = True
        if staging and not state.staged:
            shutil.rmtree(staging, ignore_errors=True)
        if record and not done:
            shutil.rmtree(record, ignore_errors=True)
        if held:
            release_holder(held)
        if final:
            emit(**final)
    return code
