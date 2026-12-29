from __future__ import annotations

import hashlib
import json
import math
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .ai_edit import _tool
from .ai_media import MAX_IMAGES, inspect_frames
from .ai_provider import run_provider
from .broll_media import _finite, source_problem
from .cancel import Cancelled
from .store import atomic_write

MODEL, CODEX_MODEL, EFFORT = 'claude-haiku-5-5', 'gpt-6.1-terra', 'low'
EVERY_S, STRETCH_S, WIDTH, VERSION = 2.0, 120.0, 1280, 1
PARALLEL, TIMEOUT_S = 6, 600
TOLERANCE_S, MAX_TEXT_CHARS = 0.05, 300
USD_PER_S, WALL_PER_S, MIN_WALL_S = 0.000135, 0.121, 90
CHANGED = 'Source has changed; import it again'
UNSEEN = 'Call footage_frames until next_start is null before submitting'
PROMPT = (
    'You are logging what is on screen in a screen recording, from {lo:g} to {hi:g} seconds. Call footage_frames with '
    'start {lo:g}, then keep calling it with each next_start until next_start is null. Then call footage_log once with '
    'entries that cover {lo:g} to {hi:g} seconds with no gap and no overlap: one entry for each stretch where the '
    'screen shows the same thing. Each text says in at most 25 words which app, page or file is on screen and what '
    'happens there, such as typing, scrolling, a dialog or an error, and quotes visible titles and key text. Its '
    'reply is the verdict; fix every error and submit again until it is valid.')
TOOLS = [
    _tool('footage_frames', f'See up to {MAX_IMAGES} frames from start; follow next_start for the rest.',
          {'start': {'type': 'number'}}, ['start']),
    _tool('footage_log', 'Submit the timed log for the whole stretch and get its verdict.',
          {'entries': {'type': 'array', 'items': {'type': 'object', 'properties': {
              'start_s': {'type': 'number'}, 'end_s': {'type': 'number'}, 'text': {'type': 'string'}},
              'required': ['start_s', 'end_s', 'text'], 'additionalProperties': False}}}, ['entries'])]


def map_path(project, asset):
    # Codex maps share this key, so switching providers never pays twice.
    identity = {'sha256': asset.sha256, 'model': MODEL, 'every_s': EVERY_S, 'version': VERSION}
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return Path(project) / 'cache' / 'footage-map' / f'{key}.json', identity


def grid(duration_s):
    return [(index * STRETCH_S, min((index + 1) * STRETCH_S, duration_s))
            for index in range(math.ceil(duration_s / STRETCH_S))]


def checked(entries, lo, hi):
    if not isinstance(entries, list) or not entries:
        return [], ['entries must be a non-empty list']
    tiled, errors, at = [], [], lo
    for index, entry in enumerate(entries):
        if (not isinstance(entry, dict) or not isinstance(entry.get('text'), str) or not entry['text'].strip()
                or any(type(entry.get(key)) not in (int, float) or not _finite(entry[key])
                       for key in ('start_s', 'end_s'))):
            return [], [f'entry {index} needs start_s, end_s and a text']
        text = ' '.join(entry['text'].split())
        last = index == len(entries) - 1
        end = hi if last and abs(entry['end_s'] - hi) <= TOLERANCE_S else float(entry['end_s'])
        if abs(entry['start_s'] - at) > TOLERANCE_S or end <= at:
            errors.append(f'entry {index} must start at {at:g} and end later')
        if len(text) > MAX_TEXT_CHARS:
            errors.append(f'entry {index} text must be at most {MAX_TEXT_CHARS} characters')
        tiled.append({'start_s': at, 'end_s': end, 'text': text})
        at = end
    if at != hi:
        errors.append(f'the last entry must end at {hi:g}')
    return tiled, errors


