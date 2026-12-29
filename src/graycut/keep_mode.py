import hashlib
import json
import math
from dataclasses import asdict, replace

from .broll_run import result_path
from .broll_timeline import OVERLAY_KINDS, OverlayClip, _decode_clip, ripple_shifted
from .script_norm import normalize_script
from .sequences import BROLL_RUNS, COVERAGE, MAIN, sequence_path
from .visual_brief import parse_plan


def _run_status(directory):
    try:
        events = [json.loads(line) for line in (directory/'events.jsonl').read_text().splitlines()]
        return next((e.get('status') for e in reversed(events) if e.get('type') == 'run_end'), None)
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _counted_runs(project, history, sequence):
    active = {op.get('run_id') for op in history.active}
    keeps = {op.get('keep_run_id') for op in history.active}
    for directory in sequence_path(project, sequence, BROLL_RUNS).glob('*'):
        try:
            result = result_path(project, directory.name, sequence)
            capture = json.loads((result.parent/'capture.json').read_bytes())
            kind = capture.get('mode', 'plan' if capture.get('coverage_plan', {}).get('reason') ==
                               'This run makes the plan' else 'fill')
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        if kind not in ('plan', 'fill', 'keep'):
            continue
        status = _run_status(directory)
        counts = (kind in ('plan', 'fill') and status == 'committed' and directory.name in active
                  or kind == 'plan' and status == 'planned'
                  or kind == 'keep' and (directory.name in keeps or status == 'nothing_placed'
                                         and not result.exists()))
        if counts:
            yield capture


def seen_assets(project, history, section_ids, sequence=MAIN):
    seen = {sid: set() for sid in section_ids}
    has_runs = False
    for capture in _counted_runs(project, history, sequence):
        has_runs = True
        if 'section_assets' in capture:
            by_section = capture['section_assets']
        else:
            try:
                sections = [s['id'] for s in capture['sections']] if 'sections' in capture else seen
                assets = [s['asset_id'] for s in capture['source_labels']]
                by_section = dict.fromkeys(sections, assets)
            except (TypeError, KeyError):
                continue
        if not isinstance(by_section, dict):
            continue
        for sid in seen.keys() & by_section.keys():
            try:
                seen[sid].update(by_section[sid])
            except TypeError:
                continue
    return seen, has_runs


def effective_plan(project, history, script_bytes, sequence=MAIN):
    try:
        raw = sequence_path(project, sequence, COVERAGE).read_bytes()
        data = json.loads(raw)
        span_ids = {s.span_id for s in normalize_script(script_bytes.decode('utf-8'))[0]}
        passages = parse_plan(data, script_bytes, span_ids)
    except (OSError, ValueError, TypeError):
        return None
    sha = hashlib.sha256(raw).hexdigest()
    for op in history.active:
        if not op.get('keep_run_id'):
            continue
        try:
            keep = json.loads((result_path(project, op['keep_run_id'], sequence).parent/'keep.json').read_bytes())
            if keep['coverage_sha256'] != sha:
                continue
            parsed = parse_plan({**data, 'passages': keep['passages']}, script_bytes, span_ids)
            for identity, passage in parsed.items():
                if identity not in keep.get('placed', keep['resolved']):
                    continue
                if identity in keep['resolved']:
                    passage = {k: v for k, v in passage.items() if k != 'record'}
                else:
                    if passage['verdict'] == 'screencast' or passages.get(identity, {}).get('verdict') == 'weak':
                        passage = {**passage, 'verdict': 'weak'}
                    if passages.get(identity, {}).get('record') and not passage.get('record'):
                        passage = {**passage, 'record': passages[identity]['record']}
                passages[identity] = passage
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return {**data, 'passages': [passages[i] for i in sorted(passages)]}


