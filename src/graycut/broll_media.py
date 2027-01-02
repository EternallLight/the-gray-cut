from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from fractions import Fraction
from functools import lru_cache
from typing import TYPE_CHECKING

from . import asr, credentials, ingest
from .broll_timeline import _decode_clip, _piece, overwrite_clip, validate_overlays
from .cancel import Cancelled, CancelToken
from .models import Asset, EditSegment
from .sequences import EDITS, EDITS_LOCK, MAIN, sequence_path
from .store import atomic_write
from .template import FILE_KINDS, TUTORIAL
from .timeutil import frames, snap

if TYPE_CHECKING:
    from .edits import EditContext, ReplayState


MEDIA_ROLES = FILE_KINDS - {'talking_head', 'script'}
# Projects from older versions saved only the text of a failure.
OLD_KEY_ERRORS = {'no API key for transcription engine': asr.MISSING_KEY,
                  'ElevenLabs rejected the API key': asr.AUTH_REJECTED}


@dataclass(frozen=True)
class MediaEntry:
    id: str
    role: str
    asset: Asset


@lru_cache(maxsize=256)
def _audio_timing(path: str, size: int, ctime_ns: int) -> str:
    return ingest._probe(Path(path))['audio_timing']


def _screencast_identity(project: str, entry: MediaEntry, engine: str, model: str | None, vocabulary=()):
    selected_model = asr.resolve_model(asr.get_engine(engine), model)
    identity = {'sha256': entry.asset.sha256, 'engine': engine, 'model': selected_model}
    source = Path(entry.asset.path)
    try:
        stat = source.stat()
        if ((stat.st_size, stat.st_mtime) == (entry.asset.size, entry.asset.mtime)
                or _hash_matches(str(source), stat.st_size, stat.st_ctime_ns, entry.asset.sha256)):
            if timing := _audio_timing(str(source), stat.st_size, stat.st_ctime_ns):
                identity['audio_timing'] = timing
    except (OSError, ValueError, subprocess.CalledProcessError):
        identity['audio_timing'] = ingest.AUDIO_CACHE_VERSION
    if vocabulary:
        identity['vocabulary'] = list(vocabulary)
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return Path(project) / 'cache' / 'screencasts' / key, identity, key


@lru_cache(maxsize=256)
def _hash_matches(path: str, size: int, ctime_ns: int, sha256: str) -> bool:
    return ingest._sha256(Path(path)) == sha256


def source_problem(asset: Asset) -> tuple[str, str] | None:
    source = Path(asset.path)
    try:
        if not source.is_file():
            return 'missing', 'Source is missing'
        fingerprint = source.stat()
        if ((fingerprint.st_size != asset.size or fingerprint.st_mtime != asset.mtime)
                and not _hash_matches(str(source), fingerprint.st_size, fingerprint.st_ctime_ns, asset.sha256)):
            return 'failed', 'Source has changed; import it again'
    except OSError as exc:
        return 'missing', str(exc)
    return None


_manifest_readiness: dict[Path, tuple[tuple, dict]] = {}


def screencast_status(project: str, entry: MediaEntry, engine: str, model: str | None, vocabulary=(),
                      words=True) -> dict:
    if entry.role == 'screencast':
        root, identity, key = _screencast_identity(project, entry, engine, model, vocabulary)
    else:
        root, identity, key = None, {'model': asr.resolve_model(asr.get_engine(engine), model)}, None
    result = {'media_id': entry.id, 'readiness': 'pending', 'progress': 0, 'error': None, 'error_kind': None,
              'phase': 'pending', 'engine': engine, 'model': identity['model'],
              'cache_key': key, 'words': [], 'regions': []}
    if problem := source_problem(entry.asset):
        return {**result, 'readiness': problem[0], 'phase': problem[0], 'error': problem[1]}
    if not entry.asset.has_audio:
        return {**result, 'readiness': 'no_audio', 'phase': 'complete', 'progress': 1}
    if entry.role != 'screencast':
        return result
    manifest = root / 'transcript.json'
    try:
        if words:
            return _manifest_status(manifest.read_bytes(), entry, identity, result)
        stat = manifest.stat()
        stamp = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, entry.asset.duration_s)
        saved = _manifest_readiness.get(manifest)
        if saved is not None and saved[0] == stamp:
            return {**result, **saved[1]}
        status = _manifest_status(manifest.read_bytes(), entry, identity, result)
    except OSError:
        return result
    fields = {field: status[field] for field in ('readiness', 'phase', 'progress', 'error', 'error_kind')}
    _manifest_readiness[manifest] = (stamp, fields)
    return {**result, **fields}


