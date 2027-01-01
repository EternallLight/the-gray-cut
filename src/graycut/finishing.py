import json
import math
from dataclasses import dataclass, field, fields
from pathlib import Path

from .export_xmeml import TIMEBASE, inset_target
from .motion_graphics import scene_name
from .visual_brief import DATA_FILE

TRACK_ROLES = {'v1': 'talking_head', 'v2': 'screencasts', 'v3': 'graphics',
               'a1': 'narration', 'a2': 'graphics_sound', 'a3': 'source_audio'}
KIT_LANES = (('Transitions', 'video', 'transitions'), ('Whooshes', 'audio', 'whooshes'),
             ('Intro music', 'audio', 'intro_music'), ('Intro purr', 'audio', 'intro_purr'),
             ('Outro music', 'audio', 'outro_music'))
LANE_ROLES = {'Highlight and dimming': 'highlights', 'Highlight glow': 'highlight_glow', 'Spare': 'spare',
              'Talking head inset (spare)': 'inset_spare', 'Talking head inset': 'inset', 'Captions': 'captions',
              'Backdrop': 'backdrop', 'Face backing': 'face_backing', **{name: role for name, _, role in KIT_LANES}}
OUTRO_RISE_FRAMES = 6
PRESETS = {'talking_head': 'Green Screen + LUT', 'inset_border': 'TH Stroke', 'narration': 'Voice chain'}
NOTES = ('The XML carries raw footage: key and grade the talking head in Premiere.',
         'Narration is the raw camera audio: keep the takes, add the voice chain.')
LOOK = {'background': 'background', 'lut': 'lut', 'intensity': 'lut_intensity', 'key': 'key_color',
        'left': 'crop_left_percent', 'right': 'crop_right_percent', 'blur': 'background_blur'}


@dataclass(frozen=True)
class Kit:
    section_wash: str | None = None
    section_whoosh: str | None = None
    opening_plate: str | None = None
    opening_whoosh: str | None = None
    intro_music: str | None = None
    intro_purr: str | None = None
    outro_music: str | None = None
    end_hold_s: float = 15
    wash_before_frames: int = 8
    wash_after_frames: int = 12
    whoosh_before_frames: int = 11
    purr_after_frames: int = 49
    outro_before_frames: int = 242
    outro_fade_frames: int = 30
    opening_zoom_from: float = 800
    opening_zoom_frames: int = 13
    whoosh_db: float = -10
    opening_whoosh_db: float = -10
    intro_music_db: float = -12.5
    intro_purr_db: float = 3
    outro_music_db: float = -11
    outro_under_speech_db: float = -17
    presets: dict[str, str] = field(default_factory=dict)

    @property
    def files(self) -> set[str]:
        return {getattr(self, f.name) for f in fields(self) if f.type == str | None and getattr(self, f.name)}

    @property
    def hold_frames(self) -> int:
        return round(self.end_hold_s * TIMEBASE)


@dataclass(frozen=True)
class Cue:
    lane: str
    file: str
    start: int
    length: int
    db: float | None = None
    keys: tuple[tuple[int, float], ...] = ()


@dataclass(frozen=True)
class Finishing:
    look: dict | None = None
    kit: Kit | None = None
    kit_path: str | None = None
    skipped: dict[str, str] = field(default_factory=dict)
    graphics_modes: dict[str, str] = field(default_factory=dict)
    intro_assets: frozenset[str] = frozenset()
    caption_srt: str | None = None
    talking_head: bool = True


def load_kit(path) -> tuple[Kit, dict[str, str]]:
    path = Path(path).expanduser()
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError(f'The finishing kit {path} is not readable JSON.') from exc
    if not isinstance(data, dict):
        raise ValueError('The finishing kit must be a JSON object.')
    kinds = {f.name: f.type for f in fields(Kit)}
    for key in data:
        if key not in kinds:
            raise ValueError(f'The finishing kit has an unknown key “{key}”.')
    values = {key: _kit_value(path.parent, key, kinds[key], value) for key, value in data.items()}
    skipped = {key: value for key, value in values.items()
               if kinds[key] == str | None and value and not Path(value).is_file()}
    return Kit(**{key: value for key, value in values.items() if key not in skipped}), skipped


def _kit_value(folder, key, kind, value):
    if kind == str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError(f'The finishing kit value {key} must be a file path.')
        return str(folder / Path(value).expanduser())
    if kind == dict[str, str]:
        if not isinstance(value, dict) or not all(isinstance(name, str) for name in value.values()):
            raise ValueError('The finishing kit presets must map each role to a preset name.')
        return value
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f'The finishing kit value {key} must be a finite number.')
    if kind is int and type(value) is not int:
        raise ValueError(f'The finishing kit value {key} must be a whole number of frames.')
    if key.endswith('_db') and not -60 <= value <= 12:
        raise ValueError(f'The finishing kit value {key} must be between -60 and 12 dB.')
    if not key.endswith('_db') and value < 0:
        raise ValueError(f'The finishing kit value {key} must not be negative.')
    return value


