from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from .store import atomic_write

TEXT_TYPES = {".md", ".markdown", ".txt", ".srt", ".json"}
IMAGE_TYPES = {".png", ".jpg", ".jpeg"}
MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024
SUPPORTED = TEXT_TYPES | IMAGE_TYPES
PAGE_CHARS = 12000


def _limit(suffix):
    return MAX_IMAGE_BYTES if suffix in IMAGE_TYPES else MAX_TEXT_BYTES


def _save(project, files):
    atomic_write(_root(project) / "manifest.json", {"schema_version": 1, "files": files})


def _root(project):
    root = Path(project) / "context"
    if root.is_symlink():
        raise ValueError("Project context directory cannot be a symlink")
    return root


def attachments(project):
    path = _root(project) / "manifest.json"
    if path.is_symlink():
        raise ValueError("Context manifest cannot be a symlink")
    if not path.exists():
        return []
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("files"), list):
        raise ValueError("Unsupported context manifest")
    for item in data["files"]:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not re.fullmatch(
            r"[a-f0-9]{64}", item["id"]
        ) or not isinstance(item.get("suffix"), str) or item["suffix"] not in SUPPORTED or not isinstance(item.get("name"), str) or (
            type(item.get("size")) is not int or not 0 <= item["size"] <= _limit(item["suffix"])
        ) or type(item.get("active")) is not bool:
            raise ValueError("Invalid context attachment identity")
    if len({item["id"] for item in data["files"]}) != len(data["files"]):
        raise ValueError("Duplicate context attachment identity")
    return data["files"]


def list_folder(folder, selected_ids=()):
    if (not isinstance(selected_ids, (list, tuple)) or any(
            not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{64}", identity) for identity in selected_ids)):
        raise ValueError("Invalid selected context identities")
    root = Path(folder).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Select a context folder")
    paths = []
    for directory, dirs, names in os.walk(root):
        dirs[:] = [entry for entry in dirs if not entry.startswith(".")]
        paths += [Path(directory, entry) for entry in names if not entry.startswith(".")]
    files = []
    for path in sorted(paths):
        if path.is_symlink() or not path.resolve().is_relative_to(root) or not path.is_file():
            continue
        limit = _limit(path.suffix.lower())
        supported = path.suffix.lower() in SUPPORTED
        size = path.stat().st_size
        already_added = False
        if supported and size <= limit and selected_ids:
            with path.open('rb') as stream:
                content = stream.read(limit + 1)
            already_added = hashlib.sha256(content).hexdigest() in selected_ids
        if already_added:
            reason = "Already added"
        elif path.suffix.lower() in {".mp4", ".mov", ".m4v", ".mkv", ".webm"}:
            reason = "Video · add as a screencast"
        elif not supported:
            reason = "Unsupported type"
        elif size > limit:
            reason = f"Over {limit // (1024 * 1024)} MB"
        else:
            reason = ""
        files.append({"path": str(path), "name": str(path.relative_to(root)), "size": size,
                      "supported": supported and size <= limit and not already_added,
                      "reason": reason})
    return files


def add_attachment(project, filename):
    return add_attachments(project, [filename])[0]


def add_attachments(project, filenames):
    known = {item["id"]: item for item in attachments(project)}
    added = []
    for filename in filenames:
        try:
            item = _copy(project, known, filename)
        except (OSError, ValueError) as error:
            raise ValueError(f"{Path(filename).name}: {error}") from error
        added.append(known.setdefault(item["id"], item))
    _save(project, list(known.values()))
    return added


def _copy(project, known, filename):
    source = Path(filename).expanduser()
    suffix = source.suffix.lower()
    if source.is_symlink() or not source.is_file():
        raise ValueError("Attach a regular file, not a symlink")
    if suffix not in SUPPORTED:
        raise ValueError("Supported context files: Markdown, text, SRT, JSON, PNG, and JPEG")
    limit = _limit(suffix)
    with source.open("rb") as stream:
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise ValueError(f"Context file exceeds the {limit // (1024 * 1024)} MB limit")
    if suffix in TEXT_TYPES:
        content.decode("utf-8")
    elif suffix == ".png" and not content.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Invalid PNG attachment")
    elif suffix in {".jpg", ".jpeg"} and not content.startswith(b"\xff\xd8\xff"):
        raise ValueError("Invalid JPEG attachment")
    identity = hashlib.sha256(content).hexdigest()
    item = known.get(identity) or {"id": identity, "name": source.name, "suffix": suffix,
                                   "size": len(content), "active": True}
    root = _root(project)
    root.mkdir(parents=True, exist_ok=True)
    target = root / f"{identity}{item['suffix']}"
    if target.is_symlink():
        raise ValueError("Context copy cannot be a symlink")
    with tempfile.TemporaryDirectory(prefix=".copy-", dir=root) as directory:
        temporary = Path(directory) / "attachment"
        temporary.write_bytes(content)
        temporary.replace(target)
    item["active"] = True
    return item


def remove_attachment(project, identity):
    files = attachments(project)
    item = next((item for item in files if item["id"] == identity), None)
    if item is None:
        raise ValueError("Unknown context attachment")
    item["active"] = False
    _save(project, files)


def read_attachment(project, selected, identity, offset=0):
    item = next((item for item in selected if item["id"] == identity), None)
    if (item is None or not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{64}", identity)
            or not isinstance(item.get("suffix"), str) or item["suffix"] not in SUPPORTED):
        raise ValueError("Attachment is outside this run's selected context")
    if type(offset) is not int or offset < 0:
        raise ValueError("Context offset must be a nonnegative integer")
    path = _root(project) / f"{identity}{item['suffix']}"
    if path.is_symlink():
        raise ValueError("Context copy cannot be a symlink")
    limit = _limit(item["suffix"])
    with path.open("rb") as stream:
        content = stream.read(limit + 1)
    if len(content) > limit or len(content) != item["size"] or hashlib.sha256(content).hexdigest() != identity:
        raise ValueError("Copied context changed; attach the file again")
    if item["suffix"] in IMAGE_TYPES:
        mime = "image/png" if item["suffix"] == ".png" else "image/jpeg"
        return {"id": identity, "content": [{"type": "image", "mimeType": mime,
                                             "data": base64.b64encode(content).decode()}]}
    text = content.decode("utf-8")
    end = min(offset + PAGE_CHARS, len(text))
    return {"id": identity, "offset": offset, "total_chars": len(text),
            "next_offset": end if end < len(text) else None,
            "content": [{"type": "text", "text": text[offset:end]}]}


def search_attachments(project, selected, query, offset=0):
    if not isinstance(query, str) or not 1 <= len(query) <= 256:
        raise ValueError("Context search must contain 1–256 characters")
    if type(offset) is not int or offset < 0:
        raise ValueError("Search offset must be a nonnegative integer")
    matches, count = [], 0
    for item in selected:
        if item["suffix"] not in TEXT_TYPES:
            continue
        at, last_match = 0, -1
        while True:
            page = read_attachment(project, selected, item["id"], at)
            text = page["content"][0]["text"]
            for found in re.finditer(re.escape(query), text, re.IGNORECASE):
                if at + found.start() <= last_match:
                    continue
                last_match = at + found.start()
                if offset <= count < offset + 20:
                    matches.append({"id": item["id"], "offset": last_match,
                                    "excerpt": text[max(0, found.start() - 100):found.end() + 100]})
                count += 1
            if page["next_offset"] is None:
                break
            at = page["next_offset"] - min(len(query) - 1, PAGE_CHARS - 1)
    return {"matches": matches, "total": count,
            "next_offset": offset + 20 if offset + 20 < count else None}
