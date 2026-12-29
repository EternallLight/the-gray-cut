import json
import math
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .ai_edit import _tool
from .ai_media import inspect_frames
from .ai_provider import run_provider
from .broll_inset import display_size
from .broll_run import matching_tools, word_lines
from .broll_timeline import rect_in_frame
from .effect_rules import _contains
from .screencast_update import screencast_clips
from .tall import CARD_ZONE, FACE_CARD_LAYOUT, FRAME, SAFE, ShortsLayout, scaled_point, scaled_rect, screencast_placement

FPS = 30
MIN_GAP_S = 2.0
MOVE_S = 0.5
MAX_SHOTS = 50
VIEW_S = 1.0
CAMERA_STALE = 'The short changed after the Fill, so the camera did not run.'
CAMERA_NOT_TALL = 'The camera works only in tall sequences.'
CAMERA_NO_DRAFT = 'The AI ended without a valid camera draft.'
CAMERA_INSTRUCTIONS = (
    "You frame screencasts for a vertical Short. The context gives frame as [width, height] and screencast_area "
    "as [x, y, width, height] in frame pixels. The picture is clipped to that area. Each shot puts the centre "
    "of its rect on attention_point, then slides the picture toward covering screencast_area while keeping the "
    "subject clear of every zone named in keep_clear. These zones are [x, y, width, height] in frame pixels. "
    "A shot that puts its subject under a reserved zone is refused. The zoom is the largest that fits the rect "
    "inside one of the fit_boxes around attention_point, within the clip's zoom_range in frame pixels per source "
    "pixel. The first value is the widest allowed zoom. A small rect is grown around its centre at the highest "
    "zoom. widest_rect is an example rect at the widest zoom. Screen text must stay readable on a phone, so frame "
    "the line, block of output or panel the narration talks about as tightly as the zoom limit allows. "
    "For long lines, box just the words that matter. A shot is {at, rect}: at is a timeline second inside the clip, rect is "
    "[x, y, w, h] normalized to the source frame around the content to show. The camera holds a shot and moves in a "
    "straight line during the 0.5 s before the next one. Rules: a clip's first shot is at its start_s; shots are at "
    "least 2 timeline seconds apart; at most 50 shots per clip. Before each shot, look at that clip's source with "
    "screencast_frames within 1 timeline second of at, whole or cropped so the frame contains rect. screencast_frames "
    "takes source seconds: source = source_in_s + (timeline - start_s) * speed. Keep the camera calm: change the shot "
    "only when the narration moves to another part of the screen. A clip left out keeps the layout's default framing "
    "at default_zoom. Submit with camera_draft. Its reply is the verdict, so fix every "
    "error and submit again until it is valid.")


def camera_tools():
    string, number = {'type': 'string'}, {'type': 'number'}
    shot = {'type': 'object', 'properties': {'at': number, 'rect': {'type': 'array', 'items': number}},
            'required': ['at', 'rect'], 'additionalProperties': False}
    clip = {'type': 'object', 'properties': {'clip_id': string, 'shots': {'type': 'array', 'items': shot}},
            'required': ['clip_id', 'shots'], 'additionalProperties': False}
    return [next(tool for tool in matching_tools() if tool['name'] == 'screencast_frames'),
            _tool('camera_draft', 'Submit every clip\'s shots and get the verdict; a clip left out keeps the plain fill. '
                  'Submit again until valid.', {'clips': {'type': 'array', 'items': clip}}, ['clips'])]


def camera_clips(layout, overlays, media, fill_run_id, panel_ids):
    return sorted((c for c in screencast_clips(layout, overlays, media)
                   if c['run_id'] == fill_run_id and not c['motion'] and not c['keyframes'] and c['visible']
                   and c['id'] in panel_ids), key=lambda c: c['start_frame'])


def zoom_range(display, size, layout=FACE_CARD_LAYOUT):
    default = screencast_placement(display, size, layout)[0]
    low = 0.9 * default if layout.screencast_area == FRAME else default
    return low, default, max(1.0, default)


def _keep_clear(size, layout):
    return {('face_card' if zone == CARD_ZONE else 'captions'): scaled_rect(zone, size) for zone in layout.keep_clear}


def fit_boxes(size, layout=FACE_CARD_LAYOUT):
    ax, ay = scaled_point(layout.screencast_aim, size)
    left, _, width, _ = scaled_rect(SAFE, size)
    _, top, _, height = scaled_rect(layout.screencast_area, size)
    zones = _keep_clear(size, layout)
    wide = 2 * min(ax - left, left + width - ax)
    tall = 2 * min(ay - top, top + height - ay, zones['captions'][1] - ay)
    if 'face_card' not in zones:
        return ((wide, tall),)
    card_x, card_y, _, card_h = zones['face_card']
    return (wide, min(2 * (ay - card_y - card_h), tall)), (2 * (card_x - ax), tall)


