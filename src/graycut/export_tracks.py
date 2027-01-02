import json
import math
import re
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path

from .broll_effects import effect_plan, zoom_share
from .broll_inset import display_size
from .broll_timeline import OverlayClip
from .cancel import CancelToken
from .edits import MARKS
from .export_resolve import to_resolve
from .export_safety import validate_export_paths
from .export_xmeml import (TIMEBASE, MONO_TRACK_ATTRS, STEREO_TRACK_ATTRS, _rate, _file_el,
                           _conform, _retime, _basic_motion, _zoom_keys, _opacity, _keyed_opacity, _keyframes, _named_track, _nest, _reindex_links, _still_file, _write_inset_project, sequence_size)
from .finishing import KIT_LANES, TRACK_ROLES, cues, intro_clip, manifest, manifest_path
from .ingest import external_asset
from .render import _verify_sources
from .tall import (CARD, FACE_CARD_LAYOUT, FACE_REST, FRAME, SHORTS_LAYOUTS, area_centre, card_border_png,
                   card_placement, face_backing_png, face_placement, face_tracks, is_talking_head, parts,
                   png_size, premiere_values, scaled_point, scaled_rect, screencast_placement,
                   talking_head_placement, with_motion)
from .timeutil import frames
from .tracks import SOUND_FADES, keyed, opacity_keys, sound_fades, validate_layout

SCALE = "filter/effect[effectid='basic']/parameter[parameterid='scale']"


