import math
import re
from dataclasses import dataclass
from itertools import pairwise

from .broll_effects import EffectPlan
from .broll_inset import display_size
from .export_tracks import _plan, _zoom_at
from .export_xmeml import TIMEBASE
from .keep_mode import _subtract
from .tall import fade_keys, is_talking_head, with_motion
from .tracks import keyed, keyframe_plan

LONG_HOLD_S = 20
SHORT_CLIP_FRAMES = 15
COVERS_FROM = .8
RESULTS_BY = 0.75
LAST_SECTION_S = 60
CLOSING_WORDS = {'conclusion', 'conclusions', 'takeaway', 'takeaways', 'wrap', 'wrapping', 'wrapup', 'up'}
SMALL_WORDS = {'a', 'and', 'final', 'in', 'key', 'main', 'my', 'the'}
RESULT_WORDS = {'result', 'results', 'score', 'scores', 'cost', 'costs', 'comparison', 'comparisons', 'compare',
                'compared', 'comparing', 'versus', 'vs', 'verdict', 'verdicts'}
UNMOVED = dict(offset_x=0, offset_y=0, scale=1)


@dataclass
class Shot:
    start: int
    end: int
    clip: dict
    last_clip: dict
    last_plan: EffectPlan
    layer: int


def cut_report(layout, assets, size, chapters=(), insets=(), side_graphics=frozenset()) -> dict:
    shown = _shown(layout, assets, size, side_graphics)
    shots = _shots(shown)
    end = max((shot.end for shot in shots), default=0)
    graphics = [span for clip, _, looks, spans in shown if clip['policy'] == 'motion_graphics'
                for span in _within(spans, _covered(clip, looks, side_graphics))]
    moves = [(spans, round(start * TIMEBASE), round(stop * TIMEBASE)) for clip, plan, _, spans in shown
             for start, stop in _moves(clip, plan)]
    moving = [span for spans, *move in moves for span in _within(spans, [move])]
    changes = {0, end, *(edge for shot in shots for edge in (shot.start, shot.end)),
               *(edge for span in [*graphics, *moving] for edge in span),
               *(start for spans, start, _ in moves if any(lo <= start < hi for lo, hi in spans))}
    busy = _frames([*graphics, *moving])
    holds = [(lo, hi) for lo, hi in pairwise(sorted(changes)) if lo not in busy]
    screen = _frames(span for clip, _, _, spans in shown if clip['policy'] == 'screencast' for span in spans)
    zoomed = _frames(span for clip, plan, looks, spans in shown if clip['policy'] == 'screencast'
                     for span in _within(spans, _zooms(plan, looks)))
    face = _frames(span for clip, _, looks, spans in shown if _is_face(clip) for span in _within(spans, _covered(clip, looks, side_graphics)))
    face -= _frames(span for clip, _, _, spans in shown if not _is_face(clip) and clip['asset_id'] not in side_graphics
                    for span in spans)
    items = [*_hold_items(holds, shots, assets), *_short_items(shots, assets), *_chapter_items(chapters, end / TIMEBASE)]
    return {'items': sorted(items, key=lambda item: item['at_s']),
            'numbers': {'screencast_zoomed': _share(screen & zoomed, len(screen)),
                        'screencast_small_head': _share(screen & _frames(insets), len(screen)),
                        'full_face': _share(face, end),
                        'longest_hold_s': max(((hi - lo) / TIMEBASE for lo, hi in holds), default=None)}}


def numbers_line(numbers) -> str:
    shares = [f'{label} {numbers[key]:.0%}' for label, key in (
        ('Zoomed', 'screencast_zoomed'), ('Small head', 'screencast_small_head'), ('Full face', 'full_face'))
        if numbers[key] is not None]
    hold = numbers['longest_hold_s']
    return ' · '.join([*shares, *([] if hold is None else [f'Longest hold {hold:.0f} s'])])


def _frames(spans) -> set[int]:
    return {frame for lo, hi in spans for frame in range(lo, hi)}


def _share(part, whole):
    return round(len(part) / whole, 3) if whole else None


