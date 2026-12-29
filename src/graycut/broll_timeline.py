import math
from copy import deepcopy
from dataclasses import dataclass, field, replace

from .models import Asset


@dataclass
class OverlayClip:
    clip_id: str
    asset_id: str
    source_in_s: float
    source_out_s: float
    start_frame: int
    duration_frames: int
    speed: float
    owner_section_id: str | None = None
    run_id: str | None = None
    talking_head: bool = True
    visible: bool = True
    opacity: float = 1.0
    effects: list = field(default_factory=list)
    kind: str = 'screencast'
    track_id: str | None = None

    @property
    def end_frame(self) -> int:
        return self.start_frame + self.duration_frames


OVERLAY_KINDS = {'overlay_place', 'overlay_move', 'overlay_trim', 'overlay_split',
                 'overlay_merge', 'overlay_speed', 'overlay_delete', 'overlay_props', 'overlay_effect', 'overlay_effect_set'}
PROPS = ('talking_head', 'visible', 'opacity')
CLIP_KINDS = {'screencast', 'motion_graphics'}
EFFECT_FIELDS = {'zoom': {'id', 'kind', 'in_s', 'out_s', 'rect', 'enabled', 'stays_in'},
                 'highlight': {'id', 'kind', 'in_s', 'out_s', 'rect', 'enabled'}}
HIGHLIGHT_PAD, HIGHLIGHT_PAD_LEAST = (40, 20), (8, 4)


class OverlayTargetMissing(ValueError):
    pass


def ripple_shifted(components):
    return bool(components) and all(c.get('manual') and not c.get('hand_edited') for c in components)


def edited_overlay_ids(operations):
    return {'overlay:'+edit['clip_id'] for op in operations
            for edit in (op['ops'] if op['kind'] == 'group' else [op])
            if edit['kind'] in OVERLAY_KINDS and edit.get('clip_id')}


def _number(value) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _frame(value, minimum=0) -> bool:
    return type(value) is int and minimum <= value <= 2**53 - 1


def graphics_audio_allowed(source_in_s, source_out_s, duration_frames, timebase):
    source_frames = (source_out_s - source_in_s) * timebase
    stretch = duration_frames - source_frames
    return (stretch <= 0 and abs(duration_frames - round(source_frames)) <= 1
            or 0 < stretch < .05 * source_frames - 1e-9)


def props(clip: OverlayClip) -> dict:
    return {key: getattr(clip, key) for key in PROPS}


def _validate_props(values: dict) -> None:
    if (any(type(values.get(key, True)) is not bool for key in ('talking_head', 'visible'))
            or not _number(values.get('opacity', 1)) or not 0 <= values.get('opacity', 1) <= 1):
        raise ValueError('Invalid overlay talking head, visibility, or opacity')


def rect_in_frame(rect) -> bool:
    return (isinstance(rect, list) and len(rect) == 4 and all(_number(value) for value in rect)
            and rect[0] >= 0 and rect[1] >= 0 and rect[2] > 0 and rect[3] > 0
            and rect[0] + rect[2] <= 1 + 1e-9 and rect[1] + rect[3] <= 1 + 1e-9)


def _valid_pad(pad) -> bool:
    return (isinstance(pad, list) and len(pad) == 2 and all(_number(value) for value in pad)
            and all(low <= value <= high for low, value, high in zip(HIGHLIGHT_PAD_LEAST, pad, HIGHLIGHT_PAD)))


def _validate_effects(effects) -> None:
    if not isinstance(effects, list):
        raise ValueError('Overlay effects must be a list')
    ids = set()
    for effect in effects:
        kind = effect.get('kind') if isinstance(effect, dict) else None
        if (kind not in ('zoom', 'highlight')
                or set(effect) - ({'pad'} if kind == 'highlight' else set()) != EFFECT_FIELDS[kind]):
            raise ValueError('Overlay effect has an invalid kind or fields')
        if (not isinstance(effect['id'], str) or not effect['id'] or effect['id'] in ids
                or not _number(effect['in_s']) or not _number(effect['out_s']) or effect['in_s'] >= effect['out_s']
                or type(effect['enabled']) is not bool or type(effect.get('stays_in', False)) is not bool
                or not rect_in_frame(effect['rect']) or 'pad' in effect and not _valid_pad(effect['pad'])):
            raise ValueError('Invalid overlay effect')
        ids.add(effect['id'])