def write_tracks(layout, segments, assets, path, effect_media=(), cancel=None, log=lambda _: None, nests=(),
                 insets=(), inset_crops=None, media=(), size=None, name=None, tall=None, captions=None, finishing=None,
                 section_starts=(), spans=None, resolve=False):
    cancel = cancel or CancelToken()
    validate_layout(layout, assets, media=media, frame_size=size)
    destination = Path(path)
    shorts = SHORTS_LAYOUTS.get(tall.get('layout'), FACE_CARD_LAYOUT) if tall else None
    head_area = shorts.head_stacked_area if shorts else None
    backdrop = destination.with_name(f'{destination.stem} backdrop.png') if tall else None
    border = backing = None
    if tall and tall['stacked'] and head_area is not None:
        if head_area == CARD:
            border = destination.with_name(f'{destination.stem} card border.png')
        else:
            backing = destination.with_name(f'{destination.stem} face backing.png')
    report_path = manifest_path(destination) if finishing else None
    extras = [extra for extra in (backdrop, border, backing, report_path) if extra]
    validate_export_paths([path, *extras], assets)
    for extra in extras:
        if extra.is_symlink():
            raise ValueError(f'{extra.name} is a link. Choose another export name.')
    log('Checking source and effect media…')
    used = {c['asset_id'] for c in layout['clips']}
    _verify_sources([assets[aid] for aid in used])
    width, height = sequence_size(assets, media, size)
    visible_tracks = {t['id'] for t in layout['tracks'] if t['kind'] == 'video' and t['visible']}
    effects_needed = any(h.status == 'shown' for c in layout['clips'] if c['kind'] == 'video' and c['track_id'] in visible_tracks and c['visible'] and not c['suppressed']
                         for h in _plan(c, assets[c['asset_id']], (width, height), tall is None).highlights)
    if effects_needed and not any(item.get('multiply') and item.get('glow') for item in effect_media):
        raise ValueError('Highlight export needs supporting effect media. Export through the native editor.')
    for item in effect_media:
        if (type(item['start_frame']) is not int or type(item['end_frame']) is not int
                or not 0 <= item['start_frame'] < item['end_frame']):
            raise ValueError('Invalid supporting effect interval')
        for kind in ('multiply', 'glow'):
            if not item.get(kind):
                continue
            asset = external_asset(item[kind])
            if (asset.width, asset.height) != (width, height) or round(asset.duration_s*TIMEBASE) != item['end_frame']-item['start_frame']:
                raise ValueError('Supporting effect media does not match the sequence')
    frame_count = max((c['start_frame']+c['duration_frames'] for c in layout['clips']), default=0)
    if captions is not None:
        caption_clip = external_asset(captions)
        if (caption_clip.width, caption_clip.height) != (width, height) or round(caption_clip.duration_s*TIMEBASE) != frame_count:
            raise ValueError('The caption clip does not match the sequence. Export again to draw it anew.')
    groups = _section_groups(layout, segments, nests) if nests and not tall else []
    sections = [(group[0]['start_frame'], group[-1]['start_frame'] + group[-1]['duration_frames']) for group in groups]
    bumper = intro_clip(layout, finishing.intro_assets) if finishing else None
    intro = (bumper['start_frame'], bumper['start_frame'] + bumper['duration_frames']) if bumper else None
    kit = finishing.kit if finishing else None
    placed, kit_media = _kit_cues(kit, sections, intro, frame_count) if kit else ([], {})
    destination.parent.mkdir(parents=True, exist_ok=True)
    root = ET.Element('xmeml', version='5')
    sequence = ET.SubElement(root, 'sequence', explodedTracks='true')
    ET.SubElement(sequence, 'name').text = name or destination.stem
    ET.SubElement(sequence, 'duration').text = str(frame_count)
    _rate(sequence)
    media = ET.SubElement(sequence, 'media')
    video, audio = ET.SubElement(media, 'video'), ET.SubElement(media, 'audio')
    characteristics = ET.SubElement(ET.SubElement(video, 'format'), 'samplecharacteristics')
    for key, value in [('width', width), ('height', height), ('pixelaspectratio', 'square')]:
        ET.SubElement(characteristics, key).text = str(value)
    _rate(characteristics)
    sound_format = ET.SubElement(ET.SubElement(audio, 'format'), 'samplecharacteristics')
    ET.SubElement(sound_format, 'depth').text = '24'
    ET.SubElement(sound_format, 'samplerate').text = '48000'
    defined, links = set(), {}
    frame_size = (width, height)
    components, placements, nested = _tall_components(layout, tall, shorts, frame_size, assets) if tall else (layout['clips'], {}, [])
    cards = nested if head_area == CARD else []
    faces = face_tracks(layout, tall['head_track']) if tall else []
    on = lambda t, head=None: [c for c in components if c['track_id'] == t['id'] and head in (None, is_talking_head(c))]
    video_tracks = [t for t in layout['tracks'] if t['kind'] == 'video']
    video_lanes = [(t, on(t, False) if t['id'] in faces else on(t)) for t in video_tracks if t['id'] not in faces or on(t, False)]
    if head_area is not None:
        video_lanes.extend((t, on(t, True)) for t in video_tracks if t['id'] in faces)
    if finishing:
        video_lanes = _graphics_lanes(video_lanes, finishing.graphics_modes)
    clip_nodes, track_nodes, roles = {}, {}, {}
    from .render import audio_fades
    source_fades = {s.seg_id: fade for s, fade in zip(segments, audio_fades(segments))}
    completed = 0
    total = max(1, len(components) + sum(bool(item.get(kind)) for item in effect_media for kind in ('multiply', 'glow')))
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix='.graycut-tracks-') as staging:
        staging = Path(staging)
        for kind, parent, kind_lanes in [('video', video, video_lanes), ('audio', audio, [(t, on(t)) for t in layout['tracks'] if t['kind'] == 'audio'])]:
            for track_index, (track, clips) in enumerate(kind_lanes, 1):
                clips = sorted(clips, key=lambda c: c['start_frame'])
                mono = kind == 'audio' and all(assets[c['asset_id']].audio_channels == 1 for c in clips)
                lane = ET.SubElement(parent, 'track', (MONO_TRACK_ATTRS if mono else STEREO_TRACK_ATTRS) if kind == 'audio' else {})
                track_nodes[track['id']] = lane
                roles[lane] = track.get('role') or (TRACK_ROLES.get(track['id'], kind) if not finishing or finishing.talking_head else kind)
                ET.SubElement(lane, 'name').text = track['name']
                ET.SubElement(lane, 'enabled').text = 'FALSE' if (track['muted'] if kind == 'audio' else not track['visible']) else 'TRUE'
                ET.SubElement(lane, 'locked').text = 'TRUE' if track['locked'] else 'FALSE'
                if mono:
                    ET.SubElement(lane, 'outputchannelindex').text = '1'
                for ordinal, component in enumerate(clips, 1):
                    cancel.check()
                    asset = assets[component['asset_id']]
                    if kind == 'audio' and asset.audio_channels not in (1, 2):
                        raise ValueError(f'XML export supports mono or stereo audio: {asset.filename}')
                    log(f'[{completed}/{total}] Linking {asset.filename}…')
                    identity = f'{kind}-{track_index}-{ordinal}'
                    clip = ET.SubElement(lane, 'clipitem', id=identity, **({'premiereChannelType': 'mono' if asset.audio_channels == 1 else 'stereo'} if kind == 'audio' else {}))
                    clip_nodes[component['id']] = clip
                    ET.SubElement(clip, 'name').text = asset.filename
                    ET.SubElement(clip, 'enabled').text = 'TRUE' if component['visible'] and not component['suppressed'] else 'FALSE'
                    lo = round(component['source_in_s']*TIMEBASE/component['speed'])
                    hi = lo+component['duration_frames']
                    for key, value in [('start', component['start_frame']), ('end', component['start_frame']+component['duration_frames']), ('in', lo), ('out', hi)]:
                        ET.SubElement(clip, key).text = str(value)
                    if kind == 'audio':
                        _audio_file(clip, replace(asset, id='audio-'+asset.id), defined)
                        fades = ((component['audio_fade_in_frames'], component.get('audio_fade_out_frames', 0)) if 'audio_fade_in_frames' in component
                                 else source_fades.get(component['origin_id']))
                        own = [component.get(key, 0) for key in SOUND_FADES]
                        gain_db = min(12, track['gain_db']+component.get('gain_db', 0))
                        _audio_level(clip, gain_db, lo, hi, sound_fades(component, fades or (0, 0)) if any(own) else fades, own)
                    else:
                        _file_el(clip, replace(asset, id='source-'+asset.id), defined)
                        ET.SubElement(clip, 'compositemode').text = 'normal'
                        plan = _plan(component, asset, (width, height), tall is None)
                        keyframes = component.get('keyframes', {})
                        if component['id'] in placements:
                            base, pivot, frame = placements[component['id']]
                            place = lambda k, ox, oy: premiere_values(with_motion(base, pivot, dict(scale=k, offset_x=ox, offset_y=oy)), display_size(asset), frame)
                            if 'scale' in keyframes or 'position' in keyframes:
                                _keyed_motion(clip, component, plan, lo, display_size(asset), (width, height), place)
                            else:
                                _basic_motion(clip, *premiere_values(with_motion(base, pivot, component.get('motion')), display_size(asset), frame))
                        elif 'scale' in keyframes or 'position' in keyframes:
                            _keyed_motion(clip, component, plan, lo, display_size(asset), (width, height))
                        else:
                            scales, centers = _zoom_keys(plan, lo-component['start_frame'], component['speed'], display_size(asset), (width, height))
                            motion = component.get('motion')
                            if motion is not None:
                                dx, dy = (motion[key]/size for key, size in zip(('offset_x', 'offset_y'), display_size(asset)))
                                scale = motion['scale']
                                _basic_motion(clip, plan.conform.scale*scale*100, dx, dy,
                                              [(when, value*scale) for when, value in scales],
                                              [(when, x*scale+dx, y*scale+dy) for when, x, y in centers])
                            elif scales:
                                _basic_motion(clip, plan.conform.scale*100, 0, 0, scales, centers)
                            else:
                                _conform(clip, asset, width, height)
                        if 'opacity' in keyframes:
                            _keyed_opacity(clip, component, lo)
                        else:
                            keys = opacity_keys(component)
                            if component['opacity'] < 1 or keys:
                                _opacity(clip, component['opacity']*100, keys)
                    if not math.isclose(component['speed'], 1, abs_tol=1e-9):
                        _retime(clip, component['speed'], lo, hi, max(hi, round(asset.duration_s*TIMEBASE/component['speed'])))
                        clip.findall('filter')[-1].find('effect/mediatype').text = kind
                    if component.get('link_id'):
                        links.setdefault(component['link_id'], []).append((clip, identity, kind, track_index, ordinal))
                    completed += 1
        for group in links.values():
            if len(group) < 2:
                continue
            for clip, *_ in group:
                for _, identity, kind, index, ordinal in group:
                    link = ET.SubElement(clip, 'link')
                    for key, value in [('linkclipref', identity), ('mediatype', kind), ('trackindex', index), ('clipindex', ordinal)]:
                        ET.SubElement(link, key).text = str(value)
        if backdrop:
            picture = _backdrop_picture(tall)
            (staging / backdrop.name).write_bytes(picture)
            _backdrop_lane(video, backdrop, png_size(picture), frame_count, frame_size, defined)
            if backing:
                top = round(scaled_rect(head_area, frame_size)[1])
                (staging / backing.name).write_bytes(face_backing_png(width, height, top))
                _face_backing(video, tall['stacked'], backing, frame_size, defined)
            _reindex_links(sequence)
            crops = []
            if nested:
                area = scaled_rect(head_area, frame_size)
                if cards:
                    nest_size = tuple(round(v) for v in area[2:])
                    (staging / border.name).write_bytes(card_border_png(*nest_size, frame_size))
                crops.append(('Face Card' if cards else 'Face', area, nested))
            if shorts.screencast_area != FRAME and tall['panel_clips']:
                crops.append(('Screencast', scaled_rect(shorts.screencast_area, frame_size), tall['panel_clips']))
            if crops:
                _tall_nests(sequence, crops, clip_nodes, frame_size, border, defined)
        if groups:
            _section_nests(sequence, groups, clip_nodes, track_nodes)
        for kind in ('multiply', 'glow'):
            if not any(item.get(kind) for item in effect_media):
                continue
            label = 'Highlight and dimming' if kind == 'multiply' else 'Highlight glow'
            lane = _named_track(video, label)
            for index, item in enumerate(effect_media):
                if not item.get(kind):
                    continue
                cancel.check()
                log(f'[{completed}/{total}] Linking visual effects…')
                asset = replace(external_asset(item[kind]), id=f'focus-{kind}-{index}')
                clip = ET.SubElement(lane, 'clipitem', id=asset.id)
                for key, value in [('name', label), ('enabled', 'TRUE'),
                                   ('start', item['start_frame']), ('end', item['end_frame']), ('in', 0), ('out', item['end_frame']-item['start_frame'])]:
                    ET.SubElement(clip, key).text = str(value)
                _file_el(clip, asset, defined)
                ET.SubElement(clip, 'alphatype').text = 'black'
                ET.SubElement(clip, 'compositemode').text = 'multiply' if kind == 'multiply' else 'normal'
                completed += 1
        inset_count = None
        if inset_crops and not tall:
            components = [c for t in layout['tracks'] if t['id'] in visible_tracks
                          for c in sorted(layout['clips'], key=lambda c: c['start_frame'])
                          if c['track_id'] == t['id'] and (c['origin_kind'] == 'segment' or c.get('provenance', {}).get('kind') == 'segment')
                          and c['visible'] and not c['suppressed'] and c['asset_id'] in inset_crops]
            if components:
                _write_inset_project(root, components, {aid: replace(a, id='source-'+a.id) for aid, a in assets.items()},
                                     str(destination), insets, inset_crops, width, height)
                inset_count = len(insets)
        if captions is not None:
            _captions_lane(video, replace(caption_clip, id='captions'), frame_count, defined)
        opening_zoom = False
        if kit:
            _kit_lanes(video, audio, placed, kit_media, frame_size, defined, captions is not None)
            if kit.opening_zoom_frames and 'v1' in track_nodes:
                opening_zoom = _opening_zoom(track_nodes['v1'].find('clipitem'), kit)
            if any(cue.lane == 'Intro music' for cue in placed):
                for clip, _, kind, *_ in links.get(bumper.get('link_id'), ()):
                    if kind == 'audio':
                        clip.find('enabled').text = 'FALSE'
            sequence.find('duration').text = str(frame_count + kit.hold_frames)
        if resolve:
            log('Fitting the timeline to DaVinci Resolve…')
            linked = {clip.get('id'): key for key, group in links.items() if len(group) > 1 for clip, *_ in group}
            linked.update((f'card-border-{number}', linked[face]) for number, card in enumerate(cards, 1)
                          if (face := clip_nodes[card].get('id')) in linked)
            root = to_resolve(root, linked)
        if finishing:
            report = manifest(finishing, sequence, roles, destination.name, frame_size, frame_count, sections,
                              intro, inset_count, captions, placed, opening_zoom)
            if resolve:
                report['notes'] = [note.replace('Premiere', 'DaVinci Resolve') for note in report['notes']]
            (staging / report_path.name).write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        if not tall:
            _markers(sequence, layout, segments, section_starts, spans or {})
        ET.indent(root, space='  ')
        output = staging / destination.name
        ET.ElementTree(root).write(output, encoding='utf-8', xml_declaration=True)
        def commit():
            for extra in extras:
                if (staging / extra.name).exists():
                    (staging / extra.name).replace(extra)
            output.replace(destination)
        log(f'[{total}/{total}] Timeline saved')
        cancel.commit(commit)
    return cards


