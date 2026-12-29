import json
import os
import re
import shutil
import uuid
from contextlib import suppress
from pathlib import Path

from .motion_graphics import load_record
from .store import atomic_write

MANIFEST = '.timeline-manifest.json'
MARKER = '.graycut-publish'
PREVIOUS = '.graycut-previous'
NUMBERED = re.compile(r'(\d+)__.+')


def check_staged(staged: Path) -> None:
    try:
        manifest = json.loads((staged / MANIFEST).read_text())
        listed = {segment['file']: segment['size'] for segment in manifest['segments']}
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError('The staged render has no readable manifest, so it is not complete') from None
    found = {path.name: path.stat().st_size for path in staged.iterdir() if not path.name.startswith('.')}
    if found != listed:
        raise ValueError('The staged render does not hold exactly the files its manifest lists')
    numbers = sorted(int(match.group(1)) for name in listed if (match := NUMBERED.fullmatch(Path(name).stem)))
    if numbers != list(range(1, len(listed) + 1)):
        raise ValueError('The staged render is not numbered from 1 without a hole')


def _previous(published: Path) -> Path:
    return published.with_name(published.name + '.previous')


def _real(folder: Path) -> bool:
    return folder.is_dir() and not folder.is_symlink()


def _token(folder: Path, name: str = MARKER) -> str | None:
    if not _real(folder):
        return None
    try:
        return (folder / name).read_text()
    except OSError:
        return None


def _kept(entry: Path) -> bool:
    return entry.name not in (MANIFEST, MARKER, PREVIOUS) and not (
        entry.is_file() and entry.suffix.lower() in ('.mov', '.mp4') and NUMBERED.fullmatch(entry.stem))


def _finish(project: Path, published: Path) -> None:
    previous = _previous(published)
    if _real(previous):
        for entry in previous.iterdir():
            if _kept(entry):
                os.rename(entry, published / entry.name)
    os.replace(project / 'graphics.pending.json', project / 'graphics.json')
    _drop(previous)


def _drop(previous: Path) -> None:
    if _real(previous):
        for entry in previous.iterdir():
            if entry.name != PREVIOUS:
                with suppress(OSError):
                    if entry.is_dir() and not entry.is_symlink():
                        shutil.rmtree(entry)
                    else:
                        entry.unlink()
        with suppress(OSError):
            if [entry.name for entry in previous.iterdir()] == [PREVIOUS]:
                (previous / PREVIOUS).unlink()
            previous.rmdir()


def publish(project, published: Path, staged: Path, record: dict) -> None:
    project, token, previous = Path(project), uuid.uuid4().hex, _previous(published)
    for blocker in (previous, published / PREVIOUS):
        if os.path.lexists(blocker):
            raise FileExistsError(f'{blocker} is in the way. Move it somewhere else and try again')
    if published.is_dir() and (clash := sorted(entry.name for entry in published.iterdir()
                                                if _kept(entry) and os.path.lexists(staged / entry.name))):
        raise FileExistsError(f'The staged render and {published} both hold {clash[0]}. Remove one and try again')
    try:
        atomic_write(staged / MARKER, token)
        atomic_write(project / 'graphics.pending.json',
                     {**record, 'publish': {'published': str(published), 'staged': str(staged), 'id': token}})
        if published.exists():
            os.rename(published, previous)
            atomic_write(previous / PREVIOUS, token)
        os.rename(staged, published)
        _finish(project, published)
    except OSError:
        try:
            recover(project)
        except OSError:
            pass
        if _token(published) != token:
            raise


def recover(project) -> None:
    project = Path(project)
    pending = project / 'graphics.pending.json'
    if pending.exists():
        try:
            info = json.loads(pending.read_text())['publish']
            published, token = Path(info['published']), info['id']
            if not isinstance(token, str) or not token:
                raise TypeError('The pending publish has no id')
        except (ValueError, KeyError, TypeError):
            pending.unlink()
        else:
            if _token(published) == token:
                _finish(project, published)
            else:
                if not published.exists() and _previous(published).exists():
                    os.rename(_previous(published), published)
                if _token(published, PREVIOUS) == token:
                    (published / PREVIOUS).unlink()
                pending.unlink()
    for folder in map(Path, (load_record(project) or {'folders': {}})['folders']):
        if (token := _token(folder)) is not None and _token(_previous(folder), PREVIOUS) == token:
            _drop(_previous(folder))
        with suppress(OSError):
            _previous(folder).rmdir()