def _manifest_status(text: bytes, entry: MediaEntry, identity: dict, result: dict) -> dict:
    try:
        cached = json.loads(text)
        if (not isinstance(cached, dict) or cached.get('identity') != identity
                or cached.get('readiness') not in {'ready', 'failed'}):
            return result
        if cached['readiness'] == 'ready':
            words = cached['words']
            if (not isinstance(words, list) or any(not isinstance(word, dict)
                    or not isinstance(word.get('text'), str)
                    or any(type(word.get(field)) not in (int, float) or not _finite(word[field])
                           for field in ('start', 'end', 'confidence'))
                    or not -.05 <= word['start'] < word['end'] <= entry.asset.duration_s + .05
                    or not 0 <= word['confidence'] <= 1 for word in words)):
                return result
            regions = cached['regions']
            if (not isinstance(regions, list) or any(not isinstance(region, list) or len(region) != 2
                    or any(type(value) not in (int, float) or not _finite(value) for value in region)
                    or not 0 <= region[0] < region[1] <= entry.asset.duration_s + .05
                    for region in regions)):
                return result
            words = [{**word, 'asset_id': entry.asset.id, 'start': max(0, word['start']),
                      'end': min(entry.asset.duration_s, word['end'])} for word in words
                     if max(0, word['start']) < min(entry.asset.duration_s, word['end'])]
            return {**result, 'readiness': 'ready', 'phase': 'complete', 'progress': 1,
                    'words': words, 'regions': cached['regions']}
        error = cached['error']
        old = next((kind for start, kind in OLD_KEY_ERRORS.items() if str(error).startswith(start)), None)
        return {**result, 'readiness': 'failed', 'phase': 'failed', 'error': error,
                'error_kind': cached.get('error_kind', old)}
    except (ValueError, TypeError, KeyError):
        return result


def prepare_screencast(project: str, entry: MediaEntry, engine: str, model: str | None,
                       cancel: CancelToken, progress, vocabulary=()) -> dict:
    vocabulary = tuple(vocabulary)
    cancel.check()
    status = screencast_status(project, entry, engine, model, vocabulary)
    if (entry.role != 'screencast' or status['readiness'] in {'ready', 'missing', 'no_audio'}
            or status['error'] == 'Source has changed; import it again'):
        progress(status)
        return status
    root, identity, _ = _screencast_identity(project, entry, engine, model, vocabulary)
    manifest = root / 'transcript.json'
    manifest.unlink(missing_ok=True)
    try:
        progress({**status, 'readiness': 'transcribing', 'error': None, 'error_kind': None, 'phase': 'extracting'})
        timing = f".{identity['audio_timing']}" if identity.get('audio_timing') else ''
        wav = Path(project) / 'cache' / 'screencasts' / 'audio' / f'{entry.asset.sha256}{timing}.16k.wav'
        ingest._extract_wav(Path(entry.asset.path), wav, cancel)
        cancel.check()
        progress({**status, 'readiness': 'transcribing', 'error': None, 'error_kind': None, 'phase': 'transcribing'})
        words, regions = asr.transcribe(entry.asset.id, str(wav), entry.asset.sha256, '', root,
                                        model=model, engine=engine, vocab=vocabulary, full_source=True,
                                        cancel=cancel)
        cancel.check()
        checked = screencast_status(project, entry, engine, model, vocabulary)
        if checked['readiness'] in {'missing', 'failed'}:
            progress(checked)
            return checked
        if ingest._sha256(Path(entry.asset.path)) != entry.asset.sha256:
            raise ValueError('Source has changed; import it again')
        payload = {'identity': identity, 'readiness': 'ready',
                   'words': [asdict(word) for word in words], 'regions': regions}
        cancel.commit(lambda: atomic_write(manifest, json.dumps(payload, allow_nan=False)))
    except Cancelled:
        raise
    except Exception as exc:
        cancel.check()
        kind = (asr.MISSING_KEY if isinstance(exc, credentials.MissingAPIKey)
                else exc.kind if isinstance(exc, asr.EngineFailure) else None)
        payload = {'identity': identity, 'readiness': 'failed', 'error': str(exc), 'error_kind': kind}
        cancel.commit(lambda: atomic_write(manifest, json.dumps(payload, allow_nan=False)))
    result = screencast_status(project, entry, engine, model, vocabulary)
    progress(result)
    return result


