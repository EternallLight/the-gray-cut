import hashlib
import json
import math
from bisect import bisect_left, bisect_right
from copy import deepcopy
from dataclasses import dataclass, replace

from .broll_run import apply_replace, result_path, validate_replace
from .broll_sections import parse_sections
from .broll_timeline import (OVERLAY_KINDS, _decode_clip, _frame, _number, _validate_effects,
                             edited_overlay_ids, ripple_shifted, validate_overlays)
from .script_norm import normalize_script
from .sequences import FIRST_CUT, MAIN, sequence_path
from .store import atomic_write
from .tracks import clamp_fades, cut_sound_fades, label, overlaps, validate_layout
from .visual_brief import estimate_times


def script_estimates(md):
    spans = normalize_script(md)[0]
    return {i: (round(a*30), round(b*30)) for i, (a, b) in estimate_times(parse_sections(md, spans), spans).items()}


def run_plan_sha(project, run_id, sequence=MAIN):
    try:
        directory = result_path(project, run_id, sequence).parent
        capture = json.loads((directory/'capture.json').read_text())
        if capture.get('planned_on') == 'cut':
            return None
        if capture.get('mode') in ('plan', 'keep'):
            sha = capture.get('script_sha256')
            return sha if isinstance(sha, str) and len(sha) == 64 and all(c in '0123456789abcdef' for c in sha) else None
        if capture.get('coverage_plan', {}).get('reason') == 'This run makes the plan':
            for line in (directory/'events.jsonl').read_text().splitlines():
                event = json.loads(line)
                if event.get('type') == 'run':
                    return hashlib.sha256(event['instructions'].split('\n\nScript:\n', 1)[1].encode('utf-8')).hexdigest()
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        pass
    return None


def screencast_clips(layout, overlays, media):
    assets = {e.asset.id for e in media if e.role == 'screencast'}
    if layout is None:
        return [dict(id='overlay:'+c.clip_id, asset_id=c.asset_id, track_id=c.track_id or c.kind,
                     start_frame=c.start_frame, duration_frames=c.duration_frames, source_in_s=c.source_in_s,
                     source_out_s=c.source_out_s, speed=c.speed, origin='ai' if c.run_id else 'hand',
                     run_id=c.run_id, effects=deepcopy(c.effects), motion=None, talking_head=c.talking_head,
                     opacity=c.opacity, visible=c.visible,
                     audio=[]) for c in overlays if c.asset_id in assets]
    parents = {c.clip_id: c for c in overlays}
    result = []
    for clip in layout['clips']:
        if clip['kind'] != 'video' or clip['asset_id'] not in assets:
            continue
        origin = clip.get('origin_id', '')
        parent = parents.get(origin)
        if parent is None:
            key = max((key for key in parents if origin.startswith(key+'~')), key=len, default=None)
            parent = parents.get(key)
        run_id = parent.run_id if clip['origin_kind'] == 'overlay' and parent else None
        result.append({**{k: deepcopy(clip[k]) for k in ('id', 'asset_id', 'track_id', 'start_frame',
                       'duration_frames', 'source_in_s', 'source_out_s', 'speed', 'talking_head', 'opacity', 'visible')},
                       'origin': 'ai' if run_id else 'hand', 'run_id': run_id,
                       'effects': deepcopy(clip.get('effects', [])), 'motion': deepcopy(clip.get('motion')),
                       'keyframes': deepcopy(clip.get('keyframes')),
                       'audio': [c['id'] for c in layout['clips'] if c['kind'] == 'audio'
                                 and clip.get('link_id') and c.get('link_id') == clip['link_id']]})
    return result


def write_first_cut(project, script_bytes, layout, overlays, media):
    path = sequence_path(project, MAIN, FIRST_CUT)
    if path.exists():
        return
    clips = screencast_clips(layout, overlays, media)
    atomic_write(path, dict(schema_version=1,
        script_sha256=hashlib.sha256(script_bytes).hexdigest() if script_bytes is not None else None,
        estimates={str(i): list(v) for i, v in script_estimates(script_bytes.decode('utf-8')).items()} if script_bytes else {},
        clips=[{**{k: c[k] for k in ('id', 'start_frame', 'duration_frames', 'origin', 'run_id')},
                'plan_sha256': run_plan_sha(project, c['run_id']) if c['origin'] == 'ai' else None} for c in clips]))


