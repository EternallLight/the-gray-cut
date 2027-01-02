import json
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from .store import atomic_write

MAIN = 'main'
PER_SEQUENCE = ('edits.json', 'edits.required', 'edits.lock', 'history', 'transcript.edited.md',
                'script.edited.md', 'broll/runs', 'broll/first-cut.json', 'coverage.json',
                'ai/runs', 'ai/feedback.json', 'reviewed.json', 'qa_report.json')
(EDITS, EDITS_REQUIRED, EDITS_LOCK, HISTORY, EDITED_TRANSCRIPT, EDITED_SCRIPT, BROLL_RUNS, FIRST_CUT,
 COVERAGE, AI_RUNS, FEEDBACK, REVIEWED, QA_REPORT) = PER_SEQUENCE
TALL = (1080, 1920)
SIZES = (('1080p', 1920, 1080), ('4K', 3840, 2160), ('Tall', *TALL), ('Square', 1080, 1080), ('4:5', 1080, 1350))
SIZE_RULE = 'Use even numbers from 360 to 3840. One side must be 2160 or less.'
TUTORIAL_RULE = 'A tutorial needs a 16:9 size, like 1920 × 1080.'
FPS = {'num': 30, 'den': 1}
DEFAULT = {'id': MAIN, 'name': 'Main', 'captions': {'on': False, 'style': 'default'}}


def _check_id(sequence):
    if not isinstance(sequence, str) or not re.fullmatch(r'main|[a-f0-9]{12}', sequence):
        raise ValueError(f'Invalid sequence id: {sequence!r}')


def size_problem(width, height, tutorial):
    sides = (width, height)
    if any(type(side) is not int or side % 2 or not 360 <= side <= 3840 for side in sides) or min(sides) > 2160:
        return SIZE_RULE
    return TUTORIAL_RULE if tutorial and width * 9 != height * 16 else None


def within_limits(width, height):
    shrink = min(1, 3840 / max(width, height), 2160 / min(width, height))
    return tuple(round(side * shrink / 2) * 2 for side in (width, height))


def sequence_folder(project, sequence):
    _check_id(sequence)
    if sequence == MAIN:
        raise ValueError('The first sequence lives at the project root')
    return Path(project) / 'sequences' / sequence


def sequence_path(project, sequence, name):
    _check_id(sequence)
    if sequence != MAIN and any(name == entry or name.startswith(entry + '/') for entry in PER_SEQUENCE):
        return sequence_folder(project, sequence) / name
    return Path(project) / name


def _file(project):
    return Path(project) / 'sequences.json'


def _validate(entries, path):
    def bad(reason):
        return ValueError(f'{path} is invalid: {reason}')
    if not isinstance(entries, list) or not entries or not isinstance(entries[0], dict) or entries[0].get('id') != MAIN:
        raise bad('the first sequence must be main')
    seen = set()
    for item in entries:
        if not isinstance(item, dict) or not isinstance(item.get('id'), str):
            raise bad('every sequence needs an id')
        ident = item['id']
        if ident in seen:
            raise bad(f'duplicate id {ident}')
        seen.add(ident)
        if ident == MAIN:
            if item is not entries[0] or 'width' in item or 'height' in item:
                raise bad('main must come first and keeps its size under "size"')
            size = item.get('size')
            if size is not None and (not isinstance(size, dict) or set(size) - {'step'} != {'width', 'height'} or any(
                    type(value) is not int or value <= 0 for value in size.values())):
                raise bad('the size of main must be a positive width and height, and maybe an edit step')
        elif not re.fullmatch(r'[a-f0-9]{12}', ident) or any(
                type(item.get(key)) is not int or item[key] <= 0 for key in ('width', 'height')):
            raise bad(f'sequence {ident} needs a valid id and a positive size')
        if item.get('fps', FPS) != FPS:
            raise bad(f'sequence {ident} has a frame rate other than 30')
        if not isinstance(item.get('name'), str) or not 1 <= len(item['name'].strip()) <= 100:
            raise bad(f'sequence {ident} needs a name of 1 to 100 characters')
        captions = item.get('captions')
        if (not isinstance(captions, dict) or set(captions) != {'on', 'style'} or type(captions['on']) is not bool
                or not isinstance(captions['style'], str) or not 1 <= len(captions['style']) <= 40):
            raise bad(f'sequence {ident} has invalid captions')


def load_sequences(project):
    path = _file(project)
    if not path.exists():
        return [dict(DEFAULT, captions=dict(DEFAULT['captions']))]
    data = json.loads(path.read_text())
    entries = data.get('sequences') if isinstance(data, dict) and data.get('schema_version') == 1 else None
    _validate(entries, path)
    return entries


def save_sequences(project, entries):
    entries = [{**item, 'fps': FPS} for item in entries]
    _validate(entries, _file(project))
    atomic_write(_file(project), {'schema_version': 1, 'sequences': entries})


def entry(project, sequence_id):
    for item in load_sequences(project):
        if item['id'] == sequence_id:
            return item
    raise ValueError(f'No sequence {sequence_id} in this project')


def start_size(project, sequence, ops):
    item = entry(project, sequence)
    if sequence != MAIN:
        return item['width'], item['height']
    size = item.get('size')
    if size is None or 'step' in size and all(op['id'] != size['step'] for op in ops):
        return None
    return size['width'], size['height']


def stored_size(project, sequence, ops=None):
    if ops is None:
        from .edits import load_history
        ops = load_history(project, sequence).active
    resize = next((op for op in reversed(ops) if op['kind'] == 'resize'), None)
    return (resize['width'], resize['height']) if resize else start_size(project, sequence, ops)


def store_main_size(project, size, step=None):
    first, *others = load_sequences(project)
    size = {'width': size[0], 'height': size[1], **({'step': step} if step else {})}
    save_sequences(project, [{**first, 'size': size}, *others])


def new_id():
    return uuid.uuid4().hex[:12]


def move_to_trash(path):
    if folder := os.environ.get('GRAYCUT_TRASH_DIR'):
        Path(folder).mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(Path(folder) / Path(path).name))
        return
    subprocess.run(['/usr/bin/trash', str(path)], check=True, capture_output=True)