def _finite(value) -> bool:
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def decode_entry(data: dict) -> MediaEntry:
    try:
        entry = MediaEntry(data['id'], data['role'], Asset(**data['asset']))
    except (KeyError, TypeError) as exc:
        raise ValueError('Invalid media entry metadata') from exc
    asset = entry.asset
    if (not isinstance(entry.id, str) or not entry.id or entry.role not in MEDIA_ROLES
            or not isinstance(asset.id, str) or not asset.id
            or not isinstance(asset.path, str) or not Path(asset.path).is_absolute()
            or not isinstance(asset.filename, str) or not asset.filename
            or asset.is_external is not True):
        raise ValueError('Invalid media identity, role, or source')
    if (type(asset.duration_s) not in (int, float) or not _finite(asset.duration_s)
            or asset.duration_s <= 0 or type(asset.timebase) is not int or asset.timebase <= 0
            or any(type(value) is not int or value < (0 if entry.role == 'audio' else 1) for value in (asset.width, asset.height))):
        raise ValueError('Invalid media measurements')
    if (not isinstance(asset.sha256, str) or not re.fullmatch(r'[a-f0-9]{64}', asset.sha256)
            or type(asset.size) is not int or asset.size < 0
            or type(asset.mtime) not in (int, float) or not _finite(asset.mtime)
            or any(type(value) is not bool for value in (asset.has_audio, asset.is_vfr))
            or any(type(value) is not int or value < 0 for value in (asset.audio_channels, asset.audio_sample_rate))
            or type(asset.rotation) is not int or not 0 <= asset.rotation < 360
            or asset.wav_path != ''):
        raise ValueError('Invalid media source metadata')
    try:
        if any(not isinstance(value, str) or Fraction(value) <= 0
               for value in (asset.r_frame_rate, asset.avg_frame_rate)):
            raise ValueError('Invalid media frame rate')
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError('Invalid media frame rate') from exc
    return entry


def _validate_membership(entries: list[MediaEntry], existing: dict[str, MediaEntry]) -> None:
    ids = set(existing)
    paths = {str(Path(entry.asset.path).resolve()): entry for entry in existing.values()}
    names = {entry.asset.filename: entry for entry in existing.values()}
    asset_ids = {entry.asset.id for entry in existing.values()}
    intros = sum(entry.role == 'intro' for entry in existing.values())
    for entry in entries:
        path = str(Path(entry.asset.path).resolve())
        if entry.id in ids or entry.asset.id in asset_ids or path in paths:
            raise ValueError('Media identity or source is already registered')
        conflict = names.get(entry.asset.filename)
        if conflict is not None:
            raise ValueError(f'Duplicate filename {entry.asset.filename}: {conflict.asset.path} and {entry.asset.path}')
        intros += entry.role == 'intro'
        if intros > 1:
            raise ValueError('The Intro bin holds one file')
        ids.add(entry.id)
        asset_ids.add(entry.asset.id)
        paths[path] = entry
        names[entry.asset.filename] = entry


