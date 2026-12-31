import copy
import math
import re
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from itertools import zip_longest
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote, urlparse

import numpy as np

from .export_xmeml import TIMEBASE, _basic_motion, _keyframes, _rate, _reindex_links
from .ingest import _probe_data, _rotation
from .timeutil import rate

OPACITY = "filter/effect[effectid='opacity']/.."


class Media(NamedTuple):
    size: tuple[int, int]
    drift: float = 1
    timecode: str = '00:00:00:00'


def to_resolve(root, links):
    files = {file.get('id'): file for file in root.iter('file') if len(file)}
    media = _media(files)
    nests = {nest.get('id'): nest for nest in root.iter('sequence') if len(nest)}
    main = nests.get('sequence-main', root.find('sequence'))
    if project := root.findtext('project/name'):
        main.find('name').text = project
    frame = _size(main)
    for kind in ('video', 'audio'):
        parent = main.find(f'media/{kind}')
        for track in parent.findall('track'):
            lanes = _lanes(track, kind, nests)
            for clip in track.findall('clipitem'):
                track.remove(clip)
            index, shell = list(parent).index(track), copy.deepcopy(track)
            parent.remove(track)
            for depth, leaves in enumerate(lanes):
                lane = copy.deepcopy(shell) if depth else track
                if depth and lane.find('name') is not None:
                    lane.find('name').text += f' {depth + 1}'
                parent.insert(index + depth, lane)
                for clip, levels in leaves:
                    _convert(clip, kind, levels, media[clip.find('file').get('id')], frame)
                    # Resolve ignores a muted audio track, but honours muted clips.
                    if kind == 'audio' and track.findtext('enabled') == 'FALSE':
                        clip.find('enabled').text = 'FALSE'
                    lane.append(clip)
                # Resolve plays a track with only mono files 3 dB quieter.
                if kind == 'audio' and all(files[file.get('id')].findtext('media/audio/channelcount') == '1' for file in lane.iter('file')):
                    for level in lane.iterfind("clipitem/filter/effect[effectid='audiolevels']/parameter//value"):
                        level.text = f'{float(level.text) * math.sqrt(2):.15g}'
    used = Counter()
    for clip in main.iter('clipitem'):
        used[clip.get('id')] += 1
        if (number := used[clip.get('id')]) > 1:
            clip.set('id', f"{clip.get('id')}-{number}")
    _relink(main, links)
    for file in main.iter('file'):
        full = files.pop(file.get('id'), None)
        file[:] = [] if full is None else _file(full, media[file.get('id')].timecode)
    resolve = ET.Element('xmeml', version='5')
    resolve.append(main)
    return resolve


def _media(files):
    paths = {identity: Path(unquote(urlparse(file.findtext('pathurl')).path)) for identity, file in files.items()}
    # Our stills state their true size and may not be saved yet.
    media = {identity: Media(_size(files[identity])) for identity, path in paths.items() if path.suffix == '.png'}
    unique = {path for identity, path in paths.items() if identity not in media}
    with ThreadPoolExecutor(8) as pool:
        probed = dict(zip(unique, pool.map(_probe, unique)))
    return media | {identity: probed[path] for identity, path in paths.items() if path in probed}


def _probe(path):
    try:
        data = _probe_data(path)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError(f'DaVinci Resolve export needs {path.name}, but it cannot be read.') from exc
    video = next((s for s in data['streams'] if s['codec_type'] == 'video'
                  and not s.get('disposition', {}).get('attached_pic')), None)
    size, drift, fps = (0, 0), 1, 0
    if video:
        size = (video['width'], video['height'])[::-1 if _rotation(video) % 180 == 90 else 1]
        fps = rate(video['r_frame_rate'])
        drift = fps / round(fps) if round(fps) else 1
    tags = [owner.get('tags', {}) for owner in (*data['streams'], data['format'])]
    timecode = next((tag['timecode'] for tag in tags if 'timecode' in tag), None)
    if timecode is not None:
        # A 60 fps camera can count its start time at 30.
        clock = next((rate(s['avg_frame_rate']) for s in data['streams'] if s.get('codec_tag_string') == 'tmcd'), 0)
        nominal = round(clock) or round(fps) or TIMEBASE
        # Resolve reads the frames field at the timeline rate, not the file's.
        timecode = re.sub(r'\d+$', lambda field: f'{min(round(int(field[0]) * TIMEBASE / nominal), TIMEBASE - 1):02}', timecode)
    elif 'time_reference' in tags[-1]:
        samplerate = next(int(s['sample_rate']) for s in data['streams'] if s['codec_type'] == 'audio')
        seconds, samples = divmod(int(tags[-1]['time_reference']), samplerate)
        timecode = (f'{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}:'
                    f'{samples * TIMEBASE // samplerate:02}')
    return Media(size, drift, timecode or '00:00:00:00')