def _is_face(clip) -> bool:
    return is_talking_head(clip) and clip['policy'] != 'external'


def _span(clip):
    return clip['start_frame'], clip['start_frame'] + clip['duration_frames']


def _within(spans, ranges):
    return [(max(lo, a), min(hi, b)) for lo, hi in spans for a, b in ranges if max(lo, a) < min(hi, b)]


def _keys(clip):
    faded = clip.get('video_fade_in_frames') or clip.get('video_fade_out_frames')
    return {**clip.get('keyframes', {}), **({'opacity': fade_keys(clip, *_span(clip))} if faded else {})}


def _looks(clip, plan, display, size):
    (lo, hi), keys, motion = _span(clip), _keys(clip), clip.get('motion') or UNMOVED

    def look(frame, fitted):
        source = clip['source_in_s'] + (frame - lo) * clip['speed'] / TIMEBASE
        opacity = keyed(keys['opacity'], source)[0] if 'opacity' in keys else clip['opacity']
        k = keyed(keys['scale'], source)[0] / 100 if 'scale' in keys else motion['scale']
        x, y = keyed(keys['position'], source) if 'position' in keys else (motion['offset_x'], motion['offset_y'])
        scale, *middle = with_motion(fitted, [side / 2 for side in size], dict(scale=k, offset_x=x, offset_y=y))
        filled = math.prod(max(0, min(whole, at + scale * side / 2) - max(0, at - scale * side / 2)) / whole
                           for at, side, whole in zip(middle, display, size))
        return round(opacity, 6), round(k, 6), filled

    still = look(lo, (plan.conform.scale, plan.conform.center_x, plan.conform.center_y))
    # A zoom only adds picture, so a clip that covers keeps covering.
    if not keys and (not plan.zooms or _covers(*still)):
        return [(lo, hi, still)]
    return [(frame, frame + 1, look(frame, _zoom_at(plan, frame / TIMEBASE))) for frame in range(lo, hi)]


def _covers(opacity, _, filled) -> bool:
    return opacity >= 1 and filled >= COVERS_FROM


def _where(looks, wanted):
    runs = []
    for lo, hi, look in looks:
        if not wanted(*look):
            continue
        if runs and runs[-1][1] == lo:
            runs[-1] = runs[-1][0], hi
        else:
            runs.append((lo, hi))
    return runs


def _covered(clip, looks, side_graphics):
    return [] if clip['asset_id'] in side_graphics else _where(looks, _covers)


def _zooms(plan, looks):
    return [*((round(z.start_s * TIMEBASE), round(z.end_s * TIMEBASE)) for z in plan.zooms if z.status == 'applied'),
            *_where(looks, lambda _, scale, __: scale > 1)]


def _shown(layout, assets, size, side_graphics):
    shown, above = [], []
    for track in reversed(layout['tracks']):
        if track['kind'] != 'video' or not track['visible']:
            continue
        lane = []
        for clip in sorted(layout['clips'], key=lambda c: c['start_frame']):
            if clip['track_id'] == track['id'] and clip['visible'] and not clip['suppressed']:
                asset = assets[clip['asset_id']]
                plan = _plan(clip, asset, size)
                lane.append((clip, plan, _looks(clip, plan, display_size(asset), size)))
        for clip, plan, looks in lane:
            if spans := _subtract(_where(looks, lambda opacity, _, filled: opacity > 0 and filled > 0), above):
                shown.append((clip, plan, looks, spans))
        above += [span for clip, _, looks in lane for span in _covered(clip, looks, side_graphics)]
    return shown


def _shots(shown) -> list[Shot]:
    shots = []
    for lo, hi, layer in sorted((lo, hi, layer) for layer, (*_, spans) in enumerate(shown) for lo, hi in spans):
        clip, plan = shown[layer][:2]
        if shot := next((shot for shot in shots if shot.end == lo and _runs_on(shot, clip, plan)), None):
            shot.end, shot.last_clip, shot.last_plan = hi, clip, plan
        else:
            shots.append(Shot(lo, hi, clip, clip, plan, layer))
    return shots


