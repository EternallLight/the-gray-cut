import math

from .tracks import semantic_origin

EPS = 1e-8
FRAME_EPS = 1e-6


def _end(clip):
    return clip['start_frame'] + clip['duration_frames']


def _anchor(clip, start, end, side=None):
    anchor = dict(clip_id=clip['id'], media=clip['kind'], asset_id=clip['asset_id'], start=start, end=end)
    return {**anchor, 'side': side} if side else anchor


def _rank(layout, clip):
    talking_head = semantic_origin(clip)['kind'] == 'segment'
    index = [t['id'] for t in layout['tracks']].index(clip['track_id'])
    picture = clip['kind'] == 'video'
    return (0 if talking_head and picture else 1 if talking_head else 2), not picture, -index if picture else index


def capture(layout, target, timebase=30, *, side=None):
    kind = target.get('kind') if isinstance(target, dict) else None
    if kind not in {'point', 'clip', 'cut', 'range'} or kind == 'cut' and target.get('edge') not in {'in', 'out'}:
        raise ValueError('Feedback target must be a point, clip, cut, or range')
    clips = {c['id']: c for c in layout['clips']}

    def named(identity):
        if not isinstance(identity, str) or identity not in clips:
            raise ValueError('This clip is no longer on the timeline')
        return clips[identity]

    if kind == 'point':
        at = target.get('at')
        last = max(map(_end, layout['clips']), default=0)
        if type(at) not in (int, float) or not math.isfinite(at) or not 0 <= at * timebase <= last + FRAME_EPS:
            raise ValueError('Feedback timestamp is outside the timeline')
        frame = at * timebase
        if 'clip_id' in target:
            clip = named(target['clip_id'])
            if not clip['start_frame'] - FRAME_EPS <= frame <= _end(clip) + FRAME_EPS:
                raise ValueError('The playhead is not on this clip')
        else:
            under = [c for c in layout['clips'] if c['start_frame'] - FRAME_EPS <= frame <= _end(c) + FRAME_EPS]
            if not under:
                raise ValueError('Nothing is on the timeline at this time')
            clip = min(under, key=lambda c: (frame <= c['start_frame'] + FRAME_EPS if side == 'left'
                                             else frame >= _end(c) - FRAME_EPS, *_rank(layout, c)))
        moment = clip['source_in_s'] + (at - clip['start_frame'] / timebase) * clip['speed']
        moment = min(clip['source_out_s'], max(clip['source_in_s'], moment))
        return dict(kind=kind, timeline_start=at, timeline_end=None, anchors=[_anchor(clip, moment, moment, side)])
    if kind == 'clip':
        clip = named(target.get('clip_id'))
        return dict(kind=kind, timeline_start=clip['start_frame'] / timebase, timeline_end=_end(clip) / timebase,
                    anchors=[_anchor(clip, clip['source_in_s'], clip['source_out_s'])])
    if kind == 'cut':
        clip = named(target.get('clip_id'))
        lane = [c for c in layout['clips'] if c['track_id'] == clip['track_id']]
        if target['edge'] == 'in':
            left, right = next((c for c in lane if _end(c) == clip['start_frame']), None), clip
        else:
            left, right = clip, next((c for c in lane if c['start_frame'] == _end(clip)), None)
        if left is None or right is None:
            raise ValueError('There is no cut here. Nothing touches this edge of the clip.')
        return dict(kind=kind, timeline_start=right['start_frame'] / timebase, timeline_end=None,
                    anchors=[_anchor(left, left['source_out_s'], left['source_out_s'], 'left'),
                             _anchor(right, right['source_in_s'], right['source_in_s'], 'right')])
    identities = target.get('clip_ids')
    if not isinstance(identities, list) or not identities:
        raise ValueError('Select one or more clips first')
    chosen = sorted((named(identity) for identity in dict.fromkeys(identities)), key=lambda c: (c['start_frame'], c['id']))
    return dict(kind=kind, timeline_start=min(c['start_frame'] for c in chosen) / timebase,
                timeline_end=max(map(_end, chosen)) / timebase,
                anchors=[_anchor(c, c['source_in_s'], c['source_out_s']) for c in chosen])


