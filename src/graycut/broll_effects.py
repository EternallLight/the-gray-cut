from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Literal

from .broll_inset import display_size
from .broll_timeline import HIGHLIGHT_PAD, OverlayClip
from .models import Asset

ZOOM_MOVE_S = 1.0
ZOOM_SNAP_S = 0.5
ZOOM_STAY_S = 3.0
ZOOM_FILL = 0.8
HIGHLIGHT_FADE_S = 0.2
GLOW_LOW = 0.45
GLOW_PULSE_S = 0.7
EDGE_S = 1e-6

Rect = tuple[float, float, float, float]


@dataclass(frozen=True)
class Transform:
    scale: float
    center_x: float
    center_y: float


@dataclass(frozen=True)
class ZoomPlan:
    effect_id: str
    status: Literal['applied', 'skipped', 'disabled']
    rect: Rect
    amount: float
    hold: Transform
    start_s: float
    in_end_s: float
    out_start_s: float
    end_s: float


@dataclass(frozen=True)
class HighlightPlan:
    effect_id: str
    status: Literal['shown', 'disabled', 'clip_hidden']
    start_s: float
    end_s: float
    fade_in_s: float
    fade_out_s: float
    zoom_id: str | None
    transform: Transform
    frame_rect: Rect
    glow: tuple[tuple[float, float], ...]
    pad: tuple[float, float]


@dataclass(frozen=True)
class EffectPlan:
    conform: Transform
    zooms: tuple[ZoomPlan, ...]
    highlights: tuple[HighlightPlan, ...]


def conform_transform(display: tuple[int, int], sequence: tuple[int, int]) -> Transform:
    return Transform(min(sequence[0] / display[0], sequence[1] / display[1]), sequence[0] / 2, sequence[1] / 2)


def _inside(lo: float, size: float, total: float) -> float:
    return (total - size) / 2 if size > total else min(max(lo, 0.0), total - size)


def fit_zoom_rect(rect, display: tuple[int, int], sequence: tuple[int, int]) -> Rect:
    (dw, dh), aspect = display, sequence[0] / sequence[1]
    width = rect[2] * dw
    height = width / aspect
    if height > dh:
        height, width = dh, dh * aspect
    x = _inside((rect[0] + rect[2] / 2) * dw - width / 2, width, dw)
    y = _inside((rect[1] + rect[3] / 2) * dh - height / 2, height, dh)
    return (x / dw, y / dh, width / dw, height / dh)


def frame_target(target, display: tuple[int, int], sequence: tuple[int, int], most: float) -> Rect:
    (dw, dh), (sw, sh) = display, sequence
    width = max(target[2] * dw, target[3] * dh * sw / sh) / ZOOM_FILL
    width = min(max(width, sw / (most * conform_transform(display, sequence).scale)) / dw, 1.0)
    return fit_zoom_rect((target[0] + (target[2] - width) / 2, target[1], width, target[3]), display, sequence)


def zoom_transform(rect: Rect, display: tuple[int, int], sequence: tuple[int, int]) -> Transform:
    (dw, dh), (sw, sh) = display, sequence
    scale = sw / (rect[2] * dw)
    return Transform(scale, sw / 2 + scale * (dw / 2 - (rect[0] + rect[2] / 2) * dw),
                     sh / 2 + scale * (dh / 2 - (rect[1] + rect[3] / 2) * dh))


def frame_rect(rect, transform: Transform, display: tuple[int, int]) -> Rect:
    dw, dh = display
    return (transform.center_x + transform.scale * (rect[0] - .5) * dw,
            transform.center_y + transform.scale * (rect[1] - .5) * dh,
            transform.scale * rect[2] * dw, transform.scale * rect[3] * dh)


def _window(effect: dict, clip: OverlayClip, length: float):
    start = (effect['in_s'] - clip.source_in_s) / clip.speed
    stays_in = effect.get('stays_in', False)
    end = length if stays_in else (effect['out_s'] - clip.source_in_s) / clip.speed
    if end <= 0 or start >= length:
        return None
    return start, end, start < -EDGE_S, stays_in or end > length + EDGE_S


def ease(share: float) -> float:
    return 4 * share ** 3 if share < .5 else 1 - (2 - 2 * share) ** 3 / 2


