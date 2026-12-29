from __future__ import annotations

import fcntl
import hashlib
import json
import os
import posixpath
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from . import graphics_records as records
from .graphics_adapter import Busy, GraphicsAdapter, Refused, SceneFacts, TreeFacts, WriteSet, wait_for
from .graphics_records import Conflict, Transaction, job_dir, keep_copy, log_text, prune, reconcile, records_dir, sha
from .graphics_state import OLD_PLAN
from .graphics_workspace import ChangeSet, JobContext, base_bytes, brief_scenes
from .store import atomic_write

ENTRY = re.compile(r"(?m)^## FB-(\d+)")
SOURCE = (".ts", ".tsx", ".js", ".jsx")
IMPORT = re.compile(r"""\b(?:import|export)\s+(?:type\s+)?(?:([^'"();=]*?)\s*from\s*)?["'](\.\.?/[^"']+)["']""")
EXPORT = re.compile(r"\bexport\s+(?:declare\s+)?(?:async\s+)?(?:const|let|var|function\*?|class|type|interface|enum)\s+(\w+)")
EXPORT_LIST = re.compile(r"\bexport\s+(?:type\s+)?\{([^}]*)\}")
RENDER_HOLDS = "A graphics render is running or waiting to be placed. Undo after it ends."
UNDO_LEAVES = ("Rendered files, timeline clips, generated files, added pictures, catalog keys and earlier "
               "feedback-log entries were left as they are.")


@dataclass(frozen=True)
class Outcome:
    state: str
    reason: str | None = None
    landed: list[str] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    keys_added: dict[str, list[str]] = field(default_factory=dict)
    dropped: list[str] = field(default_factory=list)
    log_numbers: list[int] = field(default_factory=list)


def apply(job: dict, ctx: JobContext, ws: Path, changes: ChangeSet, *, on_wait=lambda: None,
          on_acquired=lambda: None, stop=lambda: False) -> Outcome:
    lock = _hold(ctx.adapter, job["job_id"], on_wait, stop)
    if lock is None:
        return Outcome("stopped", "The fix was stopped while it waited for the render.")
    try:
        on_acquired()
        if stop():
            return Outcome("stopped", "The fix was stopped while it waited for the render.")
        return _apply(job, ctx, Path(ws), changes)
    finally:
        lock.release()


def _hold(adapter: GraphicsAdapter, job_id: str, on_wait, stop):
    lock = adapter.lock("job", job_id)
    try:
        return lock.acquire()
    except Busy:
        pass
    waiting = records_dir(adapter.repo) / "apply-waiting.json"
    atomic_write(waiting, {"pid": os.getpid(), "job_id": job_id, "since": datetime.now().isoformat(timespec="seconds")})
    on_wait()
    try:
        return lock if wait_for(lock, stop=stop) else None
    finally:
        waiting.unlink(missing_ok=True)