def _covers(a, b):
    return a[0] < b[0] + b[2] - 1e-6 and b[0] < a[0] + a[2] - 1e-6 and a[1] < b[1] + b[3] - 1e-6 and b[1] < a[1] + a[3] - 1e-6


def _clamp(value, ends):
    return min(max(value, min(ends)), max(ends))


def _slide(target, centre, shown, size, layout):
    x, y, w, h = target
    left, top, width, _ = scaled_rect(SAFE, size)
    area = scaled_rect(layout.screencast_area, size)
    if layout.screencast_area != FRAME:
        top = area[1]
    zones = _keep_clear(size, layout)
    card = zones.get('face_card')
    card_bottom = card[1] + card[3] if card else top
    gx, gy = (_clamp(c, (start + s / 2, start + length - s / 2)) - c
              for c, s, start, length in zip(centre, shown, area[:2], area[2:]))
    ceiling = card_bottom if card and x + w > card[0] + 1e-6 else top
    dy = _clamp(gy, (ceiling - y, zones['captions'][1] - y - h))
    right = card[0] if card and y + dy < card_bottom - 1e-6 else left + width
    return _clamp(gx, (left - x, right - x - w)), dy


def shot_view(rect, display, size, layout=FACE_CARD_LAYOUT):
    dw, dh = display
    x, y, w, h = rect
    rw, rh = w * dw, h * dh
    low, default, high = zoom_range(display, size, layout)
    boxes = fit_boxes(size, layout)
    fit = max(min(bw / rw, bh / rh) for bw, bh in boxes)
    zoom = min(max(fit, low), high)
    tx, ty = x * dw + rw / 2, y * dh + rh / 2
    ax, ay = scaled_point(layout.screencast_aim, size)
    placed = (ax - zoom * rw / 2, ay - zoom * rh / 2, zoom * rw, zoom * rh)
    area = scaled_rect(layout.screencast_area, size)
    panel = layout.screencast_area != FRAME
    if panel and not _contains(area, placed):
        raise ValueError('this rect would extend outside the screencast area, so pick a smaller area.')
    zones = _keep_clear(size, layout)
    for name, zone in zones.items():
        if _covers(placed, zone):
            raise ValueError(f'even at the widest zoom this rect would cover the {name.replace("_", " ")}; '
                             'the widest rect that fits is '
                             f'{round(boxes[0][0] / low)}x{round(boxes[0][1] / low)} source pixels, so pick a smaller area.')
    dx, dy = _slide(placed, (ax - zoom * (tx - dw / 2), ay - zoom * (ty - dh / 2)), (zoom * dw, zoom * dh),
                    size, layout)
    if panel:
        shifted = (placed[0] + dx, placed[1] + dy, *placed[2:])
        if not _contains(area, shifted) or any(_covers(shifted, zone) for zone in zones.values()):
            raise ValueError('this rect cannot stay inside the screencast area and clear of reserved zones.')
    return zoom / default, tx - dx / zoom, ty - dy / zoom, fit > high


def shot_values(view, display, size, layout=FACE_CARD_LAYOUT):
    k, cx, cy, _ = view
    scale, bx, by = screencast_placement(display, size, layout)
    ax, ay = scaled_point(layout.screencast_aim, size)
    px, py = scaled_point(layout.screencast_pivot, size)
    return (100 * k, ax - px + k * (scale * (display[0] / 2 - cx) + px - bx),
            ay - py + k * (scale * (display[1] / 2 - cy) + py - by))


def shot_crop(view, display, size, layout=FACE_CARD_LAYOUT):
    k, cx, cy, _ = view
    zoom = screencast_placement(display, size, layout)[0] * k
    ax, ay = scaled_point(layout.screencast_aim, size)
    x, y, width, height = scaled_rect(layout.screencast_area, size)
    left, top = max(0, cx + (x - ax) / zoom) / display[0], max(0, cy + (y - ay) / zoom) / display[1]
    right = min(display[0], cx + (x + width - ax) / zoom) / display[0]
    bottom = min(display[1], cy + (y + height - ay) / zoom) / display[1]
    return [left, top, right - left, bottom - top]


def _source(clip, t):
    return clip['source_in_s'] + (t - clip['start_frame'] / FPS) * clip['speed']


