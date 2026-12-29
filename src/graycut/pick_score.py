from __future__ import annotations

import io
import json
import shutil
import tempfile
from collections import defaultdict
from pathlib import Path

TOLERANCE_S = 5.0
RATE = 30
SKIPPED = ('export-assets', 'exports', 'preview-audio', 'frames', 'history', 'screencasts')
OUTCOMES = ('same_s', 'other_moment_s', 'other_file_s', 'no_pick_s', 'no_narration_s')


def _mix(a, b, share):
    return a + (b - a) * share


def _at(row, t, lo, hi):
    return _mix(row[lo], row[hi], (t - row['start_s']) / (row['end_s'] - row['start_s']))


def cut(narration, shots):
    result = []
    for line in sorted(narration, key=lambda row: row['start_s']):
        edges = sorted({line['start_s'], line['end_s'], *(edge for shot in shots for edge in (shot['start_s'], shot['end_s'])
                                                          if line['start_s'] < edge < line['end_s'])})
        for a, b in zip(edges, edges[1:]):
            result.append({
                'take': line['take'], 'take_in_s': round(_at(line, a, 'take_in_s', 'take_out_s'), 3),
                'take_out_s': round(_at(line, b, 'take_in_s', 'take_out_s'), 3), 'seconds': round(b - a, 3),
                'picks': [{'file': shot['file'], 'source_in_s': round(_at(shot, a, 'source_in_s', 'source_out_s'), 3),
                           'source_out_s': round(_at(shot, b, 'source_in_s', 'source_out_s'), 3)}
                          for shot in shots if shot['start_s'] <= a and b <= shot['end_s']]})
    return result


def narration_rows(layout, assets):
    from .tracks import semantic_origin
    return [{'take': assets[clip['asset_id']].sha256, 'start_s': clip['start_frame'] / RATE,
             'end_s': (clip['start_frame'] + clip['duration_frames']) / RATE, 'take_in_s': clip['source_in_s'],
             'take_out_s': clip['source_in_s'] + clip['duration_frames'] / RATE * clip['speed']}
            for clip in layout['clips'] if clip['kind'] == 'audio' and semantic_origin(clip)['kind'] == 'segment']


def shot_rows(layout, assets):
    shown = {track['id'] for track in layout['tracks'] if track['visible']}
    return [{'file': assets[clip['asset_id']].sha256, 'start_s': clip['start_frame'] / RATE,
             'end_s': (clip['start_frame'] + clip['duration_frames']) / RATE, 'source_in_s': clip['source_in_s'],
             'source_out_s': clip['source_in_s'] + clip['duration_frames'] / RATE * clip['speed']}
            for clip in layout['clips'] if clip['kind'] == 'video' and clip['policy'] == 'screencast'
            and clip['visible'] and clip['opacity'] > 0 and clip['track_id'] in shown]


def pieces(layout, assets):
    return cut(narration_rows(layout, assets), shot_rows(layout, assets))


def score(reference, candidate):
    by_take = defaultdict(list)
    for piece in candidate:
        by_take[piece['take']].append(piece)
    seconds = dict.fromkeys(OUTCOMES, 0.0)
    for piece in reference:
        if not piece['picks']:
            continue
        steps = max(1, round(piece['seconds'] * RATE))
        for step in range(steps):
            share = (step + .5) / steps
            t = _mix(piece['take_in_s'], piece['take_out_s'], share)
            wanted = [(pick['file'], _mix(pick['source_in_s'], pick['source_out_s'], share)) for pick in piece['picks']]
            found = [other for other in by_take[piece['take']] if other['take_in_s'] <= t < other['take_out_s']]
            got = [(pick['file'], _mix(pick['source_in_s'], pick['source_out_s'],
                                       (t - other['take_in_s']) / (other['take_out_s'] - other['take_in_s'])))
                   for other in found for pick in other['picks']]
            if any(a == b and abs(x - y) <= TOLERANCE_S + 1e-6 for a, x in wanted for b, y in got):
                outcome = 'same_s'
            elif any(a == b for a, _ in wanted for b, _ in got):
                outcome = 'other_moment_s'
            elif got:
                outcome = 'other_file_s'
            else:
                outcome = 'no_pick_s' if found else 'no_narration_s'
            seconds[outcome] += piece['seconds'] / steps
    covered = sum(seconds.values())
    if not covered:
        raise ValueError('The reference covers no narration')
    return {'covered_s': round(covered, 1), **{key: round(value, 1) for key, value in seconds.items()},
            'score': round(100 * seconds['same_s'] / covered, 1)}


def open_cut(project, cursor=None, engine=None):
    from .asr import DEFAULT_ENGINE
    from .edits import replay_edits
    from .server import Server
    from .tracks import default_layout
    with tempfile.TemporaryDirectory(prefix='graycut-pick-score-') as scratch:
        copy = Path(scratch) / Path(project).resolve().name
        shutil.copytree(project, copy, ignore=shutil.ignore_patterns(*SKIPPED))
        meta = json.loads((copy / 'project.json').read_text())
        server = Server(io.StringIO())
        server._select_engine(engine or DEFAULT_ENGINE)
        server.m_project_open({'project': str(copy), 'inputs': meta['inputs'],
                               'script': str(copy / meta['script']) if meta.get('script') else None,
                               'vocabulary': meta.get('vocabulary') or ''})
        server._align()
        state, history = server._last, server._session.history
        if cursor is not None:
            if not 0 <= cursor <= len(history.ops):
                raise ValueError(f'--cursor must be between 0 and {len(history.ops)}')
            state = replay_edits(state.base, history.ops[:cursor], state.ctx)
        return state.layout or default_layout(state.segments, state.overlays, state.assets), state.assets


def project_pieces(project, cursor=None, engine=None):
    return pieces(*open_cut(project, cursor, engine))


def load_pieces(path):
    data = json.loads(Path(path).read_text())
    if not isinstance(data, dict) or data.get('schema_version') != 1 or not isinstance(data.get('pieces'), list):
        raise ValueError(f'{path} is not a version 1 pick file')
    return data['pieces']


def report(result):
    lines = [f"Score: {result['score']:.1f}% of {result['covered_s']:.1f} reference seconds show the same footage "
             f"within {TOLERANCE_S:g} s"]
    lines += [f"  {label}: {result[key]:.1f} s" for key, label in zip(OUTCOMES, (
        'same footage', 'same file, another moment', 'another file', 'no screencast', 'narration not in this cut'))]
    return '\n'.join(lines)
