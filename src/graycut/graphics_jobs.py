from __future__ import annotations

import os
import shutil
import threading
import time
import traceback
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from . import chat_pictures, graphics_apply, graphics_helper, graphics_workspace
from .graphics_adapter import BUSY, Busy, Refused, inactive, take_lock
from .graphics_preview import free_port
from .graphics_records import Transaction, checkout_id, discard, job_dir, reconcile, same_volume
from .graphics_state import OLD_PLAN, _read
from .graphics_workspace import SCRATCH, JobContext
from .store import atomic_write

LIMIT_S = 30 * 60
STATUS_LINES = 20
CONTEXT_MESSAGES = 10
SCENE_IDS = 40
ACTIVE = ("running", "waiting_choice", "waiting_render")
FINAL = {"applied", "undone", "no_change", "not_applied", "stopped", "failed"}
CLOSED = "The project was closed."
QUIT = "The Gray Cut quit."
CLEARED = "The chat was cleared."
STOPPED = "Stopped by the creator."
TOO_LONG = "The job ran for more than 30 minutes."
RUNNING = "Another graphics job or Undo is running. Try again when it ends."
NO_APPLIED = "This chat has no applied graphics fix to undo."
NO_CHANGE = "The helper changed no file."
CONTEXT = "Context (earlier messages, not the request):"
NOT_STARTED = "Stopped, not started."

_lock = threading.RLock()
_jobs: dict[str, Job] = {}
_busy: dict[str, str] = {}
_applied: dict[str, int] = {}


def live() -> str | None:
    with _lock:
        if "migration" in _busy.values():
            return "The graphics records are being updated. Wait for the update to finish."
        if _busy or any(job.record["state"] != "waiting_choice" for job in _jobs.values()):
            return "A graphics job is running. Wait for it to finish."
        if _jobs:
            return "A graphics fix is waiting for your answer in the chat. Answer it or stop it first."
    return None


def claim(repo, kind: str) -> bool:
    with _lock:
        if checkout_id(repo) in _busy:
            return False
        _busy[checkout_id(repo)] = kind
        return True


def busy(repo) -> str:
    with _lock:
        kind = _busy.get(checkout_id(repo))
    return BUSY["migration"] if kind == "migration" else RUNNING


def release(repo) -> None:
    with _lock:
        _busy.pop(checkout_id(repo), None)
    _advance(checkout_id(repo))


def pending(project) -> bool:
    with _lock:
        return any(str(job.ctx.project) == str(project) for job in _jobs.values())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _folder(project) -> Path:
    return Path(project) / "chats" / "graphics"


def records(project, chat_id: str | None = None) -> list[dict]:
    found = [_read(path, None) for path in _folder(project).glob("*.json") if path.name != "sessions.json"]
    return sorted((record for record in found if isinstance(record, dict) and chat_id in (None, record.get("chat_id"))),
                  key=lambda record: record.get("created_at") or "")


def _write(project, record: dict) -> None:
    from .chat import _locked
    record["updated_at"] = _now()
    with _locked(project):
        atomic_write(_folder(project) / f"{record['job_id']}.json", record)


def sessions(project) -> dict:
    return _read(_folder(project) / "sessions.json", {})


def _session(project, chat_id: str, **fields) -> None:
    from .chat import _locked
    with _locked(project):
        data = sessions(project)
        data[chat_id] = {"session_id": None, "last_base": None, "last_job_at": None, "cleared": False,
                         **data.get(chat_id, {}), **fields}
        atomic_write(_folder(project) / "sessions.json", data)


class Job:
    def __init__(self, ctx: JobContext, record: dict, reservation, request: list[dict], context: list[dict], title: str):
        self.ctx, self.record, self.reservation, self.title = ctx, record, reservation, title
        self.request, self.context = request, context
        self.id, self.lock = record["job_id"], threading.RLock()
        self.stop_reason = self.thread = self.base = self.session = None

    @property
    def file(self) -> Path:
        return job_dir(self.ctx.adapter.repo, self.id) / "job.json"

    def update(self, **fields) -> None:
        with self.lock:
            self.record.update(fields)
            _write(self.ctx.project, self.record)
            self.ctx.notify("graphics.job", {"chat_id": self.record["chat_id"], "job": dict(self.record)})

    def status(self, line: str) -> None:
        self.update(status=[*self.record["status"], line][-STATUS_LINES:])


