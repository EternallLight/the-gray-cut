from __future__ import annotations

import json
import math
import os
import threading
from pathlib import Path

from .models import Asset
from .store import atomic_write, load_json

FRAME_W, FRAME_H = 3840, 2160
PADDING, PICTURE_X, PICTURE_W = .013, 50, 3740
MAX_LENGTH_GAP_S, MAX_OUTSIDE = .1, .05
JOIN_S, JOIN_DISTANCE, MAX_HINTS = 3, .1, 12
_importing = threading.Lock()
CLICK_INSTRUCTIONS = (
    ' A clip with clicks lists where the creator clicked during it, as [source second, x, y] with x and y normalized '
    'to the source frame. Clicks are only hints about where to look: the narration decides what gets a zoom or a '
    'highlight, and most clicks need neither. Still look at a frame before you place an effect on a clicked spot.')


class Refused(ValueError):
    pass


def _clicks_path(project, asset: Asset) -> Path:
    return Path(project) / 'cache' / 'clicks' / f'{asset.sha256}.json'


def _check(clicks):
    if not isinstance(clicks, list) or any(not isinstance(click, list) or len(click) != 3
                                           or any(type(n) not in (int, float) for n in click) for click in clicks):
        raise ValueError('Invalid saved clicks')


def load_clicks(project, asset: Asset) -> list:
    try:
        return load_json(_clicks_path(project, asset), [], validate=_check)
    except OSError:
        return []


def find_recording(video, folder=None) -> Path | None:
    name = Path(video).with_suffix('.focusee').name
    return next((path for root in (Path(video).parent, folder)
                 if root and os.path.isdir(path := Path(root) / name)), None)


def read_clicks(recording: Path, asset: Asset) -> list:
    metadata = json.loads((recording / 'recording' / 'metadata.json').read_text())
    displays = [recorder for recorder in metadata['recorders'] if recorder['type'] == 'display']
    if len(displays) != 1:
        raise Refused('more than one display was recorded' if displays else 'FocuSee did not record a whole display')
    if len(displays[0]['sessions']) != 1:
        raise Refused('the recording has more than one part')
    display = displays[0]['sessions'][0]
    bounds, length = display['bounds'], display['durationMs'] / 1000
    if not abs(length - asset.duration_s) <= MAX_LENGTH_GAP_S:
        raise Refused(f'the recording is {length:.2f} s long but the video is {asset.duration_s:.2f} s')
    if (asset.width, asset.height) != (FRAME_W, FRAME_H):
        raise Refused(f'the video is {asset.width}×{asset.height}, not {FRAME_W}×{FRAME_H}')
    if bounds['height'] / bounds['width'] > 9 / 16 + .001:
        raise Refused('the recorded screen is taller than 16:9')
    padding = json.loads((recording / 'configure.focuseeproj').read_text())['background']['padding']
    if not abs(padding - PADDING) < 1e-4:
        raise Refused(f'the FocuSee padding is {padding:g}, not {PADDING}')
    picture_h = PICTURE_W * bounds['height'] / bounds['width']
    clicks, outside = [], 0
    for event in json.loads((recording / 'recording' / 'mouseclicks.json').read_text()):
        t = (event['processTimeMs'] - display['processTimeStartMs']) / 1000
        if event['type'] != 'mouseDown' or not 0 <= t <= asset.duration_s:
            continue
        u, v = (event['x'] - bounds['x']) / bounds['width'], (event['y'] - bounds['y']) / bounds['height']
        x, y = (PICTURE_X + u * PICTURE_W) / FRAME_W, ((FRAME_H - picture_h) / 2 + v * picture_h) / FRAME_H
        if 0 <= u <= 1 and 0 <= v <= 1:
            clicks.append([round(t, 3), round(x, 5), round(y, 5)])
        else:
            outside += 1
    if outside > MAX_OUTSIDE * (outside + len(clicks)):
        raise Refused(f'{outside} of {outside + len(clicks)} clicks fall outside the picture')
    if not clicks:
        raise Refused('none were recorded')
    return sorted(clicks)


def clicks_note(project, asset: Asset, folder=None) -> str | None:
    with _importing:
        clicks = load_clicks(project, asset)
        if not clicks:
            recording = find_recording(asset.path, folder)
            if recording is None:
                return None
            try:
                clicks = read_clicks(recording, asset)
                atomic_write(_clicks_path(project, asset), json.dumps(clicks))
            except Refused as exc:
                return f'No clicks: {exc}'
            except (OSError, ValueError, LookupError, TypeError, ArithmeticError):
                return 'No clicks: the FocuSee files could not be read'
    return f'{len(clicks)} click{"s" * (len(clicks) != 1)} found'


def click_hints(clicks, start_s, end_s) -> dict:
    hints, last = [], -math.inf
    for t, x, y in clicks:
        if not start_s <= t <= end_s:
            continue
        if t - last >= JOIN_S or math.dist((x, y), hints[-1][1:]) >= JOIN_DISTANCE:
            hints.append([round(t, 2), round(x, 3), round(y, 3)])
        last = t
    return {'clicks': hints[:MAX_HINTS]} if hints else {}
