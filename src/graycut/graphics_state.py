from __future__ import annotations

import json
import shutil
import tempfile
import threading
import traceback
import uuid
from dataclasses import asdict
from pathlib import Path

from .graphics_adapter import Busy, Problem, Refused, SceneList, inactive, take_lock
from .graphics_records import job_dir, reconcile, records_dir, unfinished
from .graphics_run import Failed, Run, Steps
from .sequences import MAIN

OLD_PLAN = "This video uses the old plan format"
FIRST_ONLY = "Motion graphics belong to the first sequence."
KEEP_BRIEFS = 2
MEDIA_LABELS = {"fresh": "Rendered", "stale": "Changed", "none": "Missing", "draft": "Draft"}


class Refresher:
    def __init__(self, server):
        self.server, self.lock = server, threading.Lock()
        self.running = self.again = False
        self.ticket = 0

    def request(self) -> int:
        with self.lock:
            self.ticket += 1
            ticket = self.ticket
            if self.running:
                self.again = True
                return ticket
            self.running = True
        threading.Thread(target=self._loop, daemon=True).start()
        return ticket

    def _loop(self) -> None:
        while True:
            with self.lock:
                ticket = self.ticket
            try:
                refresh(self.server, ticket)
            except Exception:
                traceback.print_exc()
                self._failed(ticket)
            with self.lock:
                if not self.again:
                    self.running = False
                    return
                self.again = False

    def _failed(self, ticket: int) -> None:
        try:
            linked = self.server._linked_folder()
            self.server._notify("graphics.state", {"state": self.server._graphics_list(linked), "linked": linked,
                                                   "skipped": "The graphics list could not be refreshed.", "ticket": ticket})
        except Exception:
            traceback.print_exc()


def label(scene: dict) -> str:
    if scene["blocked"]:
        return "Blocked"
    if scene["source"] == "missing":
        return "Not built" if scene["media"] == "none" else "Source missing"
    return MEDIA_LABELS[scene["media"]]


def refresh(server, ticket: int = 0) -> dict:
    from .server import RpcError
    session = server._need_session()
    linked = server._linked_folder()
    cached = server._graphics_list(linked)
    reply = {"state": cached, "linked": linked}
    try:
        adapter = server._open_adapter(linked)
    except RpcError as error:
        adapter, reply["state"] = None, _only(None, None, Problem("link", error.message, True))
    if skipped := server._timeline_job or (server._sequence() != MAIN and FIRST_ONLY) or (adapter and _busy(adapter)):
        reply = {"state": cached, "skipped": skipped, "linked": linked}
    elif adapter:
        reply["state"] = {**_list(server, adapter), **adapter.looks()}
    if adapter and not skipped and (found := unfinished(adapter.repo, adapter.check().slug, adapter.workspace_spec().write_set)):
        reply["state"]["problems"].append({"kind": "unfinished", "message": found[1], "blocking": True, "id": found[0]})
    if server._linked_folder() != linked:
        server._graphics_state.request()
        return reply
    session.graphics_state, session.graphics_linked = reply["state"], linked
    if server._session is session:
        server._notify("graphics.state", {**reply, "ticket": ticket})
    return reply


def _busy(adapter) -> str | None:
    try:
        take_lock(adapter.lock_file, hold=False)
    except Busy as busy:
        return None if busy.holder["kind"] == "render" else str(busy)
    return None


def _only(slug, active, problem: Problem) -> dict:
    return {**asdict(SceneList(slug, active, [problem], [])), "jobs": {}}


def _list(server, adapter) -> dict:
    from .server import RpcError
    slug, active = adapter.folder.name, adapter.check().slug
    if problem := inactive(adapter):
        return _only(slug, active, problem)
    if (adapter.folder / "visual-plan.md").is_file():
        return _only(slug, active, Problem("old-plan-format", OLD_PLAN, True))
    project = Path(server._session.project)
    briefs = project / "graphics" / "state"
    try:
        with server._state_lock:
            brief = Path(server._write_brief(briefs / uuid.uuid4().hex)["json_path"])
            briefed = {f"{scene['section']}__{scene['id']}": scene for scene in json.loads(brief.read_text())["scenes"]}
    except RpcError as error:
        return _only(slug, active, Problem("brief", error.message, True))
    for old in sorted(briefs.iterdir(), key=lambda path: path.stat().st_mtime_ns)[:-KEEP_BRIEFS]:
        shutil.rmtree(old, ignore_errors=True)
    state = asdict(adapter.scenes(brief, project / "cache"))
    state["published"] = str(adapter.published)
    for scene in state["scenes"]:
        scene["label"] = label(scene)
        if found := briefed.get(scene["id"]):
            scene.update({key: found.get(key) for key in ("section_title", "sentence", "idea", "mode", "under", "span")})
    changed = {scene["id"] for scene in state["scenes"] if scene["label"] == "Changed"}
    state["jobs"] = {scene: job for scene, job in _applied(adapter.repo, slug).items() if scene in changed}
    return state


def _applied(repo, slug: str) -> dict[str, str]:
    jobs = {}
    for entry in _read(records_dir(repo) / "index.json", {}).get("applied", []):
        job = _read(job_dir(repo, entry["job_id"]) / "job.json", {})
        if entry["slug"] == slug and job.get("scene_id"):
            jobs[job["scene_id"]] = entry["job_id"]
    return jobs


def _read(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


class _Lines:
    def __init__(self, notify):
        self.notify = notify

    def write(self, text: str) -> None:
        for line in text.splitlines():
            self.notify("graphics.progress", {"operation": "migration", "line": line})

    def flush(self) -> None:
        pass


def migrate(adapter, lock, brief: Path, notify, after, run: Run) -> None:
    try:
        found = reconcile(adapter.repo, adapter.check().slug, adapter.workspace_spec().write_set, locked=True)
        if found.refused:
            raise Refused(found.refused)
        with tempfile.TemporaryDirectory(prefix="graycut-migration-") as tmp:
            steps = Steps(run, _Lines(notify), tmp, emit=lambda *args, **fields: None)
            adapter.migrate(brief, steps)
        result = {"ok": True, "message": next(reversed(steps.tail), "The graphics records were updated.")}
    except Refused as error:
        result = {"ok": False, "message": str(error)}
    except Failed as error:
        result = {"ok": False, "message": " ".join([error.message, *error.detail[-1:]])}
    except Exception as error:
        result = {"ok": False, "message": f"The graphics records update stopped: {error}"}
    finally:
        lock.release()
    notify("graphics.operation", {"operation": "migration", **result})
    after()