def _live(**match) -> list[Job]:
    with _lock:
        return [job for job in _jobs.values() if all(job.record.get(key) == value for key, value in match.items())]


def _scene_refusal(listing, scene_id: str, slug: str) -> str | None:
    for problem in listing.problems:
        if problem.kind == "old-manifest":
            return (f"The published graphics of {slug} use the old records format. Update them with the button in the "
                    f"Graphics list, or run npm run graphics:migrate -- {slug} in motion-graphics, then ask again.")
        if problem.kind == "listing":
            return problem.message
    scene = next((scene for scene in listing.scenes if scene.id == scene_id), None)
    if scene is None:
        ids = ", ".join(scene.id for scene in listing.scenes[:SCENE_IDS]) or "none"
        return f"Unknown scene {scene_id}. Scene ids: {ids}."
    if scene.source == "missing":
        return f"{scene_id} has no source yet. Building scenes is not possible from the chat."
    if scene.blocked:
        return f"{scene_id} is blocked: {scene.blocked}"
    return None


def _checkout_refusal(ctx: JobContext, slug: str, queued: bool = False) -> str | None:
    adapter = ctx.adapter
    try:
        take_lock(adapter.lock_file, hold=False)
    except Busy as busy:
        if busy.holder["kind"] not in ("render", "clone", *(("job",) if queued else ())):
            return RUNNING if busy.holder["kind"] == "job" else str(busy)
    if not queued and (found := reconcile(adapter.repo, slug, adapter.workspace_spec().write_set, locked=False).refused):
        return found
    parent = Path(os.path.realpath(adapter.repo)).parent
    if not os.access(parent, os.W_OK) or not same_volume(parent, adapter.repo):
        return f"The folder {parent} must be writable and on the YouTube repo's volume for graphics jobs."
    return None


def _reserve(ctx: JobContext, slug: str, chat_id: str, job_id: str, title: str):
    if not claim(ctx.adapter.repo, "job"):
        raise Refused(busy(ctx.adapter.repo))
    try:
        if reason := _checkout_refusal(ctx, slug):
            raise Refused(reason)
        return graphics_workspace.reserve(ctx.adapter, slug, chat_id, job_id, str(ctx.project), title)
    except BaseException:
        release(ctx.adapter.repo)
        raise


def _admission(ctx: JobContext, chat_id: str, scene_id: str, folder: Path, asking: bool) -> None:
    adapter = ctx.adapter
    if problem := inactive(adapter):
        raise Refused(problem.message)
    if (adapter.folder / "visual-plan.md").is_file():
        raise Refused(f"{OLD_PLAN}.")
    if asking and (waiting := _live(chat_id=chat_id, state="waiting_choice")):
        raise Refused(f"This chat's graphics job {waiting[0].id} is waiting for a choice. Answer it or stop it first.")
    shutil.rmtree(folder / "start", ignore_errors=True)
    brief = Path(ctx.write_brief(folder / "start")["json_path"])
    if reason := _scene_refusal(adapter.scenes(brief, Path(ctx.project) / "cache"), scene_id, adapter.folder.name):
        raise Refused(reason)


def begin(ctx: JobContext, chat_id: str, scene_id: str, title: str, question_id: str, request: list[dict],
          context: list[dict]) -> dict:
    adapter = ctx.adapter
    slug, checkout = adapter.folder.name, checkout_id(adapter.repo)
    job_id = uuid.uuid4().hex
    folder = Path(ctx.project) / "graphics" / "jobs" / job_id

    def add(reservation) -> Job:
        now = _now()
        record = {"version": 1, "job_id": job_id, "chat_id": chat_id, "question_id": question_id, "scene_id": scene_id,
                  "checkout_id": checkout, "slug": slug, "state": "queued" if reservation is None else "running",
                  "reason": None, "status": [], "landed": [], "conflicts": [], "changed_scenes": [], "choice": None,
                  "result": None, "undo": None, "created_at": now, "updated_at": now, "run_seconds": 0}
        job = Job(ctx, record, reservation, request, context, title)
        with _lock:
            _jobs[job_id] = job
        return job

    try:
        _admission(ctx, chat_id, scene_id, folder, asking=True)
        with _lock:
            if queued := bool(_live(checkout_id=checkout)):
                if reason := _checkout_refusal(ctx, slug, queued=True):
                    raise Refused(reason)
                job = add(None)
        if not queued:
            job = add(_reserve(ctx, slug, chat_id, job_id, title))
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    job.update()
    if queued:
        _advance(checkout)
    else:
        _start(job, lambda: _first(job))
    return dict(job.record)


