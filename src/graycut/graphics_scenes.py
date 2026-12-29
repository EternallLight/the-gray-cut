from __future__ import annotations

import hashlib
import json
import re
import shutil
import threading
import uuid
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from . import graphics_jobs
from .broll_sections import parse_sections
from .graphics_adapter import Refused, take_lock
from .script_norm import normalize_script
from .sequences import MAIN
from .store import atomic_write
from .visual_brief import LAYOUTS, UNDER, scene_names

FILE = "graphics-chat-scenes.json"
ADDED = "Added from the chat."
DELETED = "Deleted from the chat."
VERDICTS = ("motion_graphics", "talking_head")
FPS = 60
REFIT = "The voiceover of these scenes changed. Refit their beats and sound cues; keep the design: "
AT_OR_SPAN = "Give either at or span."
NOT_SPOKEN = "No sentence is spoken at or after that time."
NOT_IN_CUT = "That sentence is not in the cut."
SPLIT = "That sentence is in the cut in more than one piece. Pick another sentence."
SCREENCAST = ("That sentence is a screencast passage. A graphic there must be an overlay with under: screencast, "
              "so the screencast stays visible.")
UNDER_ONLY = "under works only with mode overlay."
NO_CUT = "Build the cut first. Graphics are added to the recorded cut."
NO_PLAN = "The graphics plan is missing or out of date. Plan coverage again first."
CHANGED = "The graphics plan changed while this was checked. Ask again."
LAST = ("This is the last graphics scene of the video. Remove its clip from the timeline instead; "
        "the chat cannot delete the last scene.")
HAND = ("{verb} this scene shortens {name} from {before:.1f} s to {after:.1f} s, and its clip on the timeline was "
        "edited by hand. The next Generate would cut that clip or drop it. Ask the user; call again with confirm true "
        "only after they agree. Nothing was {done}.")
DRAFT = "every scene goes back to Draft and Render All renders all of them again."

_lock = threading.Lock()


def _path(project) -> Path:
    return Path(project) / FILE


def _sha(script: bytes) -> str:
    return hashlib.sha256(script).hexdigest()


def _passage(p) -> bool:
    return (isinstance(p, dict) and type(p.get("span_id")) is int and p.get("verdict") in VERDICTS
            and isinstance(p.get("reason"), str) and isinstance(p.get("idea", ""), str)
            and p.get("mode", "full") in tuple(LAYOUTS) and p.get("under") in (None, *UNDER))


def _readable(data) -> bool:
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("passages"), list):
        return False
    refit, passages = data.get("refit", []), data["passages"]
    return (isinstance(refit, list) and all(isinstance(name, str) for name in refit)
            and all(_passage(p) for p in passages) and len({p["span_id"] for p in passages}) == len(passages))


def _spans_of(script: bytes) -> set[int]:
    md = script.decode("utf-8")
    return {span for section in parse_sections(md, normalize_script(md)[0]) for span in section.span_ids}


def load(project, script: bytes) -> dict | None:
    path = _path(project)
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        data = None
    if _readable(data) and data.get("script_sha256") == _sha(script) and _spans_of(script) >= {
            p["span_id"] for p in data["passages"]}:
        return {**data, "refit": data.get("refit", [])}
    path.unlink(missing_ok=True)
    return None


def save(project, script: bytes, passages: list[dict], refit: list[str]) -> None:
    if not passages and not refit:
        return clear(project)
    atomic_write(_path(project), {"version": 1, "script_sha256": _sha(script),
                                  "passages": sorted(passages, key=lambda p: p["span_id"]), "refit": refit})


def clear(project) -> None:
    _path(project).unlink(missing_ok=True)


def overlay(plan: dict, passages: list[dict]) -> dict:
    chat = {p["span_id"]: p for p in passages}
    kept = [p for p in plan.get("passages", []) if not (isinstance(p, dict) and p.get("span_id") in chat)]
    return {**plan, "passages": kept + sorted(chat.values(), key=lambda p: p["span_id"])}


def apply(project, plan: dict | None, script: bytes, sequence: str, chat: list[dict] | None = None):
    if sequence != MAIN or plan is None:
        return plan, []
    refit = []
    if chat is None:
        data = load(project, script)
        chat, refit = (data["passages"], data["refit"]) if data else ([], [])
    return (overlay(plan, chat) if chat else plan), refit


def refit_done(project, script: bytes, names: list[str]) -> list[str]:
    data = load(project, script)
    if data is None:
        return []
    left = [name for name in data["refit"] if name not in names]
    save(project, script, data["passages"], left)
    return left


@dataclass(frozen=True)
class Outcome:
    text: str
    card: dict


def place(words: list[dict], at=None, span=None) -> int:
    if (at is None) == (span is None):
        raise ValueError(AT_OR_SPAN)
    spoken = [word for word in words if word.get("span_id") is not None]
    if span is not None:
        if span not in {word["span_id"] for word in spoken}:
            raise ValueError(NOT_IN_CUT)
        return span
    found = next((word["span_id"] for word in spoken if word["end_ms"] >= at * 1000), None)
    if found is None:
        raise ValueError(NOT_SPOKEN)
    return found