def estimate_basis(project, script_bytes, section_document, sequence=MAIN):
    path = sequence_path(project, sequence, FIRST_CUT)
    sha = hashlib.sha256(script_bytes).hexdigest() if script_bytes is not None else None
    snapshot = json.loads(path.read_text()) if path.exists() else None
    estimates = ({int(i): tuple(v) for i, v in snapshot['estimates'].items()} if snapshot is not None
                 else script_estimates(script_bytes.decode('utf-8')) if script_bytes else {})
    return dict(sha=snapshot['script_sha256'] if snapshot is not None else sha, estimates=estimates,
                snapshot=snapshot is not None, refusal='section_script' if section_document is not None else
                'script_changed' if snapshot is not None and sha != snapshot['script_sha256'] else None)


def stale_clips(project, views, basis, layout=None, operations=(), sequence=MAIN):
    snapshot = (json.loads(sequence_path(project, sequence, FIRST_CUT).read_text())
                if basis['snapshot'] else None)
    saved = {c['id']: c for c in snapshot['clips']} if snapshot is not None else {}
    components = {c['id']: c for c in layout['clips']} if layout is not None else {}
    edited = edited_overlay_ids(operations)
    overlay_cuts = {f"{op['id']}:{side}" for op in operations if op['kind'] in OVERLAY_KINDS
                    for side in ('left', 'right')}
    updates = [op for op in operations if op['kind'] == 'screencast_update']
    retimed = {move['clip_id'] for op in updates for move in op['moves']}
    retimed.update('overlay:'+identity for op in operations if op['kind'] == 'media_add'
                   for identity in op.get('remove_clip_ids', ()))
    trimmed = {piece['clip_id']: piece for op in updates for trim in op.get('trims', [])
               for piece in trim['pieces']}
    runs, result = {}, []
    for view in views:
        identity = view['id']
        members = [identity, *view['audio']]
        if any(i in retimed for i in members):
            continue
        entry = saved.get(identity)
        sha = entry.get('plan_sha256') if entry is not None else None
        if snapshot is None and view['origin'] == 'ai':
            run_id = view['run_id']
            if run_id not in runs:
                try:
                    sha = run_plan_sha(project, run_id, sequence)
                    clips = json.loads(result_path(project, run_id, sequence).read_text())['clips'] if sha else []
                    runs[run_id] = (sha, {'overlay:'+c['clip_id']: c for c in clips})
                except (OSError, ValueError, TypeError, KeyError):
                    runs[run_id] = (None, {})
            sha, clips = runs[run_id]
            entry = clips.get(identity)
        if entry is None:
            continue
        bounds = {k: entry[k] for k in ('start_frame', 'duration_frames')}
        if any(i in trimmed and any(trimmed[i][k] != value for k, value in bounds.items()) for i in members):
            continue
        if (all(view[k] == value for k, value in bounds.items()) or layout is not None
                and view['duration_frames'] >= bounds['duration_frames']
                and overlay_cuts.isdisjoint(identity.split('~')[1:])
                and not any(identity == target or identity.startswith(target+'~') for target in edited)
                and ripple_shifted([components[i] for i in members])):
            result.append({**deepcopy(view), **bounds, 'plan_sha256': sha})
    return result


@dataclass
class TimeMap:
    estimates: tuple
    real: tuple
    anchored: set

    @staticmethod
    def _map(frame, source, target):
        if frame <= source[0]:
            return float(frame+target[0]-source[0])
        if frame >= source[-1]:
            return float(frame+target[-1]-source[-1])
        i = bisect_right(source, frame)-1
        return target[i]+(frame-source[i])*(target[i+1]-target[i])/(source[i+1]-source[i])

    def to_real(self, frame):
        return self._map(frame, self.estimates, self.real)

    def to_estimate(self, frame):
        return self._map(frame, self.real, self.estimates)


