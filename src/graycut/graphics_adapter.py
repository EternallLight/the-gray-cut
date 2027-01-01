from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import subprocess
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal, Protocol

from .store import atomic_write

VERIFIER_FILE = "verify-studio.json"


class Refused(Exception):
    pass


BUSY = {
    "render": "Another graphics render is already running for this Remotion project.",
    "job": "A graphics fix is being applied. The render waits for it.",
    "undo": "A graphics Undo is running.",
    "migration": "The graphics records are being updated.",
    "build": "Scenes are being built for this video. Try again when Generate has finished.",
}


class Busy(Refused):
    def __init__(self, holder: dict):
        super().__init__(BUSY.get(holder["kind"], BUSY["render"]))
        self.holder = holder


@dataclass(frozen=True)
class Active:
    state: Literal["this", "other", "none"]
    slug: str | None


@dataclass(frozen=True)
class RenderRequest:
    srt: Path
    plan: Path | None
    force: bool
    only: str | None = None
    placed: tuple[str, ...] = ()
    draft: bool = False


@dataclass(frozen=True)
class Problem:
    kind: str
    message: str
    blocking: bool


@dataclass(frozen=True)
class Scene:
    id: str
    section: str
    name: str
    start_s: float
    end_s: float
    source: Literal["present", "missing"]
    media: Literal["none", "fresh", "stale", "draft"]
    blocked: str | None
    file: str | None
    overlay: bool
    hint: bool
    uses_webgl: bool
    preview: str


@dataclass(frozen=True)
class SceneList:
    slug: str
    active: str | None
    problems: list[Problem]
    scenes: list[Scene]


@dataclass(frozen=True)
class SceneFacts:
    file: str
    hint: bool
    overlay: bool
    resolves: bool


@dataclass(frozen=True)
class TreeFacts:
    slug: str | None
    scenes: dict[str, SceneFacts]


@dataclass(frozen=True)
class WriteSet:
    folders: list[str]
    add_only: list[str]
    merge: dict[str, str]

    def kind(self, rel: str) -> str | None:
        parts = rel.split("/")
        if rel.startswith("/") or {"", ".", ".."} & set(parts):
            return None
        if rel in self.merge:
            return "merge"
        for kind, roots in (("scene", self.folders), ("add_only", self.add_only)):
            if any(rel.startswith(root.rstrip("/") + "/") for root in roots):
                return kind
        return None

    def contains(self, rel: str) -> bool:
        return self.kind(rel) is not None


@dataclass(frozen=True)
class WorkspaceSpec:
    write_set: Callable[[str, list[str]], WriteSet]
    merge_files: dict[str, str]
    catalog_lock: Path
    timing_command: Callable[[Path, str, Path], list[str]]
    mirror: dict[str, tuple[str, ...] | None]
    leave_out: list[str]
    links: list[str]
    generated: list[str]
    by_content: list[str]
    instructions: Callable[[str, str, list[str], Path, int], str]
    checks: Callable[[Path], dict[str, tuple[list[str], Path]]]
    environment: dict[str, str]


@dataclass(frozen=True)
class WorkList:
    lines: list[str]
    stop: str | None


@dataclass(frozen=True)
class PreviewSpec:
    command: Callable[[int], list[str]]
    cwd: Path
    hosts: list[str]
    missing: str | None


class GraphicsAdapter(Protocol):
    name: str
    folder: Path
    repo: Path
    published: Path
    lock_file: Path

    def check(self) -> Active: ...

    def looks(self) -> dict: ...

    def pick_look(self, name: str) -> None: ...

    def prepare_render(self, uses_brief: bool) -> None: ...

    def render(self, request: RenderRequest, staging: Path, steps) -> None: ...

    def scenes(self, brief: Path, cache: Path) -> SceneList: ...

    def tree_facts(self, root: Path, overrides: dict[str, bytes | None] | None = None) -> TreeFacts: ...

    def validate(self, base: TreeFacts, now: TreeFacts, target: str) -> list[str]: ...

    def workspace_spec(self) -> WorkspaceSpec: ...

    def lock(self, kind: str, run: str) -> CheckoutLock: ...

    def preview_spec(self) -> PreviewSpec: ...

    def freeze(self, record: Path) -> None: ...

    def after_publish(self, record: Path) -> str: ...

    def migrate(self, brief: Path, steps) -> None: ...

    def timed(self, brief: Path) -> dict: ...

    def unbuilt(self, brief: Path) -> list[str]: ...

    def work_list(self) -> WorkList: ...

    def build_rules(self, scratch: Path, port: int, paragraphs: list[str]) -> str: ...


