import math
from copy import deepcopy
from itertools import pairwise

from .models import EditSegment
from .template import TUTORIAL
from .timeutil import frames, rational, snap


def track(identity, kind, name, required=False):
    return dict(id=identity, kind=kind, name=name, muted=False, gain_db=0.0, visible=True, locked=False, required=required)


def label(tracks, item):
    peers = [t['id'] for t in tracks if t['kind'] == item['kind']]
    return f"{item['kind'][0].upper()}{peers.index(item['id'])+1} {item['name']}"


def default_layout(segments, overlays, assets, timebase=30, template=TUTORIAL):
    has_takes = 'talking_head' in template['files']
    tracks = [{**track(t['id'], t['kind'], t['name'], has_takes and t['id'] in ('v1', 'a1')), 'gain_db': float(t.get('gain_db', 0))}
              for t in template['tracks']]
    from .render import audio_fades
    from .broll_timeline import graphics_audio_allowed
    fades = {s.seg_id: value for s, value in zip(segments, audio_fades(segments, timebase))}
    clips, cursor = [], 0
    for segment in segments:
        lo, hi = snap(segment.source_in_s, segment.source_out_s, timebase)
        speed, source_in_s, source_out_s, count = getattr(segment, 'timeline_speed', 1.0), lo/timebase, hi/timebase, hi-lo
        if speed != 1:
            source_in_s, source_out_s = segment.source_in_s, segment.source_out_s
            length = (source_out_s-source_in_s)*timebase
            count = max(1, round(length/speed))
            if not math.isclose(length, count*speed, abs_tol=1e-6):
                speed = length/count
        clips.append(dict(id='segment:' + segment.seg_id, origin_id=segment.seg_id, origin_kind='segment',
                          kind='video', track_id='v1', asset_id=segment.asset_id, start_frame=getattr(segment, 'timeline_start_frame', cursor),
                          duration_frames=count, source_in_s=source_in_s, source_out_s=source_out_s,
                          speed=speed, visible=True, opacity=1.0, policy=segment.kind, effects=[],
                          talking_head=False, link_id='segment:' + segment.seg_id, suppressed=False,
                          span_id=segment.span_id))
        cursor += count
    for overlay in overlays:
        clips.append(dict(id='overlay:' + overlay.clip_id, origin_id=overlay.clip_id, origin_kind='overlay',
                          kind='video', track_id=overlay.track_id or ('v3' if overlay.kind == 'motion_graphics' else 'v2'),
                          asset_id=overlay.asset_id, start_frame=overlay.start_frame,
                          duration_frames=overlay.duration_frames, source_in_s=overlay.source_in_s,
                          source_out_s=overlay.source_out_s, speed=overlay.speed, visible=overlay.visible,
                          opacity=overlay.opacity, policy=overlay.kind, effects=deepcopy(overlay.effects),
                          talking_head=overlay.talking_head, link_id='overlay:' + overlay.clip_id,
                          suppressed=False))
    for video in list(clips):
        if getattr(assets.get(video['asset_id']), 'has_audio', False):
            audio_track = 'a1' if video['origin_kind'] == 'segment' else 'a2' if video['policy'] == 'motion_graphics' else 'a3'
            clips.append({**video, 'id': 'audio:' + video['id'], 'kind': 'audio',
                          'track_id': audio_track, 'suppressed': video['policy'] == 'screencast' or video['policy'] == 'motion_graphics' and not graphics_audio_allowed(
                              video['source_in_s'], video['source_out_s'], video['duration_frames'], timebase),
                          'audio_fade_in_frames': fades.get(video['origin_id'], (0, 0))[0],
                          'audio_fade_out_frames': fades.get(video['origin_id'], (0, 0))[1]})
    return dict(version=1, tracks=tracks, clips=clips)


def copy_layout(layout):
    return {**layout, 'tracks': [dict(t) for t in layout['tracks']], 'clips': [dict(c) for c in layout['clips']]}


def narration_shifts(layout, previous, current):
    lane = next((t['id'] for t in layout['tracks'] if t['required'] and t['kind'] == 'video'), None)
    clips = sorted((c for c in layout['clips'] if c['track_id'] == lane and c['origin_kind'] == 'segment'),
                   key=lambda c: c['start_frame'])
    if not any(c.get('manual') for c in clips):
        return {}
    previous_order = [identity for identity, c in previous.items() if c['track_id'] == lane and identity in current]
    current_order = [identity for identity, c in current.items() if c['track_id'] == lane and identity in previous]
    if previous_order != current_order:
        return {}
    kept = set(current_order)
    added, slot = {}, 0
    for identity, c in current.items():
        if c['track_id'] == lane:
            if identity in kept:
                slot += 1
            else:
                added[slot] = added.get(slot, 0) + c['duration_frames']
    cleared, slot = set(), 0
    for c in clips:
        if c['id'] in kept:
            slot += 1
        elif c['id'] in previous:
            cleared.add(slot)
    walked = [c['id'] for c in clips if c['id'] in previous]
    walked_set = set(walked)
    if added and (added.keys() - cleared or walked != [identity for identity in previous if identity in walked_set]):
        return {}
    inserted = {identity: added.get(n, 0) for n, identity in enumerate(current_order)}
    locked = {t['id'] for t in layout['tracks'] if t['locked']}
    locked_links = {c['link_id'] for c in layout['clips'] if c['track_id'] in locked and c.get('link_id')}
    shifts, links = {}, {}
    delta, end = 0, None
    use_baseline_start = broken = False
    for clip in clips:
        identity = clip['id']
        link = clip.get('link_id')
        old, new = previous.get(identity), current.get(identity)
        if lane in locked or link in locked_links:
            delta = 0
            use_baseline_start = False
        elif clip['start_frame'] != end:
            delta = 0
            use_baseline_start = not clip.get('manual')
        broken = broken or lane in locked or link in locked_links or clip['start_frame'] != (0 if end is None else end)
        if inserted.get(identity):
            if broken:
                return {}
            delta += inserted[identity]
        if use_baseline_start and old is not None and new is not None:
            if not clip.get('manual'):
                delta = new['start_frame'] - old['start_frame']
            use_baseline_start = False
        if delta:
            shifts[identity] = delta
            if link:
                links[link] = delta
        end = clip['start_frame'] + clip['duration_frames']
        broken = broken and (old is None or new is None)
        if old is not None:
            delta += (new['duration_frames'] if new is not None else 0) - old['duration_frames']
    shifts.update({c['id']: links[c.get('link_id')] for c in layout['clips'] if c.get('link_id') in links})
    return shifts


def sync_layout(layout, baseline, assets=None, *, ripple_narration=False):
    if layout is None:
        return None
    result = copy_layout(layout)
    previous = {c['id']: c for c in result.pop('baseline', baseline)['clips']}
    current = {c['id']: c for c in baseline['clips']}
    shifts = narration_shifts(layout, previous, current) if ripple_narration else {}
    added = current.keys() - previous.keys()
    ancestors = layout['clips']
    retained = []
    for clip in result['clips']:
        if assets is not None and clip['asset_id'] not in assets:
            continue
        old, new = previous.get(clip['id']), current.get(clip['id'])
        if old is not None and new is None and clip['origin_kind'] != 'placed':
            if clip['kind'] == 'audio' and clip.get('link_id') is None:
                clip['origin_kind'] = 'placed'
            else:
                continue
        if old is not None and new is not None and not (clip['kind'] == 'audio' and clip.get('link_id') is None):
            for key in new:
                if new[key] != old[key] and key not in {'track_id', 'link_id'}:
                    if key == 'start_frame' and (clip.get('manual') or clip['id'] in shifts):
                        continue
                    clip[key] = clip[key] + new[key] - old[key] if key == 'start_frame' else new[key]
        if shift := shifts.get(clip['id']):
            clip['start_frame'] += shift
        if clip['kind'] == 'video' and any(identity.startswith(clip['id'] + suffix)
                                           for identity in added for suffix in (':', '~')):
            clip[fade_fields(clip)[1]] = 0
        clamp_fades(clip)
        retained.append(clip)
    known = {c['id'] for c in retained}
    removed = set(result.get('removed', []))
    for identity, clip in current.items():
        if identity in known or identity in previous or identity in removed:
            continue
        candidate = dict(clip)
        parent = max((c for c in ancestors if candidate['id'].startswith(c['id'] + ':')
                      or candidate['id'].startswith(c['id'] + '~')), key=lambda c: len(c['id']), default=None)
        if candidate['kind'] == 'audio' and (parent is not None and parent.get('link_id') is None or any(
                identity.startswith(removed_id+':') or identity.startswith(removed_id+'~') for removed_id in removed)):
            continue
        if parent is not None:
            if parent.get('manual'):
                candidate['track_id'] = parent['track_id']
                candidate['start_frame'] = parent['start_frame'] + round(
                    (candidate['source_in_s'] - parent['source_in_s']) * 30 / parent['speed'])
            candidate['manual'] = parent.get('manual', False)
            if parent.get('hand_edited'):
                candidate['hand_edited'] = True
            candidate['suppressed'] = parent['suppressed']
            if candidate['kind'] == 'video':
                candidate['opacity'] = parent['opacity']
                if parent.get('motion') is not None:
                    candidate['motion'] = deepcopy(parent['motion'])
                if parent.get('keyframes'):
                    candidate['keyframes'] = deepcopy(parent['keyframes'])
                for key, edge in zip(fade_fields(candidate), ('source_in_s', 'source_out_s')):
                    candidate[key] = parent.get(key, 0) if abs(candidate[edge]-parent[edge]) < 1e-8 else 0
            clamp_fades(candidate)
            if parent.get('link_id') is None:
                candidate['link_id'] = None
        if not any(t['id'] == candidate['track_id'] for t in result['tracks']):
            result['tracks'].append(track(candidate['track_id'], candidate['kind'], 'Imported'))
        if any(c['track_id'] == candidate['track_id'] and overlaps(c, candidate) for c in retained):
            talking_head = candidate['origin_kind'] == 'segment'
            if shifts and talking_head and parent is None:
                return sync_layout(layout, baseline, assets)
            free = next((t for t in result['tracks'] if t['kind'] == candidate['kind']
                         and (talking_head or not t['required'] and not t['locked']) and not any(
                c['track_id'] == t['id'] and overlaps(c, candidate) for c in retained)), None)
            candidate['track_id'] = free['id'] if free else f"import:{identity}"
            if free is None:
                result['tracks'].append(track(candidate['track_id'], candidate['kind'], 'Imported'))
        retained.append(candidate)
    result['clips'] = retained
    result['baseline'] = baseline
    if shifts:
        for lane in {c['track_id'] for c in retained if c['id'] in shifts}:
            clips = sorted((c for c in retained if c['track_id'] == lane), key=lambda c: c['start_frame'])
            if clips[0]['start_frame'] < 0 or any(overlaps(a, b) for a, b in zip(clips, clips[1:])):
                return sync_layout(layout, baseline, assets)
    return result