def time_map(estimates, spoken):
    ids = sorted(estimates.keys() & spoken.keys())
    if not ids:
        return None
    tails, indices, previous = [], [], {}
    for i in ids:
        pos = bisect_left(tails, spoken[i][0])
        previous[i] = indices[pos-1] if pos else None
        if pos == len(tails):
            tails.append(spoken[i][0])
            indices.append(i)
        else:
            tails[pos], indices[pos] = spoken[i][0], i
    selected, i = [], indices[-1]
    while i is not None:
        selected.append(i)
        i = previous[i]
    selected.reverse()
    xs, ys = [], []
    for i, following in zip(selected, [*selected[1:], None]):
        start, end = estimates[i]
        real_start, real_end = spoken[i]
        xs.append(start)
        ys.append(real_start)
        if following is not None:
            if end >= estimates[following][0]:
                continue
            real_end = min(real_end, spoken[following][0])
        if end > start and real_end > real_start:
            xs.append(end)
            ys.append(real_end)
    return TimeMap(tuple(xs), tuple(ys), set(selected))


def plan_moves(views, stale, basis, spoken, layout, assets, locked_tracks, sections=(), unassigned=()):
    estimates = basis['estimates']
    mapping = time_map(estimates, spoken)
    spoken_ends = {estimates[i][1]: spoken[i][1] for i in mapping.anchored} if mapping else {}
    by_id = {v['id']: v for v in views}
    components = {c['id']: c for c in layout['clips']} if layout is not None else by_id
    candidates, removed, left = {}, set(), {}
    for clip in stale:
        identity = clip['id']
        reason = ('placed_by_hand' if clip['origin'] == 'hand' else basis['refusal'] or
                  ('other_script' if clip['plan_sha256'] is None or clip['plan_sha256'] != basis['sha'] else None) or
                  ('no_sentences' if mapping is None else None))
        if reason:
            left[identity] = reason
            continue
        estimated_end = clip['start_frame']+clip['duration_frames']
        spans = [i for i, (a, b) in estimates.items() if a < estimated_end and clip['start_frame'] < b]
        if spans and not any(i in spoken for i in spans):
            removed.add(identity)
        elif any(i in spoken and i not in mapping.anchored for i in spans):
            left[identity] = 'reordered'
        else:
            start = max(0, round(mapping.to_real(clip['start_frame'])))
            end = max(0, round(mapping.to_real(estimated_end)))
            end = min(end, spoken_ends.get(estimated_end, end))
            if end <= start:
                removed.add(identity)
            else:
                candidates[identity] = dict(clip_id=identity, start_frame=start, duration_frames=end-start,
                                            source_in_s=clip['source_in_s'], source_out_s=clip['source_out_s'])
    timing = ('start_frame', 'duration_frames', 'source_in_s', 'source_out_s')
    for identity in list(candidates.keys() | removed):
        linked_audio = by_id[identity]['audio']
        if any(components[i]['track_id'] in locked_tracks for i in [identity, *linked_audio]):
            reason = 'locked'
        elif any(components[i][k] != components[identity][k] for i in linked_audio for k in timing):
            reason = 'linked_audio_edited'
        else:
            continue
        candidates.pop(identity, None)
        removed.discard(identity)
        left[identity] = reason
    ordered = sorted(views, key=lambda c: (c['start_frame'], c['id']))
    previous = {}
    continuation = {}
    for clip in ordered:
        key = (clip['asset_id'], clip['id'].split('~', 1)[0])
        prior = previous.get(key)
        if prior is not None and math.isclose(prior['source_out_s'], clip['source_in_s'], abs_tol=1e-6, rel_tol=0):
            continuation[clip['id']] = prior['id']
        previous[key] = clip
    lengths = {i: m['duration_frames'] for i, m in candidates.items()}
    exhausted = set()
    while True:
        out_of_footage = []
        for clip in ordered:
            identity = clip['id']
            if identity not in candidates:
                continue
            move = candidates[identity]
            prior = continuation.get(identity)
            source_in = candidates[prior]['source_out_s'] if prior in candidates else clip['source_in_s']
            available = max(0, math.floor((assets[clip['asset_id']].duration_s-source_in)*30/clip['speed']+1e-8))
            length = min(lengths[identity], available)
            move.update(source_in_s=source_in, duration_frames=length,
                        source_out_s=source_in+length*clip['speed']/30)
            if length < lengths[identity]:
                out_of_footage.append(identity)
            if length < 1:
                exhausted.add(identity)
                candidates.pop(identity)
                removed.add(identity)
        moving = {i for identity in candidates for i in [identity, *by_id[identity]['audio']]}
        deleting = {i for identity in removed for i in [identity, *by_id[identity]['audio']]}
        blocked = set()
        for identity, move in candidates.items():
            for i in [identity, *by_id[identity]['audio']]:
                proposed = {**components[i], **move}
                if any(c['id'] not in moving | deleting and c['track_id'] == components[i]['track_id']
                       and overlaps(proposed, c) for c in components.values()):
                    blocked.add(identity)
        if not blocked:
            break
        for identity in blocked:
            candidates.pop(identity)
            left[identity] = 'blocked'
    joins = {(estimates[i][1], estimates[j][0]) for section in sections
             for i, j in zip(section.span_ids, section.span_ids[1:])
             if mapping is not None and i in mapping.anchored and j in mapping.anchored}
    if joins:
        narration = [*spoken.values(), *unassigned]
        estimated_bounds = {c['id']: (c['start_frame'], c['start_frame']+c['duration_frames']) for c in stale}
        landed = {i: move for identity, move in candidates.items() for i in [identity, *by_id[identity]['audio']]}
        continuing = {prior for identity, prior in continuation.items() if identity in candidates}
        previous_on_track = {}
        for clip in ordered:
            track = clip['track_id']
            prior = previous_on_track.get(track)
            previous_on_track[track] = clip
            if (prior is None or prior['id'] not in candidates or clip['id'] not in candidates
                    or prior['id'] in continuing or not all(c['visible'] and c['opacity'] > 0 for c in (prior, clip))
                    or (estimated_bounds[prior['id']][1], estimated_bounds[clip['id']][0]) not in joins):
                continue
            move = candidates[prior['id']]
            end = move['start_frame']+move['duration_frames']
            stop = candidates[clip['id']]['start_frame']
            source_out = move['source_in_s']+(stop-move['start_frame'])*prior['speed']/30
            if (end >= stop or source_out > assets[prior['asset_id']].duration_s+1e-8
                    or any(a < stop and end < b and a < b for a, b in narration)):
                continue
            tracks = {components[i]['track_id'] for i in [prior['id'], *prior['audio']]}
            gap = dict(start_frame=end, duration_frames=stop-end)
            if any(c['track_id'] in tracks and i not in deleting and overlaps(gap, landed.get(i, c))
                   for i, c in components.items()):
                continue
            move.update(duration_frames=stop-move['start_frame'], source_out_s=source_out)
    moves = [{**move, 'clip_id': i} for identity, move in candidates.items()
             for i in [identity, *by_id[identity]['audio']]]
    removals = [i for clip in ordered if clip['id'] in removed for i in [clip['id'], *clip['audio']]]
    report = dict(moved=list(candidates), removed=[c['id'] for c in ordered if c['id'] in removed],
                  out_of_footage=sorted(set(out_of_footage) | exhausted), left=[dict(clip_id=c['id'], filename=assets[c['asset_id']].filename,
                      start_frame=c['start_frame'], reason=left[c['id']]) for c in ordered if c['id'] in left])
    return moves, removals, report