def clip_keys(clip, views):
    keys = [(clip['start_frame'] / FPS, views[0][1])]
    for (_, before), (at, values) in zip(views, views[1:]):
        keys += [(at - MOVE_S, before), (at, values)]
    return {'scale': [[_source(clip, t), v[0]] for t, v in keys],
            'position': [[_source(clip, t), v[1], v[2]] for t, v in keys]}


def camera_context(clips, assets, size, fill_op, words, layout=FACE_CARD_LAYOUT):
    timed = [{'text': w['text'], 'start': w['start_ms'] / 1000, 'end': w['end_ms'] / 1000} for w in words]
    matches = [m for result in fill_op['results'] for m in result['draft']['matches']]
    items = []
    boxes = fit_boxes(size, layout)
    for clip in clips:
        asset = assets[clip['asset_id']]
        display = display_size(asset)
        low, default, high = zoom_range(display, size, layout)
        zoom_limits = ([round(default, 3)] * 2 if low == high else
                       [math.ceil(low * 1000) / 1000, math.floor(high * 1000) / 1000])
        w = min(1, math.floor(boxes[0][0] / low / display[0] * 1000) / 1000)
        h = min(1, math.floor(boxes[0][1] / low / display[1] * 1000) / 1000)
        start = clip['start_frame']
        items.append({
            'clip_id': clip['id'], 'asset_id': clip['asset_id'], 'filename': asset.filename, 'source_size': list(display),
            'start_s': round(start / FPS, 3), 'end_s': round((start + clip['duration_frames']) / FPS, 3),
            'source_in_s': round(clip['source_in_s'], 3), 'source_out_s': round(clip['source_out_s'], 3),
            'speed': round(clip['speed'], 3), 'default_zoom': round(default, 3),
            'zoom_range': zoom_limits,
            'widest_rect': [round(v, 3) for v in ((1 - w) / 2, (1 - h) / 2, w, h)],
            'reason': next((m['reason'] for m in matches if m['asset_id'] == clip['asset_id']
                            and m['start_frame'] <= start < m['end_frame']), None)})
    return {'frame': list(size), 'screencast_area': [round(v) for v in scaled_rect(layout.screencast_area, size)],
            'attention_point': [round(v) for v in scaled_point(layout.screencast_aim, size)],
            'keep_clear': {name: [round(v) for v in zone] for name, zone in _keep_clear(size, layout).items()},
            'fit_boxes': [[round(v) for v in box] for box in boxes],
            'narration': [f"{line[0]['start']:.1f}-{line[-1]['end']:.1f} {' '.join(w['text'].strip() for w in line)}"
                          for line in word_lines(timed)],
            'clips': items}