def recorded_clips(project, history, extra_moves=()):
    result = {}
    def remember(clips, prefix=''):
        for clip in clips:
            identity = prefix+clip['clip_id']
            if not prefix and identity not in result:
                continue
            result[identity] = {**(asdict(_decode_clip(clip)) if prefix else result[identity]),
                                **clip}
            result[identity]['track_id'] = clip.get('track_id') or result[identity].get('track_id') or 'v2'
    for op in history.active:
        for edit in op['ops'] if op['kind'] == 'group' else [op]:
            if edit['kind'] not in {*OVERLAY_KINDS, 'timeline_edit'}:
                continue
            for step in edit['steps'] if edit.get('action') == 'batch' else [edit]:
                for identity in [step.get('clip_id'), *step.get('clip_ids', [])]:
                    if identity:
                        key = 'overlay:'+identity if edit['kind'] in OVERLAY_KINDS else identity.removeprefix('audio:')
                        result.pop(key, None)
        if op['kind'] == 'broll_replace':
            remember(op['clips'], 'overlay:')
        elif op['kind'] == 'media_add':
            remember([clip for clip in op.get('clips', []) if clip.get('kind', 'screencast') == 'screencast'
                      and clip.get('run_id') and 'overlay:' + clip['clip_id'] in result], 'overlay:')
        elif op['kind'] == 'screencast_update':
            remember(op['moves'])
            for trim in op.get('trims', []):
                if trim['clip_id'] not in result:
                    continue
                for piece in trim['pieces']:
                    result[piece['clip_id']] = dict(result[trim['clip_id']])
                remember(trim['pieces'])
            remember(op.get('clips', []), 'overlay:')
            remember(op.get('fill', {}).get('clips', []), 'overlay:')
            for effect in op['effects']:
                if effect['clip_id'] in result:
                    result[effect['clip_id']].update(effect)
    remember(extra_moves)
    return result


def match_confidence(project, clip_id, sequence=MAIN):
    try:
        root = clip_id.split('~', 1)[0]
        prefix, kind, run, section, number, index, part = root.split(':')
        if (prefix, kind, section) != ('overlay', 'broll', 'section'):
            return 'confident'
        path = result_path(project, run, sequence)
        keep = path.parent/'keep.json'
        data = json.loads((keep if keep.exists() else path).read_bytes())
        result = next(r for r in data['results'] if r['section_id'] == 'section:'+number)
        return result['draft']['matches'][int(index)].get('confidence', 'confident')
    except (OSError, ValueError, TypeError, KeyError, IndexError, StopIteration):
        return 'confident'


def _matches_recorded_timing(view, saved, components):
    if abs(view['source_in_s']-saved['source_in_s']) > 1e-6:
        return False
    extra_frames = view['duration_frames']-saved['duration_frames']
    extra_source = view['source_out_s']-saved['source_out_s']
    same_length = extra_frames == 0 and abs(extra_source) <= 1e-6
    if same_length and view['start_frame'] == saved['start_frame']:
        return True
    return ripple_shifted(components) and (
        same_length or extra_frames > 0 and abs(extra_source-extra_frames*view['speed']/30) <= 1e-6)


