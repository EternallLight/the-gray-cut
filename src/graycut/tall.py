import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .broll_inset import display_size
from .export_xmeml import TIMEBASE
from .tracks import keyed

BASE = (1080, 1920)
ATTENTION = (485, 1010)
SAFE = (70, 350, 830, 1110)
FACE_REST = (485, 960)
CARD = (680, 370, 360, 450)
CARD_RADIUS = 32
CARD_BORDER = 6
CARD_BORDER_OPACITY = 0.45
CARD_ZONE = (CARD[0] - 20, CARD[1] - 20, CARD[2] + 40, CARD[3] + 40)
CAPTION_BAND = (125, 1180, 830, 240)
CAPTION_CENTRE = (BASE[0] // 2, 1300)
FRAME = (0, 0, *BASE)
DEFAULT_SHORTS_LAYOUT = 'face_card'
CARD_MASK_WARNING = ('Premiere drops masks from imported XML, so the Face Card nest has square corners. '
                     'Add a rounded mask once inside the nest.')
RESOLVE_CARD_WARNING = 'The face card has square corners in DaVinci Resolve. Add a rounded mask to its clips there.'


@dataclass(frozen=True)
class ShortsLayout:
    screencast_area: tuple[int, int, int, int] = FRAME
    screencast_aim: tuple[int, int] = ATTENTION
    head_stacked_area: tuple[int, int, int, int] | None = CARD
    head_gap_area: tuple[int, int, int, int] | None = FRAME
    caption_stacked_centre: tuple[int, int] = CAPTION_CENTRE
    caption_gap_centre: tuple[int, int] = CAPTION_CENTRE
    keep_clear: tuple[tuple[int, int, int, int], ...] = (CARD_ZONE, CAPTION_BAND)

    @property
    def screencast_pivot(self):
        return self.screencast_aim if self.screencast_area == FRAME else area_centre(self.screencast_area)


FACE_CARD_LAYOUT = ShortsLayout()
SHORTS_LAYOUTS = {
    DEFAULT_SHORTS_LAYOUT: FACE_CARD_LAYOUT,
    'talking_head_below': ShortsLayout(screencast_area=(0, 0, 1080, 1280), screencast_aim=(540, 640),
                                     head_stacked_area=(0, 1280, 1080, 640), caption_stacked_centre=(CAPTION_CENTRE[0], 1280),
                                     keep_clear=((125, 1160, 830, 240),)),
    'wide_slice': ShortsLayout(screencast_area=(0, 350, 1080, 1080), screencast_aim=(ATTENTION[0], 890)),
    'headless': ShortsLayout(head_stacked_area=None, head_gap_area=None, keep_clear=(CAPTION_BAND,)),
}


def backdrop_path():
    packaged = Path(__file__).with_name('shorts-backdrop.png')
    return packaged if packaged.is_file() else Path(__file__).resolve().parents[2] / 'assets' / 'shorts-backdrop.png'


def png_size(data):
    return struct.unpack('>II', data[16:24])


def is_talking_head(clip):
    return clip['kind'] == 'video' and (clip.get('origin_kind') == 'segment'
                                        or (clip.get('provenance') or {}).get('kind') == 'segment')


def talking_head_track(layout):
    videos = [t['id'] for t in layout['tracks'] if t['kind'] == 'video']
    heads = {c['track_id'] for c in layout['clips'] if is_talking_head(c)}
    return next((t for t in videos if t in heads), 'v1')


def tall_facts(layout, assets, framings, *, shorts_layout=DEFAULT_SHORTS_LAYOUT):
    videos = [t for t in layout['tracks'] if t['kind'] == 'video']
    ids = [t['id'] for t in videos]
    head_track = talking_head_track(layout)
    above = {t['id'] for t in videos[ids.index(head_track) + 1:] if t['visible']} if head_track in ids else set()
    panel = sorted((c for c in layout['clips'] if c['kind'] == 'video' and c['track_id'] in above
                    and c['visible'] and not c['suppressed'] and not is_talking_head(c)),
                   key=lambda c: (c['start_frame'], c['id']))
    stacked = []
    for lo, hi in sorted((c['start_frame'], c['start_frame'] + c['duration_frames']) for c in panel):
        if stacked and lo <= stacked[-1][1]:
            stacked[-1][1] = max(stacked[-1][1], hi)
        else:
            stacked.append([lo, hi])
    faces = {}
    for asset_id in sorted({c['asset_id'] for c in layout['clips'] if is_talking_head(c)}):
        asset = assets.get(asset_id)
        framing = framings.get(asset.sha256) if asset is not None else None
        if (framing is not None and framing.status == 'ready' and framing.crop is not None
                and (framing.display_width, framing.display_height) == display_size(asset)):
            crop = framing.crop
            faces[asset_id] = {'x': crop.x + crop.width / 2, 'y': crop.y + crop.height / 2, 'found': True}
        else:
            faces[asset_id] = {'x': 0.5, 'y': 0.5, 'found': False}
    return {'stacked': stacked, 'panel_clips': [c['id'] for c in panel], 'faces': faces, 'head_track': head_track,
            'backdrop': str(backdrop_path()), 'layout': shorts_layout}


def face_tracks(layout, head_track):
    heads = {c['track_id'] for c in layout['clips'] if is_talking_head(c)}
    return [t['id'] for t in layout['tracks'] if t['kind'] == 'video' and t['id'] in heads] or [head_track]


def scaled_point(point, size):
    return point[0] * size[0] / BASE[0], point[1] * size[1] / BASE[1]


def scaled_rect(rect, size):
    (x, y), (right, bottom) = scaled_point(rect[:2], size), scaled_point((rect[0] + rect[2], rect[1] + rect[3]), size)
    return x, y, right - x, bottom - y


def card_rect(size):
    return scaled_rect(CARD, size)


def area_centre(area):
    x, y, width, height = area
    return x + width / 2, y + height / 2


def card_centre(size):
    return area_centre(card_rect(size))


def slide_to_cover(aim, low, length, shown):
    return min(max(aim, low + length - shown / 2), low + shown / 2) if shown > length - 1e-6 else aim


def cover_placement(display, area, focus, target):
    x, y, width, height = area
    scale = max(width / display[0], height / display[1])

    def centre(low, length, shown, share, aim):
        return slide_to_cover(aim + (0.5 - share) * shown, low, length, shown)
    return (scale, centre(x, width, display[0] * scale, focus[0], target[0]),
            centre(y, height, display[1] * scale, focus[1], target[1]))


def face_placement(display, face, size):
    return cover_placement(display, (0, 0, *size), face, scaled_point(FACE_REST, size))


def card_placement(display, face, area):
    return cover_placement(display, area, face, area_centre(area))


def talking_head_placement(display, face_x, area):
    x, _, width, height = area
    middle_x, middle_y = area_centre(area)
    scale = height / display[1]
    shown = display[0] * scale
    centre_x = slide_to_cover(middle_x + (0.5 - face_x) * shown, x, width, shown) if shown >= width else middle_x
    return scale, centre_x, middle_y


def screencast_placement(display, size, layout=FACE_CARD_LAYOUT):
    target = scaled_point(layout.screencast_aim, size)
    if layout.screencast_area != FRAME:
        return cover_placement(display, scaled_rect(layout.screencast_area, size), (0.5, 0.5), target)
    scale = size[1] / display[1]
    return scale, *(slide_to_cover(aim, 0, length, side * scale)
                    for aim, length, side in zip(target, size, display))


def with_motion(placement, pivot, motion):
    if not motion:
        return placement
    scale, cx, cy = placement
    k = motion['scale']
    mx, my = pivot
    return scale * k, mx + k * (cx - mx) + motion['offset_x'], my + k * (cy - my) + motion['offset_y']


def premiere_values(placement, display, size):
    scale, cx, cy = placement
    return scale * 100, (cx - size[0] / 2) / display[0], (cy - size[1] / 2) / display[1]


def parts(clip, stacked):
    start, end = clip['start_frame'], clip['start_frame'] + clip['duration_frames']
    edges = sorted({edge for interval in stacked for edge in interval if start < edge < end})
    bounds = [start, *edges, end]

    def inside(frame):
        return any(lo <= frame < hi for lo, hi in stacked)
    if not edges:
        return [(clip, inside(start))]
    speed, source = clip['speed'], clip['source_in_s']
    result = []
    for number, (lo, hi) in enumerate(zip(bounds, bounds[1:]), 1):
        part = {**clip, 'id': f"{clip['id']}#{number}", 'start_frame': lo, 'duration_frames': hi - lo,
                'source_in_s': source + (lo - start) * speed / TIMEBASE,
                'source_out_s': clip['source_out_s'] if hi == end else source + (hi - start) * speed / TIMEBASE,
                'link_id': None}
        if clip.get('video_fade_in_frames') or clip.get('video_fade_out_frames'):
            part.update(video_fade_in_frames=0, video_fade_out_frames=0,
                        keyframes={**clip.get('keyframes', {}), 'opacity': fade_keys(clip, lo, hi)})
        result.append((part, inside(lo)))
    return result


def fade_keys(clip, lo, hi):
    start, length, speed = clip['start_frame'], clip['duration_frames'], clip['speed']
    first, last = clip.get('video_fade_in_frames', 0), clip.get('video_fade_out_frames', 0)
    keys = clip.get('keyframes', {}).get('opacity')

    def source(frame):
        return clip['source_in_s'] + (frame - start) * speed / TIMEBASE

    def level(frame):
        offset = frame - start
        base = keyed(keys, source(frame))[0] if keys else clip['opacity']
        return base * min(1, offset / first if first else 1, (length - offset) / last if last else 1)

    fades = [f for f in range(lo, hi) if f - start < first or f - start > length - last] if keys else []
    turns = [f for f in (start + first, start + length - last) if lo < f < hi]
    moments = [start + (point[0] - clip['source_in_s']) * TIMEBASE / speed for point in keys or ()]
    return [[source(f), level(f)] for f in sorted({lo, hi, *fades, *turns, *(f for f in moments if lo < f < hi)})]


def card_border_png(width, height, size):
    unit = size[1] / BASE[1]
    radius, border = CARD_RADIUS * unit, CARD_BORDER * unit
    rows, cols = np.mgrid[0:height, 0:width] + .5
    qx = np.abs(cols - width / 2) - width / 2 + radius
    qy = np.abs(rows - height / 2) - height / 2 + radius
    edge = np.hypot(np.maximum(qx, 0), np.maximum(qy, 0)) + np.minimum(np.maximum(qx, qy), 0) - radius
    ring = np.clip(.5 - edge, 0, 1) - np.clip(.5 - edge - border, 0, 1)
    image = np.full((height, width, 4), 255, np.uint8)
    image[:, :, 3] = np.round(CARD_BORDER_OPACITY * ring * 255)
    raw = np.concatenate([np.zeros((height, 1), np.uint8), image.reshape(height, -1)], axis=1)
    return _rgba_png(width, height, raw)


def face_backing_png(width, height, top):
    transparent = bytes(1 + 4 * width)
    black = b'\x00' + b'\x00\x00\x00\xff' * width
    return _rgba_png(width, height, transparent * top + black * (height - top))


def _rgba_png(width, height, raw):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))

    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))
