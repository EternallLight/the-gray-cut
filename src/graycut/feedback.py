import json
import uuid

from . import references
from .sequences import FEEDBACK, MAIN, sequence_path
from .store import atomic_write

UNRESOLVED = {'gone': 'This moment is no longer on the timeline.',
              'ambiguous': 'This footage is on the timeline more than once.'}


def _path(project, sequence):
    return sequence_path(project, sequence, FEEDBACK)


def _save(project, current, sequence):
    atomic_write(_path(project, sequence), {'schema_version': 2, 'notes': current})


def notes(project, sequence=MAIN):
    path = _path(project, sequence)
    if not path.exists():
        return []
    data = json.loads(path.read_text())
    if data.get('schema_version') not in (1, 2) or not isinstance(data.get('notes'), list):
        raise ValueError('Unsupported feedback document')
    return data['notes']


def save_note(project, history, text, *, identity=None, reference=None, sequence=MAIN):
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 12000:
        raise ValueError('Feedback must contain 1–12000 characters')
    current = notes(project, sequence)
    if identity is not None:
        note = next((n for n in current if n['id'] == identity), None)
        if note is None:
            raise ValueError('Unknown feedback note')
    elif reference is None:
        raise ValueError('Feedback target must be a point, clip, cut, or range')
    else:
        note = {'id': uuid.uuid4().hex, 'version': 0}
        current.append(note)
    if reference is not None:
        note.update(reference, revision=history.revision, source_generation=history.source_generation)
    note.update(text=text.strip(), version=note['version'] + 1, dismissed=False)
    _save(project, current, sequence)
    return note


def dismiss(project, identity, sequence=MAIN):
    current = notes(project, sequence)
    note = next((n for n in current if n['id'] == identity), None)
    if note is None:
        raise ValueError('Unknown feedback note')
    note['dismissed'] = True
    _save(project, current, sequence)


def _clock(seconds):
    total = int(max(0, seconds) + 0.5)
    hours, minutes, rest = total // 3600, total % 3600 // 60, total % 60
    return f'{hours}:{minutes:02d}:{rest:02d}' if hours else f'{minutes}:{rest:02d}'


def _cut_picture(clip):
    return clip['kind'] == 'video' and clip['origin_kind'] == 'segment'


def listing(project, history, layout, timebase=30, sequence=MAIN):
    outcomes = {(o['id'], o['version']): {**o, 'run_id': op['run_id']}
                for op in history.active if op['kind'] == 'snapshot'
                for o in op.get('feedback_outcomes', [])}
    clips = {c['id']: c for c in layout['clips']}
    result = []
    for note in notes(project, sequence):
        if note.get('dismissed'):
            continue
        if note['source_generation'] != history.source_generation:
            found, unresolved = {}, 'Source transcript changed'
        else:
            found = references.resolve(note, layout, timebase)
            unresolved = UNRESOLVED.get(found.get('unresolved'))
            if unresolved and note.get('timeline_start') is not None:
                unresolved += f" It was at {_clock(note['timeline_start'])}."
        targets = found.get('clips', [])
        result.append({**note, 'outcome': outcomes.get((note['id'], note['version'])), 'unresolved': unresolved,
                       'timeline_start': found.get('timeline_start'), 'timeline_end': found.get('timeline_end'),
                       'targets': targets,
                       'ai_edit': any(_cut_picture(clips[t['clip_id']]) for t in targets) if unresolved is None
                       else any(a.get('media', 'video') == 'video' and a.get('clip_id', 'segment:').startswith('segment:')
                                for a in note['anchors'])})
    return result