def unedited_clips(project, history, views, extra_moves=(), layout=None):
    recorded = recorded_clips(project, history, extra_moves)
    components = {c['id']: c for c in layout['clips']} if layout is not None else {}
    baseline = {c['id']: c for c in layout.get('baseline', {}).get('clips', [])} if layout is not None else {}
    protected_tracks = {t['id'] for t in layout['tracks'] if t['locked'] or t['muted']
                        or not t['visible'] or t['gain_db'] != 0} if layout is not None else set()
    audio_fields = ('track_id', 'suppressed', 'audio_fade_in_frames', 'audio_fade_out_frames')
    settings = ('speed', 'opacity', 'visible', 'effects', 'talking_head')
    return {v['id'] for v in views if v['origin'] == 'ai' and not v.get('keyframes') and v.get('motion') is None
            and not any(components.get(i, {}).get('hand_edited') for i in [v['id'], *v['audio']])
            and v['id'] in recorded
            and all(v[k] == recorded[v['id']][k] for k in settings)
            and not any(components.get(v['id'], {}).get(k, 0) for k in ('video_fade_in_frames', 'video_fade_out_frames'))
            and (layout is None or components[v['id']].get('link_id') == v['id'])
            and (layout is None or {i for i, c in baseline.items() if c['kind'] == 'audio' and c.get('link_id') == v['id']} == set(v['audio']))
            and v['track_id'] not in protected_tracks
            and (layout is None or v['track_id'] == recorded[v['id']]['track_id'])
            and all(i in components and components[i]['track_id'] not in protected_tracks and components[i].get('suppressed') and all(components[i].get(k) == baseline.get(i, {}).get(k)
                    for k in audio_fields) and all(components[i][k] == v[k] for k in
                    ('start_frame', 'duration_frames', 'source_in_s', 'source_out_s', 'speed')) for i in v['audio'])
            and _matches_recorded_timing(v, recorded[v['id']], [components[i] for i in [v['id'], *v['audio']]]
                                         if layout is not None else [])}


def unedited_weak(project, history, views, extra_moves=(), layout=None, sequence=MAIN):
    return {i for i in unedited_clips(project, history, views, extra_moves, layout)
            if match_confidence(project, i, sequence) == 'weak'}


def occupied(layout, overlays, timebase=30):
    if layout is None:
        return [('overlay:'+c.clip_id, c.start_frame, c.end_frame) for c in overlays]
    from .tracks import narration_segments
    narration_kinds = {'speech', 'source'}
    audio_by_asset = {}
    for audio in narration_segments(layout, []):
        if audio.kind in narration_kinds:
            audio_by_asset.setdefault(audio.asset_id, []).append(audio)
    blocked = []
    for clip in layout['clips']:
        if clip['kind'] != 'video':
            continue
        start = clip['start_frame']
        end = start + clip['duration_frames']
        aligned = []
        if clip['origin_kind'] == 'segment' and clip['track_id'] == 'v1' and clip['policy'] in narration_kinds:
            for audio in audio_by_asset.get(clip['asset_id'], []):
                lo = audio.timeline_start_frame
                hi = lo + audio.timeline_duration_frames
                source_at_start = audio.source_in_s + (start-lo)*audio.timeline_speed/timebase
                if lo < end and start < hi and math.isclose(audio.timeline_speed, clip['speed']) and math.isclose(
                        source_at_start, clip['source_in_s'], rel_tol=0, abs_tol=1e-6):
                    aligned.append((lo, hi))
        blocked.extend((clip['id'], a, b) for a, b in _subtract([(start, end)], aligned))
    return blocked


def _subtract(pieces, ranges):
    for start, end in ranges:
        pieces = [(a, b) for lo, hi in pieces for a, b in ((lo, min(hi, start)), (max(lo, end), hi)) if a < b]
    return pieces


def open_ranges(sentences, occupied, weak_ids):
    return {i: _subtract([(a, b)], [(lo, hi) for identity, lo, hi in occupied if identity not in weak_ids])
            for _, i, a, b in sentences}


def candidate_sentences(plan, sections, estimates):
    passages = {p['span_id']: p for p in plan['passages']}
    return [(s.id, i, *estimates[i]) for s in sections for i in s.span_ids if i in estimates and i in passages
            and (passages[i]['verdict'] == 'weak' or passages[i].get('record'))]


def sentence_maps(estimates, spoken):
    from .screencast_update import time_map
    return {i: time_map({i: estimates[i]}, {i: spoken[i]}) for i in estimates if i in spoken
            and estimates[i][0] < estimates[i][1] and spoken[i][0] < spoken[i][1]}