def _advance(checkout: str) -> None:
    with _lock:
        ahead = _live(checkout_id=checkout)
        if not ahead or ahead[0].stop_reason or any(job.record["state"] != "queued" for job in ahead):
            return
        job = ahead[0]
        if not claim(job.ctx.adapter.repo, "job"):
            return
    with job.lock:
        if job.record["state"] == "queued" and not job.stop_reason:
            job.update(state="running")
            return _start(job, lambda: _dispatch(job))
    release(job.ctx.adapter.repo)


def _dispatch(job: Job) -> None:
    ctx, slug = job.ctx, job.record["slug"]
    if job.stop_reason:
        return _end(job, "stopped", job.stop_reason)
    try:
        _admission(ctx, job.record["chat_id"], job.record["scene_id"], Path(ctx.project) / "graphics" / "jobs" / job.id,
                   asking=False)
        if reason := _checkout_refusal(ctx, slug):
            raise Refused(reason)
        job.reservation = graphics_workspace.reserve(ctx.adapter, slug, job.record["chat_id"], job.id,
                                                     str(ctx.project), job.title)
    except Refused as refused:
        return _end(job, "stopped" if job.stop_reason else "failed", job.stop_reason or str(refused))
    _first(job)


def _start(job: Job, work) -> None:
    def run():
        try:
            work()
        except Exception as error:
            traceback.print_exc()
            reason = getattr(error, "message", None) or str(error) or type(error).__name__
            _end(job, "stopped" if job.stop_reason else "failed", job.stop_reason or reason)
        finally:
            release(job.ctx.adapter.repo)

    job.thread = threading.Thread(target=run, daemon=True)
    job.thread.start()


def _reconcile(adapter, job_id: str) -> str | None:
    lock = adapter.lock("job", job_id)
    try:
        lock.acquire()
    except Busy as busy:
        return str(busy) if busy.holder["kind"] == "build" else None
    try:
        return reconcile(adapter.repo, adapter.check().slug, adapter.workspace_spec().write_set, locked=True).refused
    finally:
        lock.release()


def _end_previous(ws: Path, job_id: str, repo) -> None:
    marker = ws.with_name(ws.name + ".last")
    previous = _read(marker, {}).get("job_id")
    if previous and (job_dir(repo, previous) / "job.json").is_file():
        graphics_helper.end_processes(job_dir(repo, previous) / "job.json", ws)
    atomic_write(marker, {"job_id": job_id})


def _first(job: Job) -> None:
    ctx, adapter, ws = job.ctx, job.ctx.adapter, job.reservation.path
    spec, slug = adapter.workspace_spec(), adapter.folder.name
    if refused := _reconcile(adapter, job.id):
        return _end(job, "failed", refused)
    _end_previous(ws, job.id, adapter.repo)
    graphics_workspace.mirror(spec, adapter.repo, ws, slug)
    if job.stop_reason:
        return _end(job, "stopped", job.stop_reason)
    known = sessions(ctx.project).get(job.record["chat_id"], {})
    resume = None if known.get("cleared") else known.get("session_id")
    base = job.base = graphics_workspace.prepare(ctx, ws, job.id, known.get("last_base") if resume else None)
    atomic_write(job.file, {
        "job_id": job.id, "slug": slug, "chat_id": job.record["chat_id"], "project": str(ctx.project),
        "scene_id": job.record["scene_id"], "sections": base.sections, "base_commit": base.commit,
        "base_facts": asdict(base.facts), "brief_scenes": base.scenes, "unresolved_at_base": base.unresolved,
        "started_at": datetime.now().isoformat(timespec="seconds"), "worker": None, "verifier": None,
        "protected": False})
    if job.stop_reason:
        return _end(job, "stopped", job.stop_reason)
    _helper(job, _prompt(job, ws, base.changed), resume)