def _digest(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


def _apply(job: dict, ctx: JobContext, ws: Path, changes: ChangeSet) -> Outcome:
    adapter, job_id, slug = ctx.adapter, job["job_id"], job["slug"]
    repo, spec = adapter.repo, adapter.workspace_spec()
    write_set = spec.write_set(slug, job["sections"])
    commit = job["base_commit"]
    found = reconcile(repo, adapter.check().slug, spec.write_set, locked=True)
    before = {c.path: _digest(base_bytes(ws, commit, c.path)) for c in changes.entries if c.op != "add"}
    if reason := found.refused or _refusal(job, ctx, ws, changes, write_set, before):
        return Outcome("not_applied", reason)
    folder = job_dir(repo, job_id)
    paths, merges, dropped = [], {}, []
    for change in changes.entries:
        kind = write_set.kind(change.path)
        if kind == "merge":
            rule = spec.merge_files[change.path]
            if rule != "feedback-log" and change.op != "delete":
                try:
                    merges[change.path] = (rule, json.loads(base_bytes(ws, commit, change.path) or b"{}"),
                                           json.loads((ws / change.path).read_bytes()))
                except ValueError:
                    dropped.append(f"{change.path} in the workspace is not valid JSON; its keys were not added.")
            continue
        if change.op != "delete":
            keep_copy(ws / change.path, folder / "after" / change.path)
        paths.append({"path": change.path, "phase": 1 if kind == "add_only" else 3, "before_sha": before.get(change.path),
                      "after_sha": None if change.op == "delete" else sha(folder / "after" / change.path)})
    txn = Transaction(repo, "apply", job_id, slug, write_set, sorted(paths, key=lambda p: p["phase"]))
    txn.begin()
    added = {}
    try:
        for entry in txn.paths:
            if entry["phase"] == 1:
                txn.move(entry)
        added, lost = merge_catalogs(txn, spec.catalog_lock, merges)
        dropped += lost
        for entry in txn.paths:
            if entry["phase"] == 3:
                txn.move(entry)
        log, numbers, lost = _log(repo, ws, commit, changes, spec.merge_files)
    except Exception as error:
        txn.rollback()
        txn.end()
        prune(repo, slug)
        reason = str(error) if isinstance(error, Conflict) else f"The fix was put back after an error: {error}"
        return Outcome("not_applied", reason, txn.journal["landed"], txn.journal["conflicts"], added, dropped)
    txn.commit(log)
    skipped = txn.finish()
    txn.end()
    prune(repo, slug)
    clashes = [f"FB-{n} is also used by another entry in {rel}." for n in numbers for rel in log
               if (repo / rel).is_file() and len(re.findall(rf"(?m)^## FB-{n}\b", log_text(repo / rel))) > 1]
    return Outcome("applied", None, txn.journal["landed"] + list(log), txn.journal["conflicts"], added,
                   dropped + lost + skipped + clashes, numbers)


def _refusal(job: dict, ctx: JobContext, ws: Path, changes: ChangeSet, write_set: WriteSet,
             before: dict[str, str | None]) -> str | None:
    adapter, slug, target = ctx.adapter, job["slug"], job["scene_id"]
    if changes.refused:
        return " ".join(changes.refused)
    if (active := adapter.check().slug) != slug:
        return f"The active video is now {active}, not {slug}."
    if (adapter.folder / "visual-plan.md").is_file():
        return f"{OLD_PLAN}."
    brief = Path(ctx.write_brief(Path(ctx.project) / "graphics" / "jobs" / job["job_id"] / "apply")["json_path"])
    if brief_scenes(json.loads(brief.read_text()))[0] != job["brief_scenes"]:
        return "The brief's scene list changed while the fix was being made."
    listed = next((s for s in adapter.scenes(brief, Path(ctx.project) / "cache").scenes if s.id == target), None)
    if listed and listed.blocked:
        return f"{target} is blocked: {listed.blocked}"
    moved = [c for c in changes.entries if write_set.kind(c.path) != "merge"]
    if changed := [f"{c.path} now exists in the YouTube repo." if c.op == "add" else
                   f"{c.path} changed in the YouTube repo while the fix was being made."
                   for c in moved if sha(adapter.repo / c.path) != before.get(c.path)]:
        return " ".join(changed)
    overrides = {c.path: None if c.op == "delete" else (ws / c.path).read_bytes() for c in moved
                 if write_set.kind(c.path) == "scene"}
    base = TreeFacts(job["base_facts"]["slug"], {id: SceneFacts(**facts) for id, facts in job["base_facts"]["scenes"].items()})
    return " ".join(adapter.validate(base, adapter.tree_facts(adapter.repo, overrides), target)) or None


def merge_catalogs(txn: Transaction, lock_file: Path, merges: dict[str, tuple[str, dict, dict]]
                   ) -> tuple[dict[str, list[str]], list[str]]:
    added, dropped = {}, []
    if not merges:
        return added, dropped
    fd = os.open(lock_file, os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        for n, (rel, (rule, base, final)) in enumerate(sorted(merges.items())):
            target = txn.repo / rel
            if not target.is_file():
                dropped.append(f"{rel} is not in the YouTube repo; the job's keys were not added.")
                continue
            temp = records.temp_name(target, txn.id, f"merge{n}")
            expect = own = None
            data = target.read_bytes()
            while True:
                try:
                    out, keys, lost = _merged(rel, rule, base, final, json.loads(data))
                except ValueError:
                    keys, lost = [], [f"{rel} in the YouTube repo is not valid JSON; the job's keys were not added."]
                if not keys and expect is None:
                    break
                expect = expect or data
                with open(temp, "wb") as f:
                    f.write(out)
                    f.flush()
                    os.fsync(f.fileno())
                records.swap(temp, target)
                displaced = temp.read_bytes()
                if displaced != own:
                    keep_copy(temp, txn.keep / rel)
                temp.unlink()
                if displaced == expect:
                    break
                data, expect, own = displaced, out, out
            dropped += lost
            if keys:
                added[rel] = keys
                txn.journal["merge"][rel] = {"added": keys, "dropped": lost}
                txn.journal["landed"].append(rel)
                txn.save()
    finally:
        os.close(fd)
    return added, dropped


def _merged(rel: str, rule: str, base: dict, final: dict, real: dict) -> tuple[bytes, list[str], list[str]]:
    def keys(obj: dict) -> dict:
        return obj.get("icons", {}) if rule == "provenance" else obj

    old, new, merged = keys(base), keys(final), dict(keys(real))
    added = []
    lost = [f"{key} in {rel} was not changed: a fix may only add keys." for key in old if new.get(key) != old[key]]
    for key, value in new.items():
        if key in old:
            continue
        if key not in merged:
            merged[key] = value
            added.append(key)
        elif merged[key] != value:
            lost.append(f"{key} in {rel} was not added: the YouTube repo already holds another value.")
    if rule != "catalog-append":
        merged = dict(sorted(merged.items()))
    out = {**real, "icons": merged} if rule == "provenance" else merged
    return (json.dumps(out, indent=2, ensure_ascii=False) + "\n").encode(), added, lost


def _blocks(text: str) -> tuple[str, list[str]]:
    head, *blocks = re.split(r"(?m)^(?=## FB-\d)", text)
    return head.strip(), [block.strip() for block in blocks]


def log_entries(base_text: str, final_text: str) -> tuple[list[str], bool]:
    base_head, base = _blocks(base_text)
    head, final = _blocks(final_text)
    numbers = {ENTRY.match(block)[1] for block in base}
    new = [block for block in final if ENTRY.match(block)[1] not in numbers]
    return new, head != base_head or any(block not in final for block in base)


def next_number(repo: Path, rels: list[str]) -> int:
    return max((int(n) for rel in rels if (repo / rel).is_file()
                for n in ENTRY.findall(log_text(repo / rel))), default=0) + 1


def _log_files(merge_files: dict[str, str]) -> list[str]:
    return [rel for rel, rule in merge_files.items() if rule == "feedback-log"]


def _log(repo: Path, ws: Path, commit: str, changes: ChangeSet, merge_files: dict[str, str]
         ) -> tuple[dict[str, list[str]], list[int], list[str]]:
    rels = _log_files(merge_files)
    blocks, dropped = [], []
    for change in changes.entries:
        if change.path in rels and change.op != "delete":
            new, edited = log_entries((base_bytes(ws, commit, change.path) or b"").decode("utf-8"),
                                      (ws / change.path).read_text(encoding="utf-8"))
            blocks = blocks or new
            if edited:
                dropped.append(f"An edit to earlier entries of {change.path} was dropped; only new entries are added.")
    if not blocks:
        return {}, [], dropped
    first = next_number(repo, rels)
    numbers = list(range(first, first + len(blocks)))
    texts = [f"\n{ENTRY.sub(f'## FB-{n}', block, count=1)}\n" for n, block in zip(numbers, blocks)]
    return {rel: texts for rel in rels if (repo / rel).is_file()}, numbers, dropped


def undo(job_id: str, adapter: GraphicsAdapter, *, waiting: str | None = None) -> Outcome:
    lock = adapter.lock("undo", job_id)
    try:
        lock.acquire()
    except Busy as busy:
        raise Refused(RENDER_HOLDS if busy.holder["kind"] in ("render", "clone") else str(busy)) from None
    try:
        return _undo(job_id, adapter, waiting)
    finally:
        lock.release()


def _undo(job_id: str, adapter: GraphicsAdapter, waiting: str | None) -> Outcome:
    repo, spec = adapter.repo, adapter.workspace_spec()
    found = reconcile(repo, adapter.check().slug, spec.write_set, locked=True)
    if found.refused:
        raise Refused(found.refused)
    index = records_dir(repo) / "index.json"
    applied = [a["job_id"] for a in json.loads(index.read_text())["applied"]] if index.is_file() else []
    done = Transaction.load(repo, "apply", job_id)
    if job_id not in applied or done is None:
        raise Refused(f"The graphics fix {job_id} is not applied.")
    job = json.loads((job_dir(repo, job_id) / "job.json").read_text())
    slug = job["slug"]
    if (active := adapter.check().slug) != slug:
        raise Refused(f"The active video is {active}, not {slug}. Make {slug} the active video to undo this fix.")
    scene = [entry for entry in done.paths if entry["phase"] == 3]
    if changed := [e["path"] for e in scene if sha(repo / e["path"]) != e["after_sha"]]:
        raise Refused(f"{', '.join(changed)} changed after the fix was applied. Nothing was undone.")
    kept = job_dir(repo, job_id) / "before"
    overrides = {e["path"]: (kept / e["path"]).read_bytes() if e["before_sha"] else None for e in scene}
    if problems := adapter.validate(adapter.tree_facts(repo), adapter.tree_facts(repo, overrides), job["scene_id"]):
        raise Refused(" ".join(problems))
    write_set = spec.write_set(slug, job["sections"])
    _check_imports(repo, applied[applied.index(job_id) + 1:], overrides, write_set)
    undone = sorted({int(n) for texts in done.journal["log"].values() for text in texts for n in ENTRY.findall(text)})
    rels = [rel for rel in _log_files(spec.merge_files) if (repo / rel).is_file()]
    first = next_number(repo, rels)
    numbers = list(range(first, first + len(undone)))
    today = date.today().isoformat()
    texts = [f"\n## FB-{n} — FB-{m} was undone ({today})\n\nThe fix recorded as FB-{m} was undone. Do not follow it.\n"
             for n, m in zip(numbers, undone)]
    txn = Transaction(repo, "undo", job_id, slug, write_set,
                      [{"path": e["path"], "before_sha": e["after_sha"], "after_sha": e["before_sha"]} for e in scene])
    txn.begin()
    try:
        for entry in txn.paths:
            txn.move(entry)
    except Exception as error:
        txn.rollback()
        txn.end()
        reason = str(error) if isinstance(error, Conflict) else f"The Undo was put back after an error: {error}"
        return Outcome("applied", reason, txn.journal["landed"], txn.journal["conflicts"])
    txn.commit({rel: texts for rel in rels} if texts else None)
    skipped = txn.finish()
    txn.end()
    warning = waiting and f"Job {waiting} is waiting for a choice on the same workspace and will likely end Not applied."
    return Outcome("undone", " ".join(filter(None, [UNDO_LEAVES, *skipped, warning])), txn.journal["landed"],
                   log_numbers=numbers)


def _imports(rel: str, text: str):
    folder = posixpath.dirname(rel)
    for clause, spec in IMPORT.findall(text):
        target = posixpath.normpath(posixpath.join(folder, spec))
        yield {target, *(target + s for s in SOURCE), *(f"{target}/index{s}" for s in SOURCE)}, _names(clause)


def _names(clause: str) -> set[str]:
    clause = clause.strip()
    if not clause or clause.startswith("*"):
        return set()
    default, _, braces = clause.partition("{")
    names = {"default"} if default.strip(" ,") else set()
    for item in braces.rstrip("} ").split(","):
        if words := item.replace("type ", " ").split():
            names.add(words[0])
    return names


def _exports(text: str) -> set[str]:
    names = set(EXPORT.findall(text))
    for group in EXPORT_LIST.findall(text):
        names |= {words[-1] for item in group.split(",") if (words := item.replace("type ", " ").split())}
    if re.search(r"\bexport\s+default\b", text):
        names.add("default")
    return names


def _check_imports(repo: Path, later: list[str], overrides: dict[str, bytes | None], write_set: WriteSet) -> None:
    for other in later:
        txn = Transaction.load(repo, "apply", other)
        for entry in txn.paths if txn else []:
            path = repo / entry["path"]
            if entry["after_sha"] and path.suffix in SOURCE and path.is_file():
                for targets, _ in _imports(entry["path"], path.read_text(encoding="utf-8")):
                    if hit := min(targets & overrides.keys(), default=None):
                        raise Refused(f"Undo the graphics fix {other} first: it changed {entry['path']}, "
                                      f"which imports from {hit}.")
    files = {path.relative_to(repo).as_posix() for folder in write_set.folders for path in (repo / folder).rglob("*")
             if path.suffix in SOURCE and path.is_file()}
    for rel in sorted((files | overrides.keys()) - {rel for rel, data in overrides.items() if data is None}):
        if Path(rel).suffix not in SOURCE:
            continue
        text = overrides[rel].decode("utf-8") if rel in overrides else (repo / rel).read_text(encoding="utf-8")
        for targets, names in _imports(rel, text):
            for hit in sorted(targets & overrides.keys()):
                if overrides[hit] is None:
                    raise Refused(f"{rel} imports from {hit}, which the Undo deletes.")
                if missing := names - _exports(overrides[hit].decode("utf-8")):
                    raise Refused(f"{rel} imports {', '.join(sorted(missing))} from {hit}, which the Undo takes away.")