def _ids(values):
    return (isinstance(values, list) and all(isinstance(i, str) and i for i in values)
            and len(values) == len(set(values)))


def validate_update(op):
    fields = {'kind', 'run_id', 'moves', 'removals', 'effects', 'results', 'failed', 'report', 'elapsed_s'}
    optional = {'keep_run_id', 'clips', 'trims', 'fill'}
    if (not isinstance(op, dict) or not fields <= set(op) or set(op)-fields-optional-{'id'}
            or op.get('kind') != 'screencast_update'):
        raise ValueError('Invalid screencast update fields')
    result_path('', op['run_id'])
    if 'keep_run_id' in op:
        result_path('', op['keep_run_id'])
    clips = op.get('clips', [])
    trims = op.get('trims', [])
    if not isinstance(clips, list) or not isinstance(trims, list):
        raise ValueError('Invalid screencast additions or trims')
    decoded = [_decode_clip(c) for c in clips]
    if (not _ids([c.clip_id for c in decoded]) or any(c.owner_section_id is None or
            c.run_id != op.get('keep_run_id', op['run_id']) for c in decoded)):
        raise ValueError('Invalid screencast addition origin')
    if 'fill' in op:
        if not isinstance(op['fill'], dict) or set(op['fill'])-{'section_ids', 'clips', 'results', 'failed'}:
            raise ValueError('Invalid screencast fill')
        validate_replace({**op['fill'], 'kind': 'broll_replace', 'run_id': op['run_id']})
    if not _number(op['elapsed_s']) or op['elapsed_s'] < 0:
        raise ValueError('Invalid screencast update elapsed time')
    if any(not isinstance(op[k], list) for k in ('moves', 'effects', 'results', 'failed')) or not _ids(op['removals']):
        raise ValueError('Invalid screencast update lists')
    for trim in trims:
        if not isinstance(trim, dict) or set(trim) != {'clip_id', 'pieces'} or not isinstance(trim['pieces'], list):
            raise ValueError('Invalid screencast trim')
    pieces = [p for t in trims for p in t['pieces']]
    for move in [*op['moves'], *pieces]:
        if (not isinstance(move, dict) or set(move) != {'clip_id', 'start_frame', 'duration_frames', 'source_in_s', 'source_out_s'}
                or not _frame(move['start_frame']) or not _frame(move['duration_frames'], 1)
                or not _frame(move['start_frame']+move['duration_frames'])
                or not all(_number(move[k]) for k in ('source_in_s', 'source_out_s'))
                or not 0 <= move['source_in_s'] < move['source_out_s']):
            raise ValueError('Invalid screencast move')
    moved = [m.get('clip_id') for m in op['moves']]
    if not _ids(moved+op['removals']+[t['clip_id'] for t in trims]) or not _ids([p['clip_id'] for p in pieces]):
        raise ValueError('Screencast moves and removals must name distinct clips')
    for effect in op['effects']:
        if not isinstance(effect, dict) or set(effect) != {'clip_id', 'effects', 'talking_head'} or type(effect['talking_head']) is not bool:
            raise ValueError('Invalid screencast effect fields')
        _validate_effects(effect['effects'])
    effected = [e['clip_id'] for e in op['effects']]
    if not _ids(effected) or set(effected) & set(op['removals']):
        raise ValueError('Screencast effects must name distinct remaining clips')
    for result in op['results']:
        if (not isinstance(result, dict) or set(result)-{'emphasis_warning', 'dropped_effects'} != {'section_id', 'clip_ids', 'effect_count'}
                or not _ids(result['clip_ids']) or not _frame(result['effect_count'])
                or 'emphasis_warning' in result and not isinstance(result['emphasis_warning'], str)
                or 'dropped_effects' in result and not _frame(result['dropped_effects'])):
            raise ValueError('Invalid screencast section result')
    for failed in op['failed']:
        if not isinstance(failed, dict) or set(failed) != {'section_id', 'error'} or not isinstance(failed['error'], str):
            raise ValueError('Invalid failed screencast section')
    if not _ids([r['section_id'] for r in op['results']+op['failed']]):
        raise ValueError('Screencast sections must be distinct')
    report = op['report']
    if (not isinstance(report, dict) or set(report) != {'moved', 'removed', 'out_of_footage', 'left'}
            or any(not _ids(report[k]) for k in ('moved', 'removed', 'out_of_footage')) or not isinstance(report['left'], list)):
        raise ValueError('Invalid screencast update report')
    reasons = {'placed_by_hand', 'other_script', 'script_changed', 'section_script', 'reordered', 'blocked',
               'locked', 'no_sentences', 'linked_audio_edited'}
    for item in report['left']:
        if (not isinstance(item, dict) or set(item) != {'clip_id', 'filename', 'start_frame', 'reason'}
                or not _ids([item['clip_id']]) or not isinstance(item['filename'], str)
                or not _frame(item['start_frame']) or not isinstance(item['reason'], str) or item['reason'] not in reasons):
            raise ValueError('Invalid screencast update reason')