def _words(message: dict, ws: Path | None, project) -> str:
    words = []
    for part in message["parts"]:
        if chat_pictures.is_part(part):
            name = f"{chat_pictures.short(part)}{part['suffix']}"
            if ws is not None:
                try:
                    content = chat_pictures._verified_content(project, part)
                except ValueError:
                    words.append("[a pasted picture that is no longer available]")
                    continue
                folder = ws / SCRATCH / "request"
                folder.mkdir(parents=True, exist_ok=True)
                (folder / name).write_bytes(content)
            words.append(f"[picture {SCRATCH}/request/{name}]" if ws is not None else "[picture]")
        else:
            words.append(part.get("text", part.get("label", "")))
    return "".join(words)


def _prompt(job: Job, ws: Path, changed: list[str]) -> str:
    project = job.ctx.project
    lines = [f"Fix the scene {job.record['scene_id']} of the video {job.record['slug']}.", "", "The creator's request:",
             "\n\n".join(_words(message, ws, project) for message in job.request)]
    if job.context:
        lines += ["", CONTEXT, *(f"- {_words(message, None, project)}" for message in job.context)]
    if changed:
        lines += ["", f"Files changed in the YouTube repo since your last job: {', '.join(changed)}."]
    return "\n".join(lines)


def _helper(job: Job, prompt: str, resume: str | None) -> None:
    ctx, adapter, ws, base = job.ctx, job.ctx.adapter, job.reservation.path, job.base
    spec, scene_id = adapter.workspace_spec(), job.record["scene_id"]
    instructions = spec.instructions(job.record["slug"], scene_id, base.sections, ws / SCRATCH, free_port())
    worker = graphics_helper.start_worker({"workspace": str(ws), "prompt": prompt, "instructions": instructions,
                                           "resume": resume, "environment": spec.environment}, job.file)
    started, spent = time.monotonic(), job.record["run_seconds"]

    def stop() -> bool:
        if not job.stop_reason and spent + time.monotonic() - started > LIMIT_S:
            job.stop_reason = TOO_LONG
        return bool(job.stop_reason)

    message = worker.wait(job.status, stop)
    job.update(run_seconds=round(spent + time.monotonic() - started, 1))
    left = graphics_helper.end_processes(job.file, ws)
    if message is None:
        return _end(job, "stopped", job.stop_reason)
    if message.get("session_id"):
        job.session = message["session_id"]
        _session(ctx.project, job.record["chat_id"], session_id=job.session, last_base=base.commit, cleared=False)
    denials = message.get("denials") or []
    if message["type"] == "choice":
        options, refused = graphics_helper.choice_options(ctx.project, ws, message)
        with job.lock:
            if job.stop_reason:
                return _end(job, "stopped", job.stop_reason)
            return job.update(state="waiting_choice", status=[*job.record["status"], *refused][-STATUS_LINES:],
                              choice={"id": uuid.uuid4().hex, "question": message["question"], "options": options})
    if message["type"] == "error":
        result = graphics_helper.compose_result(message["message"], changed=[], keys_added={}, denials=denials,
                                                generated_changed=[], checks={}, left_running=left, logs_changed=False)
        return _end(job, "failed", message["message"], result=result)
    write_set = spec.write_set(job.record["slug"], base.sections)
    changes = graphics_workspace.change_set(ws, base.commit, spec, write_set, base.generated)
    if not changes.entries and not changes.refused:
        outcome, checks = graphics_apply.Outcome("no_change", NO_CHANGE), {}
    else:
        checks = {} if changes.refused else graphics_helper.run_checks(spec, ws, stop=lambda: bool(job.stop_reason))
        with job.lock:
            if job.stop_reason:
                return _end(job, "stopped", job.stop_reason)
            job.update(state="applying")
        outcome = graphics_apply.apply(_read(job.file, {}), ctx, ws, changes,
                                       on_wait=lambda: job.update(state="waiting_render"),
                                       on_acquired=lambda: job.update(state="applying"),
                                       stop=lambda: bool(job.stop_reason))
    scenes = [path for path in outcome.landed if write_set.kind(path) == "scene"]
    changed = sorted({id for id, facts in base.facts.scenes.items() if facts.file in scenes} | (
        {scene_id} if scenes else set()))
    result = graphics_helper.compose_result(
        message["text"], changed=changed, keys_added=outcome.keys_added, denials=denials,
        generated_changed=changes.generated_changed, checks=checks, left_running=left,
        logs_changed=bool(outcome.log_numbers), dropped=outcome.dropped)
    _end(job, outcome.state, outcome.reason, result=result, landed=outcome.landed, conflicts=outcome.conflicts,
         changed_scenes=changed)