def add_passages(plan: dict, chat: list[dict], span: int, idea: str, mode: str, under: str | None) -> list[dict]:
    if under and mode != "overlay":
        raise ValueError(UNDER_ONLY)
    base = next((p for p in plan["passages"] if isinstance(p, dict) and p.get("span_id") == span), {})
    if base.get("verdict") == "screencast" and not (mode == "overlay" and under == "screencast"):
        raise ValueError(SCREENCAST)
    return [p for p in chat if p["span_id"] != span] + [
        {"span_id": span, "verdict": "motion_graphics", "reason": ADDED, "idea": idea, "mode": mode,
         **({"under": under} if under else {})}]


def delete_passages(plan: dict, chat: list[dict], span: int) -> list[dict]:
    hidden = {"span_id": span, "verdict": "talking_head", "reason": DELETED}
    if any(p["span_id"] == span and p["verdict"] == "motion_graphics" for p in chat):
        base = next((p for p in plan["passages"] if isinstance(p, dict) and p.get("span_id") == span), {})
        head = base.get("scene_span_id", span)
        planned = base.get("verdict") == "motion_graphics" and (head == span or {**hidden, "span_id": head} in chat)
        return [p for p in chat if p["span_id"] != span] + ([hidden] if planned else [])
    added = {p["span_id"] for p in chat if p["verdict"] == "motion_graphics"}
    spans = {span} | {p["span_id"] for p in plan["passages"]
                      if isinstance(p, dict) and p.get("scene_span_id") == span and p["span_id"] not in added}
    return [p for p in chat if p["span_id"] not in spans] + [
        {"span_id": s, "verdict": "talking_head", "reason": DELETED} for s in sorted(spans)]


def _seconds(clock: str) -> float:
    minutes, seconds = clock.split(":")
    return int(minutes) * 60 + float(seconds)


def lengths(timing: dict) -> dict[str, int]:
    return {f"{section}__{row['id']}": round(_seconds(row["out"]) * FPS) - round(_seconds(row["in"]) * FPS)
            for section, rows in timing.items() for row in rows}


def neighbours(before: dict[str, int], after: dict[str, int], skip: str) -> list[tuple[str, int, int]]:
    return [(name, before[name], frames) for name, frames in after.items()
            if name != skip and name in before and before[name] != frames]


def _clock(seconds: float) -> str:
    return f"{int(seconds // 60)}:{seconds % 60:04.1f}"


def _slash(name: str) -> str:
    return name.replace("__", "/", 1)


def _key(scene: dict) -> str:
    return f"{scene['section']}__{scene['id']}"


def _busy(server):
    from .server import RpcError
    try:
        adapter = server._graphics_adapter()
    except RpcError as exc:
        raise Refused(exc.message) from exc
    if reason := graphics_jobs.live():
        raise Refused(reason)
    take_lock(adapter.lock_file, hold=False)
    return adapter


def _inputs(server):
    from .server import RpcError
    with server._state_lock:
        try:
            inputs = server._brief_inputs()
        except RpcError as exc:
            raise Refused(exc.message) from exc
        if inputs.words is None:
            raise Refused(NO_CUT)
        if inputs.plan is None:
            raise Refused(NO_PLAN)
        data = load(inputs.project, inputs.script)
        return inputs, (data["passages"] if data else []), (data["refit"] if data else [])


@contextmanager
def _trial(project):
    folder = Path(project) / "cache/graphics/chat-scenes-trial" / uuid.uuid4().hex
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        with suppress(OSError):
            folder.parent.rmdir()


def _brief(server, dest: Path, chat: list[dict], prefix: str = ""):
    from .server import RpcError
    with server._state_lock:
        try:
            reply = server._write_brief(dest, chat=chat)
        except RpcError as exc:
            raise Refused(prefix + exc.message) from exc
    return json.loads(Path(reply["json_path"]).read_text()), reply


def _timed(adapter, data: dict, reply: dict) -> dict[str, int]:
    return lengths(adapter.timed(Path(reply["json_path"]))) if data["scenes"] else {}


def _changes(server, adapter, before, after, skip: str, verb: str, done: str, confirm) -> list[tuple[str, int, int]]:
    changed = neighbours(_timed(adapter, *before), _timed(adapter, *after), skip)
    with server._state_lock:
        hand = server._hand_edited_scenes()
    shorter = [change for change in changed if change[2] < change[1] and change[0] in hand]
    if shorter and confirm is not True:
        name, frames_before, frames_after = shorter[0]
        raise Refused(HAND.format(verb=verb, name=name, before=frames_before / FPS, after=frames_after / FPS, done=done))
    return changed