def apply_update(layout, overlays, op, assets, timebase, media, frame_size=None):
    validate_update(op)
    eligible = {i for c in screencast_clips(layout, overlays, media) for i in [c['id'], *c['audio']]}
    moves = {m['clip_id']: m for m in op['moves']}
    effects = {e['clip_id']: e for e in op['effects']}
    removals = set(op['removals'])
    trims = {t['clip_id']: t['pieces'] for t in op.get('trims', [])}
    if not (moves.keys() | effects.keys() | removals | trims.keys()) <= eligible:
        raise ValueError('Screencast update names an unknown clip')
    if layout is None:
        result = []
        for clip in overlays:
            identity = 'overlay:'+clip.clip_id
            if identity in removals:
                continue
            pieces = trims.get(identity, [dict(clip_id=identity, **{k: v for k, v in moves.get(identity, {}).items()
                                                                 if k != 'clip_id'})])
            for piece in pieces:
                result.append(replace(clip, clip_id=piece['clip_id'].removeprefix('overlay:'),
                    **{k: v for k, v in piece.items() if k != 'clip_id'},
                    **{k: deepcopy(v) for k, v in effects.get(identity, {}).items() if k != 'clip_id'}))
        validate_overlays(result, assets, timebase)
        return None, result
    result = deepcopy(layout)
    result['clips'] = []
    for clip in layout['clips']:
        identity = clip['id']
        if identity in removals:
            continue
        pieces = trims.get(identity, [dict(clip_id=identity, **{k: v for k, v in moves.get(identity, {}).items()
                                                              if k != 'clip_id'})])
        for piece in pieces:
            new = deepcopy(clip)
            new.update({k: v for k, v in piece.items() if k != 'clip_id'}, id=piece['clip_id'])
            if identity in trims or identity in moves:
                new['manual'] = True
                new['origin_id'] += piece['clip_id'][len(identity):]
                if new.get('link_id') and identity in trims:
                    new['link_id'] += piece['clip_id'][len(identity):]
                if identity in trims:
                    cut_sound_fades(new, clip)
                clamp_fades(new)
            if identity in effects:
                if clip['kind'] != 'video':
                    raise ValueError('Screencast effects need a video clip')
                new.update({k: deepcopy(v) for k, v in effects[identity].items() if k != 'clip_id'})
            result['clips'].append(new)
    result['removed'] = sorted(set(result.get('removed', [])) | removals |
                               {identity for identity, pieces in trims.items() if not pieces})
    _check_locked(layout, result)
    validate_layout(result, assets, timebase, media, frame_size)
    return result, list(overlays)