def _end(job: Job, state: str, reason: str | None, **fields) -> None:
    from . import chat
    with job.lock:
        if job.record["state"] in FINAL:
            return
        job.update(state=state, reason=reason, choice=None, **fields)
    if job.reservation is not None:
        job.reservation.release()
    project = str(job.ctx.project)
    with _lock:
        _jobs.pop(job.id, None)
        if state == "applied":
            _applied[project] = _applied.get(project, 0) + 1
        drained = 0 if pending(project) else _applied.pop(project, 0)
    result = job.record["result"] or {}
    text = "\n\n".join(filter(None, [None if state == "applied" or state == "failed" and result else reason,
                                       result.get("text")]))
    message = {"id": uuid.uuid4().hex, "role": "assistant", "at": _now(), "reply_to": job.record["question_id"],
               "status": "done", "parts": [{"text": text or state}],
               "graphics_job": {"job_id": job.id, "state": state, "scene_id": job.record["scene_id"]}}
    if saved := chat.add_graphics_message(job.ctx.project, job.record["chat_id"], message):
        job.ctx.notify("chat.graphics", {"chat_id": job.record["chat_id"], "message": saved})
    job.ctx.refresh()
    if drained:
        job.ctx.notify("graphics.drained", {"project": project, "applied": drained, "folder": str(job.ctx.adapter.folder)})
    _advance(job.record["checkout_id"])


def stop(project, job_id: str, reason: str = STOPPED) -> dict:
    with _lock:
        job = _jobs.get(job_id)
    if job is None:
        return _record(project, job_id)
    with job.lock:
        if job.record["state"] == "applying":
            return dict(job.record)
        job.stop_reason = job.stop_reason or (NOT_STARTED if job.record["state"] == "queued" else reason)
        if job.record["state"] in ("waiting_choice", "queued"):
            _end(job, "stopped", job.stop_reason)
        return dict(job.record)


def _record(project, job_id) -> dict:
    record = next((record for record in records(project) if record.get("job_id") == job_id), None)
    if record is None:
        raise Refused(f"Unknown graphics job {job_id}.")
    return record


def choose(job_id: str, choice_id: str, option) -> dict:
    with _lock:
        job = _jobs.get(job_id)
    if job is None:
        raise Refused("This choice is no longer open.")
    with job.lock:
        choice = job.record["state"] == "waiting_choice" and job.record["choice"]
        if not choice or choice["id"] != choice_id:
            raise Refused("This choice is no longer open.")
        options = choice["options"]
        if type(option) is not int or not 1 <= option <= len(options):
            raise Refused(f"option is a number from 1 to {len(options)}.")
        if not claim(job.ctx.adapter.repo, "job"):
            raise Refused(busy(job.ctx.adapter.repo))
        job.update(state="running", choice=None)
    prompt = f"The creator chose option {option}: {options[option - 1]['label']}."
    _start(job, lambda: _helper(job, prompt, job.session))
    return dict(job.record)


def undo(ctx: JobContext, chat_id: str | None, job_id: str | None = None) -> dict:
    if job_id is None:
        applied = [record for record in records(ctx.project, chat_id) if record.get("state") == "applied"]
        if not applied:
            raise Refused(NO_APPLIED)
        record = applied[-1]
    else:
        record = _record(ctx.project, job_id)
    adapter = ctx.adapter
    if not claim(adapter.repo, "undo"):
        raise Refused(busy(adapter.repo))
    try:
        waiting = next((job.id for job in _live(state="waiting_choice", slug=record.get("slug"))
                        if job.ctx.adapter.repo == adapter.repo), None)
        outcome = graphics_apply.undo(record["job_id"], adapter, waiting=waiting)
    finally:
        release(adapter.repo)
    if outcome.state == "undone":
        record["state"] = "undone"
    record["undo"] = {"state": outcome.state, "message": outcome.reason}
    _write(ctx.project, record)
    ctx.notify("graphics.job", {"chat_id": record["chat_id"], "job": record})
    ctx.refresh()
    return record


def _hold_queued(**match) -> list[Job]:
    with _lock:
        jobs = _live(**match)
        for job in jobs:
            if job.record["state"] == "queued":
                job.stop_reason = job.stop_reason or NOT_STARTED
    return jobs