def set_effect(effects, effect):
    by_id = {item['id']: item for item in effects}
    by_id[effect['id']] = effect
    return list(by_id.values())


def _validate_clip(clip: OverlayClip) -> None:
    if (not isinstance(clip.clip_id, str) or not clip.clip_id
            or not isinstance(clip.asset_id, str) or not clip.asset_id):
        raise ValueError('Invalid overlay identity')
    if (not _number(clip.source_in_s) or not _number(clip.source_out_s)
            or not 0 <= clip.source_in_s < clip.source_out_s
            or not _number(clip.speed) or clip.speed <= 0
            or not _frame(clip.start_frame) or not _frame(clip.duration_frames, 1)
            or not _frame(clip.end_frame)):
        raise ValueError('Invalid overlay source range, output interval, or speed')
    if ((clip.owner_section_id is None) != (clip.run_id is None)
            or any(value is not None and (not isinstance(value, str) or not value)
                   for value in (clip.owner_section_id, clip.run_id))):
        raise ValueError('Invalid overlay origin')
    _validate_props(props(clip))
    _validate_effects(clip.effects)
    if clip.kind not in CLIP_KINDS:
        raise ValueError('Invalid overlay kind')
    if clip.kind == 'motion_graphics' and (clip.talking_head or clip.effects):
        raise ValueError('Motion graphics carry no talking head inset and no effects')


def _decode_clip(data: dict) -> OverlayClip:
    if not isinstance(data, dict):
        raise ValueError('Overlay clip must be an object')
    try:
        clip = OverlayClip(**data)
    except TypeError as exc:
        raise ValueError('Invalid overlay clip metadata') from exc
    _validate_clip(clip)
    return replace(clip, effects=deepcopy(clip.effects))


def validate_overlays(clips: list[OverlayClip], assets: dict[str, Asset], timebase: int) -> None:
    if not _frame(timebase, 1):
        raise ValueError('Invalid timeline timebase')
    seen = set()
    previous_end = {}
    for clip in sorted(clips, key=lambda clip: clip.start_frame):
        _validate_clip(clip)
        asset = assets.get(clip.asset_id)
        if asset is None:
            raise ValueError('Overlay asset is unavailable')
        if not _number(asset.duration_s) or clip.source_out_s > asset.duration_s + 1e-9:
            raise ValueError('Overlay source range exceeds asset duration')
        derived = (clip.source_out_s - clip.source_in_s) * timebase / clip.duration_frames
        if not math.isfinite(derived) or derived <= 0 or not math.isclose(clip.speed, derived, rel_tol=1e-9):
            raise ValueError('Overlay speed does not match its source and output duration')
        if clip.clip_id in seen or clip.start_frame < previous_end.get(clip.track_id or clip.kind, 0):
            raise ValueError('Overlay identities must be unique and intervals must not overlap')
        seen.add(clip.clip_id)
        previous_end[clip.track_id or clip.kind] = clip.end_frame


def _piece(clip: OverlayClip, start: int, end: int, op_id: int, side: str, timebase: int) -> OverlayClip:
    source_in = clip.source_in_s + (start - clip.start_frame) * clip.speed / timebase
    source_out = clip.source_in_s + (end - clip.start_frame) * clip.speed / timebase
    return replace(clip, clip_id=f'{clip.clip_id}~{op_id}:{side}', source_in_s=source_in,
                   source_out_s=source_out, start_frame=start, duration_frames=end-start)


