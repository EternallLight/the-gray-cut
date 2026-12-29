from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .graphics_adapter import Refused, WriteSet
from .store import atomic_write

RENAME_SWAP = 0x2
RENAME_EXCL = 0x4
KEEP_JOBS = 20
SHARED = "motion-graphics/src/videos/current-video/compositions/_shared/"
TIMING_PATHS = (SHARED + "words.json", SHARED + "scene-timing.json")
UNFINISHED = "An unfinished graphics change is waiting to be finished. It is finished before the next fix starts."
KINDS = {
    "apply": ("jobs", "journal.json", "after", "before"),
    "undo": ("jobs", "undo-journal.json", "before", "after"),
    "timing": ("timing", "journal.json", "run", "before"),
}

_libc = ctypes.CDLL(None, use_errno=True)
_libc.renamex_np.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)


def _renamex(src, dst, flags: int) -> None:
    if _libc.renamex_np(os.fsencode(src), os.fsencode(dst), flags):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(src), None, str(dst))


def swap(a, b) -> None:
    _renamex(a, b, RENAME_SWAP)


def create_exclusive(src, dst) -> None:
    _renamex(src, dst, RENAME_EXCL)


def same_volume(a, b) -> bool:
    return os.stat(a).st_dev == os.stat(b).st_dev


def temp_name(target: Path, job: str, n: int) -> Path:
    return target.with_name(f".graycut-{job}-{n}")


def sha(path) -> str | None:
    try:
        with open(path, "rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest()
    except FileNotFoundError:
        return None


def _copy(src, dst, mode: str = "xb") -> None:
    with open(src, "rb") as i, open(dst, mode) as o:
        shutil.copyfileobj(i, o)
        o.flush()
        os.fsync(o.fileno())


def keep_copy(src, dest: Path) -> None:
    want = sha(src)
    if sha(dest) == want:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".graycut-copy-{uuid.uuid4().hex}")
    try:
        _copy(src, tmp)
        if sha(tmp) != want:
            raise OSError(f"The copy of {src} does not match it.")
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def log_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def append_missing(path: Path, entries: list[str]) -> None:
    for entry in entries:
        if entry not in log_text(path):
            fd = os.open(path, os.O_WRONLY | os.O_APPEND)
            try:
                os.write(fd, entry.encode())
                os.fsync(fd)
            finally:
                os.close(fd)


def checkout_id(repo) -> str:
    return hashlib.sha256(os.path.realpath(repo).encode()).hexdigest()[:16]


def records_dir(repo) -> Path:
    return Path(os.path.realpath(repo)).parent / ".graycut-jobs" / checkout_id(repo)


def job_dir(repo, job_id: str) -> Path:
    return records_dir(repo) / "jobs" / job_id


def timing_dir(repo, run_id: str) -> Path:
    return records_dir(repo) / "timing" / run_id


def _folder(repo, kind: str, id: str) -> Path:
    return records_dir(repo) / KINDS[kind][0] / id