def load_initial_media(project: str) -> dict[str, MediaEntry]:
    path = Path(project) / 'media.json'
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
        if (not isinstance(data, dict) or type(data.get('schema_version')) is not int
                or data['schema_version'] != 1 or not isinstance(data.get('entries'), list)):
            raise ValueError('Unsupported or invalid media document')
        entries = [decode_entry(item) for item in data['entries']]
        _validate_membership(entries, {})
        return {entry.id: entry for entry in entries}
    except (OSError, ValueError, TypeError) as exc:
        raise ValueError(f'Cannot load media.json; the file was preserved: {exc}') from exc


def seed_media(project: str, entries: list[MediaEntry]) -> None:
    path = Path(project) / 'media.json'
    if path.exists():
        raise ValueError('Initial media is already seeded')
    entries = [decode_entry(asdict(entry)) for entry in entries]
    _validate_membership(entries, {})
    atomic_write(path, json.dumps({'schema_version': 1, 'entries': [asdict(e) for e in entries]}, allow_nan=False))
    if bin_path(project).exists():
        change_bin(project, lambda b: Bin({entry.id: entry for entry in entries} | b.entries, b.hidden))


@dataclass(frozen=True)
class Bin:
    entries: dict[str, MediaEntry]
    hidden: frozenset[str]


def bin_path(root) -> Path:
    return Path(root) / 'bin.json'


def derive_bin(root) -> Bin:
    from .edits import load_history, replay_media
    history, initial = load_history(root), load_initial_media(root)
    shown = replay_media(history, initial).media
    latest = dict(initial)
    for op in history.ops:
        if op.get('kind') == 'media_add':
            latest.update((entry.id, entry) for entry in map(decode_entry, op.get('entries', [])))
    entries = {key: shown.get(key, entry) for key, entry in latest.items()}
    return Bin(entries, frozenset(entries) - set(shown))


def _decode_bin(data) -> Bin:
    if (not isinstance(data, dict) or type(data.get('schema_version')) is not int or data['schema_version'] != 1
            or not isinstance(data.get('entries'), list) or not isinstance(data.get('hidden'), list)):
        raise ValueError('Unsupported or invalid bin document')
    entries = [decode_entry(item) for item in data['entries']]
    by_id = {entry.id: entry for entry in entries}
    hidden = data['hidden']
    if (len(by_id) != len(entries) or any(not isinstance(key, str) for key in hidden)
            or len(set(hidden)) != len(hidden) or not set(hidden) <= by_id.keys()):
        raise ValueError('Invalid bin entries or hidden ids')
    return Bin(by_id, frozenset(hidden))


def load_bin(root) -> Bin:
    path = bin_path(root)
    if not path.exists():
        history = sequence_path(root, MAIN, EDITS)
        if history.exists() and json.loads(history.read_text()).get('schema_version') == 2:
            from .edits import HistoryError
            raise HistoryError('The media bin is missing; restore bin.json from a project backup')
        return derive_bin(root)
    try:
        return _decode_bin(json.loads(path.read_text()))
    except (OSError, ValueError, TypeError) as exc:
        raise ValueError(f'Cannot load bin.json; the file was preserved: {exc}') from exc


def write_bin(root, media_bin: Bin) -> None:
    atomic_write(bin_path(root), json.dumps({'schema_version': 1,
                                             'entries': [asdict(entry) for entry in media_bin.entries.values()],
                                             'hidden': sorted(media_bin.hidden)}, allow_nan=False))


def ensure_bin(root) -> Bin:
    if bin_path(root).exists():
        return load_bin(root)
    media_bin = derive_bin(root)
    write_bin(root, media_bin)
    return media_bin


def change_bin(root, change) -> Bin:
    import fcntl
    from .edits import stamp_history
    Path(root).mkdir(parents=True, exist_ok=True)
    with sequence_path(root, MAIN, EDITS_LOCK).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        media_bin = change(ensure_bin(root))
        write_bin(root, media_bin)
        stamp_history(root)
        return media_bin


def visible_media(media: dict, media_bin: Bin) -> dict:
    return {key: entry for key, entry in media.items() if key not in media_bin.hidden}