def _runs_on(shot, clip, plan) -> bool:
    before, at = shot.last_clip, shot.end / TIMEBASE
    return (_span(before)[1] == clip['start_frame']
            and all(before.get(key) == clip.get(key) for key in ('asset_id', 'speed', 'opacity', 'keyframes'))
            and (before.get('motion') or UNMOVED) == (clip.get('motion') or UNMOVED)
            and abs(before['source_out_s'] - clip['source_in_s']) * TIMEBASE < 0.5
            and not before.get('video_fade_out_frames') and not clip.get('video_fade_in_frames')
            and _zoom_at(shot.last_plan, at - 1e-9) == _zoom_at(plan, at)
            and {h.effect_id for h in plan.highlights if h.status == 'shown' and not h.fade_in_s}
            <= {h.effect_id for h in shot.last_plan.highlights if h.status == 'shown'})


def _moves(clip, plan):
    for zoom in plan.zooms:
        if zoom.status != 'applied':
            continue
        if zoom.in_end_s > zoom.start_s:
            yield zoom.start_s, zoom.in_end_s
        if zoom.end_s > zoom.out_start_s:
            yield zoom.out_start_s, zoom.end_s
    yield from ((h.start_s, h.start_s) for h in plan.highlights if h.status == 'shown' and h.fade_in_s)
    for points in keyframe_plan({**clip, 'keyframes': _keys(clip)}, TIMEBASE).values():
        yield from ((a[0], b[0]) for a, b in pairwise(points) if a[1:] != b[1:])


def _item(key, frame, text, detail) -> dict:
    return {'key': key, 'at_s': math.ceil(round(frame * 1000 / TIMEBASE, 6)) / 1000, 'text': text, 'detail': detail}


def _hold_items(holds, shots, assets):
    for lo, hi in holds:
        seconds = (hi - lo) / TIMEBASE
        if seconds <= LONG_HOLD_S:
            continue
        shot = min((shot for shot in shots if shot.start <= lo < shot.end), key=lambda shot: shot.layer, default=None)
        place = f"{shot.clip['id']}:{lo - shot.clip['start_frame']}" if shot else f'empty:{lo}'
        yield _item(f'hold:{place}:{seconds:.0f}', lo, f'{seconds:.0f} s with no cut, zoom or highlight',
                    f"Long hold on {assets[shot.clip['asset_id']].filename}" if shot else 'Long hold on an empty picture')


def _short_items(shots, assets):
    for shot in shots:
        count = shot.end - shot.start
        if count < SHORT_CLIP_FRAMES:
            yield _item(f"short:{shot.clip['id']}:{shot.start - shot.clip['start_frame']}:{count}", shot.start,
                        f"{count} frame{'s' * (count > 1)} on screen",
                        f"Short clip of {assets[shot.clip['asset_id']].filename}")


def _chapter_items(chapters, end_s):
    if len(chapters) < 2 or not end_s:
        return
    named = [(start_ms / 1000, section, set(re.findall('[a-z]+', section.title.lower())) - SMALL_WORDS)
             for start_ms, section in chapters]
    for start, section, words in named:
        if words and words <= CLOSING_WORDS:
            yield _item(f'name:{section.heading_index}:{section.title}', start * TIMEBASE, f'A chapter named “{section.title}”',
                        'The name does not say what is in it')
    first = next(((start, section) for start, section, words in named if words & RESULT_WORDS), None)
    if first is None:
        yield _item('results:none', 0, 'No chapter name mentions results, scores, cost, a comparison or a verdict',
                    f'{len(chapters)} chapters')
    elif first[0] / end_s > RESULTS_BY:
        share = f'{first[0] / end_s:.0%}'
        yield _item(f'results:{first[1].heading_index}:{share}', first[0] * TIMEBASE,
                    f'The first chapter about results starts {share} into the video', f'“{first[1].title}”')
    start, section, _ = named[-1]
    if (seconds := end_s - start) > LAST_SECTION_S:
        yield _item(f'last:{section.heading_index}:{seconds:.0f}', start * TIMEBASE, f'The last section runs {seconds:.0f} s',
                    f'“{section.title}”')