def _markers(sequence, layout, segments, section_starts, spans):
    starts = {c['origin_id']: c['start_frame'] for c in sorted(layout['clips'], key=lambda c: c['kind'] == 'audio')
              if c['origin_kind'] == 'segment'}
    markers = [(frame, title, '') for frame, title in section_starts]
    for segment in segments:
        marks = [mark for mark in segment.markers if mark in MARKS]
        if marks and segment.seg_id in starts:
            span = spans.get(segment.span_id)
            markers.append((starts[segment.seg_id], ', '.join(marks), span.text[:80] if span else ''))
    for frame, name, comment in sorted(markers, key=lambda marker: marker[0]):
        marker = ET.SubElement(sequence, 'marker')
        for key, value in [('name', name), ('comment', comment), ('in', frame), ('out', -1)]:
            # XML cannot hold control characters, even escaped.
            ET.SubElement(marker, key).text = re.sub(r'[\x00-\x1f\ufffe\uffff]', ' ', str(value))


def _graphics_lanes(lanes, modes):
    split = []
    for track, clips in lanes:
        if not any(c['asset_id'] in modes for c in clips):
            split.append((track, clips))
            continue
        full = [c for c in clips if modes.get(c['asset_id']) != 'overlay']
        overlay = [c for c in clips if modes.get(c['asset_id']) == 'overlay']
        split += [(dict(track, **lane), part) for part, lane in (
            (full, dict(name=f"{track['name']} full screen", role='graphics_full')),
            (overlay, dict(id=f"{track['id']} overlay", name=f"{track['name']} overlay", role='graphics_overlay'))) if part]
    return split