def _commit(server, inputs, current: list[dict], candidate: list[dict], drop: str | None,
            changed) -> None:
    with server._state_lock:
        fresh, passages, saved = _inputs(server)
        if fresh != inputs or passages != current:
            raise Refused(CHANGED)
        names = [name for name in saved if name != drop]
        names += [_slash(name) for name, *_ in changed if _slash(name) not in names]
        save(inputs.project, inputs.script, candidate, names)
    server._graphics_state.request()


def _neighbour_text(changed) -> str:
    if not changed:
        return ""
    parts = [f"{name} {'shorter' if after < before else 'longer'} ({before / FPS:.1f} s → {after / FPS:.1f} s)"
             for name, before, after in changed]
    return " These scenes change length and are refitted in that build: " + ", ".join(parts) + "."


def _refitted(changed) -> list[str]:
    return [f"Refitted: {', '.join(name for name, *_ in changed)}"] if changed else []


def add(server, at, span, idea: str, mode: str, under: str | None, confirm) -> Outcome:
    with _lock:
        adapter = _busy(server)
        inputs, current, _ = _inputs(server)
        try:
            span = place(inputs.words, at, span)
            candidate = add_passages(inputs.plan, current, span, idea, mode, under)
        except ValueError as exc:
            raise Refused(str(exc)) from exc
        md = inputs.script.decode("utf-8")
        name = scene_names(parse_sections(md, normalize_script(md)[0]))[0][span]
        with _trial(inputs.project) as folder:
            before = _brief(server, folder / "before", current)
            after = _brief(server, folder / "after", candidate, "The brief cannot hold this scene: ")
            if taken := next((s for s in before[0]["scenes"] if s["span"] == span), None):
                raise Refused(f"That sentence already has the graphics scene {_key(taken)}.")
            if name in after[0]["split"]:
                raise Refused(SPLIT)
            new = next((s for s in after[0]["scenes"] if s["span"] == span), None)
            if new is None or name in after[0]["not_found"]:
                raise Refused(NOT_IN_CUT)
            if "warning" in after[1]:
                raise Refused(after[1]["warning"] + " Nothing was added.")
            changed = _changes(server, adapter, before, after, _key(new), "Adding", "added", confirm)
        _commit(server, inputs, current, candidate, None, changed)
    spoken = after[0]["words"]
    start, end = _clock(spoken[new["at"][0]][0]), _clock(spoken[new["at"][1]][1])
    section = ("" if any(s["section"] == new["section"] for s in before[0]["scenes"]) else
               f" It is the first scene of section “{new['section_title']}”, so {DRAFT}")
    text = (f"Added scene {_key(new)} ({new['section_title']}) at {start}–{end} for the sentence “{new['sentence']}”. "
            "It is built, drafted and placed when Generate runs; Generate starts when this answer ends and takes minutes."
            + _neighbour_text(changed) + section
            + " To take it back, delete the scene. Tell the user in one or two short sentences.")
    return Outcome(text, {"summary": f"Scene added: {_key(new)}", "details": [
        f"{start}–{end} · built when Generate runs", *_refitted(changed), "To take it back, ask to delete it."]})


def _number(server, scene_id: str) -> str:
    listing = server._graphics_list(server._linked_folder()) or {}
    file = next((s.get("file") for s in listing.get("scenes", []) if s.get("id") == scene_id), None)
    found = re.match(r"(\d+)__", Path(file).name) if isinstance(file, str) else None
    return found.group(1) + " " if found else ""


def delete(server, scene_id: str, confirm) -> Outcome:
    with _lock:
        adapter = _busy(server)
        inputs, current, _ = _inputs(server)
        with _trial(inputs.project) as folder:
            before = _brief(server, folder / "before", current)
            scenes = {_key(s): s for s in before[0]["scenes"]}
            if scene_id not in scenes:
                raise Refused(f"Unknown scene {scene_id}. Scene ids: {', '.join(list(scenes)[:40])}.")
            if len(scenes) == 1:
                raise Refused(LAST)
            target = scenes[scene_id]
            candidate = delete_passages(inputs.plan, current, target["span"])
            after = _brief(server, folder / "after", candidate)
            changed = _changes(server, adapter, before, after, scene_id, "Deleting", "deleted", confirm)
        _commit(server, inputs, current, candidate, _slash(scene_id), changed)
        number = _number(server, scene_id)
    left = len(after[0]["scenes"])
    section = ("" if any(s["section"] == target["section"] for s in after[0]["scenes"]) else
               f" Section “{target['section_title']}” has no scene left, so {DRAFT}")
    text = (f"Deleted scene {scene_id}. Generate starts when this answer ends; it removes the scene's file and its clips "
            f"from the timeline, hand-edited ones included. {left} scenes are left."
            + _neighbour_text(changed) + section
            + " There is no exact Undo: adding a scene at the same sentence builds it again from scratch. "
            "Tell the user in one or two short sentences.")
    return Outcome(text, {"summary": f"Scene deleted: {number}{scene_id}", "details": [
        f"Leaves the Graphics track when Generate runs · {left} scenes left", *_refitted(changed),
        "No Undo: ask to add it again; it is built from scratch."]})