def read_map(project, asset):
    path, identity = map_path(project, asset)
    if source_problem(asset):
        return []
    try:
        data = json.loads(path.read_text())
        stretches = data['stretches']
        cells = [(stretch['start_s'], stretch['end_s']) for stretch in stretches]
        if (data['identity'] != identity or data['duration_s'] != asset.duration_s
                or cells != [cell for cell in grid(asset.duration_s) if cell in cells]
                or any(type(stretch['cost_usd']) not in (int, float)
                       or checked(stretch['entries'], *cell) != (stretch['entries'], [])
                       for stretch, cell in zip(stretches, cells))):
            return []
        return stretches
    except (OSError, ValueError, TypeError, KeyError):
        return []


def map_state(project, asset):
    stretches = read_map(project, asset)
    if len(stretches) == len(grid(asset.duration_s)):
        return {'state': 'mapped', 'done_s': asset.duration_s}
    return {'state': 'partial' if stretches else 'none',
            'done_s': sum(stretch['end_s'] - stretch['start_s'] for stretch in stretches)}


def _switched_off(project):
    from .broll_run import switched_off
    return switched_off(project)


def word_list(project):
    for folder in (Path(project).absolute(), *Path(project).absolute().parents):
        if (path := folder / 'sensitive-footage.json').exists():
            try:
                data = json.loads(path.read_text())
            except (OSError, ValueError) as exc:
                raise ValueError(f'The word list {path} cannot be read: {exc}') from exc
            if (not isinstance(data, dict) or set(data) - {'never_show', 'fine_to_show'}
                    or any(not isinstance(terms, list) or not all(isinstance(t, str) and t.strip() for t in terms)
                           for terms in data.values())):
                raise ValueError(f'The word list {path} must hold only "never_show" and "fine_to_show" lists of words.')
            return {'never_show': data.get('never_show', []), 'fine_to_show': data.get('fine_to_show', [])}
    return None


def _edge(text, at):
    return (at in (0, len(text)) or not text[at - 1].isalnum() or not text[at].isalnum()
            or text[at - 1].islower() and text[at].isupper())


def _hits(term, text):
    return [(m.start(1), m.end(1)) for m in re.finditer(f'(?=({re.escape(term)}))', text, re.IGNORECASE)
            if _edge(text, m.start(1)) and _edge(text, m.end(1))]


def never_shown(words, text):
    fine = [hit for term in words['fine_to_show'] for hit in _hits(term, text)]
    return [term for term in dict.fromkeys(words['never_show'])
            if any(not any(lo <= start and end <= hi for lo, hi in fine) for start, end in _hits(term, text))]


def _tagged(item, words):
    return {**item, 'never_show': hits} if words and (hits := never_shown(words, item['text'])) else item


def load_maps(project, media):
    off, words = _switched_off(project), word_list(project)
    return {entry.asset.id: [_tagged(item, words) for stretch in stretches for item in stretch['entries']]
            for entry in media.values()
            if entry.role == 'screencast' and entry.id not in off
            and len(stretches := read_map(project, entry.asset)) == len(grid(entry.asset.duration_s))}


def saved_maps(project, media):
    words, maps, complete = word_list(project), {}, set()
    for entry in media.values():
        if entry.role == 'screencast':
            stretches = read_map(project, entry.asset)
            maps[entry.asset.id] = [_tagged(item, words) for stretch in stretches for item in stretch['entries']]
            if len(stretches) == len(grid(entry.asset.duration_s)):
                complete.add(entry.asset.id)
    return maps, complete


def redactions(words, layout, maps, complete, files, timebase):
    rows, used = [], set()
    shown = {track['id'] for track in layout['tracks'] if track['kind'] == 'video' and track['visible']}
    for clip in layout['clips']:
        if (clip['kind'] != 'video' or clip['track_id'] not in shown or not clip['visible'] or clip['suppressed']
                or clip['asset_id'] not in files):
            continue
        used.add(aid := clip['asset_id'])
        lo, hi, first, frames = clip['source_in_s'], clip['source_out_s'], clip['start_frame'], clip['duration_frames']
        for item in maps.get(aid, ()):
            if item.get('never_show') and (a := max(lo, item['start_s'])) < (b := min(hi, item['end_s'])):
                at = [max(first, math.floor(first + (a - lo) / (hi - lo) * frames)),
                      min(first + frames, math.ceil(first + (b - lo) / (hi - lo) * frames))]
                rows.append({'clip_id': clip['id'], 'file': files[aid], 'timeline_frames': at,
                             'timeline_s': [round(frame / timebase, 3) for frame in at], 'source_s': [round(a, 3), round(b, 3)],
                             'never_show': item['never_show'], 'screen': item['text']})
    return {**words, 'unmapped': sorted({files[aid] for aid in used if aid not in complete}),
            'redactions': sorted(rows, key=lambda row: row['timeline_frames'][0])}