def sentence_windows(ranges):
    narration = [(i, start, end) for i, pieces in ranges.items() for start, end in pieces]
    windows_by_span = {}
    for i, pieces in ranges.items():
        windows = []
        available = []
        for start, end in pieces:
            blockers = [(a, b) for j, a, b in narration if j != i and a < end and start < b]
            available.extend(_subtract([(start, end)], blockers))
        for lo, hi in sorted(available):
            if windows and lo <= windows[-1][1]+windows[-1][2]:
                a, b, offset = windows[-1]
                windows[-1] = (a, max(b, hi-offset), offset)
            else:
                cursor = windows[-1][1] if windows else 0
                windows.append((cursor, cursor+hi-lo, lo-cursor))
        if windows:
            windows_by_span[i] = windows
    return windows_by_span


def window_parts(start, end, windows):
    return [(max(start, a), min(end, b), offset) for a, b, offset in windows
            if max(start, a) < min(end, b)]


def map_picks(clips, mapping, occupied_real, weak_ids, assets, parts=None, windows=None):
    result, dropped = [], []
    parts = {} if parts is None else parts
    for clip in clips:
        start = round(mapping.to_real(clip.start_frame)) if mapping else clip.start_frame
        end = round(mapping.to_real(clip.end_frame)) if mapping else clip.end_frame
        end = min(end, start+math.floor((assets[clip.asset_id].duration_s-clip.source_in_s)*30/clip.speed+1e-7))
        pieces = _subtract([(max(0, start), end)] if end > max(0, start) else [],
                           [(a, b) for identity, a, b in occupied_real if identity not in weak_ids])
        if not pieces:
            dropped.append(clip.clip_id)
        root = clip.clip_id.rsplit(':', 1)[0]
        mapped = ([(a, b, 0) for a, b in pieces] if windows is None
                  else [part for a, b in pieces for part in window_parts(a, b, windows)])
        for a, b, offset in mapped:
            part = parts.get(root, 0)
            parts[root] = part+1
            source = clip.source_in_s+(a-start)*clip.speed/30
            result.append(replace(clip, clip_id=f'{root}:{part}', start_frame=a+offset, duration_frames=b-a,
                                  source_in_s=source, source_out_s=source+(b-a)*clip.speed/30))
    return result, dropped


def weak_trims(views, new_clips, weak_ids, run_id, timebase):
    trims = []
    for view in views:
        start, end = view['start_frame'], view['start_frame']+view['duration_frames']
        if view['id'] not in weak_ids:
            continue
        pieces = _subtract([(start, end)], [(c.start_frame, c.end_frame) for c in new_clips])
        if pieces == [(start, end)]:
            continue
        pieces = [(a, b) for a, b in pieces if (b-a)*2 >= timebase]
        for identity in [view['id'], *view['audio']]:
            geometry = []
            for index, (a, b) in enumerate(pieces):
                suffix = '' if index == 0 else f'~{run_id}:right' if index == 1 else f'~{run_id}:piece{index}'
                geometry.append(dict(clip_id=identity+suffix, start_frame=a, duration_frames=b-a,
                    source_in_s=view['source_in_s']+(a-start)*view['speed']/timebase,
                    source_out_s=view['source_in_s']+(b-start)*view['speed']/timebase))
            trims.append(dict(clip_id=identity, pieces=geometry))
    return trims


def hand_clips(layout, overlays):
    result = [replace(c, owner_section_id=None) for c in overlays if c.run_id is None]
    if layout is None:
        return result
    mirrored = {'overlay:'+c.clip_id for c in overlays}
    for c in layout['clips']:
        if c['kind'] != 'video' or c['origin_kind'] == 'segment' or c['id'] in mirrored:
            continue
        root = max((o for o in overlays if c['origin_id'] == o.clip_id or c['origin_id'].startswith(o.clip_id+'~')),
                   key=lambda o: len(o.clip_id), default=None)
        if c['origin_kind'] == 'placed' or root is None or root.run_id is None:
            result.append(OverlayClip(c['id'], c['asset_id'], c['source_in_s'], c['source_out_s'],
                c['start_frame'], c['duration_frames'], c['speed'], visible=c['visible'], kind=c['policy'],
                track_id=c['track_id']))
    return result