def follow_fades(layout, baseline):
    previous = {c['id']: c for c in layout['baseline']['clips']}
    current = {c['id']: c for c in baseline['clips']}
    for clip in layout['clips']:
        old, new = previous.get(clip['id']), current.get(clip['id'])
        if clip['kind'] == 'audio' and clip.get('link_id') and old is not None and new is not None:
            for key in ('audio_fade_in_frames', 'audio_fade_out_frames'):
                if new[key] != old[key]:
                    clip[key] = new[key]
    layout['baseline'] = baseline


def fade_fields(clip):
    return tuple(f"{clip['kind']}_fade_{edge}_frames" for edge in ('in', 'out'))


def clamp_fades(clip):
    if clip['kind'] != 'video':
        return
    first, last = fade_fields(clip)
    a, b = clip.get(first, 0), clip.get(last, 0)
    total = a+b
    if total > clip['duration_frames'] > 0:
        clip[first] = round(a*clip['duration_frames']/total)
        clip[last] = clip['duration_frames']-clip[first]


def opacity_keys(clip, timebase=30):
    first, last = (clip.get(key, 0) for key in ('video_fade_in_frames', 'video_fade_out_frames'))
    if not first and not last:
        return []
    level, length = clip['opacity']*100, clip['duration_frames']
    keys = {0: 0 if first else level}
    if first:
        keys[first] = level
    if last:
        keys[length-last] = level
    keys[length] = 0 if last else level
    origin = round(clip['source_in_s']*timebase/clip['speed'])
    return [(origin+frame, value) for frame, value in sorted(keys.items())]


def keyed(keys, t):
    if t <= keys[0][0]:
        return keys[0][1:]
    for first, last in zip(keys, keys[1:]):
        if t <= last[0]:
            share = (t-first[0])/(last[0]-first[0])
            return [a+(b-a)*share for a, b in zip(first[1:], last[1:])]
    return keys[-1][1:]


def keyframe_plan(clip, timebase=30):
    return {setting: [[clip['start_frame']/timebase+(point[0]-clip['source_in_s'])/clip['speed'],
                       *(v/100 if setting == 'scale' else v for v in point[1:])] for point in points]
            for setting, points in clip['keyframes'].items()}


def occupied(layout):
    lanes = {}
    for clip in layout['clips']:
        lanes.setdefault(clip['track_id'], []).append(clip)
    return any(overlaps(a, b) for clips in lanes.values()
               for a, b in pairwise(sorted(clips, key=lambda c: c['start_frame'])))


def overlaps(a, b):
    return a['start_frame'] < b['start_frame'] + b['duration_frames'] and b['start_frame'] < a['start_frame'] + a['duration_frames']


def finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def validate_layout(layout, assets, timebase=30, media=(), frame_size=None, limit_scale=True):
    if not isinstance(layout, dict) or layout.get('version') != 1:
        raise ValueError('Unsupported track layout')
    tracks = {}
    for item in layout['tracks']:
        identity = item['id']
        if not isinstance(identity, str) or not identity or identity in tracks or item['kind'] not in {'video', 'audio'}:
            raise ValueError('Invalid or duplicate track')
        if not isinstance(item['name'], str) or any(type(item[k]) is not bool for k in ('muted', 'visible', 'locked')):
            raise ValueError('Invalid track settings')
        if not finite(item['gain_db']) or not -60 <= item['gain_db'] <= 12:
            raise ValueError('Track volume must be between −60 and +12 dB')
        tracks[identity] = item
    seen = set()
    for clip in layout['clips']:
        if not isinstance(clip['id'], str) or not clip['id'] or clip['id'] in seen:
            raise ValueError('Invalid or duplicate clip')
        seen.add(clip['id'])
        lane = tracks.get(clip['track_id'])
        if lane is None or lane['kind'] != clip['kind']:
            raise ValueError('Video and audio clips need matching tracks')
        asset = assets.get(clip['asset_id'])
        if asset is None or clip['kind'] == 'audio' and not asset.has_audio:
            raise ValueError('Clip source is unavailable or has no audio')
        if clip['kind'] == 'video' and (asset.width <= 0 or asset.height <= 0):
            raise ValueError('Audio files cannot be placed on video tracks')
        if any(type(clip[k]) is not int or clip[k] < minimum or clip[k] > 2**53-1
               for k, minimum in [('start_frame', 0), ('duration_frames', 1)]):
            raise ValueError('Clip positions must be nonnegative frames with a positive duration')
        source_end = max(asset.duration_s, frames(asset.duration_s, timebase)/timebase)
        if (not all(finite(clip[k]) for k in ('source_in_s', 'source_out_s', 'speed', 'opacity'))
                or not 0 <= clip['source_in_s'] < min(clip['source_out_s'], asset.duration_s)
                or clip['source_out_s'] > source_end + 1e-8
                or not 0 <= clip['opacity'] <= 1 or clip['speed'] <= 0
                or not math.isclose((clip['source_out_s']-clip['source_in_s'])*timebase,
                                    clip['duration_frames']*clip['speed'], abs_tol=1e-6)
                or any(type(clip[k]) is not bool for k in ('visible', 'suppressed'))):
            raise ValueError('Invalid source range, speed, opacity or visibility')
        fades = [clip.get(key, 0) for key in fade_fields(clip)] if clip['kind'] == 'video' else []
        if any(type(value) is not int or not 0 <= value <= clip['duration_frames'] for value in fades) or sum(fades) > clip['duration_frames']:
            raise ValueError('Clip fades need nonnegative whole frames within the clip duration')
        motion = clip.get('motion')
        if motion is not None and (clip['kind'] != 'video' or not isinstance(motion, dict)
                or motion.keys() != {'offset_x', 'offset_y', 'scale'}
                or not all(finite(value) for value in motion.values()) or motion['scale'] <= 0):
            raise ValueError('Video motion needs finite X/Y offsets and a positive finite scale')
        keyframes = clip.get('keyframes', {})
        if 'keyframes' in clip:
            if clip['kind'] != 'video' or clip['origin_kind'] == 'segment':
                raise ValueError('Only screencast, graphic and hand-placed video clips can have keyframes')
            if (not isinstance(keyframes, dict) or not keyframes or not keyframes.keys() <= KEYFRAME_SETTINGS.keys()
                    or any(not isinstance(points, list) or not 1 <= len(points) <= 100
                           or any(not isinstance(point, list) or len(point) != KEYFRAME_SETTINGS[setting]
                                  or not all(finite(v) for v in point) or not 0 <= point[0] <= asset.duration_s+1e-8
                                  for point in points)
                           or any(a[0] >= b[0] for a, b in zip(points, points[1:]))
                           for setting, points in keyframes.items())):
                raise ValueError('Keyframes need rising times inside the source file and finite values')
        scales = []
        if limit_scale and (motion is not None or 'scale' in keyframes):
            from .broll_effects import effect_plan
            from .broll_timeline import OverlayClip
            from .export_xmeml import sequence_size
            size = sequence_size(assets, media, frame_size)
            planned = effect_plan(OverlayClip(clip['id'], asset.id, clip['source_in_s'], clip['source_out_s'],
                                  clip['start_frame'], clip['duration_frames'], clip['speed'], effects=clip.get('effects', [])),
                                  asset, size, timebase)
            scales = [planned.conform.scale, *(z.hold.scale for z in planned.zooms if z.status == 'applied')]
        if motion is not None:
            if (abs(motion['offset_x']) > 1_000_000 or abs(motion['offset_y']) > 1_000_000
                    or any(not 0 < value*motion['scale']*100 <= 1000 for value in scales)):
                raise ValueError('Motion needs offsets within ±1,000,000 pixels and fitted scale within 1,000%, including zooms')
        if (any(not 0 <= point[1] <= 1 for point in keyframes.get('opacity', []))
                or any(abs(v) > 1_000_000 for point in keyframes.get('position', []) for v in point[1:])
                or any(not 0 < scale*point[1] <= 1000 for point in keyframes.get('scale', []) for scale in scales)):
            raise ValueError('Keyframes need opacity from 0 to 1, offsets within ±1,000,000 pixels and fitted scale within 1,000%, including zooms')
    if occupied(layout):
        raise ValueError('This track is occupied. Choose an empty region or another track.')