def planned(brief: Path) -> list[str]:
    return list(dict.fromkeys(f"{scene['section']}__{scene['id']}"
                              for scene in json.loads(Path(brief).read_text(encoding="utf-8"))["scenes"]))


def inactive(adapter: GraphicsAdapter) -> Problem | None:
    active = adapter.check()
    if active.state == "none":
        return Problem("no-video", f"The {adapter.name} project has no current video.", True)
    if active.state == "other":
        return Problem("other-video", f"The {adapter.name} project is set up for “{active.slug}”, "
                                      f"but this project is linked to “{adapter.folder.name}”.", True)
    return None


def open_adapter(video_folder) -> GraphicsAdapter:
    if not video_folder:
        raise Refused("This project is not linked to a video folder.")
    folder = Path(video_folder).resolve()
    if not folder.is_dir():
        raise Refused(f"The video folder {folder} was not found.")
    return load_adapter(folder)


def load_adapter(video_folder: Path) -> GraphicsAdapter:
    if path := os.environ.get("GRAYCUT_GRAPHICS_ADAPTER"):
        spec = importlib.util.spec_from_file_location("graycut_graphics_adapter", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.Adapter(video_folder)
    from .graphics_render import RemotionAdapter
    return RemotionAdapter(video_folder)


def started_at(pid: int) -> str:
    try:
        return subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                              env={**os.environ, "TZ": "UTC", "LC_ALL": "C"}).stdout.strip()
    except OSError:
        return ""


def read_holder(lock_file: Path) -> dict:
    try:
        found = json.loads(lock_file.with_suffix(".holder").read_text())
    except (OSError, ValueError):
        found = None
    if not isinstance(found, dict) or not isinstance(found.get("kind"), str) or not found["kind"]:
        return {"kind": "render", "run": None}
    if type(pid := found.get("pid")) is int and (not found.get("started") or started_at(pid) != found["started"]):
        return {"kind": "render", "run": None}
    return found


def take_lock(lock_file: Path, hold: bool, run: str | None = None, kind: str = "render") -> None:
    if hold:
        lock_file.parent.mkdir(exist_ok=True)
    elif not lock_file.exists():
        return
    fd = os.open(lock_file, os.O_RDWR | os.O_CREAT if hold else os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise Busy(read_holder(lock_file)) from None
    if not hold:
        os.close(fd)
        return
    try:
        set_holder(lock_file, kind, run)
    except BaseException:
        os.close(fd)
        raise


def set_holder(lock_file: Path, kind: str, run: str | None) -> None:
    atomic_write(lock_file.with_suffix(".holder"), {"kind": kind, "run": run})


def release_holder(lock_file: Path) -> None:
    with suppress(OSError):
        lock_file.with_suffix(".holder").unlink(missing_ok=True)


class CheckoutLock:
    def __init__(self, lock_file: Path, kind: str, run: str):
        self.lock_file, self.kind, self.run, self.fd = Path(lock_file), kind, run, None

    def acquire(self) -> CheckoutLock:
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_file, os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise Busy(read_holder(self.lock_file)) from None
        try:
            atomic_write(self.lock_file.with_suffix(".holder"), {"kind": self.kind, "run": self.run,
                                                              "pid": os.getpid(), "started": started_at(os.getpid())})
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd
        return self

    def release(self) -> None:
        release_holder(self.lock_file)
        os.close(self.fd)
        self.fd = None

    __enter__ = acquire

    def __exit__(self, *exc) -> None:
        self.release()


def wait_for(lock: CheckoutLock, poll: float = 0.5, stop=lambda: False) -> bool:
    while True:
        try:
            lock.acquire()
            return True
        except Busy:
            if stop():
                return False
            time.sleep(poll)