def _zoom_at(plan, time):
    conform = (plan.conform.scale, plan.conform.center_x, plan.conform.center_y)
    for zoom in plan.zooms:
        if zoom.status != 'applied' or not zoom.start_s <= time < zoom.end_s:
            continue
        share = zoom_share(zoom, time)
        return tuple(a+(b-a)*share for a, b in zip(conform, (zoom.hold.scale, zoom.hold.center_x, zoom.hold.center_y)))
    return conform


def _keyed_motion(clip, component, plan, lo, display, sequence, place=None):
    keys = component['keyframes']
    motion = component.get('motion') or dict(scale=1, offset_x=0, offset_y=0)
    speed, length = component['speed'], component['duration_frames']

    def value_at(frame):
        source = component['source_in_s']+frame*speed/TIMEBASE
        time = (component['start_frame']+frame)/TIMEBASE
        scale, cx, cy = _zoom_at(plan, time-1e-9 if frame == length else time)
        k = keyed(keys['scale'], source)[0]/100 if 'scale' in keys else motion['scale']
        ox, oy = keyed(keys['position'], source) if 'position' in keys else (motion['offset_x'], motion['offset_y'])
        if place:
            return place(k, ox, oy)
        return scale*k*100, (cx-sequence[0]/2)/display[0]*k+ox/display[0], (cy-sequence[1]/2)/display[1]*k+oy/display[1]

    zooms = [z for z in plan.zooms if z.status == 'applied']
    points = sorted({0, length, *(f for setting in ('scale', 'position') for point in keys.get(setting, [])
                                if 0 < (f := (point[0]-component['source_in_s'])*TIMEBASE/speed) < length),
                     *(f for z in zooms for t in (z.start_s, z.in_end_s, z.out_start_s, z.end_s)
                       if 0 < (f := t*TIMEBASE-component['start_frame']) < length)})
    frames = {edge(round(f, 6)) for f in points for edge in (math.floor, math.ceil)}
    media_frames = {edge(round((lo+f)*speed, 6)) for f in points for edge in (math.floor, math.ceil)}
    for a, b in zip(points, points[1:]):
        middle = (component['start_frame']+(a+b)/2)/TIMEBASE
        if any(z.start_s <= middle < z.in_end_s or z.out_start_s <= middle < z.end_s for z in zooms):
            frames.update(range(math.floor(a)+1, math.ceil(b)))
            media_frames.update(range(math.floor((lo+a)*speed)+1, math.ceil((lo+b)*speed)))
    scales = [(lo+f, value_at(f)[0]) for f in sorted(frames)]
    centers = [(m, *value_at(min(length, max(0, m/speed-lo)))[1:]) for m in sorted(media_frames)]
    _basic_motion(clip, *value_at(0), scales, centers)