def cut(clip, lo, hi, identity, timebase):
    end = clip['start_frame'] + clip['duration_frames']
    pieces = []
    if clip['start_frame'] < lo:
        pieces.append({**clip, 'duration_frames': lo-clip['start_frame'],
                       'source_out_s': clip['source_in_s'] + (lo-clip['start_frame'])*clip['speed']/timebase})
    if end > hi:
        right = {**clip, 'start_frame': hi, 'duration_frames': end-hi,
                 'source_in_s': clip['source_in_s'] + (hi-clip['start_frame'])*clip['speed']/timebase}
        if pieces:
            right.update(id=f"{clip['id']}~{identity}:right", origin_id=f"{clip['origin_id']}~{identity}:right")
        pieces.append(right)
    for piece in pieces:
        for key, edge in zip(fade_fields(piece), ('source_in_s', 'source_out_s')):
            if piece['kind'] == 'video' and piece[edge] != clip[edge]:
                piece[key] = 0
        clamp_fades(piece)
    return [{**piece, 'manual': True} for piece in pieces]


def resolve_clip_group(layout, identities):
    if (not isinstance(identities, list) or not identities
            or any(not isinstance(identity, str) or not identity for identity in identities)
            or len(set(identities)) != len(identities)):
        raise ValueError('Choose distinct clip IDs')
    selected = [c for c in layout['clips'] if c['id'] in identities]
    if len(selected) != len(identities):
        raise ValueError('Clip no longer exists')
    links = {c['link_id'] for c in selected if c.get('link_id')}
    return [c for c in layout['clips'] if c['id'] in identities or c.get('link_id') in links]


def semantic_origin(clip):
    if clip.get('provenance') is not None:
        return clip['provenance']
    return dict(kind='segment' if clip['id'].startswith('audio:segment:') else clip['origin_kind'],
                origin_id=clip['origin_id'], span_id=clip.get('span_id'))


def clipboard_snapshot(layout, identities, assets):
    clips = deepcopy(resolve_clip_group(layout, identities))
    return dict(version=1, clips=clips,
                tracks={c['track_id']: c['kind'] for c in clips},
                fingerprints={c['asset_id']: assets[c['asset_id']].sha256 for c in clips})


def validate_clipboard(snapshot, layout, assets, timebase=30, media=(), frame_size=None):
    from .broll_timeline import _validate_effects
    if (not isinstance(snapshot, dict) or type(snapshot.get('version')) is not int or snapshot['version'] != 1
            or not isinstance(snapshot.get('clips'), list) or not snapshot['clips']
            or not isinstance(snapshot.get('tracks'), dict) or not isinstance(snapshot.get('fingerprints'), dict)):
        raise ValueError('Unsupported or empty clip clipboard')
    clips = snapshot['clips']
    lanes = {t['id']: t['kind'] for t in layout['tracks']}
    if (snapshot['tracks'] != {c['track_id']: c['kind'] for c in clips}
            or any(lanes.get(identity) != kind for identity, kind in snapshot['tracks'].items())
            or snapshot['fingerprints'] != {c['asset_id']: assets[c['asset_id']].sha256 for c in clips}):
        raise ValueError('Clipboard sources or tracks changed')
    validate_layout(dict(version=1, tracks=layout['tracks'], clips=clips), assets, timebase, media, frame_size)
    for clip in clips:
        if (clip['origin_kind'] not in {'segment', 'overlay', 'placed'} or not isinstance(clip['origin_id'], str)
                or not isinstance(clip.get('policy'), str) or type(clip.get('talking_head')) is not bool
                or clip.get('link_id') is not None and not isinstance(clip['link_id'], str)):
            raise ValueError('Invalid clipboard clip metadata')
        origin = semantic_origin(clip)
        if (not isinstance(origin, dict) or set(origin) != {'kind', 'origin_id', 'span_id'}
                or origin['kind'] not in {'segment', 'overlay', 'placed'} or not isinstance(origin['origin_id'], str)
                or origin['span_id'] is not None and type(origin['span_id']) is not int):
            raise ValueError('Invalid clipboard provenance')
        _validate_effects(clip.get('effects'))
        for key in ('audio_fade_in_frames', 'audio_fade_out_frames'):
            if key in clip and (type(clip[key]) is not int or clip[key] < 0):
                raise ValueError('Invalid clipboard audio fades')
    return clips


def clone_group(group, identity):
    ordered = sorted(group, key=lambda c: c['id'])
    identities = {c['id']: f'copy:{identity}:{index}' for index, c in enumerate(ordered)}
    for clip in ordered:
        if clip['kind'] != 'audio':
            continue
        videos = [c for c in ordered if c['kind'] == 'video' and (
            clip['id'] == 'audio:'+c['id'] or clip.get('link_id') is not None and clip['link_id'] == c.get('link_id'))]
        if len(videos) == 1:
            identities[clip['id']] = 'audio:'+identities[videos[0]['id']]
    links = {link: f'copy:{identity}:link:{index}' for index, link in
             enumerate(sorted({c['link_id'] for c in ordered if c.get('link_id')}))}
    return [{**deepcopy(clip), 'id': identities[clip['id']], 'origin_id': identities[clip['id']],
             'origin_kind': 'placed', 'manual': True, 'provenance': deepcopy(semantic_origin(clip)),
             'link_id': links.get(clip.get('link_id'))} for clip in ordered]


def insert_group(result, group, identity, timebase, *, strict=False):
    start = min(c['start_frame'] for c in group)
    span = max(c['start_frame']+c['duration_frames'] for c in group)-start
    landed_ids = {c['id'] for c in group}
    if strict and any(c['id'] in landed_ids for c in result['clips']):
        raise ValueError('Invalid or duplicate clip')
    affected = {c['id'] for c in result['clips'] if c['id'] not in landed_ids and c['start_frame']+c['duration_frames'] > start}
    links = {c['link_id'] for c in result['clips'] if c['id'] in affected and c.get('link_id')}
    touched = {c['track_id'] for c in result['clips'] if c['id'] in affected or c.get('link_id') in links}
    if any(t['locked'] and t['id'] in touched for t in result['tracks']):
        raise ValueError('An affected track or linked partner is locked. Unlock it before inserting.')
    partitioned_links = {c['link_id'] for c in result['clips'] if c['id'] not in landed_ids and c.get('link_id')
                         and c['start_frame'] < start}
    partitioned_links &= {c['link_id'] for c in result['clips'] if c['id'] not in landed_ids and c.get('link_id')
                          and c['start_frame']+c['duration_frames'] > start}
    fixed = []
    for clip in result['clips']:
        if clip['id'] in landed_ids:
            continue
        end = clip['start_frame']+clip['duration_frames']
        if clip['start_frame'] < start < end:
            left = cut(clip, start, end, identity, timebase)[0]
            right = cut(clip, clip['start_frame'], start, identity, timebase)[0]
            suffix = f'~{identity}:insert'
            right.update(id=clip['id']+suffix, origin_id=clip['origin_id']+suffix,
                         link_id=clip['link_id']+suffix if clip.get('link_id') else None)
            right['start_frame'] += span
            fixed.extend([left, right])
        else:
            if clip['start_frame'] >= start:
                clip['start_frame'] += span
                clip['manual'] = True
                if clip.get('link_id') in partitioned_links:
                    clip['link_id'] += f'~{identity}:insert'
            fixed.append(clip)
    result['clips'] = [*fixed, *group]


def refuse_locked_changes(layout, result):
    for item in layout['tracks']:
        if item['locked'] and [c for c in layout['clips'] if c['track_id'] == item['id']] != [
                c for c in result['clips'] if c['track_id'] == item['id']]:
            raise ValueError(f'{label(layout["tracks"], item)} is locked. Unlock it to edit its clips.')


def insert_intro(layout, baseline, op, timebase, *, strict=False):
    result = copy_layout(layout)
    anchor = next((c for c in result['clips'] if c['id'] == 'segment:' + op['after_seg_id']), None)
    if anchor is None:
        raise ValueError('Intro anchor no longer exists')
    point = anchor['start_frame'] + anchor['duration_frames']
    fresh = {c['id']: c for c in baseline['clips']}
    if split := op.get('intro_split'):
        point = anchor['start_frame'] + round((split['source_at_s']-anchor['source_in_s'])*timebase/anchor['speed'])
        right_id = 'segment:' + split['right_seg_id']
        pieces = []
        for clip in result['clips']:
            if clip is not anchor and (clip.get('link_id') is None or clip.get('link_id') != anchor.get('link_id')):
                pieces.append(clip)
                continue
            end = clip['start_frame'] + clip['duration_frames']
            if not clip['start_frame'] < point < end:
                raise ValueError('Intro split no longer fits its anchor')
            right = cut(clip, clip['start_frame'], point, op['id'], timebase)[0]
            right.update(id=right_id if clip['kind'] == 'video' else 'audio:' + right_id, origin_id=split['right_seg_id'],
                         link_id=right_id if clip.get('link_id') else None, span_id=fresh[right_id]['span_id'])
            if right['kind'] == 'audio':
                right.update({k: fresh[right['id']][k] for k in fade_fields(right)})
            pieces.extend([cut(clip, point, end, op['id'], timebase)[0], right])
        result['clips'] = pieces
    intro = 'segment:' + op['intro_segment']['seg_id']
    group = [{**fresh[i], 'start_frame': point, 'manual': True} for i in (intro, 'audio:' + intro) if i in fresh]
    insert_group(result, group, op['id'], timebase, strict=strict)
    refuse_locked_changes(layout, result)
    follow_fades(result, baseline)
    return result


