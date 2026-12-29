from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatch
from pathlib import Path
from typing import Callable

from .graphics_adapter import GraphicsAdapter, Refused, TreeFacts, WorkspaceSpec, WriteSet
from .graphics_preview import end_group
from .graphics_records import checkout_id, sha
from .store import atomic_write
from .visual_brief import REFS_DIR

SCRATCH = ".graycut-scratch"
GIT_CONFIG = [f"{key}={value}" for key, value in {
    "core.hooksPath": "/dev/null", "core.fsmonitor": "false", "core.excludesFile": "/dev/null",
    "core.quotePath": "false", "commit.gpgsign": "false", "init.defaultBranch": "main",
    "user.name": "The Gray Cut", "user.email": "graycut@localhost"}.items()]
OPS = {"A": "add", "M": "modify", "T": "modify", "D": "delete"}


class Failed(Exception):
    pass


@dataclass(frozen=True)
class JobContext:
    project: Path
    adapter: GraphicsAdapter
    write_brief: Callable[[Path], dict]
    notify: Callable[[str, dict], None] = lambda method, params: None
    refresh: Callable[[], None] = lambda: None


@dataclass(frozen=True)
class Base:
    commit: str
    facts: TreeFacts
    scenes: list[list[str]]
    sections: list[str]
    unresolved: list[str]
    generated: dict[str, str]
    changed: list[str]


@dataclass(frozen=True)
class Change:
    path: str
    op: str
    mode: str


@dataclass(frozen=True)
class ChangeSet:
    entries: list[Change]
    generated_changed: list[str]
    refused: list[str]


@dataclass
class Reservation:
    path: Path
    fd: int | None

    def release(self) -> None:
        if self.fd is not None:
            _owner(self.path).unlink(missing_ok=True)
            os.close(self.fd)
            self.fd = None


def workspace_path(repo, slug: str) -> Path:
    return Path(os.path.realpath(repo)).parent / ".graycut-workspaces" / f"{checkout_id(repo)}-{slug}"


def in_use(repo) -> bool:
    folder = Path(os.path.realpath(repo)).parent / ".graycut-workspaces"
    for lock in folder.glob(f"{checkout_id(repo)}-*.lock"):
        try:
            fd = os.open(lock, os.O_RDONLY)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        finally:
            os.close(fd)
    return False


def _owner(ws: Path) -> Path:
    return ws.with_name(ws.name + ".owner")


