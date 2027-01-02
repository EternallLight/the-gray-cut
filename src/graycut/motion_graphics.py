import json
import math
import re
import subprocess
import tempfile
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from fractions import Fraction
from functools import cache
from pathlib import Path

from . import ingest
from .broll_effects import conform_transform
from .broll_inset import display_size
from .broll_timeline import OverlayClip, _decode_clip
from .cancel import CancelToken
from .models import Asset
from .store import atomic_write

MIN_FULL_SCREEN_ALPHA = 250
SCENE_NAME = re.compile(r'\d+__(gap|.+?__.+)')
_full_screen: dict[tuple[str, int, int, float, float], bool] = {}


@dataclass(frozen=True)
class RenderedScene:
    path: str
    index: int
    start_s: float
    duration_s: float


def is_full_screen(clip: OverlayClip, asset: Asset, sequence: tuple[int, int], cancel: CancelToken) -> bool:
    cancel.check()
    display = display_size(asset)
    scale = conform_transform(display, sequence).scale
    if any(abs(size * scale - target) > 1 for size, target in zip(display, sequence)):
        return False
    try:
        stat = Path(asset.path).stat()
        key = (asset.path, stat.st_size, stat.st_mtime_ns, clip.source_in_s, clip.source_out_s)
        if key in _full_screen:
            return _full_screen[key]
        data = ingest._probe_data(Path(asset.path), cancel)
        stream = next(stream for stream in data['streams'] if stream['codec_type'] == 'video')
        decoder = {'vp8': 'libvpx', 'vp9': 'libvpx-vp9'}.get(stream.get('codec_name'))
        command = ['ffmpeg', '-nostdin', '-v', 'error', *(['-c:v', decoder] if decoder else []),
                   '-ss', str(clip.source_in_s)]
        alpha_filter = 'format=rgba,alphaextract,scale=1:1:flags=area'
        raw_output = ['-map', '0:v:0', '-an', '-fps_mode', 'passthrough', '-pix_fmt', 'gray', '-f', 'rawvideo', '-']
        with tempfile.TemporaryFile() as output:
            cancel.run([*command, '-i', asset.path, '-t', str(clip.source_out_s - clip.source_in_s),
                        '-vf', alpha_filter, *raw_output], stdout=output, stderr=subprocess.DEVNULL)
            output.seek(0)
            samples = output.read()
            if not samples:
                cancel.run([*command, '-noaccurate_seek', '-i', asset.path, '-frames:v', '1',
                            '-vf', alpha_filter + ',trim=end=0.000001,reverse',
                            *raw_output], stdout=output, stderr=subprocess.DEVNULL)
                output.seek(0)
                samples = output.read()
        if not samples:
            raise ValueError('No decoded frames')
    except (OSError, ValueError, KeyError, StopIteration, subprocess.CalledProcessError) as exc:
        raise ValueError(f'Cannot inspect motion-graphics transparency in {asset.filename}') from exc
    _full_screen[key] = max(samples) >= MIN_FULL_SCREEN_ALPHA
    return _full_screen[key]


def numbered_files(folder) -> list[tuple[int, Path]]:
    return _numbered_files(path for path in Path(folder).iterdir() if path.is_file())


def _numbered_files(paths) -> list[tuple[int, Path]]:
    files = sorted((int(match.group(1)), path) for path in map(Path, paths)
                   if (match := re.fullmatch(r'(\d+)__.+', path.stem)))
    if not files:
        raise ValueError('No numbered render files in the selection')
    if len({number for number, _ in files}) != len(files):
        raise ValueError('Duplicate scene numbers in the render folder')
    return files


def _fps(value) -> Fraction:
    try:
        return Fraction(value or 0)
    except (ValueError, ZeroDivisionError):
        return Fraction(0)


def _video_duration(path: Path) -> Fraction:
    try:
        stat = path.stat()
    except OSError:
        raise ValueError(f'{path.name} has no video stream') from None
    return _probe_duration(path, stat.st_size, stat.st_mtime_ns)