def _plan(component, asset, size, effects=True):
    overlay = OverlayClip(component['id'], asset.id, component['source_in_s'], component['source_out_s'],
                          component['start_frame'], component['duration_frames'], component['speed'],
                          talking_head=False, visible=component['visible'], opacity=component['opacity'],
                          effects=component.get('effects', []) if effects else [])
    return effect_plan(overlay, asset, size, TIMEBASE)


def _tall_components(layout, tall, shorts, size, assets):
    head_area = shorts.head_stacked_area
    x, y, width, height = scaled_rect(shorts.screencast_area, size)
    px, py = scaled_point(shorts.screencast_pivot, size)
    screen_frame = round(width), round(height)
    if head_area is not None:
        nest = (0, 0, *(round(v) for v in scaled_rect(head_area, size)[2:]))
    panel = set(tall['panel_clips'])
    components, placements, nested = [], {}, []
    for clip in layout['clips']:
        if not is_talking_head(clip):
            if clip['id'] in panel:
                scale, cx, cy = screencast_placement(display_size(assets[clip['asset_id']]), size, shorts)
                placements[clip['id']] = (scale, cx - x, cy - y), (px - x, py - y), screen_frame
            elif clip['kind'] == 'video':
                clip = {**clip, 'visible': False}
            components.append(clip)
            continue
        if head_area is None:
            continue
        face = tall['faces'].get(clip['asset_id'], {})
        focus, display = (face.get('x', 0.5), face.get('y', 0.5)), display_size(assets[clip['asset_id']])
        for part, inside in parts(clip, tall['stacked']):
            if inside and part['visible'] and not part['suppressed']:
                nested.append(part)
                base = card_placement(display, focus, nest) if head_area == CARD else talking_head_placement(display, focus[0], nest)
                placements[part['id']] = base, area_centre(nest), nest[2:]
            else:
                placements[part['id']] = face_placement(display, focus, size), scaled_point(FACE_REST, size), size
            components.append(part)
    order = [t['id'] for t in layout['tracks']]
    return components, placements, [p['id'] for p in sorted(nested, key=lambda p: (order.index(p['track_id']), p['start_frame']))]


