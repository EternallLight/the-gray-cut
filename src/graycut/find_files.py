from __future__ import annotations

import json
import os
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

from .broll_media import change_bin, load_bin
from .ingest import media_facts
from .motion_graphics import load_facts
from .sequences import EDITS, load_sequences, sequence_path

REFUSED = {'take': 'is a talking-head file. Put it back in its old folder.',
           'graphics': 'belongs to a motion graphics folder. Put the folder back in its old place.'}


def _unplugged_disk(path) -> str | None:
    parts = Path(path).parts
    if parts[:2] != ('/', 'Volumes') or len(parts) < 4 or Path(*parts[:3]).resolve().is_mount():
        return None
    return parts[2]


def missing_files(project) -> list[dict]:
    project = Path(project)
    media_bin, facts, meta = load_bin(project), load_facts(project) or {}, project / 'project.json'
    takes = json.loads(meta.read_text()).get('inputs') or [] if meta.exists() else []
    edits = ''.join(path.read_text() for item in load_sequences(project)
                    if (path := sequence_path(project, item['id'], EDITS)).exists())
    files = [(Path(path).stem, 'take', path) for path in takes]
    for entry in media_bin.entries.values():
        asset = facts.get(entry.asset.id, entry.asset)
        if asset is not None and (entry.id not in media_bin.hidden or json.dumps(entry.id) in edits):
            files.append((entry.id, 'graphics' if entry.asset.id in facts else 'media', asset.path))
    return [{'id': key, 'kind': kind, 'name': Path(path).name, 'path': path, 'disk': _unplugged_disk(path)}
            for key, kind, path in files if not os.path.isfile(path)]


def _moved_root(old: Path, new: Path) -> tuple[Path, Path]:
    was, now = list(old.parent.parts), list(new.parent.parts)
    while was and now and was[-1] == now[-1]:
        was.pop()
        now.pop()
    return Path(*was), Path(*now)


def _same_file(asset, path: Path, cancel):
    path = path.resolve(strict=True)
    stat = path.stat()
    if (not path.is_file() or stat.st_size != asset.size
            or stat.st_mtime != asset.mtime and media_facts(path, cancel)['sha256'] != asset.sha256):
        return None
    return replace(asset, path=str(path), filename=path.name, size=stat.st_size, mtime=stat.st_mtime)


def _used_twice(media_bin, file_id, moved) -> bool:
    old = media_bin.entries[file_id].asset
    return file_id not in media_bin.hidden and any(
        entry.id != file_id and entry.id not in media_bin.hidden
        and (entry.asset.path == moved.path or entry.asset.filename == moved.filename != old.filename)
        for entry in media_bin.entries.values())


def _folders(top: Path, cancel) -> list[Path]:
    if top.is_mount() or top == Path.home():
        return [top]
    folders = []
    for folder, _, _ in os.walk(top):
        cancel.check()
        folders.append(Path(folder))
    return folders


def _look_for(asset, places, cancel):
    for place in places:
        cancel.check()
        with suppress(OSError):
            if moved := _same_file(asset, place, cancel):
                return moved
    return None


def find_file(project, file_id, picked, cancel, progress) -> list[str]:
    missing = {item['id']: item for item in missing_files(project)}
    wanted = missing.get(file_id)
    if wanted is None:
        raise ValueError('This file is not missing.')
    if wanted['kind'] in REFUSED:
        raise ValueError(f"{wanted['name']} {REFUSED[wanted['kind']]}")
    media_bin, files = load_bin(project), [item for item in missing.values() if item['kind'] == 'media']
    files.sort(key=lambda item: item is not wanted)
    found, folders = [], None
    for number, item in enumerate(files, 1):
        cancel.check()
        progress({'name': item['name'], 'number': number, 'total': len(files)})
        asset, old = media_bin.entries[item['id']].asset, Path(item['path'])
        if item is wanted:
            try:
                picked = Path(picked).resolve(strict=True)
                moved = _same_file(asset, picked, cancel)
            except OSError as exc:
                raise ValueError(f'{Path(picked).name} cannot be read.') from exc
            if moved is None:
                raise ValueError('This is a different file. Nothing was changed.')
            if _used_twice(media_bin, file_id, moved):
                raise ValueError(f'“{moved.filename}” is already used by another file in this project.')
            was, now = _moved_root(old, picked)
        else:
            moved = old.is_relative_to(was) and _look_for(asset, [now / old.relative_to(was)], cancel)
            if not moved:
                folders = folders or _folders(picked.parent, cancel)
                moved = _look_for(asset, (folder / old.name for folder in folders), cancel)
        if moved:
            media_bin = cancel.commit(lambda: change_bin(project, lambda b: replace(
                b, entries={**b.entries, item['id']: replace(b.entries[item['id']], asset=moved)})))
            found.append(item['id'])
    return found