def overwrite(result, landed, identity, timebase):
    landed_ids = {c['id'] for c in landed}
    lanes = {}
    for clip in landed:
        lanes.setdefault(clip['track_id'], []).append((clip['start_frame'], clip['start_frame']+clip['duration_frames']))
    cuts, clips = {}, []
    for clip in result['clips']:
        intervals = [(clip['start_frame'], clip['start_frame']+clip['duration_frames'])]
        if clip['id'] not in landed_ids:
            for lo, hi in sorted(lanes.get(clip['track_id'], [])):
                intervals = [(a, b) for start, end in intervals for a, b in
                             ((start, min(end, lo)), (max(start, hi), end)) if a < b]
        if intervals == [(clip['start_frame'], clip['start_frame']+clip['duration_frames'])]:
            clips.append(clip)
            continue
        pieces = []
        for index, (lo, hi) in enumerate(intervals):
            suffix = '' if index == 0 else f"~{identity}:right" if index == 1 else f"~{identity}:piece{index}"
            piece = {**clip, 'id': clip['id']+suffix, 'origin_id': clip['origin_id']+suffix,
                     'start_frame': lo, 'duration_frames': hi-lo, 'manual': True,
                     'source_in_s': clip['source_in_s']+(lo-clip['start_frame'])*clip['speed']/timebase,
                     'source_out_s': clip['source_in_s']+(hi-clip['start_frame'])*clip['speed']/timebase}
            for key, edge in zip(fade_fields(piece), ('source_in_s', 'source_out_s')):
                if piece['kind'] == 'video' and piece[edge] != clip[edge]:
                    piece[key] = 0
            clamp_fades(piece)
            pieces.append(piece)
        cuts[clip['id']] = pieces
        clips.extend(pieces)
    for link_id in {c['link_id'] for c in result['clips'] if c['id'] in cuts and c.get('link_id')}:
        group = [c for c in result['clips'] if c.get('link_id') == link_id]
        shapes = {tuple((p['start_frame'], p['duration_frames']) for p in cuts.get(c['id'], [c])) for c in group}
        for component in group:
            for index, piece in enumerate(cuts.get(component['id'], [component])):
                suffix = '' if index == 0 else f"~{identity}:right" if index == 1 else f"~{identity}:piece{index}"
                piece['link_id'] = None if len(shapes) > 1 else link_id+suffix
    result['removed'] = sorted(set(result.get('removed', [])) | {cut_id for cut_id, pieces in cuts.items() if not pieces})
    result['clips'] = clips


def close_time(result, first, last, identity, timebase):
    from .render import MICROFADE_FRAMES
    before = {c['id']: c for c in result['clips']}
    overwrite(result, [dict(id='', track_id=t['id'], start_frame=first, duration_frames=last-first) for t in result['tracks']],
              identity, timebase)
    for piece in result['clips']:
        old = before.get(piece['id'].removesuffix(f"~{identity}:right"))
        if old is not None and piece['start_frame']+piece['duration_frames'] == old['start_frame']+old['duration_frames']:
            piece['source_out_s'] = old['source_out_s']
            if piece['kind'] == 'video' and 'video_fade_out_frames' in old:
                piece['video_fade_out_frames'] = old['video_fade_out_frames']
        if (piece['id'] not in before and piece['kind'] == 'audio'
                and semantic_origin(piece)['kind'] == 'segment' and piece['policy'] != 'source'):
            piece['audio_fade_in_frames'] = min(MICROFADE_FRAMES, piece['duration_frames']//2)
    for later in result['clips']:
        if later['start_frame'] >= last:
            later['start_frame'] -= last-first
            later['manual'] = True


def open_time(result, point, frames, assets, timebase):
    clips = result['clips']
    locked = {t['id'] for t in result['tracks'] if t['locked']}
    grown = set()
    for item in sorted((t for t in result['tracks'] if not t['required']), key=lambda t: t['kind'] != 'video'):
        candidates = [c for c in clips if c['track_id'] == item['id'] and c['id'] not in grown
                      and semantic_origin(c)['kind'] != 'segment'
                      and c['policy'] != 'motion_graphics']
        clip = next((c for c in candidates if c['start_frame'] < point < c['start_frame']+c['duration_frames']), None)
        right = None
        if clip is None:
            for candidate in candidates:
                if candidate['start_frame']+candidate['duration_frames'] != point:
                    continue
                prefix = candidate['id']+'~'
                right = next((c for c in clips if c['id'].startswith(prefix) and c['id'].endswith(':right')
                              and (suffix := c['id'][len(prefix):-6]) and not any(ch in suffix for ch in '~:')), None)
                if right is not None or (candidate['kind'] == 'video'
                        and any(c['track_id'] == item['id'] and c['start_frame'] == point for c in clips)):
                    clip = candidate
                    break
        if clip is None:
            continue
        components = resolve_clip_group(result, [clip['id']])
        if (right is None and clip['start_frame']+clip['duration_frames'] == point
                and any(c['track_id'] in locked for c in components)):
            continue
        grow = frames
        for component in components:
            start = component['start_frame']
            end = start+component['duration_frames']
            room = (assets[component['asset_id']].duration_s-component['source_out_s'])*timebase/component['speed']
            grow = min(grow, max(0, math.floor(room+1e-8)))
            grow = min(grow, min((c['start_frame']-end+(frames if start < point <= c['start_frame'] else 0)
                                  for c in clips if c['track_id'] == component['track_id']
                                  and c['start_frame'] >= end), default=frames))
        if right is not None:
            gap = right['source_in_s']-clip['source_out_s'] if right['asset_id'] == clip['asset_id'] else 0
            grow = min(grow, max(0, math.floor(gap*timebase/clip['speed']+1e-8)))
        for component in components:
            grown.add(component['id'])
            if grow > 0:
                component['duration_frames'] += grow
                component['source_out_s'] += grow*component['speed']/timebase
                component['manual'] = True
    for clip in clips:
        if clip['start_frame'] >= point:
            clip['start_frame'] += frames
            clip['manual'] = True


def footprint(layout, video_ids, assets):
    message = "This sentence's clips are not one unbroken run on V1 with matching sound beside them. Close the gap or align the sound's position, source and speed first."
    by_id = {c['id']: c for c in layout['clips']}
    required = {t['id']: t['kind'] for t in layout['tracks'] if t['required']}
    videos = sorted((by_id[identity] for identity in video_ids if identity in by_id), key=lambda c: c['start_frame'])
    if (not videos or len(videos) != len(video_ids)
            or any(c['kind'] != 'video' or required.get(c['track_id']) != 'video' for c in videos)
            or any(a['start_frame']+a['duration_frames'] != b['start_frame'] for a, b in zip(videos, videos[1:]))):
        raise ValueError(message)
    for video in videos:
        if not assets[video['asset_id']].has_audio:
            continue
        audio = by_id.get('audio:'+video['id'])
        if (audio is None or required.get(audio['track_id']) != 'audio'
                or audio['asset_id'] != video['asset_id']
                or (audio['start_frame'], audio['duration_frames']) != (video['start_frame'], video['duration_frames'])
                or any(not math.isclose(audio[key], video[key], rel_tol=0, abs_tol=1e-8)
                       for key in ('source_in_s', 'source_out_s', 'speed'))):
            raise ValueError(message)
    links = {c['link_id'] for c in videos if c.get('link_id')}
    identities = set(video_ids) | {'audio:'+c['id'] for c in videos if assets[c['asset_id']].has_audio}
    clips = [c for c in layout['clips'] if c['id'] in identities or c.get('link_id') in links]
    return clips, videos[0]['start_frame'], videos[-1]['start_frame']+videos[-1]['duration_frames']


def keep_clips_before_read_end(result, first, end, old_end, assets):
    optional = {t['id'] for t in result['tracks'] if not t['required']}
    clips = [c for c in result['clips'] if c['track_id'] in optional
             and end <= c['start_frame'] and c['start_frame']+c['duration_frames'] <= old_end]
    if not clips:
        return
    ids = {c['id'] for c in clips}
    links = {c['link_id'] for c in clips if c.get('link_id')}
    others = [c for c in result['clips'] if c['id'] not in ids]
    shift = end-max(c['start_frame']+c['duration_frames'] for c in clips)
    moved = [{**c, 'start_frame': c['start_frame']+shift, 'manual': True} for c in clips]
    if (any(c.get('link_id') in links for c in others)
            or any(c['start_frame'] < first or any(c['track_id'] == other['track_id'] and overlaps(c, other)
                                                  for other in others) for c in moved)):
        names = ', '.join(sorted({assets[c['asset_id']].filename for c in clips}))
        raise ValueError(f'The shorter read has no room to keep these clips with their linked sound: {names}. Move them first.')
    result['clips'] = others + moved


def replace_footprint(layout, old, parts, first, last, point, identity, assets, timebase, media, *, keep_covered=False,
                      frame_size=None):
    result = copy_layout(layout)
    removed = {c['id'] for c in old}
    result['clips'] = [c for c in result['clips'] if c['id'] not in removed]
    parts = deepcopy(parts)
    cursor = first
    for video in (c for c in parts if c['kind'] == 'video'):
        video['start_frame'] = cursor
        audio = next((c for c in parts if c['id'] == 'audio:'+video['id']), None)
        if audio is not None:
            audio['start_frame'] = cursor
        cursor += video['duration_frames']
    for clip in parts:
        clip['manual'] = True
    delta = cursor-last
    if delta > 0:
        open_time(result, point, delta, assets, timebase)
    elif delta < 0:
        start = cursor if point == last else point
        if keep_covered:
            keep_clips_before_read_end(result, first, start, start-delta, assets)
        close_time(result, start, start-delta, identity, timebase)
    result['clips'].extend(parts)
    refuse_locked_changes(layout, result)
    validate_layout(result, assets, timebase, media, frame_size)
    return result


def ripple_frames(clip, lo, hi, timebase=30):
    if not finite(lo) or not finite(hi):
        raise ValueError('This clip no longer shows that footage')
    lo, hi = max(lo, clip['source_in_s']), min(hi, clip['source_out_s'])
    first = clip['start_frame']+round((lo-clip['source_in_s'])*timebase/clip['speed'])
    last = clip['start_frame']+round((hi-clip['source_in_s'])*timebase/clip['speed'])
    if first >= last:
        raise ValueError('This clip no longer shows that footage')
    return first, last


def slide_limits(layout, group):
    identities = {c['id'] for c in group}
    lower, upper = -min(c['start_frame'] for c in group), 2**53-1
    for clip in group:
        end = clip['start_frame']+clip['duration_frames']
        for fixed in layout['clips']:
            if fixed['id'] in identities or fixed['track_id'] != clip['track_id']:
                continue
            if fixed['start_frame'] >= end:
                upper = min(upper, fixed['start_frame']-end)
            elif fixed['start_frame']+fixed['duration_frames'] <= clip['start_frame']:
                lower = max(lower, fixed['start_frame']+fixed['duration_frames']-clip['start_frame'])
    return lower, upper


def delete_group(result, group, close):
    removed = {c['id'] for c in group}
    clips = result['clips'] = [c for c in result['clips'] if c['id'] not in removed]
    result['removed'] = sorted(set(result.get('removed', [])) | removed)
    if not close:
        return None
    order = {t['id']: i for i, t in enumerate(result['tracks'])}
    shown = {t['id'] for t in result['tracks'] if t['kind'] == 'video' and t['visible']}
    playing = [c for c in clips if c['track_id'] in shown and c['visible'] and not c['suppressed']]
    pictures = {c['link_id'] for c in group if c['kind'] == 'video' and c.get('link_id')}
    spans = []
    for clip in sorted(group, key=lambda c: c['start_frame']):
        video = clip['kind'] == 'video'
        if (not video and clip.get('link_id') in pictures
                or any(overlaps(c, clip) and (not video or order[c['track_id']] < order[clip['track_id']]) for c in playing)):
            continue
        first, last = clip['start_frame'], clip['start_frame']+clip['duration_frames']
        if spans and first <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], last)
        else:
            spans.append([first, last])
    locked = {t['id'] for t in result['tracks'] if t['locked']}
    blocker = None
    for first, last in reversed(spans):
        later = [c['id'] for c in clips if c['start_frame'] >= last and c['track_id'] not in locked]
        if not later:
            continue
        later = resolve_clip_group(result, later)
        delta = max(first-last, slide_limits(result, later)[0])
        if delta > first-last:
            moving, edges = {c['id'] for c in later}, {(c['track_id'], c['start_frame']+delta) for c in later}
            blocker = next((c['id'] for c in clips if c['id'] not in moving
                            and (c['track_id'], c['start_frame']+c['duration_frames']) in edges),
                           min(later, key=lambda c: c['start_frame'])['id'])
        if delta:
            for clip in later:
                clip['start_frame'] += delta
                clip['manual'] = True
    return blocker