def overwrite_clip(clips: list[OverlayClip], replacement: OverlayClip, op_id: int,
                   timebase: int, *, separate_layers: bool = True) -> list[OverlayClip]:
    _validate_clip(replacement)
    if not _frame(op_id, 1) or not _frame(timebase, 1):
        raise ValueError('Invalid overlay operation ID or timebase')
    result = []
    for clip in clips:
        _validate_clip(clip)
        if clip.clip_id == replacement.clip_id:
            raise ValueError('Overlay identity already exists')
        if (separate_layers and (clip.track_id or clip.kind) != (replacement.track_id or replacement.kind)
                or clip.end_frame <= replacement.start_frame or clip.start_frame >= replacement.end_frame):
            result.append(replace(clip))
            continue
        if clip.start_frame < replacement.start_frame:
            result.append(_piece(clip, clip.start_frame, replacement.start_frame, op_id, 'left', timebase))
        if clip.end_frame > replacement.end_frame:
            result.append(_piece(clip, replacement.end_frame, clip.end_frame, op_id, 'right', timebase))
    result.append(replace(replacement))
    if len({clip.clip_id for clip in result}) != len(result):
        raise ValueError('Overlay survivor identity collision')
    return sorted(result, key=lambda clip: (clip.start_frame, clip.clip_id))


def validate_overlay_operation(op: dict) -> None:
    if op.get('kind') not in OVERLAY_KINDS or not _frame(op.get('id'), 1):
        raise ValueError('Invalid overlay operation kind or ID')
    kind = op['kind']
    if kind != 'overlay_place' and (not isinstance(op.get('clip_id'), str) or not op['clip_id']):
        raise ValueError('Overlay operation requires clip_id')
    if kind in {'overlay_place', 'overlay_trim', 'overlay_speed'} or kind == 'overlay_move' and 'clip' in op:
        clip = _decode_clip(op.get('clip'))
        if kind != 'overlay_place' and clip.clip_id != op['clip_id']:
            raise ValueError('Overlay replacement identity must match its target')
    if kind == 'overlay_move' and 'clip' not in op and not _frame(op.get('start_frame')):
        raise ValueError('Overlay move requires a valid start frame')
    if kind == 'overlay_split' and not _frame(op.get('at_frame')):
        raise ValueError('Overlay split requires a valid frame')
    if kind == 'overlay_merge' and 'other_clip_id' in op and (
            not isinstance(op['other_clip_id'], str) or not op['other_clip_id']):
        raise ValueError('Invalid merge target')
    if kind == 'overlay_props':
        if not any(key in op for key in PROPS):
            raise ValueError('Overlay properties need talking_head, visible, or opacity')
        _validate_props(op)
    if kind == 'overlay_effect_set':
        try:
            _validate_effects([op.get('effect')])
        except ValueError as exc:
            raise ValueError('Overlay effect set needs one whole zoom or highlight') from exc
    if kind == 'overlay_effect' and (
            not isinstance(op.get('effect_id'), str) or not op['effect_id']
            or ('remove' in op) == ('enabled' in op) or op.get('remove', True) is not True
            or type(op.get('enabled', True)) is not bool):
        raise ValueError('Overlay effect edit needs effect_id and either enabled or remove')