def _flock(ws: Path) -> int | None:
    fd = os.open(ws.with_name(ws.name + ".lock"), os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def reserve(adapter: GraphicsAdapter, slug: str, chat_id: str, job_id: str, project: str, title: str) -> Reservation:
    ws = workspace_path(adapter.repo, slug)
    ws.parent.mkdir(parents=True, exist_ok=True)
    if os.path.realpath(ws.parent) != os.path.abspath(ws.parent):
        raise Refused("The graphics workspaces folder is reached through a link.")
    fd = _flock(ws)
    if fd is None:
        try:
            holder = json.loads(_owner(ws).read_text())["title"]
        except (OSError, ValueError, KeyError, TypeError):
            holder = "unknown"
        raise Refused(f"Another chat's graphics job is using the workspace (chat {holder}).")
    atomic_write(_owner(ws), {"chat_id": chat_id, "job_id": job_id, "project": project, "title": title})
    for other in ws.parent.glob(f"{checkout_id(adapter.repo)}-*"):
        if other != ws and other.is_dir() and not other.is_symlink() and (free := _flock(other)) is not None:
            shutil.rmtree(other)
            os.close(free)
    return Reservation(ws, fd)


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _within(ws: Path, rel: str, last: bool = True) -> Path:
    path, parts = ws, rel.strip("/").split("/")
    for part in parts if last else parts[:-1]:
        path = path / part
        if path.is_symlink():
            path.unlink()
    return ws / rel


def _run(*command: str) -> None:
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode:
        raise Failed(next(iter(done.stderr.strip().splitlines()), f"{command[0]} failed in the graphics workspace."))


def _rsync(src: Path, dest: Path, *options: str) -> None:
    suffix = "/" if src.is_dir() else ""
    _run("/usr/bin/rsync", "-a", *options, f"{src}{suffix}", f"{dest}{suffix}")


def mirror(spec: WorkspaceSpec, repo, ws: Path, slug: str) -> None:
    repo, ws = Path(repo), Path(ws)
    if ws.is_symlink():
        ws.unlink()
    if os.path.realpath(ws) != os.path.abspath(ws):
        raise Failed("The graphics workspace folder is reached through a link.")
    for rel in (*spec.leave_out, SCRATCH):
        _remove(_within(ws, rel))
    (ws / SCRATCH).mkdir(parents=True)
    kept = [*spec.leave_out, *spec.links]
    for entry, only in spec.mirror.items():
        rel = entry.format(slug=slug)
        src, dest = repo / rel, _within(ws, rel)
        if not src.exists():
            _remove(dest)
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir() and only is None and not dest.exists():
            dest.mkdir()
            for child in src.iterdir():
                if rel + child.name not in kept:
                    _run("/bin/cp", "-cRp", str(child), str(dest))
        filters = ([f"--exclude=/{path[len(rel):]}" for path in kept if path.startswith(rel)] if only is None else
                   ["--prune-empty-dirs", "--include=*/", *(f"--include={pattern}" for pattern in only), "--exclude=*"])
        _rsync(src, dest, "--delete", *filters)
    for rel in spec.by_content:
        if (repo / rel).exists():
            _rsync(repo / rel, _within(ws, rel), "--checksum", "--delete")
    for rel in spec.links:
        link, target = _within(ws, rel, last=False), str(repo / rel)
        if not (link.is_symlink() and os.readlink(link) == target):
            _remove(link)
            link.symlink_to(target)


def _git(ws: Path, *args: str, index: Path | None = None, input: str | None = None,
         text: bool = True) -> subprocess.CompletedProcess:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_DIR=str(ws / ".git"), GIT_COMMON_DIR=str(ws / ".git"), GIT_WORK_TREE=str(ws),
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    config = [part for item in GIT_CONFIG for part in ("-c", item)]
    return subprocess.run(["git", *config, *args], cwd=ws, env=env, input=input, capture_output=True, text=text)


def _out(ws: Path, *args: str, **options) -> str:
    done = _git(ws, *args, **options)
    if done.returncode:
        raise Failed(next(iter(done.stderr.strip().splitlines()), "git failed in the graphics workspace."))
    return done.stdout


def _paths(text: str) -> list[str]:
    return [path for path in text.split("\0") if path]


def _exclude(ws: Path, spec: WorkspaceSpec) -> None:
    lines = ["node_modules/", f"/{SCRATCH}/", "/plans/", *(f"/{pattern}" for pattern in spec.generated)]
    (ws / ".git/info").mkdir(parents=True, exist_ok=True)
    (ws / ".git/info/exclude").write_text("\n".join(lines) + "\n")


def _stage(ws: Path, spec: WorkspaceSpec, write_set: WriteSet, index: Path | None = None) -> None:
    _out(ws, "add", "-A", index=index)
    folders = [*write_set.folders, *write_set.add_only]
    ignored = _paths(_out(ws, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--", *folders,
                          index=index))
    kept = [path for path in ignored if not any(fnmatch(path, pattern) for pattern in spec.generated)]
    if kept:
        _out(ws, "add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul", index=index, input="\0".join(kept))


def _generated(ws: Path, spec: WorkspaceSpec) -> dict[str, str]:
    return {path.relative_to(ws).as_posix(): sha(path) for pattern in spec.generated for path in ws.glob(pattern)
            if path.is_file()}


def brief_scenes(data: dict) -> tuple[list[list[str]], list[str]]:
    scenes = [[f"{scene['section']}__{scene['id']}", scene["sentence"], scene["mode"]] for scene in data["scenes"]]
    return scenes, list(dict.fromkeys(scene["section"] for scene in data["scenes"]))


def base_bytes(ws: Path, base: str, path: str) -> bytes | None:
    done = _git(Path(ws), "cat-file", "blob", f"{base}:{path}", text=False)
    return None if done.returncode else done.stdout


def prepare(ctx: JobContext, ws: Path, job_id: str, last_base: str | None = None) -> Base:
    adapter, slug = ctx.adapter, ctx.adapter.folder.name
    spec = adapter.workspace_spec()
    written = ctx.write_brief(Path(ctx.project) / "graphics" / "jobs" / job_id)
    videos = ws / "videos" / slug
    videos.mkdir(parents=True, exist_ok=True)
    for key in ("path", "json_path"):
        (videos / Path(written[key]).name).unlink(missing_ok=True)
        shutil.copyfile(written[key], videos / Path(written[key]).name)
    refs = Path(written["path"]).parent / REFS_DIR
    _remove(videos / REFS_DIR)
    if refs.is_dir():
        shutil.copytree(refs, videos / REFS_DIR)
    brief = videos / Path(written["json_path"]).name
    timing = subprocess.run(spec.timing_command(ws, slug, brief), cwd=ws, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    if timing.returncode:
        raise Failed(next(reversed(timing.stdout.strip().splitlines()), "The scene timing failed."))
    if (ws / ".git").is_symlink() or not (ws / ".git").is_dir():
        _remove(ws / ".git")
        _out(ws, "init", "-q")
    _remove(ws / ".git/commondir")
    _exclude(ws, spec)
    stale = _paths(_out(ws, "ls-files", "-z", "--cached", "--ignored", "--exclude-standard"))
    if stale:
        _out(ws, "rm", "-r", "-q", "--cached", "--pathspec-from-file=-", "--pathspec-file-nul", input="\0".join(stale))
    scenes, sections = brief_scenes(json.loads(brief.read_text()))
    _stage(ws, spec, spec.write_set(slug, sections))
    _out(ws, "commit", "-q", "--no-verify", "--allow-empty", "-m", f"Base of graphics job {job_id}")
    commit = _out(ws, "rev-parse", "HEAD").strip()
    facts = adapter.tree_facts(ws)
    unresolved = [id for id, *_ in scenes if not (id in facts.scenes and facts.scenes[id].resolves)]
    changed = []
    if last_base and _git(ws, "cat-file", "-e", f"{last_base}^{{commit}}").returncode == 0:
        changed = _paths(_out(ws, "diff", "--name-only", "-z", "--no-renames", last_base, commit))
    return Base(commit, facts, scenes, sections, unresolved, _generated(ws, spec), changed)


def change_set(ws: Path, base: str, spec: WorkspaceSpec, write_set: WriteSet, generated: dict[str, str]) -> ChangeSet:
    ws = Path(ws)
    now = _generated(ws, spec)
    generated_changed = sorted(path for path in generated.keys() | now.keys() if generated.get(path) != now.get(path))
    if (ws / ".git").is_symlink() or not (ws / ".git").is_dir() or _git(
            ws, "cat-file", "-e", f"{base}^{{commit}}").returncode:
        return ChangeSet([], generated_changed, ["The workspace's base commit is missing."])
    _exclude(ws, spec)
    index = ws / SCRATCH / "change-set.index"
    index.parent.mkdir(exist_ok=True)
    try:
        _out(ws, "read-tree", base, index=index)
        _stage(ws, spec, write_set, index)
        raw = _paths(_out(ws, "diff", "--cached", "--raw", "-z", "--no-renames", "--no-abbrev", base, index=index))
    except Failed as error:
        return ChangeSet([], generated_changed, [f"The workspace could not be read: {error}"])
    finally:
        index.unlink(missing_ok=True)
    entries = []
    for header, path in zip(raw[::2], raw[1::2]):
        old_mode, new_mode, *_, status = header.lstrip(":").split()
        op = OPS[status[0]]
        entries.append(Change(path, op, old_mode if op == "delete" else new_mode))
    return ChangeSet(entries, generated_changed, check_change_set(ws, entries, write_set))


def check_change_set(ws: Path, entries: list[Change], write_set: WriteSet) -> list[str]:
    ws = Path(ws)
    added = [change.path for change in entries if change.op == "add"]
    ignored = set(_paths(_git(ws, "check-ignore", "--no-index", "-z", "--stdin", input="\0".join(added) + "\0").stdout)
                  if added else [])
    reasons = []
    for change in entries:
        path, kind = change.path, write_set.kind(change.path)
        if change.mode == "120000":
            reasons.append(f"{path} is a symbolic link.")
        elif change.mode == "160000":
            reasons.append(f"{path} is a nested git repository.")
        elif path.rsplit("/", 1)[-1] == ".gitignore":
            reasons.append(f"{path} is a .gitignore file; ignore rules may not be changed.")
        elif kind is None or change.op != "delete" and not write_set.contains(_resolved(ws, path)):
            reasons.append(f"{path} is outside the files a graphics fix may change.")
        elif kind == "add_only" and change.op != "add":
            reasons.append(f"{path} already exists and may not be changed or deleted; save a new file instead.")
        elif path in ignored:
            reasons.append(f"{path} is a new file that the repo ignores.")
    for folder in (*write_set.folders, *write_set.add_only):
        for root, dirs, files in os.walk(ws / folder):
            for name in {".git"} & {*dirs, *files}:
                reasons.append(f"{(Path(root) / name).relative_to(ws).as_posix()} is a nested git repository.")
    return list(dict.fromkeys(reasons))


def _resolved(ws: Path, path: str) -> str:
    try:
        return (ws / path).resolve().relative_to(ws.resolve()).as_posix()
    except ValueError:
        return ""


@dataclass(frozen=True)
class _Process:
    ppid: int
    pgid: int
    uid: int
    start: float
    command: str


def _processes() -> dict[int, _Process]:
    listing = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,pgid=,uid=,lstart=,command="], capture_output=True,
                             text=True, env={**os.environ, "LC_ALL": "C"}).stdout
    table = {}
    for line in listing.splitlines():
        if len(parts := line.split(None, 9)) >= 9 and (start := _epoch(" ".join(parts[4:9]))) is not None:
            table[int(parts[0])] = _Process(*map(int, parts[1:4]), start, "".join(parts[9:]))
    return table


def _epoch(text) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        pass
    try:
        return time.mktime(time.strptime(" ".join(text.split()), "%a %b %d %H:%M:%S %Y"))
    except ValueError:
        return None


def _cwd(pid: int) -> Path | None:
    found = subprocess.run(["/usr/sbin/lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], capture_output=True, text=True)
    return next((Path(line[1:]) for line in found.stdout.splitlines() if line.startswith("n")), None)


def end_leftovers(job: dict, ws: Path) -> list[dict]:
    table = _processes()
    since = _epoch(job.get("started_at"))
    since = int(since) if since is not None else None
    groups = set()
    for key in ("worker", "verifier"):
        who = job.get(key) or {}
        proc, at = table.get(who.get("pid")), _epoch(who.get("started"))
        if proc is None or at is None or since is None or proc.start < since or abs(proc.start - at) > 60:
            continue
        tree, todo = {who["pid"]}, [who["pid"]]
        while todo:
            parent = todo.pop()
            children = [pid for pid, child in table.items() if child.ppid == parent and pid not in tree]
            tree.update(children)
            todo += children
        groups |= {table[pid].pgid for pid in tree}
    groups -= {0, 1, os.getpgrp()}
    for pgid in groups:
        end_group(pgid)
    root = Path(ws).resolve()
    return [{"pid": pid, "command": proc.command} for pid, proc in sorted(table.items())
            if proc.pgid not in groups and proc.ppid == 1 and proc.uid == os.getuid() and since is not None
            and proc.start >= since and (cwd := _cwd(pid)) is not None and cwd.is_relative_to(root)]