def _captions_lane(video, asset, frame_count, defined):
    lane = ET.SubElement(video, 'track')
    for key, value in [('name', 'Captions'), ('enabled', 'TRUE'), ('locked', 'FALSE')]:
        ET.SubElement(lane, key).text = value
    clip = ET.SubElement(lane, 'clipitem', id='captions-1')
    for key, value in [('name', asset.filename), ('enabled', 'TRUE'), ('start', 0), ('end', frame_count), ('in', 0), ('out', frame_count)]:
        ET.SubElement(clip, key).text = str(value)
    _file_el(clip, asset, defined)
    ET.SubElement(clip, 'alphatype').text = 'straight'
    ET.SubElement(clip, 'compositemode').text = 'normal'


def _backdrop_picture(tall):
    try:
        return Path(tall['backdrop']).read_bytes()
    except (KeyError, OSError) as exc:
        raise ValueError('The shorts backdrop picture is missing. Install the app again.') from exc


def _backdrop_lane(video, still, picture, frame_count, size, defined):
    lane = ET.Element('track')
    first = video.find('track')
    video.insert(list(video).index(first) if first is not None else len(video), lane)
    ET.SubElement(lane, 'name').text = 'Backdrop'
    ET.SubElement(lane, 'enabled').text = 'TRUE'
    ET.SubElement(lane, 'locked').text = 'FALSE'
    if frame_count <= 0:
        return
    clip = ET.SubElement(lane, 'clipitem', id='backdrop-1')
    for key, value in [('name', 'Backdrop'), ('enabled', 'TRUE'), ('start', 0), ('end', frame_count), ('in', 0), ('out', frame_count)]:
        ET.SubElement(clip, key).text = str(value)
    _still_file(clip, still, *picture, defined)
    ET.SubElement(clip, 'compositemode').text = 'normal'
    _basic_motion(clip, max(size[0] / picture[0], size[1] / picture[1]) * 100, 0, 0)


def _face_backing(video, stacked, still, size, defined):
    lane = ET.Element('track')
    video.insert(list(video).index(video.find('track')) + 1, lane)
    for key, value in [('name', 'Face backing'), ('enabled', 'TRUE'), ('locked', 'FALSE')]:
        ET.SubElement(lane, key).text = value
    for number, (start, end) in enumerate(stacked, 1):
        clip = ET.SubElement(lane, 'clipitem', id=f'face-backing-{number}')
        for key, value in [('name', 'Face backing'), ('enabled', 'TRUE'), ('start', start), ('end', end), ('in', 0), ('out', end - start)]:
            ET.SubElement(clip, key).text = str(value)
        _still_file(clip, still, *size, defined)
        ET.SubElement(clip, 'alphatype').text = 'straight'
        ET.SubElement(clip, 'compositemode').text = 'normal'