def apply_overlay_operation(clips: list[OverlayClip], op: dict, assets: dict[str, Asset],
                            timebase: int, *, separate_layers: bool = True) -> list[OverlayClip]:
    validate_overlay_operation(op)
    validate_overlays(clips, assets, timebase)
    kind = op['kind']
    if kind == 'overlay_place':
        replacement = replace(_decode_clip(op['clip']), effects=[])
        validate_overlays([replacement], assets, timebase)
        result = overwrite_clip(clips, replacement, op['id'], timebase, separate_layers=separate_layers)
    else:
        ordered = sorted(clips, key=lambda clip: clip.start_frame)
        target = next((clip for clip in ordered if clip.clip_id == op['clip_id']), None)
        if target is None:
            raise OverlayTargetMissing('Overlay target no longer exists')
        remaining = [clip for clip in clips if clip.clip_id != target.clip_id]
        if kind == 'overlay_delete':
            result = remaining
        elif kind == 'overlay_props':
            result = remaining + [replace(target, **{key: op[key] for key in PROPS if key in op})]
        elif kind == 'overlay_effect_set':
            result = remaining + [replace(target, effects=set_effect(target.effects, op['effect']))]
        elif kind == 'overlay_effect':
            if all(effect['id'] != op['effect_id'] for effect in target.effects):
                raise OverlayTargetMissing('Overlay effect no longer exists')
            result = remaining + [replace(target, effects=[
                {**effect, 'enabled': op['enabled']} if effect['id'] == op['effect_id'] else effect
                for effect in target.effects if not (op.get('remove') and effect['id'] == op['effect_id'])])]
        elif kind == 'overlay_split':
            at = op['at_frame']
            if not target.start_frame < at < target.end_frame:
                raise ValueError('Split frame must be inside the overlay')
            result = remaining + [_piece(target, target.start_frame, at, op['id'], 'left', timebase),
                                  _piece(target, at, target.end_frame, op['id'], 'right', timebase)]
        elif kind == 'overlay_merge':
            if separate_layers:
                ordered = [clip for clip in ordered if (clip.track_id or clip.kind) == (target.track_id or target.kind)]
            index = ordered.index(target)
            other = ordered[index+1] if index+1 < len(ordered) else None
            if other is None or 'other_clip_id' in op and other.clip_id != op['other_clip_id']:
                raise ValueError('Merge requires the next adjacent overlay')
            if (target.asset_id != other.asset_id or target.speed != other.speed or target.kind != other.kind
                    or target.owner_section_id != other.owner_section_id or target.run_id != other.run_id
                    or props(target) != props(other)
                    or target.end_frame != other.start_frame
                    or not math.isclose(target.source_out_s, other.source_in_s, rel_tol=0, abs_tol=1e-9)):
                raise ValueError('Merge requires contiguous overlays with the same asset, speed, origin, and settings')
            result = [clip for clip in remaining if clip.clip_id != other.clip_id]
            kept = {effect['id'] for effect in target.effects}
            result.append(replace(target, source_out_s=other.source_out_s,
                                  duration_frames=target.duration_frames+other.duration_frames,
                                  effects=[*target.effects, *(e for e in other.effects if e['id'] not in kept)]))
        else:
            replacement = (replace(_decode_clip(op['clip']), **props(target), effects=target.effects, kind=target.kind, track_id=target.track_id)
                           if 'clip' in op
                           else replace(target, start_frame=op['start_frame']))
            if (replacement.asset_id, replacement.owner_section_id, replacement.run_id) != (
                    target.asset_id, target.owner_section_id, target.run_id):
                raise ValueError('Overlay edits must preserve asset and origin')
            if kind == 'overlay_move' and (replacement.source_in_s, replacement.source_out_s,
                    replacement.duration_frames, replacement.speed) != (target.source_in_s,
                    target.source_out_s, target.duration_frames, target.speed):
                raise ValueError('Move must preserve source range and retiming')
            if kind == 'overlay_speed' and (replacement.start_frame, replacement.source_in_s,
                    replacement.source_out_s) != (target.start_frame, target.source_in_s, target.source_out_s):
                raise ValueError('Speed must preserve position and source range')
            if kind == 'overlay_trim' and not math.isclose(replacement.speed, target.speed, rel_tol=1e-9):
                raise ValueError('Trim must preserve speed')
            validate_overlays([replacement], assets, timebase)
            result = overwrite_clip(remaining, replacement, op['id'], timebase, separate_layers=separate_layers)
    result = sorted(result, key=lambda clip: (clip.start_frame, clip.clip_id))
    validate_overlays(result, assets, timebase)
    return result