def _file(file, timecode):
    parts = [part for part in file if part.tag != 'timecode']
    element = ET.Element('timecode')
    ET.SubElement(element, 'string').text = timecode
    ET.SubElement(element, 'displayformat').text = 'DF' if ';' in timecode else 'NDF'
    _rate(element)
    parts.insert(parts.index(file.find('pathurl')) + 1, element)
    return parts


def _size(owner):
    shape = owner.find('media/video//samplecharacteristics')
    return int(shape.findtext('width')), int(shape.findtext('height'))


def _numbers(clip, *tags):
    return [int(clip.findtext(tag)) for tag in tags]


def _shift(element, by):
    for when in element.iter('when'):
        when.text = str(int(when.text) + by)


def _lanes(track, kind, nests):
    lanes = [[]]
    for clip in track.findall('clipitem'):
        nest = clip.find('sequence')
        if nest is None:
            lanes[0].append((copy.deepcopy(clip), []))
            continue
        if clip.findtext('enabled') == 'FALSE':
            continue
        nest = nests[nest.get('id')]
        start, first, last = _numbers(clip, 'start', 'in', 'out')
        inner = [lane for own in nest.findall(f'media/{kind}/track') for lane in _lanes(own, kind, nests)]
        placed = []
        for lane in inner:
            kept = []
            for leaf, levels in lane:
                begin, end, source = _numbers(leaf, 'start', 'end', 'in')
                lo, hi, clock = max(begin, first), min(end, last), begin - source
                if lo >= hi:
                    continue
                for tag, value in (('start', lo - first + start), ('end', hi - first + start),
                                   ('in', lo - clock), ('out', hi - clock)):
                    leaf.find(tag).text = str(value)
                for fade in map(copy.deepcopy, clip.findall(OPACITY)):
                    _shift(fade, -clock)
                    leaf.append(fade)
                kept.append((leaf, [*levels, (clip, clock, _size(nest))]))
            if kept:
                placed.append(kept)
        lanes = [own + new for own, new in zip_longest(lanes, placed, fillvalue=[])]
    return [lane for lane in lanes if lane]


def _convert(clip, kind, levels, media, frame):
    # Resolve makes a clip with a source track mono.
    for source in clip.findall('sourcetrack'):
        clip.remove(source)
    for remap in clip.findall("filter/effect[effectid='timeremap']"):
        for graph in remap.findall("parameter[parameterid='graphdict']"):
            remap.remove(graph)
    if kind == 'video':
        _place(clip, levels, media.size, frame)
    # Resolve counts 29.97 fps media as if it ran at 30.
    drift = round(int(clip.findtext('in')) * media.drift) - int(clip.findtext('in'))
    for tag in ('in', 'out'):
        clip.find(tag).text = str(int(clip.findtext(tag)) + drift)
    _shift(clip, drift)


def _curve(clip, name, clock, still):
    parameter = clip.find(f"filter/effect[effectid='basic']/parameter[parameterid='{name}']")
    points = [] if parameter is None else parameter.findall('keyframe') or [parameter]
    return np.array([[float(point.findtext('when', '0')) / clock,
                      *(float(value.text) for value in point.findall('value/*') or point.findall('value'))]
                     for point in points] or [[0, *still]]).T