def register_media(paths: list[str], role: str | None, existing: dict[str, MediaEntry], timebase: int,
                   takes: list[str] = (), template: dict = TUTORIAL, known: dict[str, MediaEntry] = {}) -> list[MediaEntry]:
    if role is not None and role not in MEDIA_ROLES & set(template['files']):
        raise ValueError('Media role must be intro, screencast, or motion_graphics')
    takes = {Path(take).expanduser().resolve() for take in takes}
    if names := [Path(path).name for path in paths if Path(path).expanduser().resolve() in takes]:
        raise ValueError(f"These are this project's talking-head takes and cannot be added as media: {', '.join(names)}")
    plain = 'screencast' if 'screencast' in template['files'] else 'video'
    seen = {str(Path(entry.asset.path).resolve()) for entry in existing.values()}
    ids = {entry.asset.path: key for key, entry in known.items()}
    entries = []
    intro_occupied = any(entry.role == 'intro' for entry in existing.values())
    for path in paths:
        canonical = str(Path(path).expanduser().resolve())
        if canonical in seen:
            continue
        audio_file = role == 'audio' or role is None and Path(canonical).suffix.lower() in {'.wav', '.aif', '.aiff', '.mp3', '.m4a', '.aac', '.flac', '.ogg'}
        asset = ingest.external_asset(canonical, timebase, allow_audio=True) if audio_file else ingest.external_asset(canonical, timebase)
        requested = ('audio' if asset.width == 0 else role) or ('intro' if 'intro' in template['files'] and 'intro' in Path(canonical).name.lower() else plain)
        assigned = 'screencast' if requested == 'intro' and intro_occupied else requested
        key = ids.get(canonical) or (ingest.external_id(Path(canonical), known) if asset.id in known else asset.id)
        entry = decode_entry(asdict(MediaEntry(key, assigned, replace(asset, id=key))))
        entries.append(entry)
        intro_occupied |= assigned == 'intro'
        seen.add(canonical)
    _validate_membership(entries, existing)
    return entries


def validate_media_operation(op: dict) -> list[MediaEntry]:
    if 'intro_split' in op and 'intro_segment' not in op:
        raise ValueError('Intro split requires an intro placement')
    if op.get('kind') == 'media_remove':
        if not isinstance(op.get('media_id'), str) or not op['media_id']:
            raise ValueError('Media removal requires a media_id')
        return []
    if op.get('kind') == 'intro_place':
        if not isinstance(op.get('media_id'), str) or not op['media_id']:
            raise ValueError('Intro placement requires a media_id')
        validate_intro_segment(op)
        return []
    clips = op.get('clips', [])
    if not isinstance(clips, list):
        raise ValueError('Media clips must be a list')
    for data in clips:
        _decode_clip(data)
    removed = op.get('remove_clip_ids', [])
    if not isinstance(removed, list) or any(not isinstance(clip_id, str) or not clip_id for clip_id in removed):
        raise ValueError('Removed clip ids must be nonempty strings')
    if not isinstance(op.get('entries'), list) or not op['entries'] and not clips and not removed and 'graphics' not in op:
        raise ValueError('Media addition requires entries')
    entries = [decode_entry(data) for data in op['entries']]
    _validate_membership(entries, {})
    if 'intro_segment' in op:
        intro = next((entry for entry in entries if entry.role == 'intro'), None)
        if intro is None:
            raise ValueError('Intro placement requires an Intro entry')
        validate_intro_segment(op, intro)
    return entries