@dataclass
class CameraSession:
    clips: dict
    assets: dict
    size: tuple
    directory: Path
    cache: Path
    cancel: object
    viewed: list = field(default_factory=list)
    draft: dict | None = None
    provider: dict | None = None
    layout: ShortsLayout = field(default=FACE_CARD_LAYOUT, kw_only=True)

    def run(self, provider, context, log, *, timeout, **options):
        expired = threading.Event()

        def expire():
            expired.set()
            self.cancel.cancel()

        timer = threading.Timer(timeout, expire)
        timer.daemon = True
        timer.start()
        try:
            self.provider = run_provider(provider, CAMERA_INSTRUCTIONS + '\n\nContext:\n' + json.dumps(context),
                                         camera_tools(), lambda name, args: self._logged(log, name, args),
                                         timeout=timeout, cancel=self.cancel.child(),
                                         event=lambda event: log({'type': 'provider', **event}), **options)
        except Exception:
            if expired.is_set():
                raise TimeoutError('The camera ran out of time') from None
            raise
        finally:
            timer.cancel()
        log({'type': 'end', 'provider': {k: v for k, v in self.provider.items() if k != 'text'}})

    def _logged(self, log, name, args):
        started, seen = time.monotonic(), len(self.viewed)
        line = {'type': 'tool_result', 'name': name}
        try:
            result = self.call_tool(name, args)
        except Exception as exc:
            log({**line, 'ms': round(1000 * (time.monotonic() - started)), 'error': f'{type(exc).__name__}: {exc}'})
            raise
        metadata = {k: v for k, v in result.items() if k != 'content'}
        log({**line, 'ms': round(1000 * (time.monotonic() - started)), 'reply': metadata,
             'images': [f['image_id'] for f in self.viewed[seen:]]})
        return {'content': [{'type': 'text', 'text': json.dumps(metadata, allow_nan=False)}, *result.get('content', [])]}

    def call_tool(self, name, args):
        self.cancel.check()
        if name == 'screencast_frames':
            if args.get('asset_id') not in {c['asset_id'] for c in self.clips.values()}:
                raise ValueError('Inspect the source of one of the listed clips')
            result = inspect_frames(self.assets[args['asset_id']], args['start'], args['end'], self.directory,
                                    self.cancel, fps=args.get('fps', 1), crop=args.get('crop'), cache=self.cache)
            self.viewed += result['inspected']
            return {'next_start': result['next_start'], 'content': result['content']}
        if name == 'camera_draft':
            try:
                draft = self.check(args)
            except (ValueError, TypeError, KeyError) as exc:
                return {'valid': False, 'errors': [str(exc)]}
            self.draft = draft
            shots, content = [], []
            for cid, views in draft.items():
                clip = self.clips[cid]
                asset = self.assets[clip['asset_id']]
                display = display_size(asset)
                for i, (at, k, cx, cy, grown, _) in enumerate(views, 1):
                    shots.append({'clip_id': cid, 'at': at, 'zoom': round(k, 3), 'grown': grown})
                    crop = shot_crop((k, cx, cy, grown), display, self.size, self.layout)
                    preview = inspect_frames(asset, _source(clip, at), _source(clip, at), self.directory, self.cancel,
                                             crop=crop, cache=self.cache)
                    content += [{'type': 'text', 'text': f'Preview of clip {cid} shot {i}'}, *preview['content']]
            return {'valid': True, 'errors': [], 'shots': shots, 'content': content}
        raise ValueError('Unknown camera tool')

    def check(self, args):
        items = args.get('clips') if isinstance(args, dict) else None
        if not isinstance(items, list) or any(not isinstance(i, dict) or set(i) != {'clip_id', 'shots'} for i in items):
            raise ValueError('Draft needs a clips array of {clip_id, shots}.')
        draft = {}
        for item in items:
            c, shots = item['clip_id'], item['shots']
            if not isinstance(c, str) or c not in self.clips or c in draft:
                raise ValueError(f'clip {c}: use each listed clip_id at most once.')
            if not isinstance(shots, list) or not shots:
                raise ValueError(f'clip {c}: give at least one shot, or leave the clip out.')
            if len(shots) > MAX_SHOTS:
                raise ValueError(f'clip {c}: at most {MAX_SHOTS} shots on one clip.')
            draft[c] = self._views(c, shots)
        return draft

    def _views(self, c, shots):
        clip = self.clips[c]
        start, end = clip['start_frame'] / FPS, (clip['start_frame'] + clip['duration_frames']) / FPS
        display = display_size(self.assets[clip['asset_id']])
        views = []
        for i, shot in enumerate(shots, 1):
            where = f'clip {c} shot {i}: '
            at, rect = (shot.get('at'), shot.get('rect')) if isinstance(shot, dict) else (None, None)
            low = start - 1 / FPS if i == 1 else start
            if type(at) not in (int, float) or not math.isfinite(at) or not low <= at < end:
                raise ValueError(where + f'at must be a timeline second inside the clip, {start:.2f}-{end:.2f}.')
            if i == 1 and abs(at - start) > 1 / FPS + 1e-9:
                raise ValueError(f'clip {c}: the first shot must be at the clip\'s start, {start:.2f}.')
            if views and at - views[-1][0] < MIN_GAP_S - 1e-6:
                raise ValueError(where + f'shots must be at least 2 timeline seconds apart; this one is '
                                 f'{at - views[-1][0]:.2f} s after the last.')
            if not rect_in_frame(rect):
                raise ValueError(where + 'rect must be [x, y, w, h] inside the frame.')
            try:
                view = shot_view(rect, display, self.size, self.layout)
            except ValueError as exc:
                raise ValueError(where + str(exc)) from None
            at = start if i == 1 else at
            source, reach = _source(clip, at), clip['speed'] * VIEW_S
            if not any(v['asset_id'] == clip['asset_id'] and abs(v['time'] - source) <= reach + 1e-6
                       and _contains(v.get('crop') or [0, 0, 1, 1], rect) for v in self.viewed):
                raise ValueError(where + f'view a frame of this source within 1 timeline second of the shot (source '
                                 f'{source - reach:.2f}-{source + reach:.2f} s), whole or cropped so it contains the '
                                 'rect, before you submit.')
            views.append((at, *view, shot_values(view, display, self.size, self.layout)))
        return views


def camera_op(session):
    steps = []
    for cid in sorted(session.draft, key=lambda c: session.clips[c]['start_frame']):
        keys = clip_keys(session.clips[cid], [(v[0], v[5]) for v in session.draft[cid]])
        steps += [{'action': 'clip_keyframes', 'clip_id': cid, 'setting': setting, 'keys': keys[setting]}
                  for setting in ('scale', 'position')]
    return {'kind': 'timeline_edit', 'action': 'batch', 'steps': steps}