def _place(clip, levels, size, frame):
    speed = float(clip.findtext("filter/effect[effectid='timeremap']/parameter[parameterid='speed']/value", '100')) / 100
    # Center keys count media frames; every other key counts retimed frames.
    moves = [(_curve(owner, 'scale', 1, (100,)), _curve(owner, 'center', pace, (0, 0)), clock, area)
             for owner, clock, area, pace in ((clip, 0, size, speed), *((*level, 1) for level in levels))]
    first, last = _numbers(clip, 'in', 'out')
    turns = {min(max(edge(round(when, 6)) - clock, first), last) for scale, center, clock, _ in moves for curve in (scale, center)
             if curve.shape[1] > 1 for when in curve[0] for edge in (math.floor, math.ceil)} or {first}
    every = np.arange(min(turns), max(turns) + 1)
    zoom, position = np.ones(len(every)), np.zeros((2, len(every)))
    low, high = np.full_like(position, -np.inf), np.full_like(position, np.inf)
    for number, (scale, center, clock, area) in enumerate(moves):
        area = np.array(area)[:, None]
        grow = np.interp(every + clock, scale[0], scale[1]) / 100
        move = np.array([np.interp(every + clock, center[0], axis) for axis in center[1:]]) * area
        zoom, position = zoom * grow, position * grow + move
        if number:
            low, high = np.maximum(low, -area / 2) * grow + move, np.minimum(high, area / 2) * grow + move
    low[:, zoom == 0], high[:, zoom == 0] = -np.inf, np.inf
    border, shown = np.array(frame)[:, None] / 2, np.array(size)[:, None] * zoom
    low, high = np.where(low < .5 - border, -np.inf, low), np.where(high > border - .5, np.inf, high)
    before = np.clip((low - position + shown / 2) / shown * 100, 0, 100).round(4)
    after = np.clip((position + shown / 2 - high) / shown * 100, 0, 100).round(4)
    # Resolve fits every picture into the frame before it zooms.
    fit = min(frame[0] / size[0], frame[1] / size[1])
    at = np.isin(every, list(turns))
    zoom, center = zoom[at] / fit * 100, position[:, at] / np.array(size)[:, None] / fit
    filters = clip.findall('filter')
    for old in filters:
        clip.remove(old)
    scale_keys, center_keys = _moving(every[at], zoom), _moving(every[at], *center)
    if scale_keys or center_keys or abs(zoom[0] - 100) > 1e-6 or np.abs(center[:, 0]).max() > 1e-9:
        _basic_motion(clip, zoom[0], *center[:, 0], scale_keys, center_keys)
    sides = {'left': before[0], 'right': after[0], 'top': before[1], 'bottom': after[1]}
    if any(side.any() for side in sides.values()):
        _crop(clip, every, sides)
    clip.extend(old for old in filters if old.findtext('effect/effectid') != 'basic')


def _moving(times, *rows):
    return list(zip(times, *rows)) if any(np.ptp(row) > 1e-9 for row in rows) else []


def _crop(clip, times, sides):
    effect = ET.SubElement(ET.SubElement(clip, 'filter'), 'effect')
    for key, value in [('name', 'Crop'), ('effectid', 'crop'), ('effectcategory', 'motion'), ('effecttype', 'motion'), ('mediatype', 'video')]:
        ET.SubElement(effect, key).text = value
    for name, values in sides.items():
        parameter = ET.SubElement(effect, 'parameter')
        for key, value in [('parameterid', name), ('name', name), ('value', f'{values[0]:.15g}')]:
            ET.SubElement(parameter, key).text = value
        _keyframes(parameter, _moving(times, values))


def _relink(main, links):
    groups = {}
    for kind in ('video', 'audio'):
        for clip in main.findall(f'media/{kind}/track/clipitem'):
            for link in clip.findall('link'):
                clip.remove(link)
            if clip.get('id') in links:
                groups.setdefault(links[clip.get('id')], []).append((clip, kind))
    for group in groups.values():
        for clip, _ in group:
            for partner, kind in group:
                link = ET.SubElement(clip, 'link')
                for key, value in [('linkclipref', partner.get('id')), ('mediatype', kind), ('trackindex', 0), ('clipindex', 0)]:
                    ET.SubElement(link, key).text = str(value)
    _reindex_links(main)