def validate_intro_segment(op: dict, intro: MediaEntry | None = None) -> None:
    if 'intro_split' in op:
        split = op['intro_split']
        if (not isinstance(split, dict) or set(split) != {'source_at_s', 'right_seg_id', 'right_span_id'}
                or type(split['source_at_s']) not in (int, float) or not _finite(split['source_at_s'])
                or split['source_at_s'] <= 0
                or not isinstance(split['right_seg_id'], str) or not split['right_seg_id']
                or split['right_span_id'] is not None
                and (type(split['right_span_id']) is not int or split['right_span_id'] < 0)):
            raise ValueError('Invalid intro source split metadata')
    try:
        segment = EditSegment(**op['intro_segment'])
    except (TypeError, KeyError) as exc:
        raise ValueError('Invalid intro clip metadata') from exc
    if 'intro_split' in op and op['intro_split']['right_seg_id'] == segment.seg_id:
        raise ValueError('Intro split identity collides with the inserted clip')
    if (segment.kind != 'external' or segment.span_id is not None
            or not isinstance(segment.seg_id, str) or not segment.seg_id
            or not isinstance(op.get('after_seg_id'), str) or not op['after_seg_id']
            or not all(type(value) in (int, float) and _finite(value)
                       for value in (segment.source_in_s, segment.source_out_s))
            or not 0 <= segment.source_in_s < segment.source_out_s
            or intro is not None and (intro.role != 'intro' or intro.asset.id != segment.asset_id
                                       or segment.source_out_s > intro.asset.duration_s)):
        raise ValueError('Invalid intro placement or source range')
    if (type(segment.confidence) not in (int, float) or not _finite(segment.confidence)
            or not 0 <= segment.confidence <= 1
            or any(type(value) is not int or value < 0
                   for value in (segment.handle_before_ms, segment.handle_after_ms))
            or not isinstance(segment.boundary_source, str) or not segment.boundary_source
            or any(not isinstance(items, list) or any(not isinstance(item, str) for item in items)
                   for items in (segment.reasons, segment.markers))):
        raise ValueError('Invalid intro clip measurements or metadata')
    if any(value is not None and (type(value) not in (int, float) or not _finite(value)
                                  or value < 0 or intro is not None and value > intro.asset.duration_s)
           for value in (segment.quiet_in_s, segment.quiet_out_s)):
        raise ValueError('Invalid intro quiet boundaries')
    if not isinstance(segment.alternates, list):
        raise ValueError('Invalid intro alternates')
    for alternate in segment.alternates:
        if (not isinstance(alternate, (list, tuple)) or len(alternate) != 4
                or not isinstance(alternate[0], str) or not alternate[0]
                or type(alternate[1]) is not int or type(alternate[2]) is not int
                or not 0 <= alternate[1] < alternate[2]
                or type(alternate[3]) not in (int, float) or not _finite(alternate[3])):
            raise ValueError('Invalid intro alternate metadata')