def _tall_nests(sequence, crops, clip_nodes, size, border, defined):
    lanes = {clip: lane for lane in sequence.findall('./media/video/track') for clip in lane.findall('clipitem')}
    audio = sequence.find('./media/audio/track')
    number = 0
    for name, area, identities in crops:
        nest_size = tuple(round(v) for v in area[2:])
        for ordinal, identity in enumerate(identities, 1):
            number += 1
            source = clip_nodes[identity]
            lane = lanes[source]
            _nest(sequence, lane, audio, number, [source.get('id')], [])
            clip = lane.find(f"clipitem[@id='nest-video-{number}']")
            clip.find('name').text = clip.find('sequence/name').text = name if ordinal == 1 else f'{name} {ordinal}'
            if (external := clip.find('link')) is not None:
                link = ET.Element('link')
                clip.insert(list(clip).index(external), link)
                for key, value in [('linkclipref', clip.get('id')), ('mediatype', 'video'), ('trackindex', 0), ('clipindex', 0)]:
                    ET.SubElement(link, key).text = str(value)
            characteristics = clip.find('sequence/media/video/format/samplecharacteristics')
            characteristics.find('width').text, characteristics.find('height').text = map(str, nest_size)
            _basic_motion(clip, *premiere_values((1, *area_centre(area)), nest_size, size))
            if name == 'Face Card':
                _card_border(clip, number, border, nest_size, defined)
                for fade in source.findall("filter/effect[effectid='opacity']/.."):
                    source.remove(fade)
                    for when in fade.iter('when'):
                        when.text = str(int(when.text) - int(source.findtext('in')))
                    clip.append(fade)
    _reindex_links(sequence)


def _card_border(clip, number, border, size, defined):
    length = int(clip.findtext('end')) - int(clip.findtext('start'))
    frame = ET.SubElement(clip.find('sequence/media/video'), 'track')
    ET.SubElement(frame, 'name').text = 'Card border'
    ET.SubElement(frame, 'enabled').text = 'TRUE'
    ET.SubElement(frame, 'locked').text = 'FALSE'
    item = ET.SubElement(frame, 'clipitem', id=f'card-border-{number}')
    for key, value in [('name', 'Card border'), ('enabled', 'TRUE'), ('start', 0), ('end', length), ('in', 0), ('out', length)]:
        ET.SubElement(item, key).text = str(value)
    _still_file(item, border, *size, defined)
    ET.SubElement(item, 'alphatype').text = 'straight'
    ET.SubElement(item, 'compositemode').text = 'normal'


def _section_groups(layout, segments, nests):
    owners = {s.seg_id: number for number, run in enumerate(nests) for s in segments[run.start:run.stop]}
    groups, previous = [], None
    for component in sorted((c for c in layout['clips'] if c['track_id'] == 'v1' and c['kind'] == 'video'), key=lambda c: c['start_frame']):
        owner = owners.get(component['origin_id']) if component['origin_kind'] == 'segment' else None
        if owner is not None:
            if owner != previous:
                groups.append([])
            groups[-1].append(component)
        previous = owner
    return groups


def _section_nests(sequence, groups, clip_nodes, track_nodes):
    if 'v1' not in track_nodes or 'a1' not in track_nodes:
        return
    for number, video in enumerate(([clip_nodes[c['id']] for c in group] for group in groups), 1):
        start, end = int(video[0].findtext('start')), int(video[-1].findtext('end'))
        audio = [c for c in track_nodes['a1'].findall('clipitem') if int(c.findtext('start')) < end and start < int(c.findtext('end'))]
        if any(int(c.findtext('start')) < start or int(c.findtext('end')) > end for c in audio):
            audio = []
        _nest(sequence, track_nodes['v1'], track_nodes['a1'], number,
              [c.get('id') for c in video], [c.get('id') for c in audio])
    _reindex_links(sequence)


def _audio_file(clip, asset, defined):
    identity = 'file-' + asset.id
    file = ET.SubElement(clip, 'file', id=identity)
    source_track = ET.SubElement(clip, 'sourcetrack')
    ET.SubElement(source_track, 'mediatype').text = 'audio'
    ET.SubElement(source_track, 'trackindex').text = '1'
    if identity in defined:
        return
    defined.add(identity)
    ET.SubElement(file, 'name').text = asset.filename
    ET.SubElement(file, 'pathurl').text = Path(asset.path).resolve().as_uri()
    ET.SubElement(file, 'duration').text = str(frames(asset.duration_s, TIMEBASE))
    _rate(file)
    audio = ET.SubElement(ET.SubElement(file, 'media'), 'audio')
    characteristics = ET.SubElement(audio, 'samplecharacteristics')
    ET.SubElement(characteristics, 'depth').text = '24' if asset.audio_channels == 1 else '16'
    ET.SubElement(characteristics, 'samplerate').text = str(asset.audio_sample_rate)
    ET.SubElement(audio, 'channelcount').text = str(asset.audio_channels)