def showing(layout, asset_id, media, start, end, timebase=30):
    moment = end - start <= EPS
    return [_shown(c, start, end, timebase) for c in layout['clips']
            if c['kind'] == media and c['asset_id'] == asset_id
            and (c['source_in_s'] <= end + EPS and c['source_out_s'] >= start - EPS if moment
                 else min(c['source_out_s'], end) - max(c['source_in_s'], start) > EPS)]


def _shown(clip, start, end, timebase):
    lo, hi = max(clip['source_in_s'], start), min(clip['source_out_s'], end)
    lo, hi = min(lo, clip['source_out_s']), max(hi, clip['source_in_s'])
    at = clip['start_frame'] / timebase
    return dict(clip_id=clip['id'], track_id=clip['track_id'], asset_id=clip['asset_id'], start=lo, end=hi,
                source_in_s=clip['source_in_s'], source_out_s=clip['source_out_s'],
                timeline_start=at + (lo - clip['source_in_s']) / clip['speed'],
                timeline_end=at + (hi - clip['source_in_s']) / clip['speed'])


def _holders(anchor, layout, timebase):
    identity = anchor.get('clip_id') or 'segment:' + anchor['seg_id']
    start, end = anchor['start'], anchor['end']
    moment = end - start <= EPS
    held = showing(layout, anchor['asset_id'], anchor.get('media', 'video'), start, end, timebase)
    family = [c for c in held if c['clip_id'] == identity or c['clip_id'].startswith((identity + ':', identity + '~'))]
    held = family or held
    if moment:
        playing = [c for c in held if (c['source_in_s'] < start - EPS if anchor.get('side') == 'left'
                                       else start < c['source_out_s'] - EPS)]
        held = playing or held
    if not family and any(min(a['source_out_s'], b['source_out_s']) - max(a['source_in_s'], b['source_in_s'])
                          > (-EPS if moment else EPS) for i, a in enumerate(held) for b in held[i + 1:]):
        return None
    return held


def _cut_pairs(layout, left, right):
    clips = {c['id']: c for c in layout['clips']}
    ends = {(c['track_id'], _end(clips[c['clip_id']])): c
            for c in left if abs(c['start'] - c['source_out_s']) <= EPS}
    pairs = []
    for c in right:
        frame = clips[c['clip_id']]['start_frame']
        edge = (c['track_id'], frame)
        if edge in ends and abs(c['start'] - c['source_in_s']) <= EPS:
            pairs.append((ends[edge], c, frame))
    return pairs


def resolve(reference, layout, timebase=30):
    kind = reference['kind']
    clips, edges, ambiguous = [], {}, False
    for anchor in reference['anchors']:
        held = _holders(anchor, layout, timebase)
        if not held:
            ambiguous |= held is None
            if kind in ('cut', 'span'):
                clips = []
                break
            continue
        clips += held
        if kind == 'cut':
            edges[anchor.get('side')] = held
    if not clips:
        return dict(unresolved='ambiguous' if ambiguous else 'gone')
    if kind == 'span':
        if len(clips) != 2:
            return dict(unresolved='ambiguous')
        if clips[0]['timeline_start'] >= clips[1]['timeline_start']:
            return dict(unresolved='gone')
    if kind == 'cut':
        pairs = _cut_pairs(layout, edges.get('left', []), edges.get('right', []))
        if len(pairs) != 1:
            return dict(unresolved='ambiguous' if pairs else 'gone')
        left, right, frame = pairs[0]
        clips, start, end = [left, right], frame / timebase, frame / timebase
    else:
        start, end = min(c['timeline_start'] for c in clips), max(c['timeline_end'] for c in clips)
    return dict(timeline_start=start, timeline_end=end,
                clips=[{key: c[key] for key in ('clip_id', 'track_id', 'asset_id', 'start', 'end')} for c in clips])