def _check_locked(before, after):
    for item in before['tracks']:
        if item['locked'] and [c for c in before['clips'] if c['track_id'] == item['id']] != [
                c for c in after['clips'] if c['track_id'] == item['id']]:
            raise ValueError(f'{label(before["tracks"], item)} is locked. Unlock it to edit its clips.')


def replay_update(layout, segs, overlays, op, assets, timebase, media, frame_size=None):
    from .tracks import default_layout, follow_fades, project_layout, sync_layout
    validate_update(op)
    original = layout
    layout, overlays = apply_update(layout, overlays, {**op, 'effects': []}, assets, timebase, media, frame_size)
    if layout is not None:
        segs, overlays = project_layout(layout, deepcopy(segs), overlays)
        follow_fades(layout, default_layout(segs, overlays, assets, timebase))
    if 'fill' in op:
        overlays = apply_replace(overlays, {**op['fill'], 'kind': 'broll_replace', 'run_id': op['run_id']}, assets, timebase)
    overlays = [*overlays, *(_decode_clip(c) for c in op.get('clips', []))]
    validate_overlays(overlays, assets, timebase)
    if layout is not None:
        layout = sync_layout(layout, default_layout(segs, overlays, assets, timebase), assets)
    effects = {e['clip_id']: e for e in op['effects']}
    eligible = {c['id'] for c in screencast_clips(layout, overlays, media)}
    if not effects.keys() <= eligible:
        raise ValueError('Screencast update names an unknown clip')
    if layout is not None:
        for clip in layout['clips']:
            if clip['id'] in effects:
                clip.update({k: deepcopy(v) for k, v in effects[clip['id']].items() if k != 'clip_id'})
        mirrors = {c['origin_id']: c for c in layout['clips'] if c['kind'] == 'video' and c['id'] in effects}
        overlays = [replace(c, effects=deepcopy(mirrors[c.clip_id]['effects']),
                            talking_head=mirrors[c.clip_id]['talking_head']) if c.clip_id in mirrors else c for c in overlays]
        _check_locked(original, layout)
        validate_layout(layout, assets, timebase, media, frame_size)
    else:
        overlays = [replace(c, **{k: deepcopy(v) for k, v in effects.get('overlay:'+c.clip_id, {}).items()
                                 if k != 'clip_id'}) for c in overlays]
    return layout, segs, overlays