def cues(kit, sections, intro, cut, lengths) -> list[Cue]:
    boundaries = [start for start, _ in sections[1:]]
    wanted = [('Transitions', kit.opening_plate, 0, None, None),
              *(('Transitions', kit.section_wash, b - kit.wash_before_frames, b + kit.wash_after_frames, None)
                for b in boundaries),
              ('Whooshes', kit.opening_whoosh, 0, None, kit.opening_whoosh_db),
              *(('Whooshes', kit.section_whoosh, b - kit.whoosh_before_frames, None, kit.whoosh_db)
                for b in boundaries),
              ('Outro music', kit.outro_music, cut - kit.outro_before_frames, cut + kit.hold_frames, kit.outro_music_db)]
    if intro:
        wanted += [('Intro music', kit.intro_music, intro[0], intro[1], kit.intro_music_db),
                   ('Intro purr', kit.intro_purr, intro[0] + kit.purr_after_frames, intro[1], kit.intro_purr_db)]
    placed = []
    for lane, file, start, end, db in wanted:
        if file is None:
            continue
        start = max(0, start)
        end = start + lengths[file] if end is None else min(end, start + lengths[file])
        if end > start:
            keys = _outro_keys(kit, end - start, cut - start) if lane == 'Outro music' else ()
            placed.append(Cue(lane, file, start, end - start, db, keys))
    return placed


def _outro_keys(kit, length, cut) -> tuple[tuple[int, float], ...]:
    fade = min(kit.outro_fade_frames, length // 2)
    speech, full = (10 ** (db / 20) for db in (kit.outro_under_speech_db, kit.outro_music_db))

    def gain(frame):
        level = speech + (full - speech) * min(1, max(0, frame - cut) / OUTRO_RISE_FRAMES)
        return level * min(1, frame / fade, (length - frame) / fade) if fade else level

    points = {0, fade, cut, cut + OUTRO_RISE_FRAMES, length - fade, length}
    return tuple((frame, gain(frame)) for frame in sorted(points) if frame <= length)


def graphics_modes(project, assets) -> dict[str, str]:
    try:
        modes = {f"{scene['section']}__{scene['id']}": scene['mode']
                 for scene in json.loads((Path(project) / DATA_FILE).read_text(encoding='utf-8'))['scenes']}
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return {asset.id: modes[name] for asset in assets.values() if (name := scene_name(asset.filename)) in modes}


def manifest_path(xml) -> Path:
    return Path(xml).with_name(f'{Path(xml).stem} finishing.json')


def intro_clip(layout, intro_assets) -> dict | None:
    return next((c for c in sorted(layout['clips'], key=lambda c: c['start_frame'])
                 if c['track_id'] == 'v1' and c['kind'] == 'video' and c['asset_id'] in intro_assets), None)


def manifest(finishing, sequence, roles, xml, size, cut, sections, intro, insets, captions, placed, opening_zoom) -> dict:
    duration = int(sequence.findtext('duration'))
    sections = [_span(*section) for section in sections]
    return {'schema_version': 1, 'xml': xml, 'fps': TIMEBASE, 'width': size[0], 'height': size[1],
            'cut_frames': cut, 'duration_frames': duration,
            'tracks': [{'track': f'{kind[0].upper()}{number}', 'name': lane.findtext('name'),
                        'role': roles.get(lane) or LANE_ROLES.get(lane.findtext('name'))}
                       for kind in ('video', 'audio') for number, lane in enumerate(sequence.findall(f'./media/{kind}/track'), 1)],
            'look': _look(finishing.look),
            'inset': None if insets is None else _inset(size, insets),
            'presets': {**(PRESETS if finishing.talking_head else {}), **(finishing.kit.presets if finishing.kit else {})},
            'notes': list(NOTES) if finishing.talking_head else [],
            'sections': sections,
            'hook': sections[0] if sections else None,
            'intro': _span(*intro) if intro else None,
            'outro': sections[-1] if sections else None,
            'end_hold': _span(cut, duration) if duration > cut else None,
            'captions': {'srt': finishing.caption_srt, 'clip': captions},
            'kit': finishing.kit_path,
            'placed': [{'lane': cue.lane, 'file': Path(cue.file).name, 'start_frame': cue.start,
                        'length_frames': cue.length, 'db': cue.db} for cue in placed],
            'skipped': [{'key': key, 'path': path} for key, path in finishing.skipped.items()],
            'opening_zoom': opening_zoom}


def _span(start, end):
    return {'start_frame': start, 'end_frame': end, 'start_s': round(start / TIMEBASE, 3), 'end_s': round(end / TIMEBASE, 3)}


def _look(look):
    if look is None:
        return None
    shown = {name: look.get(key) for key, name in LOOK.items()}
    if shown['key_color'] is not None:
        shown['key_color'] = f"#{shown['key_color']:06X}"
    return shown


def _inset(size, count):
    centre_x, centre_y, width, height = inset_target(*size)
    return {'x': round(centre_x - width / 2, 3), 'y': round(centre_y - height / 2, 3),
            'width': width, 'height': height, 'count': count}