@cache
def _probe_duration(path: Path, size: int, mtime_ns: int) -> Fraction:
    command = ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
               'stream=nb_frames,r_frame_rate,avg_frame_rate,duration:format=duration', '-of', 'json', str(path)]
    try:
        probe = subprocess.run(command, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        raise ValueError(f'{path.name} could not be read within 60 seconds') from None
    info = json.loads(probe.stdout or '{}') if probe.returncode == 0 else {}
    if not info.get('streams'):
        raise ValueError(f'{path.name} has no video stream')
    stream = info['streams'][0]
    rate, average = _fps(stream.get('r_frame_rate')), _fps(stream.get('avg_frame_rate'))
    if str(stream.get('nb_frames', '')).isdigit() and rate > 0 and average in (0, rate):
        return Fraction(int(stream['nb_frames'])) / rate
    try:
        return Fraction(stream.get('duration') or info.get('format', {}).get('duration'))
    except (TypeError, ValueError):
        raise ValueError(f'{path.name} has no readable duration') from None


def read_render_folder(folder) -> list[RenderedScene]:
    files = numbered_files(folder)
    for _, path in files:
        if SCENE_NAME.fullmatch(path.stem) is None:
            raise ValueError(f'{path.name} needs a section and a scene name')
    return _read_render_files(files)


def read_setup_files(paths) -> list[RenderedScene]:
    paths = list(map(Path, paths))
    numbered = [path for path in paths if SCENE_NAME.fullmatch(path.stem)]
    files = _numbered_files(numbered) if numbered else []
    next_number = files[-1][0] + 1 if files else 1
    files.extend(enumerate((path for path in paths if path not in numbered), next_number))
    return _read_render_files(files)


def _read_render_files(files) -> list[RenderedScene]:
    scenes, cursor = [], Fraction(0)
    for number, path in files:
        match = SCENE_NAME.fullmatch(path.stem)
        duration = _video_duration(path)
        if match is None or match.group(1) != 'gap':
            scenes.append(RenderedScene(str(path.resolve()), number, float(cursor), float(duration)))
        cursor += duration
    return scenes


def scene_name(filename) -> str | None:
    match = SCENE_NAME.fullmatch(Path(filename).stem)
    return None if match is None or match.group(1) == 'gap' else match.group(1)


def load_record(project) -> dict | None:
    path = Path(project) / 'graphics.json'
    if not path.exists():
        return None
    try:
        record = json.loads(path.read_text())
        if record.get('schema_version') != 1:
            raise ValueError('Unsupported graphics record')
        record_facts(record)
        return record
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError(f'Cannot load graphics.json; the file was preserved: {exc}') from exc


def decode_facts(data) -> dict[str, Asset | None]:
    from .broll_media import decode_entry
    if not isinstance(data, dict):
        raise ValueError('Graphics facts must be an object')
    return {asset_id: None if asset is None
            else decode_entry({'id': asset_id, 'role': 'motion_graphics', 'asset': asset}).asset
            for asset_id, asset in data.items()}


def encode_facts(facts) -> dict:
    return {asset_id: None if asset is None else asdict(asset) for asset_id, asset in facts.items()}


def record_facts(record) -> dict[str, Asset | None]:
    facts = {}
    for folder in record['folders'].values():
        facts.update(dict.fromkeys(folder['retired']))
        facts.update(decode_facts({scene['asset_id']: scene['asset'] for scene in folder['scenes'].values()}))
    return facts


def load_facts(project) -> dict[str, Asset | None] | None:
    record = load_record(project)
    return None if record is None else record_facts(record)


def scene_asset(source: Path, target: Path, asset_id: str, prior: Asset | None, timebase: int) -> Asset:
    stat = source.stat()
    if prior is None or (prior.size, prior.mtime) != (stat.st_size, stat.st_mtime):
        prior = ingest.external_asset(str(source), timebase)
    return replace(prior, id=asset_id, path=str(target), filename=target.name)


def update_record(record, folder: Path, files, known, timebase: int) -> tuple[dict, dict[str, Asset]]:
    record = deepcopy(record) if record else {'schema_version': 1, 'folders': {}}
    entry = record['folders'].setdefault(str(folder), {'scenes': {}, 'retired': []})
    scenes, sources, twins = entry['scenes'], {}, {}
    for _, path in files:
        name = scene_name(path.name)
        if name in sources:
            raise ValueError(f'Two files in the render folder hold the scene {name}')
        if name is not None:
            sources[name] = path
    for item in known:
        path = Path(item.asset.path)
        if path.parent == folder and scene_name(path.name) is not None:
            twins.setdefault(scene_name(path.name), []).append(item.asset)
    retired, by_source = set(entry['retired']), {}
    for name in sorted(sources.keys() | scenes.keys() | twins.keys()):
        target = folder / sources[name].name if name in sources else None
        seen = twins.get(name, [])
        if name in scenes:
            asset_id = scenes[name]['asset_id']
        elif seen:
            asset_id = next((asset.id for asset in reversed(seen) if Path(asset.path) == target), seen[-1].id)
        else:
            asset_id = ingest.external_id(target, {item.asset.id for item in known})
        retired |= {asset.id for asset in seen} - {asset_id}
        asset = None
        if target is not None:
            prior = (Asset(**scenes[name]['asset']) if scenes.get(name, {}).get('asset')
                     else next((asset for asset in reversed(seen) if asset.id == asset_id), None))
            asset = scene_asset(sources[name], target, asset_id, prior, timebase)
            by_source[str(sources[name].resolve())] = asset
        scenes[name] = {'asset_id': asset_id, 'asset': None if asset is None else asdict(asset)}
    entry['retired'] = sorted(retired)
    return record, by_source


def write_record(project, record) -> None:
    atomic_write(Path(project) / 'graphics.json', record)


def _cut(source_in_s, source_out_s, frames, speed, duration_s, timebase):
    if source_out_s <= duration_s + 1e-9:
        return source_out_s, frames
    count = math.floor((duration_s - source_in_s) * timebase / speed + 1e-6)
    return (source_in_s + count * speed / timebase, count) if count >= 1 else None


def cut_overlay(clip: OverlayClip, asset: Asset | None, timebase: int) -> OverlayClip | None:
    fit = asset and _cut(clip.source_in_s, clip.source_out_s, clip.duration_frames, clip.speed, asset.duration_s, timebase)
    return replace(clip, source_out_s=fit[0], duration_frames=fit[1]) if fit else None


def _passes(check, *args) -> bool:
    try:
        check(*args)
        return True
    except ValueError:
        return False


def apply_facts(segments, overlays, layout, media, assets, facts, timebase):
    from .broll_timeline import validate_overlays
    from .tracks import clamp_fades, copy_layout, default_layout, follow_fades, project_layout, validate_layout
    stale = {entry.asset.id: facts[entry.asset.id] for entry in media.values()
             if entry.asset.id in facts and entry.asset != facts[entry.asset.id]}
    if not stale:
        return segments, overlays, layout, media, assets, False
    media = {key: replace(entry, asset=replace(stale[entry.asset.id])) if entry.asset.id in stale else entry
             for key, entry in media.items() if stale.get(entry.asset.id, True) is not None}
    assets = {key: asset for key, asset in assets.items() if key not in stale}
    assets.update({entry.asset.id: entry.asset for entry in media.values() if entry.asset.id in stale})
    if layout is None:
        fitted = [clip for clip in (cut_overlay(clip, assets.get(clip.asset_id), timebase) if clip.asset_id in stale
                                    else clip for clip in overlays)
                  if clip is not None and (clip.asset_id not in stale or _passes(validate_overlays, [clip], assets, timebase))]
        kept = []
        for segment in segments:
            if segment.asset_id in stale:
                asset = assets.get(segment.asset_id)
                if asset is None or segment.source_in_s >= asset.duration_s:
                    continue
                segment.source_out_s = min(segment.source_out_s, asset.duration_s)
            kept.append(segment)
        return kept, fitted, None, media, assets, True
    layout = copy_layout(layout)
    fitted = []
    for clip in layout['clips']:
        if clip['asset_id'] in stale:
            asset = assets.get(clip['asset_id'])
            fit = asset and _cut(clip['source_in_s'], clip['source_out_s'], clip['duration_frames'], clip['speed'],
                                 asset.duration_s, timebase)
            if not fit:
                continue
            clip['source_out_s'], clip['duration_frames'] = fit
            clamp_fades(clip)
            if not _passes(validate_layout, dict(version=1, tracks=layout['tracks'], clips=[clip]), assets, timebase):
                continue
        fitted.append(clip)
    layout['clips'] = fitted
    segments, overlays = project_layout(layout, segments, overlays)
    follow_fades(layout, default_layout(segments, overlays, assets, timebase))
    return segments, overlays, layout, media, assets, True


def imported_clips(operations) -> dict[str, list[OverlayClip]]:
    imported = {}
    for op in operations:
        if op['kind'] == 'media_add':
            removed = set(op.get('remove_clip_ids', ()))
            imported = {asset_id: [clip for clip in clips if clip.clip_id not in removed]
                        for asset_id, clips in imported.items()}
            placed = {}
            for clip in map(_decode_clip, op.get('clips', [])):
                if clip.kind == 'motion_graphics':
                    placed.setdefault(clip.asset_id, []).append(clip)
            imported.update(placed)
    return imported


def untouched(asset: Asset, imported: list[OverlayClip], overlays, layout, assets, timebase: int,
              edited=frozenset()) -> bool:
    from .tracks import default_layout
    from .broll_timeline import ripple_shifted
    expected = [clip for clip in (cut_overlay(clip, asset, timebase) for clip in imported) if clip is not None]
    if layout is None:
        actual = {clip.clip_id: clip for clip in overlays if clip.kind == 'motion_graphics' and clip.asset_id == asset.id}
        return actual.keys() == {clip.clip_id for clip in expected} and all(
            actual[clip.clip_id] == (clip if 'overlay:' + clip.clip_id in edited
                                     else replace(clip, start_frame=actual[clip.clip_id].start_frame))
            for clip in expected)
    fresh = {clip['id']: clip for clip in default_layout([], expected, assets, timebase)['clips']}
    actual = {clip['id']: clip for clip in layout['clips']
              if clip['asset_id'] == asset.id and clip['origin_kind'] == 'overlay'}
    if fresh.keys() != actual.keys():
        return False
    for identity, clip in fresh.items():
        current = actual[identity]
        ignored = {'track_id'}
        if identity.removeprefix('audio:') not in edited and ripple_shifted([current]):
            ignored.update(('start_frame', 'manual'))
        if (any(current[field] != value for field, value in clip.items() if field not in ignored)
                or any(current[field] for field in current.keys() - clip.keys() - ignored)):
            return False
    return True


def place_in_layout(layout, segments, overlays, clips, assets, op_id: int, timebase: int):
    from .tracks import default_layout, follow_fades, overwrite, project_layout, sync_layout, track, validate_layout
    layout = sync_layout(layout, default_layout(segments, overlays, assets, timebase), assets)
    landed = default_layout([], clips, assets, timebase)['clips']
    for clip in landed:
        if not any(item['id'] == clip['track_id'] for item in layout['tracks']):
            layout['tracks'].append(track(clip['track_id'], clip['kind'], 'Imported'))
    layout['clips'].extend(landed)
    overwrite(layout, landed, op_id, timebase)
    segments, overlays = project_layout(layout, segments, [*overlays, *clips])
    follow_fades(layout, default_layout(segments, overlays, assets, timebase))
    validate_layout(layout, assets, timebase)
    return layout, segments, overlays


def _placement_blocked(components, existing):
    from .tracks import overlaps
    return any(clip['track_id'] == part['track_id'] and clip['id'] != part['id'] and overlaps(clip, part)
               for part in components for clip in existing)


def _extend_screencast(layout, screencasts, assets, lo, hi, timebase):
    from .tracks import default_layout
    tracks = {track['id']: track for track in layout['tracks']}
    overlay_tracks = [track['id'] for track in layout['tracks'] if track['kind'] == 'video'][1:]
    for clip in screencasts.values():
        lane = clip.track_id or 'v2'
        if (lane not in overlay_tracks or not clip.run_id or clip.kind != 'screencast' or not clip.visible or clip.opacity != 1
                or tracks[lane]['locked'] or not tracks[lane]['visible']):
            continue
        source = (hi - lo) * clip.speed / timebase
        if clip.end_frame == lo and clip.source_out_s + source <= assets[clip.asset_id].duration_s + 1e-9:
            extended = replace(clip, source_out_s=min(assets[clip.asset_id].duration_s, clip.source_out_s + source),
                               duration_frames=clip.duration_frames + hi - lo)
        elif clip.start_frame == hi and clip.source_in_s >= source - 1e-9:
            extended = replace(clip, source_in_s=max(0, clip.source_in_s - source), start_frame=lo,
                               duration_frames=clip.duration_frames + hi - lo)
        else:
            continue
        components = default_layout([], [extended], assets, timebase)['clips']
        if not _placement_blocked(components, layout['clips']):
            return extended, components
    return None, []


def scene_clips(scenes: list[RenderedScene], assets_by_path: dict[str, Asset], op_id: int,
                timebase: int, *, layout=None, screencasts=(), assets=None) -> list[OverlayClip]:
    starts = [round(scene.start_s * timebase) for scene in scenes]
    clips = []
    for k, (scene, start) in enumerate(zip(scenes, starts)):
        asset = assets_by_path[scene.path]
        frames = round(asset.duration_s * timebase)
        if k + 1 < len(scenes):
            room = starts[k + 1] - start
            frames = room if scenes[k + 1].index == scene.index + 1 else min(frames, room)
        if frames < 1:
            raise ValueError(f'{Path(scene.path).name} is shorter than one timeline frame')
        source_out = min(asset.duration_s, frames / timebase)
        clips.append(OverlayClip(f'mg:{op_id}:{scene.index}', asset.id, 0.0, source_out, start, frames,
                                 source_out * timebase / frames, talking_head=False, kind='motion_graphics'))
    if layout is not None:
        from .tracks import default_layout
        layout = dict(layout)
        graphics = {asset.id: asset for asset in assets_by_path.values()}
        video_tracks = [track for track in layout['tracks'] if track['kind'] == 'video']
        visible = {track['id'] for track in video_tracks[1:] if track['visible']}
        existing = [dict(clip) for clip in layout['clips'] if clip['kind'] == 'video'
                    and clip['track_id'] in visible and clip['visible']
                    and not clip['suppressed'] and clip['opacity'] == 1]
        cuts = {edge for clip in layout['clips'] if clip['kind'] == 'video'
                and video_tracks and clip['track_id'] == video_tracks[0]['id']
                for edge in (clip['start_frame'], clip['start_frame'] + clip['duration_frames'])}
        originals = {clip.clip_id: clip for clip in screencasts}
        screencasts = dict(originals)
        for index, clip in enumerate(clips):
            intervals = [(item['start_frame'], item['start_frame'] + item['duration_frames']) for item in existing]
            intervals += [(item.start_frame, item.end_frame) for item in clips if item is not clip]
            overlay_starts, overlay_ends = {a for a, _ in intervals}, {b for _, b in intervals}
            starts = [edge for edge in cuts | overlay_ends if 0 < clip.start_frame - edge < .4 * timebase
                      and not any(a < clip.start_frame and edge < b for a, b in intervals)]
            ends = [edge for edge in cuts | overlay_starts if 0 < edge - clip.end_frame < .4 * timebase
                    and not any(a < edge and clip.end_frame < b for a, b in intervals)]
            start = max((edge for edge in starts if edge in overlay_ends),
                        default=max(starts, default=clip.start_frame))
            end = min((edge for edge in ends if edge in overlay_starts),
                      default=min(ends, default=clip.end_frame))
            components = default_layout([], [clip], graphics, timebase)['clips']
            for lo, hi in ((start, clip.start_frame), (clip.end_frame, end)):
                if lo == hi:
                    continue
                extended, replacement = _extend_screencast(layout, screencasts, assets, lo, hi, timebase)
                if extended is not None:
                    screencasts[extended.clip_id] = extended
                    replaced_ids = {part['id'] for part in replacement}
                    layout['clips'] = [part for part in layout['clips'] if part['id'] not in replaced_ids] + replacement
                    for item in existing:
                        if item['origin_id'] == extended.clip_id:
                            item.update(start_frame=extended.start_frame, duration_frames=extended.duration_frames)
                elif not _placement_blocked(
                    [{**part, 'start_frame': lo, 'duration_frames': hi - lo} for part in components], layout['clips']
                ):
                    continue
                if hi == clip.start_frame:
                    start = clip.start_frame
                else:
                    end = clip.end_frame
            clips[index] = replace(clip, start_frame=start, duration_frames=end - start,
                                   speed=(clip.source_out_s - clip.source_in_s) * timebase / (end - start))
        clips.extend(clip for identity, clip in screencasts.items() if clip != originals[identity])
    return clips