def zoom_share(zoom: ZoomPlan, time: float) -> float:
    if time < zoom.in_end_s:
        return ease((time - zoom.start_s) / (zoom.in_end_s - zoom.start_s))
    if time < zoom.out_start_s:
        return 1.0
    return ease((zoom.end_s - time) / (zoom.end_s - zoom.out_start_s))


def _pulse(at: float, anchor: float) -> float:
    beat = (at - anchor) / GLOW_PULSE_S
    rise = beat % 1 if math.floor(beat) % 2 else 1 - beat % 1
    return round(GLOW_LOW + (1 - GLOW_LOW) * rise, 9)


def _glow(anchor: float, start: float, end: float, fade_in: float, fade_out: float) -> tuple[tuple[float, float], ...]:
    low, high = start + fade_in, end - fade_out
    beats = range(math.ceil((low - anchor) / GLOW_PULSE_S), math.floor((high - anchor) / GLOW_PULSE_S) + 1)
    times = sorted({low, high, *(t for k in beats if low + EDGE_S < (t := anchor + k * GLOW_PULSE_S) < high - EDGE_S)})
    return (*([(start, 0.0)] if fade_in else []), *((t, _pulse(t, anchor)) for t in times),
            *([(end, 0.0)] if fade_out else []))


def has_enabled_effects(overlays) -> bool:
    return any(effect['enabled'] for clip in overlays for effect in clip.effects)


def effect_plan(clip: OverlayClip, asset: Asset, sequence: tuple[int, int], timebase: int) -> EffectPlan:
    display = display_size(asset)
    conform = conform_transform(display, sequence)
    offset, length = clip.start_frame / timebase, clip.duration_frames / timebase
    zooms = []
    for effect in clip.effects:
        if effect['kind'] != 'zoom' or (window := _window(effect, clip, length)) is None:
            continue
        start, end = window[:2]
        cut_start, cut_end = start < ZOOM_SNAP_S - EDGE_S, end > length - ZOOM_STAY_S + EDGE_S
        drawn_start, drawn_end = 0.0 if cut_start else start, length if cut_end else end
        move = min(ZOOM_MOVE_S, (end - start) / 3)
        in_end = drawn_start if cut_start else min(start + move, drawn_end)
        out_start = drawn_end if cut_end else max(end - move, in_end)
        rect = fit_zoom_rect(effect['rect'], display, sequence)
        hold = zoom_transform(rect, display, sequence)
        zooms.append(ZoomPlan(effect['id'], 'applied' if effect['enabled'] else 'disabled', rect,
                              hold.scale / conform.scale, hold, offset + drawn_start, offset + in_end,
                              offset + out_start, offset + drawn_end))
    ordered = []
    for zoom in sorted(zooms, key=lambda zoom: (zoom.start_s, zoom.effect_id)):
        if zoom.status == 'applied' and any(other.status == 'applied' and zoom.start_s < other.end_s
                                            and other.start_s < zoom.end_s for other in ordered):
            zoom = replace(zoom, status='skipped')
        ordered.append(zoom)
    applied = [zoom for zoom in ordered if zoom.status == 'applied']
    highlights = []
    for effect in clip.effects:
        if effect['kind'] != 'highlight' or (window := _window(effect, clip, length)) is None:
            continue
        start, end, cut_start, cut_end = window
        drawn_start, drawn_end = offset + max(start, 0.0), offset + min(end, length)
        fade = min(HIGHLIGHT_FADE_S, (drawn_end - drawn_start) / 3)
        fade_in, fade_out = 0.0 if cut_start else fade, 0.0 if cut_end else fade
        zoom = next((zoom for zoom in applied if zoom.start_s < drawn_end and drawn_start < zoom.end_s), None)
        transform = zoom.hold if zoom else conform
        status = 'disabled' if not effect['enabled'] else 'shown' if clip.visible else 'clip_hidden'
        highlights.append(HighlightPlan(effect['id'], status, drawn_start, drawn_end, fade_in, fade_out,
                                        zoom.effect_id if zoom else None, transform,
                                        frame_rect(effect['rect'], transform, display),
                                        _glow(offset + start + min(HIGHLIGHT_FADE_S, (end - start) / 3),
                                              drawn_start, drawn_end, fade_in, fade_out),
                                        tuple(effect.get('pad', HIGHLIGHT_PAD))))
    return EffectPlan(conform, tuple(ordered), tuple(highlights))