def _load(path: Path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


def _protect(folder: Path) -> None:
    job = _load(folder / "job.json") or {}
    atomic_write(folder / "job.json", {**job, "protected": True})


class Conflict(Exception):
    pass


class Transaction:
    def __init__(self, repo, kind: str, id: str, slug: str, write_set: WriteSet | None, paths: list[dict],
                 journal: dict | None = None):
        self.repo, self.kind, self.id = Path(repo), kind, id
        where, name, source, keep = KINDS[kind]
        self.folder = records_dir(repo) / where / id
        self.file, self.source, self.keep = self.folder / name, self.folder / source, self.folder / keep
        self.journal = journal or {
            "kind": kind, "id": id, "state": "open", "slug": slug,
            "paths": [{"path": p["path"], "phase": p.get("phase", 3), "op": _op(p), "before_sha": p["before_sha"],
                       "after_sha": p["after_sha"], "temp": self._temp(p["path"], n)} for n, p in enumerate(paths)],
            "merge": {}, "log": {}, "landed": [], "conflicts": []}
        if journal is None and (bad := self.outside(write_set)):
            raise Refused(f"{bad} is outside the files a graphics change may write.")

    @classmethod
    def load(cls, repo, kind: str, id: str) -> Transaction | None:
        where, name, *_ = KINDS[kind]
        journal = _load(records_dir(repo) / where / id / name)
        return journal and cls(repo, kind, id, journal["slug"], None, [], journal)

    @property
    def paths(self) -> list[dict]:
        return self.journal["paths"]

    @property
    def state(self) -> str:
        return self.journal["state"]

    def _temp(self, rel: str, n: int) -> str:
        return temp_name(Path(rel), self.id, n).as_posix()

    def outside(self, write_set: WriteSet | None) -> str | None:
        allowed = (lambda rel: rel in TIMING_PATHS) if self.kind == "timing" else write_set.contains
        rels = [e["path"] for e in self.paths] + list(self.journal["merge"]) + list(self.journal["log"])
        temps = [e["temp"] for n, e in enumerate(self.paths) if e["temp"] != self._temp(e["path"], n)]
        return next((rel for rel in rels if not allowed(rel)), None) or next(iter(temps), None)

    def save(self) -> None:
        atomic_write(self.file, self.journal)

    def begin(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        if not same_volume(self.folder, self.repo):
            raise Refused("The graphics records folder is not on the YouTube repo's volume.")
        self.save()
        atomic_write(records_dir(self.repo) / "pending.json",
                     {"kind": self.kind, "id": self.id, "slug": self.journal["slug"], "attempt": uuid.uuid4().hex})

    def move(self, entry: dict) -> None:
        self._put(entry, self.source / entry["path"] if entry["after_sha"] else None, entry["before_sha"], self.keep)
        self.journal["landed"].append(entry["path"])
        self.save()

    def commit(self, log: dict[str, list[str]] | None = None) -> None:
        self.journal.update(state="committed", log=log or {})
        self.save()

    def finish(self) -> list[str]:
        skipped = []
        for rel, entries in self.journal["log"].items():
            try:
                append_missing(self.repo / rel, entries)
            except OSError:
                skipped.append(f"{rel} could not be written; its new feedback-log entries were not added.")
        self.journal["state"] = "finished"
        self.save()
        return skipped

    def settle(self) -> None:
        for entry in self.paths:
            self._settle_temp(entry)

    def rollback(self) -> None:
        self.settle()
        for entry in self.paths:
            if entry["phase"] == 3:
                self._revert(entry)
        reverted = {e["path"] for e in self.paths if e["phase"] == 3}
        self.journal["landed"] = [rel for rel in self.journal["landed"] if rel not in reverted]
        self.journal["state"] = "rolled_back"
        self.save()

    def end(self) -> None:
        if self.state == "finished" and self.kind != "timing":
            index_file = records_dir(self.repo) / "index.json"
            index = _load(index_file) or {"version": 1, "applied": []}
            applied = [a for a in index["applied"] if a["job_id"] != self.id]
            if self.kind == "apply":
                at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                applied.append({"job_id": self.id, "slug": self.journal["slug"], "at": at})
            atomic_write(index_file, {**index, "applied": applied})
        (records_dir(self.repo) / "pending.json").unlink(missing_ok=True)
        if self.kind == "timing":
            shutil.rmtree(self.folder, ignore_errors=True)

    def summary(self, note: str | None = None) -> dict:
        return {"kind": self.kind, "id": self.id, "state": self.state, "landed": self.journal["landed"],
                "conflicts": self.journal["conflicts"], "note": note}

    def _revert(self, entry: dict) -> None:
        target, before, after = self.repo / entry["path"], entry["before_sha"], entry["after_sha"]
        now, kept = sha(target), self.keep / entry["path"]
        if now == before:
            return
        if before and not kept.exists() or now != after:
            self._record(entry, [])
            return
        try:
            self._put(entry, kept if before else None, after, None)
        except Conflict:
            pass

    def _settle_temp(self, entry: dict) -> None:
        target, temp = self.repo / entry["path"], self.repo / entry["temp"]
        _part(temp).unlink(missing_ok=True)
        found = sha(temp)
        if found is None:
            return
        ours = (entry["before_sha"], entry["after_sha"])
        if found not in ours:
            self._record(entry, self._keep_versions(entry, [temp]))
            if sha(target) not in ours:
                return temp.unlink()
            if not target.exists():
                return create_exclusive(temp, target)
            swap(temp, target)
            found = sha(temp)
        if found == entry["before_sha"]:
            keep_copy(temp, self.keep / entry["path"])
        temp.unlink()

    def _put(self, entry: dict, new: Path | None, expect: str | None, keep: Path | None) -> None:
        target, temp = self.repo / entry["path"], self.repo / entry["temp"]
        if new is None:
            try:
                create_exclusive(target, temp)
            except FileNotFoundError:
                self._conflict(entry, [])
            if sha(temp) == expect:
                return self._discard_temp(temp, keep, entry)
            versions = self._keep_versions(entry, [temp])
            try:
                create_exclusive(temp, target)
            except FileExistsError:
                temp.unlink()
            self._conflict(entry, versions)
        if expect is None:
            target.parent.mkdir(parents=True, exist_ok=True)
        _copy(new, _part(temp), "wb")
        create_exclusive(_part(temp), temp)
        if expect is None:
            try:
                return create_exclusive(temp, target)
            except FileExistsError:
                versions = self._keep_versions(entry, [target, temp])
                temp.unlink()
                self._conflict(entry, versions)
        try:
            swap(temp, target)
        except FileNotFoundError:
            temp.unlink()
            self._conflict(entry, [])
        if sha(temp) == expect:
            return self._discard_temp(temp, keep, entry)
        versions = self._keep_versions(entry, [temp, new])
        if sha(target) == sha(new):
            swap(temp, target)
        temp.unlink()
        self._conflict(entry, versions)

    def _discard_temp(self, temp: Path, keep: Path | None, entry: dict) -> None:
        if keep:
            keep_copy(temp, keep / entry["path"])
        temp.unlink()

    def _keep_versions(self, entry: dict, files: list[Path]) -> list[str]:
        start = sum(len(c["versions"]) for c in self.journal["conflicts"])
        versions = [f"conflict/{start + n}/{entry['path']}" for n in range(len(files))]
        for src, rel in zip(files, versions):
            keep_copy(src, self.folder / rel)
        return versions

    def _record(self, entry: dict, versions: list[str]) -> None:
        self.journal["conflicts"].append({"path": entry["path"], "versions": versions})
        self.save()
        if versions:
            _protect(self.folder)

    def _conflict(self, entry: dict, versions: list[str]) -> None:
        self._record(entry, versions)
        raise Conflict(f"{entry['path']} changed while a graphics change was being made. The newest save stays "
                       f"in place and every version is kept in {self.folder / 'conflict'}.")


def _part(temp: Path) -> Path:
    return temp.with_name(temp.name + ".part")


def _op(path: dict) -> str:
    return "add" if path["before_sha"] is None else "delete" if path["after_sha"] is None else "modify"


@dataclass
class Reconciled:
    done: list[dict] = field(default_factory=list)
    refused: str | None = None


def _refusal(repo, pending: dict, active_slug: str | None, write_set_for) -> tuple[Transaction | None, str | None]:
    kind, id, slug = pending["kind"], pending["id"], pending["slug"]
    txn = Transaction.load(repo, kind, id)
    job = _load(_folder(repo, kind, id) / "job.json") or {}
    if txn is None or (kind != "timing" and slug != active_slug):
        return txn, (f"An unfinished graphics change belongs to the video {slug} in the project "
                     f"{job.get('project') or 'that started it'}. Make {slug} the active video and open that project "
                     f"to finish it, or discard the change.")
    if bad := txn.outside(None if kind == "timing" else write_set_for(slug, job.get("sections", []))):
        return txn, f"The unfinished graphics change names {bad}, which is outside the files it may write. Nothing was changed."
    return txn, None


def _change(pending: dict) -> str:
    return "/".join(filter(None, (pending["kind"], pending["id"], pending.get("attempt"))))


def unfinished(repo, active_slug: str | None, write_set_for) -> tuple[str, str] | None:
    pending = _load(records_dir(repo) / "pending.json")
    if pending is None:
        return None
    refused = _refusal(repo, pending, active_slug, write_set_for)[1]
    return (_change(pending), refused) if refused else None


def reconcile(repo, active_slug: str | None, write_set_for, *, locked: bool) -> Reconciled:
    pending = _load(records_dir(repo) / "pending.json")
    if pending is None:
        return Reconciled()
    kind = pending["kind"]
    if not locked:
        return Reconciled(refused=None if kind == "timing" else UNFINISHED)
    txn, refused = _refusal(repo, pending, active_slug, write_set_for)
    if refused:
        return Reconciled(refused=refused)
    if kind == "timing":
        return Reconciled([finish_timing(txn, active_slug)])
    if txn.state == "open":
        txn.rollback()
    if txn.state == "committed":
        txn.finish()
    txn.end()
    return Reconciled([txn.summary()])


def finish_timing(txn: Transaction, active_slug: str | None) -> dict:
    txn.settle()
    note = "live timing updated"
    if txn.state == "open":
        changed = [e["path"] for e in txn.paths if sha(txn.repo / e["path"]) not in (e["before_sha"], e["after_sha"])]
        missing = False
        if not changed and active_slug == txn.journal["slug"]:
            try:
                for entry in txn.paths:
                    if sha(txn.repo / entry["path"]) != entry["after_sha"]:
                        txn.move(entry)
                txn.commit()
            except Conflict:
                changed = [c["path"] for c in txn.journal["conflicts"]]
            except FileNotFoundError:
                if all((txn.source / e["path"]).exists() for e in txn.paths if e["after_sha"]):
                    raise
                missing = True
        if txn.state == "open":
            txn.rollback()
            reason = ("its new files are missing" if missing else f"{', '.join(changed)} changed" if changed
                      else f"the active video is now {active_slug}")
            note = f"live timing not updated: {reason}"
    if txn.state == "committed":
        txn.finish()
    txn.end()
    return txn.summary(note)


def discard(repo, confirm: bool, expected: str | None) -> str | None:
    if confirm is not True:
        raise Refused("Discarding an unfinished graphics change needs a confirmation.")
    pending_file = records_dir(repo) / "pending.json"
    pending = _load(pending_file)
    if pending is None:
        return None
    if _change(pending) != expected:
        raise Refused("The unfinished graphics change is no longer the one the list showed. Nothing was discarded.")
    folder = _folder(repo, pending["kind"], pending["id"])
    folder.mkdir(parents=True, exist_ok=True)
    if txn := Transaction.load(repo, pending["kind"], pending["id"]):
        txn.journal["state"] = "discarded"
        txn.save()
    _protect(folder)
    os.replace(pending_file, folder / "discarded-pending.json")
    return pending["id"]


def prune(repo, slug: str) -> None:
    root = records_dir(repo)
    pending = _load(root / "pending.json") or {}
    jobs = sorted(((job.get("started_at") or "", folder, job) for folder in (root / "jobs").glob("*")
                   if (job := _load(folder / "job.json")) and job.get("slug") == slug), key=lambda j: j[0], reverse=True)
    gone = [folder for _, folder, job in jobs[KEEP_JOBS:] if not job.get("protected") and folder.name != pending.get("id")]
    if not gone:
        return
    names = {folder.name for folder in gone}
    if index := _load(root / "index.json"):
        atomic_write(root / "index.json", {**index, "applied": [a for a in index["applied"] if a["job_id"] not in names]})
    for folder in gone:
        shutil.rmtree(folder)