KEYFRAME_SETTINGS = {'scale': 2, 'position': 3, 'opacity': 2}
BATCH_STEPS = 256
BATCH_ACTIONS = {'place', 'move_clips', 'delete_clips', 'split_clips', 'trim', 'speed', 'audio_enabled', 'ripple_delete',
                 'clip_motion', 'clip_opacity', 'clip_props', 'clip_effect', 'clip_effect_set', 'clip_keyframes', 'link', 'unlink',
                 'add_track', 'remove_track', 'track_settings', 'move_track', 'close_gap'}


def apply_layout(layout, op, assets, timebase=30, media=(), *, strict=False, frame_size=None, limit_scale=True):
    result = copy_layout(layout)
    action = op.get('action')
    tracks, clips = result['tracks'], result['clips']
    if action == 'batch':
        steps = op.get('steps')
        if (not isinstance(steps, list) or not 1 <= len(steps) <= BATCH_STEPS
                or any(not isinstance(step, dict) or not isinstance(step.get('action'), str)
                       or step['action'] not in BATCH_ACTIONS for step in steps)):
            raise ValueError(f'A batch holds 1 to {BATCH_STEPS} clip edits')
        for index, step in enumerate(steps):
            try:
                result = apply_layout(result, {**step, 'id': f"{op['id']}.{index}"}, assets, timebase, media, strict=strict,
                                      frame_size=frame_size, limit_scale=strict)
            except (ValueError, TypeError, KeyError, OverflowError) as exc:
                raise ValueError(f'Step {index+1}: {exc}') from exc
    elif action == 'add_track':
        kind = op.get('track_kind')
        if kind not in {'video', 'audio'}:
            raise ValueError('Choose a video or audio track')
        if 'anchor_track_id' in op:
            anchor = next((i for i, t in enumerate(tracks) if t['id'] == op['anchor_track_id'] and t['kind'] == kind), None)
            if anchor is None:
                raise ValueError(f'Choose a {kind} track to add the new track next to')
            index = anchor+1
        else:
            index = max((i+1 for i, t in enumerate(tracks) if t['kind'] == 'video'), default=0) if kind == 'video' else len(tracks)
        names, number = {t['name'] for t in tracks}, sum(t['kind'] == kind for t in tracks)+1
        while f'{kind.title()} {number}' in names:
            number += 1
        tracks.insert(index, track(f"track:{op['id']}", kind, f'{kind.title()} {number}'))
    elif action in {'remove_track', 'track_settings', 'move_track'}:
        item = next((t for t in tracks if t['id'] == op.get('track_id')), None)
        if item is None:
            raise ValueError('Track no longer exists')
        if action == 'track_settings':
            settings = {k: op[k] for k in ('gain_db', 'muted', 'name', 'visible', 'locked') if k in op}
            if not settings:
                raise ValueError('Choose a track setting')
            if 'name' in settings:
                if not isinstance(settings['name'], str) or not 1 <= len(settings['name'].strip()) <= 60:
                    raise ValueError('Track names need 1 to 60 characters')
                settings['name'] = settings['name'].strip()
            if 'visible' in settings and item['kind'] != 'video':
                raise ValueError('Only video tracks can be hidden. Mute an audio track instead.')
            item.update(settings)
        elif action == 'move_track':
            if op.get('direction') not in {'up', 'down'}:
                raise ValueError('Choose up or down')
            peers = [t for t in tracks if t['kind'] == item['kind']]
            index = peers.index(item) + (1 if (op['direction'] == 'up') == (item['kind'] == 'video') else -1)
            neighbor = peers[index] if 0 <= index < len(peers) else None
            for fixed in (item, neighbor):
                if fixed is not None and fixed['required']:
                    raise ValueError(f"{label(tracks, fixed)} can't be moved. It stays the "
                                     f"{'bottom video' if fixed['kind'] == 'video' else 'top audio'} track.")
            if neighbor is None:
                raise ValueError(f"This track is already at the {'top' if op['direction'] == 'up' else 'bottom'}.")
            low, high = sorted((tracks.index(item), tracks.index(neighbor)))
            tracks[low], tracks[high] = tracks[high], tracks[low]
        else:
            if item['required']:
                raise ValueError(f"{label(tracks, item)} can't be deleted. Every project needs one "
                                 f"{'talking-head' if item['kind'] == 'video' else 'narration'} track.")
            contents = [c for c in clips if c['track_id'] == item['id']]
            if contents and op.get('delete_contents') is not True:
                raise ValueError('This track contains clips. Confirm deletion or cancel.')
            removed = {c['id'] for c in contents}
            links = {c['link_id'] for c in contents if c.get('link_id')}
            result['removed'] = list(set(result.get('removed', [])) | removed)
            result['clips'] = [c for c in clips if c['id'] not in removed]
            for clip in result['clips']:
                if clip.get('link_id') in links:
                    clip['link_id'] = None
                    if clip['kind'] == 'audio':
                        clip['origin_kind'] = 'placed'
            tracks.remove(item)
    elif action == 'paste_clips':
        group = clone_group(validate_clipboard(op.get('snapshot'), result, assets, timebase, media, frame_size), op['id'])
        start = op.get('start_frame')
        if type(start) is not int or not 0 <= start <= 2**53-1:
            raise ValueError('Choose a nonnegative whole-frame paste position')
        offset = start-min(c['start_frame'] for c in group)
        for component in group:
            component['start_frame'] += offset
        mode = op.get('mode', 'overwrite')
        if mode == 'insert':
            insert_group(result, group, op['id'], timebase, strict=strict)
        elif mode == 'overwrite':
            clips.extend(group)
            overwrite(result, group, op['id'], timebase)
        else:
            raise ValueError('Choose overwrite or insert')
    elif action in {'move_clips', 'delete_clips', 'clone_clips'}:
        group = resolve_clip_group(result, op.get('clip_ids'))
        components_only = op.get('components_only', False)
        if type(components_only) is not bool or components_only and (action != 'clone_clips' or op.get('delta_frames') != 0):
            raise ValueError('Component copies need a vertical clone')
        if components_only:
            group = [c for c in group if c['id'] in op['clip_ids']]
        if (action == 'clone_clips' or action == 'move_clips' and op.get('mode') == 'insert') and any(
                t['locked'] and any(c['track_id'] == t['id'] for c in group) for t in tracks):
            raise ValueError('A source track is locked. Unlock it to edit its clips.')
        if action == 'delete_clips':
            close = op.get('close', False)
            if type(close) is not bool:
                raise ValueError('close is true or false')
            delete_group(result, group, close)
        else:
            delta, targets = op.get('delta_frames'), op.get('track_targets', {})
            if type(delta) is not int or abs(delta) > 2**53-1:
                raise ValueError('Choose a valid whole-frame move')
            mode = op.get('mode', 'overwrite')
            if mode not in {'overwrite', 'insert', 'slide'} or action == 'clone_clips' and mode != 'overwrite':
                raise ValueError('Choose a supported move mode')
            if (not isinstance(targets, dict) or any(identity not in op['clip_ids'] for identity in targets)
                    or any(not isinstance(target, str) for target in targets.values())):
                raise ValueError('Choose target tracks for the selected clips')
            lanes = {t['id']: t for t in tracks}
            if mode == 'slide':
                if any(targets.get(c['id'], c['track_id']) != c['track_id'] for c in group):
                    raise ValueError('Track selection slides on its original tracks')
                lower, upper = slide_limits(result, group)
                delta = min(max(delta, lower), upper)
            for component in group:
                target = lanes.get(targets.get(component['id'], component['track_id']))
                if target is None or target['kind'] != component['kind']:
                    raise ValueError('Video and audio clips need matching tracks')
            if delta or mode == 'insert' or any(c['track_id'] != targets.get(c['id'], c['track_id']) for c in group):
                original_ids = [c['id'] for c in group]
                if action == 'clone_clips':
                    clones = clone_group(group, op['id'])
                    if components_only:
                        partial_links = {c['link_id'] for c in clips if c['id'] not in original_ids and c.get('link_id')}
                        for clone, original in zip(clones, sorted(group, key=lambda c: c['id'])):
                            if original.get('link_id') in partial_links:
                                clone['link_id'] = None
                    by_id = {c['id']: c for c in group}
                    group = [{**c, 'track_id': targets.get(original, by_id[original]['track_id'])}
                             for c, original in zip(clones, sorted(original_ids))]
                    clips.extend(group)
                elif mode == 'insert':
                    result['clips'] = [c for c in clips if c['id'] not in original_ids]
                for component in group:
                    target = targets.get(component['id'], component['track_id'])
                    if delta or target != component['track_id']:
                        component['manual'] = True
                    component['start_frame'] += delta
                    component['track_id'] = target
                if mode == 'insert':
                    insert_group(result, group, op['id'], timebase, strict=strict)
                elif mode == 'overwrite':
                    overwrite(result, group, op['id'], timebase)
    elif action == 'split_clips':
        group = resolve_clip_group(result, op.get('clip_ids'))
        at = op.get('at_frame')
        if type(at) is not int or not 0 <= at <= 2**53-1:
            raise ValueError('Choose a valid whole-frame split')
        locked = {t['id'] for t in tracks if t['locked']}
        eligible = [c for c in group if c['start_frame'] < at < c['start_frame']+c['duration_frames']]
        affected_links = {c.get('link_id') for c in eligible} - {None}
        if any(c['track_id'] in locked for c in group if c in eligible or c.get('link_id') in affected_links):
            raise ValueError('A linked component is locked. Unlock it before splitting.')
        right_links = {}
        for link in affected_links:
            video = next((c for c in group if c['kind'] == 'video' and c.get('link_id') == link), None)
            suffix = f":{op['id']}" if video is not None and video['origin_kind'] == 'segment' else f"~{op['id']}:right"
            right_links[link] = link+suffix
        children = []
        for component in eligible:
            left_count = at-component['start_frame']
            right = deepcopy(component)
            suffix = f":{op['id']}" if component['origin_kind'] == 'segment' else f"~{op['id']}:right"
            right['id'] += suffix
            right['origin_id'] += suffix
            right['start_frame'] = at
            right['duration_frames'] -= left_count
            right['source_in_s'] += left_count*component['speed']/timebase
            component['duration_frames'] = left_count
            component['source_out_s'] = right['source_in_s']
            component['manual'] = right['manual'] = True
            fade_in, fade_out = fade_fields(component)
            if component['kind'] == 'video' or fade_in in component:
                component[fade_out] = 0
                right[fade_in] = 0
            if component.get('link_id'):
                right['link_id'] = right_links[component['link_id']]
            clips.append(right)
            children.append(right)
        for component in group:
            if component['start_frame'] >= at and component.get('link_id') in right_links:
                component['link_id'] = right_links[component['link_id']]
        child_ids = {c['id'] for c in children}
        absent_audio = {'audio:'+c['id'] for c in children if c['kind'] == 'video' and c['origin_kind'] in {'segment', 'overlay'}
                        and 'audio:'+c['id'] not in child_ids}
        if absent_audio:
            result['removed'] = sorted(set(result.get('removed', [])) | absent_audio)
    elif action == 'default_fades':
        identities = op.get('clip_ids')
        if not isinstance(identities, list) or not identities or any(not isinstance(identity, str) for identity in identities):
            raise ValueError('Choose clips for the default fades')
        selected = [c for c in clips if c['id'] in identities]
        if len({c['id'] for c in selected}) != len(set(identities)):
            raise ValueError('Clip no longer exists')
        if any(c['kind'] != 'video' for c in selected):
            raise ValueError('Choose video clips for opacity fades')
        lanes = {t['id']: t for t in tracks}
        for component in selected:
            lane = lanes[component['track_id']]
            if lane['locked'] or not lane['visible'] or not component['visible'] or component['suppressed']:
                continue
            active = [c for c in clips if c['id'] != component['id'] and c['track_id'] == component['track_id']
                      and c['visible'] and not c['suppressed'] and (c['kind'] == 'audio' or c['opacity'] > 0)]
            exposed = [not any(c['start_frame']+c['duration_frames'] == component['start_frame'] for c in active),
                       not any(c['start_frame'] == component['start_frame']+component['duration_frames'] for c in active)]
            reserved = sum(component.get(key, 0) for key, free in zip(fade_fields(component), exposed) if not free)
            count = min(timebase, (component['duration_frames']-reserved)//max(1, sum(exposed)))
            for key, free in zip(fade_fields(component), exposed):
                if free:
                    component[key] = count
    elif action == 'close_gap':
        item = next((t for t in tracks if t['id'] == op.get('track_id')), None)
        lo, hi = op.get('start_frame'), op.get('end_frame')
        everywhere = op.get('all_tracks', False)
        if (item is None or type(lo) is not int or type(hi) is not int or not 0 <= lo < hi <= 2**53-1
                or type(everywhere) is not bool):
            raise ValueError('Choose a valid gap and track')
        lane = [c for c in clips if c['track_id'] == item['id']]
        before = max((c['start_frame']+c['duration_frames'] for c in lane if c['start_frame'] < hi), default=0)
        after = min((c['start_frame'] for c in lane if c['start_frame'] >= hi), default=None)
        if before != lo or after != hi:
            raise ValueError('This gap no longer exists. Select the gap again.')
        gap = dict(start_frame=lo, duration_frames=hi-lo)
        if everywhere and (full := next((t for t in tracks if any(
                c['track_id'] == t['id'] and overlaps(c, gap) for c in clips)), None)):
            raise ValueError(f'{label(tracks, full)} has a clip in this gap. Close the gap on one track instead.')
        later = {c['id'] for c in (clips if everywhere else lane) if c['start_frame'] >= hi}
        links = {c.get('link_id') for c in clips if c['id'] in later} - {None}
        for slid in clips:
            if slid['id'] in later or slid.get('link_id') in links:
                slid['start_frame'] -= hi-lo
                slid['manual'] = True
    elif action == 'place':
        item = next((t for t in tracks if t['id'] == op.get('track_id')), None)
        asset = assets.get(op.get('asset_id'))
        if item is None or asset is None:
            raise ValueError('Choose an available source and track')
        identity = f"placed:{op['id']}"
        first = 0
        count = math.floor(asset.duration_s*timebase)
        if 'source_in_s' in op or 'source_out_s' in op:
            lo, hi = op.get('source_in_s', 0.0), op.get('source_out_s', asset.duration_s)
            if not finite(lo) or not finite(hi) or not 0 <= lo < hi:
                raise ValueError('Choose a source range inside the file')
            first = round(lo*timebase)
            count = min(max(1, round((hi-lo)*timebase)), math.floor(asset.duration_s*timebase)-first)
            if count < 1:
                raise ValueError('Choose a source range inside the file')
        clip = dict(id=identity, origin_id=identity, origin_kind='placed', kind=item['kind'], track_id=item['id'],
                    asset_id=asset.id, start_frame=op.get('start_frame'), duration_frames=count,
                    source_in_s=first/timebase, source_out_s=(first+count)/timebase, speed=1.0, visible=True, opacity=1.0,
                    policy=op.get('policy', 'source'), effects=[], talking_head=False, link_id=identity, suppressed=False, manual=True)
        mode = op.get('mode', 'overwrite')
        if mode not in {'overwrite', 'insert'}:
            raise ValueError('Choose overwrite or insert')
        landed = [clip]
        if item['kind'] == 'video' and asset.has_audio:
            audio_track = next((t for t in tracks if t['kind'] == 'audio' and not t['locked'] and not t['required'] and (
                mode == 'insert' or not any(c['track_id'] == t['id'] and overlaps(c, clip) for c in clips))), None)
            if audio_track is None:
                audio_track = track('audio:' + identity, 'audio', 'Source audio')
                tracks.append(audio_track)
            landed.append({**deepcopy(clip), 'id': 'audio:' + identity, 'kind': 'audio', 'track_id': audio_track['id'], 'suppressed': clip['policy'] == 'screencast'})
        if mode == 'insert':
            insert_group(result, landed, op['id'], timebase, strict=strict)
        else:
            clips.extend(landed)
            overwrite(result, landed, op['id'], timebase)
        if clip['policy'] == 'screencast' and item['kind'] == 'video':
            lane = [c for c in result['clips'] if c['track_id'] == item['id'] and c is not clip]
            before = max((c for c in lane if c['start_frame']+c['duration_frames'] <= clip['start_frame']),
                         key=lambda c: c['start_frame']+c['duration_frames'], default=None)
            after = min((c for c in lane if c['start_frame'] >= clip['start_frame']+clip['duration_frames']),
                        key=lambda c: c['start_frame'], default=None)
            clip['talking_head'] = bool(before and after and before['talking_head'] and after['talking_head'])
    else:
        clip = next((c for c in clips if c['id'] == op.get('clip_id')), None)
        if clip is None:
            raise ValueError('Clip no longer exists')
        companions = [c for c in clips if clip.get('link_id') and c.get('link_id') == clip['link_id']]
        if action == 'clip_effect' and clip['kind'] == 'video':
            from .broll_timeline import _validate_effects
            if not any(e['id'] == op.get('effect_id') for e in clip.get('effects', [])):
                raise ValueError('Clip effect no longer exists')
            if type(op.get('remove', False)) is not bool or not op.get('remove') and type(op.get('enabled')) is not bool:
                raise ValueError('Choose an effect setting')
            clip['effects'] = [{**effect, **({'enabled': op['enabled']} if 'enabled' in op else {})}
                               if effect['id'] == op['effect_id'] else effect for effect in clip['effects']
                               if not (op.get('remove') and effect['id'] == op['effect_id'])]
            _validate_effects(clip['effects'])
        elif action == 'clip_effect_set' and clip['kind'] == 'video':
            from .broll_timeline import _validate_effects, set_effect
            effect = op.get('effect')
            _validate_effects([effect])
            clip['effects'] = set_effect(clip.get('effects', []), effect)
            _validate_effects(clip['effects'])
        elif action == 'clip_props' and clip['kind'] == 'video':
            values = {key: op[key] for key in ('visible', 'talking_head', 'opacity') if key in op}
            if not values or any(type(values[key]) is not bool for key in ('visible', 'talking_head') if key in values):
                raise ValueError('Choose valid clip settings')
            clip.update(values)
        elif action == 'clip_motion' and clip['kind'] == 'video':
            if 'motion' not in op:
                raise ValueError('Choose motion values or reset motion')
            clip['motion'] = deepcopy(op['motion'])
        elif action == 'clip_keyframes' and clip['kind'] == 'video':
            setting, keys = op.get('setting'), op.get('keys')
            if not isinstance(setting, str) or setting not in KEYFRAME_SETTINGS or not isinstance(keys, list):
                raise ValueError('Choose scale, position or opacity keyframes')
            old = clip.get('keyframes', {})
            if keys:
                clip['keyframes'] = {**old, setting: deepcopy(keys)}
            elif setting in old:
                values = old[setting][0][1:]
                if setting == 'opacity':
                    clip['opacity'] = values[0]
                else:
                    motion = dict(clip.get('motion') or dict(offset_x=0, offset_y=0, scale=1))
                    motion.update(dict(scale=values[0]/100) if setting == 'scale'
                                  else dict(offset_x=values[0], offset_y=values[1]))
                    clip['motion'] = motion
                remaining = {k: v for k, v in old.items() if k != setting}
                if remaining:
                    clip['keyframes'] = remaining
                else:
                    clip.pop('keyframes')
        elif action == 'clip_opacity' and clip['kind'] == 'video':
            settings = {key: op[key] for key in ('opacity', *fade_fields(clip)) if key in op}
            if not settings:
                raise ValueError('Choose opacity or clip fade lengths')
            clip.update(settings)
        elif action == 'unlink':
            for component in companions:
                component['link_id'] = None
        elif action == 'link':
            video_id = clip['id'].removeprefix('audio:')
            pair = [c for c in clips if c['id'] in (video_id, 'audio:' + video_id)]
            if len(pair) != 2:
                raise ValueError('This clip no longer has its own audio or video to link')
            for component in pair:
                component['link_id'] = video_id
        elif action == 'delete':
            removed = {c['id'] for c in companions or [clip]}
            result['clips'] = [c for c in clips if c['id'] not in removed]
            result['removed'] = list(set(result.get('removed', [])) | removed)
        elif action == 'move':
            start = op.get('start_frame', clip['start_frame'])
            if type(start) is not int:
                raise ValueError('Choose a valid frame position')
            delta = start-clip['start_frame']
            for component in companions or [clip]:
                component['start_frame'] += delta
                component['manual'] = True
            clip['track_id'] = op.get('track_id', clip['track_id'])
            if clip['kind'] == 'audio':
                clip['suppressed'] = False
            overwrite(result, companions or [clip], op['id'], timebase)
        elif action == 'trim':
            lo, hi = op.get('source_in_s'), op.get('source_out_s')
            if not finite(lo) or not finite(hi):
                raise ValueError('Choose a valid source range')
            shift_in, shift_out = lo-clip['source_in_s'], hi-clip['source_out_s']
            group = companions or [clip]
            required = {t['id'] for t in tracks if t['required']}
            head = next((c for c in group if c['kind'] == 'video' and c['origin_kind'] == 'segment' and c['track_id'] in required), None)
            end = head['start_frame']+head['duration_frames'] if head else None
            delta = 0 if head else round(shift_in*timebase/clip['speed'])
            for component in group:
                previous_out = component['source_out_s']
                source_out = previous_out + shift_out
                duration = assets[component['asset_id']].duration_s
                if source_out > max(previous_out, duration) + 1e-8:
                    raise ValueError('Invalid source range: a trim cannot extend past the end of the file')
                component['source_in_s'] += shift_in
                component['source_out_s'] = source_out
                component['start_frame'] += delta
                component['duration_frames'] = round((component['source_out_s']-component['source_in_s'])*timebase/component['speed'])
                component['manual'] = True
            if head:
                trimmed = {c['id'] for c in group}
                later = {c['id'] for c in clips if c['track_id'] == head['track_id'] and c['start_frame'] >= end} - trimmed
                links = {c.get('link_id') for c in clips if c['id'] in later} - {None}
                for slid in clips:
                    if slid['id'] not in trimmed and (slid['id'] in later or slid.get('link_id') in links):
                        slid['start_frame'] += head['start_frame']+head['duration_frames']-end
        elif action == 'split':
            at = op.get('at_frame')
            if type(at) is not int or not clip['start_frame'] < at < clip['start_frame']+clip['duration_frames']:
                raise ValueError('Split must be inside the selected clip')
            if any(c['kind'] == 'video' and c['origin_kind'] != 'placed' for c in companions or [clip]):
                raise ValueError('Split this linked source through its video component')
            for component in companions or [clip]:
                left_count = at-component['start_frame']
                right = deepcopy(component)
                right['id'] += f"~{op['id']}:right"
                right['origin_kind'] = 'placed'
                right['start_frame'] = at
                right['duration_frames'] -= left_count
                right['source_in_s'] += left_count*component['speed']/timebase
                component['duration_frames'] = left_count
                component['source_out_s'] = right['source_in_s']
                component[fade_fields(component)[1]] = 0
                right[fade_fields(right)[0]] = 0
                if component.get('link_id'):
                    right['link_id'] = f"{component['link_id']}~{op['id']}:right"
                clips.append(right)
        elif action == 'rate_stretch':
            count = op.get('duration_frames')
            if type(count) is not int or not 1 <= count <= 2**53-1:
                raise ValueError('Choose a positive whole-frame duration')
            group = companions or [clip]
            geometry = (clip['start_frame'], clip['duration_frames'], clip['source_in_s'], clip['source_out_s'], clip['speed'])
            if any((c['start_frame'], c['duration_frames'], c['source_in_s'], c['source_out_s'], c['speed']) != geometry for c in group):
                raise ValueError('Linked components have different timing. Align them before rate stretching.')
            identities = {c['id'] for c in group}
            limit = min((c['start_frame']-clip['start_frame'] for c in clips if c['id'] not in identities
                         and any(c['track_id'] == part['track_id'] for part in group)
                         and c['start_frame'] >= clip['start_frame']+clip['duration_frames']), default=2**53-1)
            count = min(count, limit)
            for component in group:
                if count > (component['source_out_s']-component['source_in_s'])*timebase + 1e-8:
                    component['source_out_s'] = min(component['source_out_s'], assets[component['asset_id']].duration_s)
                component['duration_frames'] = count
                component['speed'] = (component['source_out_s']-component['source_in_s'])*timebase/count
        elif action == 'speed':
            speed = op.get('speed')
            if not finite(speed) or speed <= 0:
                raise ValueError('Speed must be positive and finite')
            for component in companions or [clip]:
                if speed < 1:
                    component['source_out_s'] = min(component['source_out_s'], assets[component['asset_id']].duration_s)
                length = (component['source_out_s']-component['source_in_s'])*timebase
                component['duration_frames'] = max(1, round(length/speed))
                component['speed'] = length/component['duration_frames']
        elif action == 'ripple_delete':
            if op.get('asset_id') != clip['asset_id']:
                raise ValueError('This clip no longer shows that footage')
            first, last = ripple_frames(clip, op.get('source_in_s'), op.get('source_out_s'), timebase)
            close_time(result, first, last, op['id'], timebase)
        elif action == 'audio_enabled' and clip['kind'] == 'audio' and type(op.get('enabled')) is bool:
            clip['suppressed'] = not op['enabled']
        else:
            raise ValueError('Unsupported track edit')
    if action != 'clip_opacity':
        for component in result['clips']:
            clamp_fades(component)
    if action != 'batch':
        refuse_locked_changes(layout, result)
    previous = {c['id']: c for c in layout['clips']} if action != 'batch' else {}
    targets = {c['id'] for c in [clip, *companions]} if action == 'ripple_delete' else set()
    for component in result['clips']:
        identity = component['id']
        old = previous.get(identity)
        if old is None and component['origin_kind'] == 'overlay':
            old = previous.get(identity.rpartition('~')[0])
        if old is None or old == component:
            continue
        if (action in {'ripple_delete', 'delete_clips'} and identity not in targets
                and component == {**old, 'start_frame': component['start_frame'], 'manual': True}):
            continue
        component['hand_edited'] = True
    validate_layout(result, assets, timebase, media, frame_size, limit_scale)
    return result


def public_layout(layout):
    result = {k: deepcopy(layout[k]) for k in ('version', 'tracks', 'clips')}
    for clip in result['clips']:
        clip.pop('hand_edited', None)
        clip['source_in'], clip['source_out'] = rational(clip.pop('source_in_s')), rational(clip.pop('source_out_s'))
    return result


def project_layout(layout, segments, overlays):
    from dataclasses import replace
    by_segment = {c['origin_id']: c for c in layout['clips'] if c['kind'] == 'video' and c['origin_kind'] == 'segment'}
    by_overlay = {c['origin_id']: c for c in layout['clips'] if c['kind'] == 'video' and c['origin_kind'] == 'overlay'}
    known = {s.seg_id: s for s in segments}
    additions = {key: [] for key in known}
    for identity in by_segment:
        if identity in known:
            continue
        parent = max((key for key in known if identity.startswith(key+':') or identity.startswith(key+'~')), key=len, default=None)
        if parent is not None:
            additions[parent].append(replace(known[parent], seg_id=identity, markers=list(known[parent].markers), reasons=list(known[parent].reasons)))
    segments = [piece for segment in segments for piece in [segment, *sorted(additions[segment.seg_id], key=lambda s: by_segment[s.seg_id]['start_frame'])]]
    result = []
    for segment in segments:
        clip = by_segment.get(segment.seg_id)
        if clip is None:
            continue
        segment.source_in_s, segment.source_out_s = clip['source_in_s'], clip['source_out_s']
        segment.timeline_speed = clip['speed']
        segment.timeline_duration_frames = clip['duration_frames']
        if clip.get('manual'):
            segment.timeline_start_frame = clip['start_frame']
        result.append(segment)
    parents = {c.clip_id: c for c in overlays}
    overlays = list(overlays)
    for identity in by_overlay.keys()-parents.keys():
        parent = max((key for key in parents if identity.startswith(key+'~')), key=len, default=None)
        if parent is not None:
            overlays.append(replace(parents[parent], clip_id=identity))
    overlays = [replace(c, start_frame=by_overlay[c.clip_id]['start_frame'], track_id=by_overlay[c.clip_id]['track_id'],
                        source_in_s=by_overlay[c.clip_id]['source_in_s'], source_out_s=by_overlay[c.clip_id]['source_out_s'],
                        duration_frames=by_overlay[c.clip_id]['duration_frames'], speed=by_overlay[c.clip_id]['speed'],
                        opacity=by_overlay[c.clip_id]['opacity'])
                for c in overlays if c.clip_id in by_overlay]
    return result, overlays


def narration_segments(layout, segments):
    if layout is None:
        return segments
    narration = []
    for clip in layout['clips']:
        origin = semantic_origin(clip)
        if clip['kind'] == 'audio' and origin['kind'] == 'segment':
            segment = EditSegment(clip['asset_id'], origin['span_id'], clip['source_in_s'], clip['source_out_s'], 0, 0, 1,
                                  seg_id=clip['id'].removeprefix('audio:segment:') if clip['id'].startswith('audio:segment:') else clip['origin_id'], kind=clip['policy'])
            segment.timeline_start_frame = clip['start_frame']
            segment.timeline_speed = clip['speed']
            segment.timeline_duration_frames = clip['duration_frames']
            narration.append(segment)
    return narration


def narration_signature(layout, segments):
    if layout is not None:
        return [(c['id'], c['asset_id'], semantic_origin(c)['span_id'], c['policy'], c['track_id'],
                 c['start_frame'], c['duration_frames'], c['source_in_s'], c['source_out_s'],
                 c['speed'], c['suppressed'], c.get('link_id'))
                for c in layout['clips'] if c['kind'] == 'audio' and semantic_origin(c)['kind'] == 'segment']
    signature, cursor = [], 0
    for segment in segments:
        lo, hi = snap(segment.source_in_s, segment.source_out_s, 30)
        start = getattr(segment, 'timeline_start_frame', cursor)
        signature.append(('audio:segment:' + segment.seg_id, segment.asset_id, segment.span_id, segment.kind,
                          'a1', start, hi - lo, lo / 30, hi / 30, 1.0, False, 'segment:' + segment.seg_id))
        cursor = start + hi - lo
    return signature


def can_merge_components(layout, left, right):
    pairs = [[c for c in layout['clips'] if c['id'] == identity or c.get('link_id') == identity] for identity in (left, right)]
    return bool(pairs[0]) and len(pairs[0]) == len(pairs[1]) and all(
        any(a['kind'] == b['kind'] and a['track_id'] == b['track_id']
            and a['start_frame']+a['duration_frames'] == b['start_frame'] for b in pairs[1]) for a in pairs[0])


def merge_video_fades(layout, left, right):
    if not can_merge_components(layout, left, right):
        raise ValueError('Merge requires adjacent components on the same tracks')
    result = copy_layout(layout)
    a, b = (next(c for c in result['clips'] if c['id'] == identity) for identity in (left, right))
    if a['opacity'] != b['opacity']:
        raise ValueError('Cannot merge clips with different opacity. Match their opacity first.')
    if a['visible'] != b['visible']:
        raise ValueError('Cannot merge clips with different visibility. Match their visibility first.')
    if a['origin_kind'] == 'segment' and a.get('effects', []) != b.get('effects', []):
        raise ValueError('Cannot merge clips with different effects. Match their effects first.')
    audio_ids = {'audio:'+left, 'audio:'+right}
    settings = {(c['visible'], c['suppressed']) for c in result['clips'] if c['id'] in audio_ids}
    if len(settings) > 1:
        raise ValueError('Cannot merge clips with different sound settings. Match their sound settings first.')
    if (a.get('motion') or dict(offset_x=0, offset_y=0, scale=1)) != (b.get('motion') or dict(offset_x=0, offset_y=0, scale=1)):
        raise ValueError('Cannot merge clips with different motion. Match their position and scale first.')
    if a.get('keyframes') != b.get('keyframes'):
        raise ValueError('Cannot merge clips with different keyframes. Match their keyframes first.')
    if a.get('video_fade_out_frames', 0) or b.get('video_fade_in_frames', 0):
        raise ValueError('Cannot merge clips with fades at the join. Remove those inner fades first.')
    a['video_fade_out_frames'] = b.get('video_fade_out_frames', 0)
    return result