def _tenths(seconds):
    return f'{math.floor(seconds * 10 + 1e-9) / 10:.1f}'


def _clock(seconds):
    tenths = math.floor(seconds * 10 + 1e-9)
    return f'{tenths // 600}:{tenths % 600 // 10:02}.{tenths % 10}'


def map_text(maps, assets, *, readable=False):
    stamp = _clock if readable else _tenths
    blocks = []
    for aid, entries in maps.items():
        lines = [f"{stamp(item['start_s'])}-{stamp(item['end_s'])} {item['text']}"
                 + (f" [never show: {', '.join(item['never_show'])}]" if item.get('never_show') else '') for item in entries]
        if not readable:
            lines.insert(0, f'## {aid} ({_tenths(assets[aid].duration_s)} s)')
        blocks.append('\n'.join(lines))
    return '\n\n'.join(blocks)


def export_text(maps, assets):
    return '\n\n'.join(f'## {assets[aid].filename} ({_clock(assets[aid].duration_s)})\n'
                       + map_text({aid: entries}, assets, readable=True)
                       for aid, entries in maps.items()) + '\n'


def _jobs(project, entries):
    jobs, errors, paths = [], {}, set()
    for entry in entries:
        if problem := source_problem(entry.asset):
            errors[entry.id] = problem[1]
            continue
        if (path := map_path(project, entry.asset)[0]) in paths:
            continue
        paths.add(path)
        have = {stretch['start_s'] for stretch in read_map(project, entry.asset)}
        jobs.append((entry, [cell for cell in grid(entry.asset.duration_s) if cell[0] not in have]))
    return jobs, errors


def estimate(project, entries, provider='claude'):
    usd_per_s = None if provider == 'codex' else USD_PER_S
    off = _switched_off(project)
    jobs, _ = _jobs(project, [entry for entry in entries if entry.role == 'screencast' and entry.id not in off])
    files = []
    for entry, todo in jobs:
        if todo:
            seconds = sum(hi - lo for lo, hi in todo)
            files.append({'media_id': entry.id, 'seconds': seconds, 'stretches': len(todo),
                          'cost_usd': usd_per_s and seconds * usd_per_s})
    seconds = sum(item['seconds'] for item in files)
    return {'provider': provider, 'screencasts': len(files), 'seconds': seconds, 'stretches': sum(item['stretches'] for item in files),
            'cost_usd': usd_per_s and seconds * usd_per_s,
            'time_s': None if provider == 'codex' else max(MIN_WALL_S, seconds * WALL_PER_S) if files else 0,
            'files': files}


def _fingerprint(entry):
    stat = Path(entry.asset.path).stat()
    return stat.st_size, stat.st_mtime


def _watch(asset, lo, hi, cancel, executable, provider, model):
    count = math.ceil((hi - lo) / EVERY_S)
    shown, logs = set(), []
    with tempfile.TemporaryDirectory(prefix='graycut-footage-') as directory:
        def call(name, arguments):
            if name == 'footage_frames':
                start = arguments.get('start')
                if type(start) not in (int, float) or not _finite(start):
                    raise ValueError('start must be a number of seconds')
                first = min(count - 1, max(0, math.floor((start - lo) / EVERY_S + 1e-6)))
                content = []
                if not set(range(first, min(first + MAX_IMAGES, count))) <= shown:
                    result = inspect_frames(asset, lo + first * EVERY_S, hi, directory, cancel,
                                            fps=1 / EVERY_S, uncropped_width=WIDTH)
                    content = result['content']
                    shown.update(range(first, first + len(result['inspected'])))
                unseen = [index for index in range(count) if index not in shown]
                reply = {'next_start': lo + unseen[0] * EVERY_S if unseen else None}
            else:
                tiled, errors = checked(arguments.get('entries'), lo, hi)
                if any(index not in shown for index in range(count)):
                    errors = [UNSEEN]
                if not errors:
                    logs.append(tiled)
                reply, content = {'valid': not errors, 'errors': errors}, []
            return {'content': [{'type': 'text', 'text': json.dumps(reply)}, *content]}

        result = run_provider(provider, PROMPT.format(lo=lo, hi=hi), TOOLS, call, model=model,
                              executable=executable, effort=EFFORT, timeout=TIMEOUT_S, cancel=cancel)
    return (logs[-1] if logs else None), float(result.get('total_cost_usd') or 0)