def apply_media_operation(state: ReplayState, op: dict, ctx: EditContext) -> ReplayState:
    from .edits import _st

    try:
        entries = validate_media_operation(op)
        if op['kind'] == 'media_remove':
            entry = state.media.get(op['media_id'])
            if entry is None:
                return replace(state, log=state.log + [_st(op, 'orphaned', 'Media entry no longer exists')])
            segments = [clip for clip in state.segments if clip.asset_id != entry.asset.id]
            overlays = [clip for clip in state.overlays if clip.asset_id != entry.asset.id]
            if ctx.whole_bin:
                return replace(state, segments=segments, overlays=overlays, log=state.log + [_st(op, 'applied')])
            media = {key: value for key, value in state.media.items() if key != entry.id}
            assets = dict(state.assets)
            assets.pop(entry.asset.id, None)
            return replace(state, media=media, segments=segments, overlays=overlays, assets=assets,
                           log=state.log + [_st(op, 'applied')])
        if op['kind'] == 'intro_place':
            intro = state.media.get(op['media_id'])
            if intro is None:
                return replace(state, log=state.log + [_st(op, 'orphaned', 'Intro entry no longer exists')])
            validate_intro_segment(op, intro)
        if ctx.whole_bin:
            entries = [entry for entry in entries if entry.id not in state.media]
        refreshed = {entry.id for entry in entries if entry.id in state.media}
        if any((state.media[entry.id].asset.id, state.media[entry.id].asset.path) != (entry.asset.id, entry.asset.path)
               for entry in entries if entry.id in refreshed):
            raise ValueError('A refreshed media entry must keep its source')
        _validate_membership(entries, {key: value for key, value in state.media.items() if key not in refreshed})
        assets = dict(state.assets)
        for entry in entries:
            known = assets.get(entry.asset.id)
            if known is not None and known != entry.asset and entry.id not in refreshed:
                raise ValueError('Media asset identity collides with an existing source')
            assets[entry.asset.id] = entry.asset
        segments, overlays = list(state.segments), list(state.overlays)
        if 'intro_segment' in op:
            segment = EditSegment(**op['intro_segment'])
            if any(clip.seg_id == segment.seg_id for clip in segments):
                raise ValueError('Intro clip identity already exists')
            index = next((i for i, clip in enumerate(segments) if clip.seg_id == op['after_seg_id']), None)
            if index is None:
                if not ctx.retain_orphaned_media:
                    return replace(state, log=state.log + [_st(op, 'orphaned', 'Intro anchor no longer exists')])
                return replace(state, assets=assets,
                               media={**state.media, **{entry.id: entry for entry in entries}},
                               log=state.log + [_st(op, 'orphaned', 'Intro anchor no longer exists')])
            if split := op.get('intro_split'):
                anchor = segments[index]
                if anchor.kind not in {'speech', 'source'} or any(c.seg_id == split['right_seg_id'] for c in segments):
                    raise ValueError('Invalid intro split anchor or identity')
                source_in, source_out = snap(anchor.source_in_s, anchor.source_out_s, ctx.timebase)
                at = split['source_at_s']
                at_frame = frames(at, ctx.timebase)
                if (not source_in < at_frame < source_out
                        or not anchor.source_in_s < at < anchor.source_out_s
                        or not math.isclose(at, at_frame / ctx.timebase, rel_tol=0, abs_tol=1e-9)):
                    if ctx.retain_orphaned_media:
                        return replace(state, assets=assets,
                                       media={**state.media, **{entry.id: entry for entry in entries}},
                                       log=state.log + [_st(op, 'orphaned', 'Intro split no longer fits its anchor')])
                    raise ValueError('Intro split requires at least one snapped frame on each side')
                left = replace(anchor, source_out_s=at, markers=list(anchor.markers), reasons=list(anchor.reasons))
                right = replace(anchor, source_in_s=at, seg_id=split['right_seg_id'],
                                span_id=split['right_span_id'] if anchor.kind == 'speech' else anchor.span_id, markers=list(anchor.markers), reasons=list(anchor.reasons))
                segments[index:index + 1] = [left, right]
            segments.insert(index + 1, segment)
            if state.layout is None and op.get('move_overlays') is True:
                point, length = (sum(hi - lo for lo, hi in (snap(c.source_in_s, c.source_out_s, ctx.timebase) for c in part))
                                 for part in (segments[:index + 1], [segment]))
                shifted = []
                for clip in overlays:
                    if clip.start_frame < point < clip.end_frame:
                        right = _piece(clip, point, clip.end_frame, op['id'], 'insert', ctx.timebase)
                        shifted += [replace(_piece(clip, clip.start_frame, point, op['id'], 'insert', ctx.timebase),
                                            clip_id=clip.clip_id), replace(right, start_frame=point + length)]
                    else:
                        shifted.append(replace(clip, start_frame=clip.start_frame + length) if clip.start_frame >= point else clip)
                overlays = shifted
        removed = set(op.get('remove_clip_ids', []))
        overlays = [clip for clip in overlays if clip.clip_id not in removed]
        layout = state.layout
        if 'graphics' in op and layout is not None:
            from .motion_graphics import place_in_layout
            layout, segments, overlays = place_in_layout(
                layout, segments, overlays, [_decode_clip(data) for data in op.get('clips', [])], assets,
                op['id'], ctx.timebase)
        else:
            for data in op.get('clips', []):
                overlays = overwrite_clip(overlays, _decode_clip(data), op['id'], ctx.timebase,
                                          separate_layers=op.get('separate_layers', False))
        validate_overlays(overlays, assets, ctx.timebase)
        return replace(state, media={**state.media, **{entry.id: entry for entry in entries}}, assets=assets,
                       segments=segments, overlays=overlays, layout=layout, log=state.log + [_st(op, 'applied')])
    except (ValueError, TypeError, KeyError) as exc:
        return replace(state, log=state.log + [_st(op, 'rejected', str(exc))])