def clear_chat(project, chat_id: str) -> None:
    for job in _hold_queued(chat_id=chat_id):
        stop(project, job.id, CLEARED)
    if chat_id in sessions(project):
        _session(project, chat_id, cleared=True)


def shutdown(reason: str = CLOSED, wait_s: float = 0) -> None:
    with _lock:
        _applied.clear()
    jobs = _hold_queued()
    for job in jobs:
        stop(job.ctx.project, job.id, reason)
    deadline = time.monotonic() + wait_s
    for job in jobs:
        if job.thread is not None:
            job.thread.join(max(0, deadline - time.monotonic()))


def on_project_open(project, open_adapter) -> None:
    left = [record for record in records(project) if isinstance(record.get("job_id"), str)
            and record["job_id"] not in _jobs and record.get("state") in (*ACTIVE, "applying", "queued")]
    adapter = None
    for record in left:
        if record["state"] != "applying":
            record.update(state="stopped", reason=NOT_STARTED if record["state"] == "queued" else CLOSED, choice=None)
            _write(project, record)
            continue
        adapter = adapter or open_adapter()
        if adapter is None or not claim(adapter.repo, "job"):
            continue
        try:
            refused = _reconcile(adapter, record["job_id"])
            done = Transaction.load(adapter.repo, "apply", record["job_id"])
        finally:
            release(adapter.repo)
        if refused or done is not None and done.state not in ("finished", "rolled_back"):
            continue
        applied = done is not None and done.state == "finished"
        record.update(state="applied" if applied else "not_applied", landed=done.journal["landed"] if done else [],
                      reason=None if applied else "The fix was interrupted and rolled back.")
        _write(project, record)


def discard_unfinished(adapter, confirm, expected) -> str | None:
    if not claim(adapter.repo, "job"):
        raise Refused(busy(adapter.repo))
    try:
        with adapter.lock("job", "discard"):
            return discard(adapter.repo, confirm, expected)
    finally:
        release(adapter.repo)


def context(server) -> JobContext:
    session = server._need_session()

    def write_brief(dest):
        with server._state_lock:
            if server._session is not session:
                raise Refused(CLOSED)
            return server._write_brief(dest)

    return JobContext(Path(session.project), server._graphics_adapter(), write_brief, server._notify,
                      server._graphics_state.request)


def _chain(messages: list[dict], since: str | None) -> tuple[list[dict], list[dict]]:
    first = len(messages) - 1
    while (first >= 2 and messages[first - 1]["role"] == "assistant" and messages[first - 1].get("ask")
           and messages[first - 2]["role"] == "user"):
        first -= 2
    earlier = [message for message in messages[:first] if message["role"] == "user"
               and (since is None or message["at"] > since)]
    return messages[first::2], earlier[-CONTEXT_MESSAGES:]


def start(server, turn, scene_id: str) -> str:
    from .chat import _title
    ctx = context(server)
    messages = [*turn.messages, turn.question]
    request, earlier = _chain(messages, sessions(ctx.project).get(turn.chat_id, {}).get("last_job_at"))
    try:
        record = begin(ctx, turn.chat_id, scene_id, _title(messages), turn.question["id"], request, earlier)
    except Refused as refused:
        raise ValueError(str(refused)) from None
    _session(ctx.project, turn.chat_id, last_job_at=turn.question["at"])
    ids = [job.id for job in _live(checkout_id=record["checkout_id"])]
    ahead = ids.index(record["job_id"]) if record["state"] == "queued" and record["job_id"] in ids else 0
    where = (f"for {scene_id} waits for the {ahead} graphics {'fix' if ahead == 1 else 'fixes'} before it and starts "
             f"when they end") if ahead else f"started for {scene_id}"
    return (f"Graphics job {record['job_id']} {where}. The user sees its row with Stop, and its result arrives as a "
            f"later message. Tell the user in one short sentence.")


def undo_from_chat(server, chat_id: str, job_id: str | None) -> str:
    try:
        record = undo(context(server), chat_id, job_id)
    except Refused as refused:
        raise ValueError(str(refused)) from None
    words = f"Undid graphics job {record['job_id']}." if record["state"] == "undone" else \
        f"Graphics job {record['job_id']} was not undone."
    return " ".join(filter(None, [words, record["undo"]["message"]]))