def map_footage(project, entries, cancel, progress=lambda event: None, executable=None, most=None,
                provider='claude'):
    started, model = time.monotonic(), CODEX_MODEL if provider == 'codex' else MODEL
    entries = [entry for entry in entries if entry.role == 'screencast']
    off = _switched_off(project)
    jobs, errors = _jobs(project, [entry for entry in entries if entry.id not in off])
    prints = {entry.id: _fingerprint(entry) for entry, _ in jobs}
    total = sum(len(todo) for _, todo in jobs)
    lock, run = threading.Lock(), {'sessions': 0, 'done': 0, 'cost_usd': 0.0, 'error': None}
    if most is not None and total > most:
        run['error'], jobs = 'The footage changed after the cost question was shown', []

    def spent():
        return None if provider == 'codex' else run['cost_usd']

    def work(entry, lo, hi):
        try:
            with lock:
                if run['error'] or cancel.cancelled() or entry.id in _switched_off(project):
                    return
                run['sessions'] += 1
            tiled, cost = _watch(entry.asset, lo, hi, cancel, executable, provider, model)
            with lock:
                run['cost_usd'] += cost
                if tiled is None:
                    raise ValueError(f'{lo:g}-{hi:g} s: the model ended without a valid log')
                if _fingerprint(entry) != prints[entry.id]:
                    raise ValueError(CHANGED)
                path, identity = map_path(project, entry.asset)
                stretches = sorted([*(stretch for stretch in read_map(project, entry.asset) if stretch['start_s'] != lo),
                                    {'start_s': lo, 'end_s': hi, 'cost_usd': cost, 'model': model, 'entries': tiled}],
                                   key=lambda stretch: stretch['start_s'])
                cancel.commit(lambda: atomic_write(path, {'identity': identity, 'duration_s': entry.asset.duration_s,
                                                          'stretches': stretches}))
                run['done'] += 1
                progress({'media_id': entry.id, 'duration_s': entry.asset.duration_s,
                          'done_s': sum(stretch['end_s'] - stretch['start_s'] for stretch in stretches),
                          'stretches_done': run['done'], 'stretches_total': total, 'cost_usd': spent()})
        except Cancelled:
            return
        except Exception as exc:
            with lock:
                errors.setdefault(entry.id, str(exc) or type(exc).__name__)
                run['error'] = run['error'] or errors[entry.id]

    with ThreadPoolExecutor(PARALLEL) as pool:
        for entry, todo in jobs:
            for lo, hi in todo:
                pool.submit(work, entry, lo, hi)
    cancel.check()
    off, files = _switched_off(project), []
    for entry in entries:
        if entry.id in off:
            files.append({'media_id': entry.id, 'state': 'off', 'done_s': 0, 'duration_s': entry.asset.duration_s,
                          'error': None})
            continue
        state, error = map_state(project, entry.asset), errors.get(entry.id)
        if error is None and state['state'] != 'mapped' and run['error']:
            error = f"Stopped after another screencast failed: {run['error']}"
        files.append({'media_id': entry.id, **state, 'duration_s': entry.asset.duration_s, 'error': error})
    return {'files': files, 'error': run['error'], 'sessions': run['sessions'], 'cost_usd': spent(),
            'elapsed_s': time.monotonic() - started}
