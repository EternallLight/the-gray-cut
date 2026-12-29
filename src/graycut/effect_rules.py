import math
from dataclasses import dataclass, replace

from .broll_effects import (EDGE_S, ZOOM_FILL, ZOOM_MOVE_S, Rect, conform_transform, effect_plan,
                            frame_rect, frame_target, zoom_transform)
from .broll_inset import card_box, display_size
from .broll_timeline import OverlayClip
from .tracks import keyed


LIMITS = {'zoom': {'gap_s': 2, 'hold_s': (1.5, 8), 'amount': (1.2, 2)},
          'highlight': {'gap_s': 10, 'length_s': (1, 6)}}
ZOOM_WIDE_S, ZOOM_FAST = 0.6, 1.5


# A zoom shorter than 3 s spends a third on each move.
def _zoom_room(hold: float, moves: int) -> float:
    return min(hold * 3 / (3 - moves), hold + moves * ZOOM_MOVE_S)


ZOOM_CLIP_S = ZOOM_WIDE_S + _zoom_room(LIMITS['zoom']['hold_s'][0], 1)


@dataclass(frozen=True)
class Placed:
    effect_id: str
    clip_id: str
    section_id: str | None
    kind: str
    start_s: float
    hold_start_s: float
    hold_end_s: float
    end_s: float
    rect: Rect
    box: Rect
    amount: float

    @property
    def holds_to_cut(self) -> bool:
        return self.kind == 'zoom' and self.hold_end_s == self.end_s


def _overlaps(a, b) -> bool:
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


def _contains(outer, inner) -> bool:
    return (outer[0] <= inner[0] + EDGE_S and outer[1] <= inner[1] + EDGE_S
            and inner[0] + inner[2] <= outer[0] + outer[2] + EDGE_S and inner[1] + inner[3] <= outer[1] + outer[3] + EDGE_S)


def conflict(a: Placed, b: Placed) -> str | None:
    if a.kind == b.kind:
        # A zoom already in at its cut has no move to pump.
        already_in = a.kind == 'zoom' and (a.hold_start_s == a.start_s or b.hold_start_s == b.start_s)
        if not already_in and abs(a.start_s - b.start_s) < LIMITS[a.kind]['gap_s'] - EDGE_S:
            return f'{a.kind} starts within {LIMITS[a.kind]["gap_s"]} s of another {a.kind}'
        return clash(a, b) if a.clip_id == b.clip_id else None
    return mixed_conflict(a, b)


def _hold_fix(p: Placed, clip: OverlayClip, least: float) -> str:
    start, end = clip.start_frame / 30, clip.end_frame / 30
    moves_in, moves_out = p.start_s > start + EDGE_S, p.end_s < end - EDGE_S
    first, last = clip.source_in_s, clip.source_out_s
    if p.start_s + _zoom_room(least, moves_in) <= end + EDGE_S:
        out_s = clip.source_in_s + (p.start_s + _zoom_room(least, moves_in + 1) - start) * clip.speed
        return f'set out_s to at least {_seconds(min(math.ceil(out_s * 100) / 100, last))} for a {least} s hold'
    if p.end_s - _zoom_room(least, moves_out) >= start - EDGE_S:
        in_s = clip.source_in_s + (p.end_s - _zoom_room(least, moves_out + 1) - start) * clip.speed
        return f'set in_s to at most {_seconds(max(math.floor(in_s * 100) / 100, first))} for a {least} s hold'
    return (f'a zoom on it holds at most {end - start:.2f} s, from in_s {_seconds(first)} to out_s {_seconds(last)}; '
            'leave the clip wide')


def _seconds(t: float) -> str:
    return text if float(text := f'{t:.2f}') == t else repr(t)


def placed_effects(clip, asset, sequence, section_id=None) -> list[Placed]:
    if not clip.effects:
        return []
    display, plan = display_size(asset), effect_plan(clip, asset, sequence, 30)
    by_id = {effect['id']: effect for effect in clip.effects}
    return [*(Placed(z.effect_id, clip.clip_id, section_id, 'zoom', z.start_s, z.in_end_s, z.out_start_s, z.end_s,
                     z.rect, frame_rect(z.rect, plan.conform, display), z.amount)
              for z in plan.zooms if z.status != 'disabled'),
            *(Placed(h.effect_id, clip.clip_id, section_id, 'highlight', h.start_s, h.start_s, h.end_s, h.end_s,
                     tuple(by_id[h.effect_id]['rect']), h.frame_rect, 1.0)
              for h in plan.highlights if h.status != 'disabled')]


