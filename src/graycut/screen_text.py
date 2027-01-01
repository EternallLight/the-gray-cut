from __future__ import annotations

import json
import math
from pathlib import Path

from .broll_inset import _finite
from .broll_media import source_problem
from .store import atomic_write

VERSION = 1
KINDS = {'key': 'Possible key on screen', 'assignment': 'Possible password or token on screen',
         'email': 'Possible email address on screen', 'long-string': 'Possible secret code on screen'}
SAMPLE_S, JOIN_S, SAME_PLACE = 0.25, 0.5, 0.3
NOTHING_FOUND = 'No private text found in the frames checked.'


def _path(project, asset):
    return Path(project) / 'cache' / 'screen-text' / f'{asset.sha256}.json'


def _checked(hits, lo, hi):
    for hit in hits if isinstance(hits, list) else [None]:
        box = hit.get('box') if isinstance(hit, dict) else None
        if (not isinstance(box, dict) or set(hit) != {'kind', 'start_s', 'end_s', 'box'}
                or set(box) != {'x', 'y', 'width', 'height'} or not isinstance(hit['kind'], str) or hit['kind'] not in KINDS
                or not all(_finite(value) for value in (hit['start_s'], hit['end_s'], *box.values()))
                or not lo <= hit['start_s'] <= hit['end_s'] <= hi
                or min(box['x'], box['y']) < 0 or min(box['width'], box['height']) <= 0
                or max(box['x'] + box['width'], box['y'] + box['height']) > 1.001):
            raise ValueError('A screen text hit holds only a kind, its times and its box')
    return hits


def _merged(ranges):
    merged = []
    for lo, hi in sorted(ranges):
        if merged and lo <= merged[-1][1] + 1e-3:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    return merged


def _left(ranges, done):
    for start, end in done:
        ranges = [[a, b] for lo, hi in ranges for a, b in ((lo, min(hi, start)), (max(lo, end), hi)) if b - a > 1e-3]
    return ranges


def _same_place(a, b):
    width = min(a['x'] + a['width'], b['x'] + b['width']) - max(a['x'], b['x'])
    height = min(a['y'] + a['height'], b['y'] + b['height']) - max(a['y'], b['y'])
    return min(width, height) > 0 and width * height >= SAME_PLACE * min(a['width'] * a['height'], b['width'] * b['height'])


def _around(a, b):
    x, y = min(a['x'], b['x']), min(a['y'], b['y'])
    return {'x': x, 'y': y, 'width': max(a['x'] + a['width'], b['x'] + b['width']) - x,
            'height': max(a['y'] + a['height'], b['y'] + b['height']) - y}


def _joined(hits, scanned):
    joined = []
    for hit in sorted(hits, key=lambda hit: hit['start_s']):
        for seen in joined:
            if (seen['kind'] == hit['kind'] and hit['start_s'] - seen['end_s'] < JOIN_S
                    and not _left([[seen['end_s'], hit['start_s']]], scanned)
                    and _same_place(seen['box'], hit['box'])):
                seen.update(end_s=max(seen['end_s'], hit['end_s']), box=_around(seen['box'], hit['box']))
                break
        else:
            joined.append(dict(hit))
    return joined


def _load(project, asset):
    try:
        data = json.loads(_path(project, asset).read_text())
        scanned = [[lo, hi] for lo, hi in data['scanned'] if _finite(lo) and _finite(hi)]
        if data['version'] == VERSION:
            return scanned, _checked(data['hits'], 0, math.inf)
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return [], []


def save_screen_text(project, asset, start_s, end_s, hits):
    if not (_finite(start_s) and _finite(end_s) and 0 <= start_s < end_s <= asset.duration_s + 0.1):
        raise ValueError('The checked range lies outside the screencast')
    _checked(hits, start_s, end_s)
    if problem := source_problem(asset):
        raise ValueError(problem[1])
    scanned, saved = _load(project, asset)
    scanned = _merged([*scanned, [start_s, end_s]])
    atomic_write(_path(project, asset), {'version': VERSION, 'scanned': scanned, 'hits': _joined([*saved, *hits], scanned)})


def _shown(layout, media):
    assets = {entry.asset.id: entry.asset for entry in media.values() if entry.role in ('screencast', 'video')}
    tracks = {track['id'] for track in layout['tracks'] if track['kind'] == 'video' and track['visible']}
    return [(clip, assets[clip['asset_id']]) for clip in sorted(layout['clips'], key=lambda clip: clip['start_frame'])
            if clip['kind'] == 'video' and clip['track_id'] in tracks and clip['visible'] and not clip['suppressed']
            and clip['asset_id'] in assets]


def screen_text_hits(project, layout, media, timebase):
    rows = []
    for clip, asset in _shown(layout, media):
        lo, hi, first, frames = clip['source_in_s'], clip['source_out_s'], clip['start_frame'], clip['duration_frames']
        for hit in _load(project, asset)[1]:
            # Text can appear up to one sample before it is first seen.
            start, end = max(lo, hit['start_s'] - SAMPLE_S), min(hi, hit['end_s'])
            if start >= end:
                continue
            seen = min(max(lo, hit['start_s']), end)
            a, b, c = (first + (at - lo) / (hi - lo) * frames for at in (start, end, seen))
            at = [math.floor(a + 1e-6), math.ceil(b - 1e-6)]
            place = ':'.join(f'{value:.3f}' for value in (hit['start_s'], hit['end_s'], hit['box']['x'], hit['box']['y']))
            key = f"private-text:{asset.sha256[:12]}:{hit['kind']}:{place}:{clip['id']}"
            rows.append({'key': key, 'at_s': round(min(math.ceil(c - 1e-6), first + frames - 1) / timebase, 3),
                         'clip_id': clip['id'], 'file': asset.filename, 'timeline_frames': at,
                         'timeline_s': [round(frame / timebase, 3) for frame in at],
                         'source_s': [round(start, 3), round(end, 3)], 'kind': hit['kind'], 'box': hit['box']})
    return sorted(rows, key=lambda row: row['at_s'])


def screen_text_state(project, layout, media, timebase, reviewed):
    assets, ranges = {}, {}
    for clip, asset in _shown(layout, media):
        assets[asset.id] = asset
        ranges.setdefault(asset.id, []).append([clip['source_in_s'], clip['source_out_s']])
    sources, warnings = [], []
    for aid, asset in assets.items():
        left = _left(_merged(ranges[aid]), _load(project, asset)[0])
        if left:
            problem = source_problem(asset)
            warnings.append(f'{asset.filename} was not fully checked for private text.' + (f' {problem[1]}.' if problem else ''))
            if not problem:
                sources.append({'asset_id': aid, 'path': asset.path, 'sha256': asset.sha256,
                                'ranges': left})
    rows = screen_text_hits(project, layout, media, timebase)
    if count := sum(row['key'] not in reviewed for row in rows):
        warnings.insert(0, f'{count} possible private text {"hit is" if count == 1 else "hits are"} not reviewed. '
                           f'Open Review to check {"it" if count == 1 else "them"}.')
    return {'sources': sources, 'warnings': warnings, 'note': NOTHING_FOUND if assets and not rows and not warnings else None}