def _kit_cues(kit, sections, intro, cut):
    media = {path: external_asset(path, allow_audio=True) for path in kit.files}
    placed = cues(kit, sections, intro, cut, {path: frames(asset.duration_s, TIMEBASE) for path, asset in media.items()})
    kinds = {name: kind for name, kind, _ in KIT_LANES}
    for cue in placed:
        asset = media[cue.file]
        if kinds[cue.lane] == 'video' and not asset.width:
            raise ValueError(f'The finishing kit file {asset.filename} has no picture.')
        if kinds[cue.lane] == 'audio' and asset.audio_channels not in (1, 2):
            raise ValueError(f'The finishing kit file {asset.filename} needs mono or stereo sound.')
    return placed, media


def _kit_lanes(video, audio, placed, media, size, defined, under_captions):
    for name, kind, role in KIT_LANES:
        lane_cues = sorted((cue for cue in placed if cue.lane == name), key=lambda cue: cue.start)
        if not lane_cues:
            continue
        mono = kind == 'audio' and all(media[cue.file].audio_channels == 1 for cue in lane_cues)
        lane = ET.Element('track', (MONO_TRACK_ATTRS if mono else STEREO_TRACK_ATTRS) if kind == 'audio' else {})
        parent = video if kind == 'video' else audio
        parent.insert(list(parent).index(parent.findall('track')[-1]) if kind == 'video' and under_captions else len(parent), lane)
        for key, value in [('name', name), ('enabled', 'TRUE'), ('locked', 'FALSE')]:
            ET.SubElement(lane, key).text = value
        if mono:
            ET.SubElement(lane, 'outputchannelindex').text = '1'
        for number, cue in enumerate(lane_cues, 1):
            asset = media[cue.file]
            channels = {'premiereChannelType': 'mono' if asset.audio_channels == 1 else 'stereo'} if kind == 'audio' else {}
            clip = ET.SubElement(lane, 'clipitem', id=f'{role}-{number}', **channels)
            for key, value in [('name', asset.filename), ('enabled', 'TRUE'), ('start', cue.start),
                               ('end', cue.start + cue.length), ('in', 0), ('out', cue.length)]:
                ET.SubElement(clip, key).text = str(value)
            if kind == 'video':
                _file_el(clip, replace(asset, id='kit-' + asset.id), defined)
                ET.SubElement(clip, 'alphatype').text = 'straight'
                ET.SubElement(clip, 'compositemode').text = 'normal'
                _conform(clip, asset, *size)
            else:
                _audio_file(clip, replace(asset, id='kit-audio-' + asset.id), defined)
                _audio_level(clip, cue.db, 0, cue.length, None)
                _keyframes(clip.find('filter/effect/parameter'), cue.keys)


def _opening_zoom(clip, kit) -> bool:
    if clip is None:
        return False
    if clip.find(SCALE) is None:
        _basic_motion(clip, 100, 0, 0)
    scale = clip.find(SCALE)
    if scale.find('keyframe') is not None:
        return False
    value, lo = float(scale.findtext('value')), int(clip.findtext('in'))
    peak = value * kit.opening_zoom_from / 100
    _keyframes(scale, [(lo, peak), (lo + kit.opening_zoom_frames, value)])
    if peak > 1000:
        scale.find('valuemax').text = '10000'
    return True


def _fade_marks(count, curved):
    marks = [count] if count else []
    while curved and marks[-1] > max(1, count/30):
        marks.append(min(marks[-1]-1, math.ceil(marks[-1]/1.8)))
    return marks


def _audio_level(clip, gain_db, lo, hi, fades, own=(0, 0)):
    effect = ET.SubElement(ET.SubElement(clip, 'filter'), 'effect')
    for key, value in [('name', 'Audio Levels'), ('effectid', 'audiolevels'), ('effectcategory', 'audiolevels'), ('effecttype', 'audiolevels'), ('mediatype', 'audio')]:
        ET.SubElement(effect, key).text = value
    ET.SubElement(effect, 'pproBypass').text = 'false'
    parameter = ET.SubElement(effect, 'parameter', authoringApp='PremierePro')
    ET.SubElement(parameter, 'parameterid').text = 'level'
    ET.SubElement(parameter, 'name').text = 'Level'
    ET.SubElement(parameter, 'valuemin').text = '0'
    ET.SubElement(parameter, 'valuemax').text = '3.98109'
    level = math.pow(10, gain_db/20)
    ET.SubElement(parameter, 'value').text = f'{level:.15g}'
    if fades is not None:
        fade_in, fade_out = fades
        keys = {lo: 0 if fade_in else level, **{lo+n: level*(n/fade_in) for n in _fade_marks(fade_in, own[0])},
                **{hi-n: level*(n/fade_out) for n in _fade_marks(fade_out, own[1])}, hi: 0 if fade_out else level}
        _keyframes(parameter, sorted(keys.items()))