def fit_zoom(rect, asset, sequence) -> Rect:
    framed = frame_target(rect, display_size(asset), sequence, LIMITS['zoom']['amount'][1])
    if not _contains(framed, rect):
        raise ValueError('zoom target does not fit a sequence-shaped view inside the frame; '
                         'pick a smaller target or skip the zoom')
    return framed


def zoom_wanted(rect, asset, sequence) -> float:
    display = display_size(asset)
    (dw, dh), (sw, sh) = display, sequence
    width = max(rect[2] * dw, rect[3] * dh * sw / sh) / ZOOM_FILL
    return sw / width / conform_transform(display, sequence).scale


def limit_error(p: Placed, clip: OverlayClip, *, allow_open_hold=True) -> str | None:
    limits = LIMITS[p.kind]
    hold = p.hold_end_s - p.hold_start_s
    if p.kind == 'zoom':
        if p.amount < limits['amount'][0] - EDGE_S:
            return (f'zoom target fits at {p.amount:.2f}x, under {limits["amount"][0]}x; '
                    'pick a smaller target or skip the zoom')
        least, most = limits['hold_s']
        outside = f'zoom hold {hold:.2f} s is outside {least}-{most} s'
        if hold < least - EDGE_S:
            return outside + f'; this clip plays at {clip.speed:.2f}x, so ' + _hold_fix(p, clip, least)
        if hold > most + EDGE_S and (not allow_open_hold or p.hold_end_s < p.end_s - EDGE_S):
            return outside
    elif not limits['length_s'][0] - EDGE_S <= hold <= limits['length_s'][1] + EDGE_S:
        return f'highlight length {hold:.2f} s is outside {limits["length_s"][0]}-{limits["length_s"][1]} s'
    return None


def mixed_conflict(a: Placed, b: Placed) -> str | None:
    highlight, zoom = (a, b) if a.kind == 'highlight' else (b, a)
    if highlight.end_s <= zoom.start_s + EDGE_S or zoom.end_s <= highlight.start_s + EDGE_S:
        return None
    if (zoom.hold_start_s <= highlight.start_s + EDGE_S and highlight.end_s <= zoom.hold_end_s + EDGE_S
            and _contains(zoom.rect, highlight.rect)):
        return None
    return 'highlight overlaps a zoom outside its hold or its rect'


def clash(a: Placed, b: Placed) -> str | None:
    if a.kind != b.kind:
        return mixed_conflict(a, b)
    if min(a.end_s, b.end_s) - max(a.start_s, b.start_s) > EDGE_S:
        return f'This {a.kind} overlaps {a.kind} {b.effect_id} on this clip; a clip shows one {a.kind} at a time.'
    return None


def under_card(p: Placed, sequence, motion=None, keyframes=None) -> bool:
    if p.kind != 'highlight':
        return False
    card = card_box(*sequence)
    if not motion and not keyframes:
        return _overlaps(p.box, card)

    motion = motion or dict(scale=1, offset_x=0, offset_y=0)
    keyframes = keyframes or {}
    scales, positions = keyframes.get('scale'), keyframes.get('position')
    x, y, width, height = p.box
    left, top, card_width, card_height = card
    cx, cy = (size / 2 for size in sequence)

    def distances(at):
        scale = keyed(scales, at)[0] if scales else motion['scale']
        dx, dy = keyed(positions, at) if positions else (motion['offset_x'], motion['offset_y'])
        gx, gy = (x - cx)*scale + cx + dx, (y - cy)*scale + cy + dy
        return (left + card_width - gx, gx + width*scale - left,
                top + card_height - gy, gy + height*scale - top)

    times = sorted({p.start_s, p.end_s, *(t for points in (scales, positions) for t, *_ in points or ()
                                         if p.start_s < t < p.end_s)})
    distances_at_edges = [distances(t) for t in times]
    for start, end in zip(distances_at_edges, distances_at_edges[1:]):
        earliest, latest = 0.0, 1.0
        for first, last in zip(start, end):
            if max(first, last) <= 0:
                break
            if first <= 0:
                earliest = max(earliest, first / (first - last))
            elif last <= 0:
                latest = min(latest, first / (first - last))
        else:
            if earliest < latest:
                return True
    return False


def zoom_under_card(p: Placed, target, asset, sequence, motion=None, keyframes=None) -> bool:
    display = display_size(asset)
    box = frame_rect(target, zoom_transform(p.rect, display, sequence), display)
    held = replace(p, kind='highlight', start_s=p.hold_start_s, end_s=p.hold_end_s, box=box)
    return under_card(held, sequence, motion, keyframes)
