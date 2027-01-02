"""`graycut serve` — JSON-RPC 2.0 over stdio (PLAN Phase 4 / D8).

A THIN layer over the existing pipeline: it opens a project, dispatches align/
render/export to the same functions the CLI uses, streams the pipeline's stage
logs as progress notifications, and serializes the cut timeline. Zero editing or
business logic lives here — the engine stays the single source of truth.

Framing: newline-delimited JSON (one JSON-RPC message per line). Simpler than
LSP Content-Length headers and sufficient over a private stdio pipe — json.dumps
never emits a bare newline. Long ops (align, render) run on a worker thread so
`cancel` can be received mid-run; cancellation is cooperative at the pipeline's
stage boundaries (checked in the progress callback). Rational cut times go on the
wire as {num, den} frames at the timeline timebase (D12) — never float seconds.
"""
from __future__ import annotations

import hashlib
import json
import math
import pickle
import signal
import subprocess
import sys
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from copy import copy, deepcopy
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from . import asr, captions, credentials, graphics_jobs, graphics_scenes, graphics_state, ingest, pacing, rescue, review, sequences
from .asr import DEFAULT_ENGINE, LOCAL_ENGINE, TURBO, EngineFailure
from .autoscript import extra_line_notes
from .broll_media import Bin, MediaEntry, _validate_membership, change_bin, load_bin, register_media, source_problem, visible_media
from .broll_sections import (associate_source_words, intro_operation, parse_sections, script_words, section_runs, section_slots, sections_text,
                             whole_sequence_section)
from .broll_effects import effect_plan, has_enabled_effects
from .broll_inset import XML_INSET_WARNINGS, InsetError, analyze_source, inset_appearances, inset_sources, load_framings
from .broll_timeline import OVERLAY_KINDS, props
from .cancel import CancelToken, Cancelled
from .motion_graphics import load_facts
from .edits import (EditContext, EditHistory, HistoryError, ReplayState, check_script_corrections, extra_line_op,
                    load_history, only_resizes, replay_edits, replay_media, save_history, sequence_start_op, stamp_take, validate_group)
from .export_otio import write_otio
from .export_safety import validate_export_paths
from .export_srt import (SubtitleStyle, chapter_starts, srt_text, write_chapters, write_transcript_srt, write_transcript_txt,
                         write_words_srt, write_words_txt, section_starts)
from . import template
from .export_xmeml import TIMEBASE, sequence_size, write_xmeml
from .finishing import Finishing, graphics_modes, load_kit, manifest_path
from .ingest import validate_recording_ids
from .pipeline import (AUTOSCRIPT_MD, RETOLD_MD, AlignState, _text_sha, build_segments, derived_notes, derived_script_state,
                       retell_script, retold_notes, summarize, write_timeline, publish_derived_script, _provenance_path)
from .screen_text import save_screen_text, screen_text_hits, screen_text_state
from .script_norm import normalize_script, parse_vocabulary
from .sequences import COVERAGE, EDITS, FIRST_CUT, MAIN, QA_REPORT, REVIEWED, load_sequences, sequence_path
from .store import atomic_write, load_json
from .tall import CARD_MASK_WARNING, DEFAULT_SHORTS_LAYOUT, RESOLVE_CARD_WARNING, SHORTS_LAYOUTS, tall_facts
from .timeutil import rational, snap
from .tracks import narration_segments, narration_signature
from .transcript import cues, corrected_stream, estimated_cues, script_projection, write_edited_script, write_edited_transcript
from .trim import audit_post_edit
from .waveform import RATE, cached_peaks, peaks_for_asset, waveform_cache
from .words import WordStreamError, output_words, source_words

# JSON-RPC error codes (spec range + a couple app-specific)
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
NO_PROJECT = -32001
NO_TIMELINE = -32002
BUSY = -32003
CANCELLED = -32004
INVALID_EDIT = -32005
MISSING_API_KEY = -32006
# One code per hosted-engine condition: the app words each differently, and a
# single generic failure code would collapse them.
ENGINE_AUTH_REJECTED = -32007
ENGINE_UNREACHABLE = -32008
ENGINE_RATE_LIMITED = -32009
ENGINE_SERVICE_ERROR = -32010
ENGINE_REQUEST_REJECTED = -32011
WRONG_SEQUENCE = -32012

# The only place kind and wire code meet — no message is ever parsed.
ENGINE_FAILURE_CODES = {
    asr.MISSING_KEY: MISSING_API_KEY,
    asr.AUTH_REJECTED: ENGINE_AUTH_REJECTED,
    asr.UNREACHABLE: ENGINE_UNREACHABLE,
    asr.RATE_LIMITED: ENGINE_RATE_LIMITED,
    asr.SERVICE_ERROR: ENGINE_SERVICE_ERROR,
    asr.REQUEST_REJECTED: ENGINE_REQUEST_REJECTED,
}


def engine_failure_code(exc: EngineFailure) -> int:
    """The wire code for a transcription engine's failure. An engine that grows a
    condition nobody mapped yet reports as a service error rather than as an
    internal crash — still honest, still not a success."""
    return ENGINE_FAILURE_CODES.get(getattr(exc, "kind", ""), ENGINE_SERVICE_ERROR)


LEXICON_CHANGED = 'The Lexicon changed since this window opened. Open it again.'


def lexicon_hash(lexicon, vocabulary_text):
    stored = json.dumps({'lexicon': lexicon, 'vocabulary': vocabulary_text}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(stored.encode()).hexdigest()


GRAPHICS_REPLACED = 'Other projects that use this graphics folder must import it again before they export.'


def _published_files(folder) -> dict:
    if not isinstance(folder, str) or not Path(folder).is_absolute() or not Path(folder).is_dir():
        return {}
    return {entry.name: (stat.st_size, stat.st_mtime_ns) for entry in Path(folder).iterdir()
            if not entry.name.startswith('.') and entry.is_file() and (stat := entry.stat())}


def _folded(staged: Path) -> list:
    try:
        return json.loads((staged / '.timeline-manifest.json').read_text()).get('folded') or []
    except (OSError, ValueError, AttributeError):
        return []


class RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code, self.message = code, message


SUBTITLE_LIMITS = {"max_chars": (10, 200), "lines": (1, 2), "min_ms": (0, 10_000), "gap_frames": (0, 30)}


def _subtitle_style(raw) -> SubtitleStyle:
    if raw is None:
        return SubtitleStyle()
    if not isinstance(raw, dict) or any(key not in SUBTITLE_LIMITS or type(value) is not int
                                        or not SUBTITLE_LIMITS[key][0] <= value <= SUBTITLE_LIMITS[key][1]
                                        for key, value in raw.items()):
        raise RpcError(INVALID_PARAMS, "subtitles takes whole numbers: max_chars 10-200, lines 1-2, "
                                       "min_ms 0-10000, gap_frames 0-30")
    return SubtitleStyle(**raw)


def _hidden_assets(media_bin) -> frozenset:
    return frozenset(media_bin.entries[media_id].asset.id for media_id in media_bin.hidden)


def _video_clips(layout):
    return [clip for clip in (layout or {}).get('clips', ()) if clip['kind'] == 'video']


def _saved_shorts_layout(item):
    layout = item.get('shorts_layout')
    return layout if isinstance(layout, str) and layout in SHORTS_LAYOUTS else DEFAULT_SHORTS_LAYOUT


def _file_problem(asset):
    problem = source_problem(asset)
    return problem and ('missing' if problem[0] == 'missing' else 'changed')


def _effects_enabled(last):
    if getattr(last, 'layout', None) is not None:
        return any(e['enabled'] for c in last.layout['clips'] if c['kind'] == 'video' for e in c.get('effects', []))
    return has_enabled_effects(getattr(last, 'overlays', ()))


def serialize_timeline(segments, by_id, timebase: int = TIMEBASE, *, overlays=(), layout=None, media=(), size=None,
                       effects=True) -> dict:
    """The wire timeline: frame-snapped {num,den} cut times (D12) + the assets a
    shell needs to build an AVMutableComposition. Single-sourced with the spike."""
    from .render import audio_fades
    used = {s.asset_id for s in segments} | {clip.asset_id for clip in overlays}
    if layout is not None:
        used |= {clip['asset_id'] for clip in layout['clips']}
    out, cursor = [], 0
    for s, (fade_in, fade_out) in zip(segments, audio_fades(segments, timebase)):
        in_f, out_f = snap(s.source_in_s, s.source_out_s, timebase)
        dur = getattr(s, 'timeline_duration_frames', out_f-in_f)
        out.append({
            "seg_id": s.seg_id or str(s.span_id), "span_id": s.span_id, "asset_id": s.asset_id,
            "source_in": rational(s.source_in_s) if hasattr(s, 'timeline_duration_frames') else {"num": in_f, "den": timebase},
            "source_out": rational(s.source_out_s) if hasattr(s, 'timeline_duration_frames') else {"num": out_f, "den": timebase},
            "timeline_start": {"num": getattr(s, "timeline_start_frame", cursor), "den": timebase},
            "duration": {"num": dur, "den": timebase},
            "kind": s.kind,
            "audio_fade_in_frames": fade_in, "audio_fade_out_frames": fade_out,
            "confidence": round(s.confidence, 4),
            "markers": list(s.markers), "reasons": list(s.reasons),
            "boundary_source": s.boundary_source,
            "alternates": [{"asset_id": a, "spoken_lo": lo, "spoken_hi": hi,
                            "score": round(sc, 4)} for (a, lo, hi, sc) in s.alternates],
        })
        cursor += dur
    assets = {}
    for aid in used:
        a = by_id[aid]
        fn, _, fd = a.r_frame_rate.partition("/")
        assets[aid] = {"id": a.id, "path": a.path, "filename": a.filename,
                       "width": a.width, "height": a.height, "is_vfr": a.is_vfr,
                       "has_audio": a.has_audio, "duration_s": a.duration_s, "rotation": a.rotation,
                       "problem": _file_problem(a),
                       "fps": {"num": int(fn), "den": int(fd or 1)}}
    # explicit canonical geometry: the shell must never infer the render/preview
    # size from whichever assets happen to be in use (external-only timelines)
    w, h = sequence_size(by_id, media, size)
    result = {"timebase": timebase, "segments": out, "assets": assets,
              "sequence_format": {"width": w, "height": h, "fps": timebase}}
    if overlays:
        result['overlays'] = [{"clip_id": clip.clip_id, "asset_id": clip.asset_id,
                               "source_in": rational(clip.source_in_s),
                               "source_out": rational(clip.source_out_s),
                               "timeline_start": {"num": clip.start_frame, "den": timebase},
                               "duration": {"num": clip.duration_frames, "den": timebase},
                               "speed": clip.speed, "owner_section_id": clip.owner_section_id,
                               "run_id": clip.run_id, **props(clip), "effects": clip.effects, "kind": clip.kind,
                               "effect_plan": asdict(effect_plan(clip if effects else replace(clip, effects=[]),
                                                                  by_id[clip.asset_id], (w, h), timebase))}
                              for clip in overlays]
    if layout is not None:
        from .tracks import public_layout, keyframe_plan
        result['track_layout'] = public_layout(layout)
        from .export_tracks import _plan
        for raw, clip in zip(layout['clips'], result['track_layout']['clips']):
            if clip['kind'] == 'video':
                clip['effect_plan'] = asdict(_plan(raw, by_id[clip['asset_id']], (w, h), effects))
                if raw.get('keyframes'):
                    clip['keyframe_plan'] = keyframe_plan(raw, timebase)
    return result


REASONS = {"takes": "Add talking-head takes first", "script": "Add a script first",
           "screencasts": "Add a screencast first", "clips": "Add a clip first"}
SCRIPT_CHANGED = "The script changed since the cut was built. Open the project again, then write the brief."
NEEDS = {"cut": ("takes",), "fill_screencasts": ("takes", "screencasts"),
         "plan_coverage": ("script", "screencasts"), "motion_graphics_brief": ("script",),
         "import_motion_graphics": ("takes",), "export": ("takes",), "render": ("takes",)}


def talking_head_track_sources(op: dict) -> list:
    if op.get('kind') == 'group':
        return [s for inner in op['ops'] if isinstance(inner, dict) for s in talking_head_track_sources(inner)]
    if op.get('kind') != 'timeline_edit':
        return []
    action, targets, snapshot = op.get('action'), op.get('track_targets'), op.get('snapshot')
    if action == 'batch' and isinstance(op.get('steps'), list):
        return [source for step in op['steps'] if isinstance(step, dict)
                and isinstance(step.get('action'), str) and step['action'] != 'batch'
                for source in talking_head_track_sources({**step, 'kind': 'timeline_edit'})]
    if action in {'place', 'move'}:
        landings = [(op.get('asset_id') or op.get('clip_id'), op.get('track_id'))]
    elif action in {'move_clips', 'clone_clips'} and isinstance(targets, dict):
        landings = list(targets.items())
    elif action == 'paste_clips' and isinstance(snapshot, dict) and isinstance(snapshot.get('clips'), list):
        landings = [(c.get('asset_id'), c.get('track_id')) for c in snapshot['clips'] if isinstance(c, dict)]
    else:
        landings = []
    return [source for source, track_id in landings if track_id in ('v1', 'a1')]


def capabilities(has_takes: bool, has_script: bool, has_screencasts: bool) -> dict[str, str | None]:
    have = {"takes": has_takes, "script": has_script, "screencasts": has_screencasts}
    return {action: next((REASONS[need] for need in needs if not have[need]), None)
            for action, needs in NEEDS.items()}


def saved_segments(project) -> list | None:
    try:
        return json.loads((Path(project) / 'timeline.json').read_bytes())['segments']
    except (OSError, ValueError, TypeError, KeyError):
        return None


def saved_cut_is_empty(project) -> bool:
    return saved_segments(project) == []


LOST_SCRIPT_WARNING = ("The first cut of this project used a script, but the project now opens without it. "
                       "Clips placed on that cut can sit on the wrong words. Adding a script here will not fix that: "
                       'see "A project that lost its script" in the README.')


def first_cut_had_script(project) -> bool:
    try:
        return json.loads(sequence_path(project, MAIN, FIRST_CUT).read_bytes())['script_sha256'] is not None
    except (OSError, ValueError, TypeError, KeyError):
        return False


def saved_script(project) -> str | None:
    try:
        saved = Path(project) / json.loads((Path(project) / 'project.json').read_bytes())['script']
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return str(saved) if saved.is_file() and saved.resolve().is_relative_to(Path(project).resolve()) else None


def export_refusals(last, *, native_only=False, tall=False) -> dict[str, str]:
    refusals = {} if getattr(last, 'layout', None) is None else {
        kind: f'{name} does not support this track arrangement or audio mix. Use Premiere XML.'
        for kind, name in (('otio', 'OTIO export'), ('mp4', 'MP4 rendering'))}
    if native_only:
        refusals.setdefault('mp4', "This sequence exports MP4 through the app's own renderer.")
    if tall:
        refusals['otio'] = 'OTIO cannot show the stacked layout of a tall sequence. Use Premiere XML.'
    return refusals


def adds_effect(op) -> bool:
    if not isinstance(op, dict):
        return False
    kind, action = op.get('kind'), op.get('action')
    if kind == 'group':
        return isinstance(op.get('ops'), list) and any(adds_effect(inner) for inner in op['ops'])
    if kind == 'timeline_edit' and action == 'batch':
        return isinstance(op.get('steps'), list) and any(
            adds_effect({**step, 'kind': 'timeline_edit'}) for step in op['steps'] if isinstance(step, dict))
    if kind != 'timeline_edit':
        action = None
    return (kind == 'overlay_effect_set' or action == 'clip_effect_set'
            or (kind == 'overlay_effect' or action == 'clip_effect') and op.get('enabled') is True)


def engine_readiness(engine: str, model: str = TURBO) -> dict:
    """Readiness for `engine`, answered without network or credit — the Whisper
    model cache for local, key presence for hosted. Raises UnknownEngineError."""
    asr.get_engine(engine)                 # UnknownEngineError names the bad id
    out = {"selected": engine, "available": asr.engine_names(),
           "requiresModel": engine == LOCAL_ENGINE,
           "requiresApiKey": engine != LOCAL_ENGINE,
           "model": None, "ready": True, "missing": [], "message": ""}
    if engine == LOCAL_ENGINE:
        out["model"] = asr.model_status(model)
        if not out["model"]["present"]:
            out.update(ready=False, missing=["model"],
                       message=f"the Whisper model {out['model']['repo']} is not in the "
                               "local cache — download it before transcribing")
    elif not credentials.has_api_key(engine):
        # the same wording the transcription path fails with, so a client shows
        # one message for "not configured" and "refused mid-run"
        out.update(ready=False, missing=["apiKey"],
                   message=str(credentials.MissingAPIKey(engine)))
    return out


NO_TALL_EFFECTS = 'Zooms and highlights are not used in tall sequences.'
GRAPHICS_BEHIND = ('The graphics on disk are newer than this point of the timeline. '
                   'Redo, edit, or align the graphics again first.')
MAX_SHORT_BUILDS = 3
BUILDING_SHORTS = "Shorts are being built. Wait for the build to finish, or press Stop in the Find shorts window."
BUILDING_SHORT = "“{}” is still being built. It opens when its build finishes."
NOT_A_BUILT_SHORT = "Build fills only a short made by Build."


@dataclass(frozen=True)
class BriefInputs:
    project: Path
    script: bytes
    plan: dict | None
    words: list | None
    stale: bool


class _Silent:
    def write(self, line):
        pass

    def flush(self):
        pass


class _ShortBuildCancel(CancelToken):
    def __init__(self, publish_lock):
        super().__init__()
        self._publish_lock = publish_lock

    def commit(self, action):
        with self._publish_lock:
            return super().commit(action)


def _log_fields(op):
    kept = {key: op[key] for key in ('run_id', 'section_ids', 'results', 'failed', 'elapsed_s', 'keep_run_id', 'report')
            if key in op}
    if isinstance(fill := op.get('fill'), dict):
        kept['fill'] = {key: fill[key] for key in ('section_ids', 'results', 'failed') if key in fill}
    return kept


class Server:
    _checkpoint_kinds = {'adjust', 'restore_pause', 'split', 'merge', 'delete', 'drop_span', 'mark',
                         'timeline_edit', 'group', 'broll_replace', 'screencast_update', 'media_add', 'media_remove', 'intro_place',
                         'snapshot', 'correct', 'unkeep', 'sequence_start', 'put_back', 'resize', *OVERLAY_KINDS}

    def __init__(self, out, model: str = TURBO, engine: str = DEFAULT_ENGINE):
        self._out = out                       # the real stdout; the protocol wire
        self._wlock = threading.Lock()        # serialize writes across threads
        self._cancel = CancelToken()          # flag + in-flight ffmpeg, so cancel kills promptly
        self._worker: threading.Thread | None = None
        self._busy = False
        self._waveform_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="waveform")
        self._waveform_lock = threading.RLock()
        self._waveforms = {}
        self._audio_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="audio")
        self._audio_jobs = set()
        self._session = None                  # set by project.open
        self._last = None                     # last align result (SimpleNamespace)
        self._points = {}
        self._reads_inside = {}
        self._caption_cache = None
        self._match_cache = None
        self._model = model
        # Server-wide, not per-session: the app re-sends initialize on a switch.
        self._engine = engine
        self._state_lock = threading.RLock()
        self._timeline_job = None
        self._generation = 0
        self._job = None
        self._chat = None
        self._chat_worker = None
        self._running = True
        self._ai_checked = {}
        self._media_progress = {}
        self._features = set()
        self._focusee_folder = None
        self._graphics_state = graphics_state.Refresher(self)
        self._preview = None
        self._migration = None
        self._setup = None
        self._builds = {}
        # method name -> (handler, is_async); handlers take a params dict
        self._methods = {
            "initialize": (self.m_initialize, False),
            "project.open": (self.m_project_open, False),
            "history.recovery": (self.m_history_recovery, False),
            "sequences.list": (self.m_sequences_list, False),
            "sequences.sizes": (self.m_sequences_sizes, False),
            "sequences.open": (self.m_sequences_open, False),
            "sequences.create": (self.m_sequences_create, False),
            "sequences.duplicate": (self.m_sequences_duplicate, False),
            "sequences.rename": (self.m_sequences_rename, False),
            "sequences.update": (self.m_sequences_update, False),
            "sequences.delete": (self.m_sequences_delete, False),
            "history.recover": (self.m_history_recover, False),
            "align": (lambda p: self._align(), True),
            "ai.prepare": (self._prepare_ai, True),
            "ai.run": (self._run_ai, True),
            "ai.runs": (self.m_ai_runs, False),
            "ai.details": (self.m_ai_details, True),
            "feedback.list": (self.m_feedback_list, False),
            "ai.constraints": (self.m_ai_constraints, False),
            "feedback.save": (self.m_feedback_save, False),
            "feedback.dismiss": (self.m_feedback_dismiss, False),
            "ai.providers": (self.m_ai_providers, True),
            "ai.models": (self.m_ai_models, True),
            "ai.check": (self.m_ai_check, True),
            "context.list": (self.m_context_list, False),
            "context.folder": (self.m_context_folder, False),
            "context.add": (self.m_context_add, False),
            "context.remove": (self.m_context_remove, False),
            "render": (self._render, True),
            "render.preflight": (self.m_render_preflight, True),
            "qa.run": (self._qa, True),
            "model.download": (self._model_download, True),
            "cancel": (self.m_cancel, False),
            "media.list": (self.m_media_list, False),
            "media.add": (self.m_media_add, False),
            "motion_graphics.import": (self.m_motion_graphics_import, True),
            "motion_graphics.recover": (self.m_motion_graphics_recover, False),
            "graphics.placed": (self.m_graphics_placed, False),
            "graphics.state": (self.m_graphics_state, False),
            "graphics.preview.start": (self.m_graphics_preview_start, False),
            "graphics.preview.stop": (self.m_graphics_preview_stop, False),
            "graphics.migrate": (self.m_graphics_migrate, False),
            "graphics.setup": (self.m_graphics_setup, False),
            "graphics.look": (self.m_graphics_look, False),
            "graphics.jobs": (self.m_graphics_jobs, False),
            "graphics.job.stop": (self.m_graphics_job_stop, False),
            "graphics.job.undo": (self.m_graphics_job_undo, False),
            "graphics.job.choose": (self.m_graphics_job_choose, False),
            "graphics.discard_unfinished": (self.m_graphics_discard_unfinished, False),
            "media.hide": (self.m_media_hide, False),
            "media.prepare": (self._prepare_media, True),
            "media.enable": (self.m_media_enable, False),
            "broll.sections": (self.m_broll_sections, False),
            "motion_graphics.brief": (self.m_motion_graphics_brief, False),
            "motion_graphics.refit_done": (self.m_motion_graphics_refit_done, False),
            "broll.settings.get": (self.m_broll_settings_get, False),
            "broll.settings.save": (self.m_broll_settings_save, False),
            "broll.run": (self._run_broll, True),
            "camera.run": (self._run_camera, True),
            "broll.keep": (self._keep_broll, True),
            "broll.new_files": (self.m_broll_new_files, False),
            "broll.stale": (self.m_broll_stale, False),
            "broll.emphasize": (self._emphasize_broll, True),
            "plan.coverage": (self._plan_coverage, True),
            "shorts.find": (self._find_shorts, True),
            "shorts.ideas": (self.m_shorts_ideas, False),
            "shorts.create": (self.m_shorts_create, False),
            "shorts.fill": (None, False),
            "shorts.fill.cancel": (self.m_shorts_fill_cancel, False),
            "footage.estimate": (self.m_footage_estimate, False),
            "footage.read": (self.m_footage_read, False),
            "footage.map": (self._map_footage, True),
            "inset.sources": (self.m_inset_sources, False),
            "inset.analyze": (self.m_inset_analyze, False),
            "screen_text.sources": (self.m_screen_text_sources, False),
            "screen_text.save": (self.m_screen_text_save, False),
            "timeline.get": (self.m_timeline_get, False),
            "audio.prepare": (self.m_audio_prepare, False),
            "script.get": (self.m_script_get, False),
            "script.replace": (self.m_script_replace, False),
            "words.get": (self.m_words_get, False),
            "transcript.get": (self.m_transcript_get, False),
            "transcript.correct": (self.m_transcript_correct, False),
            "waveform.get": (self.m_waveform_get, False),
            "diagnostics.get": (self.m_diagnostics_get, False),
            "edits.apply": (self.m_edits_apply, False),
            "clipboard.copy": (self.m_clipboard_copy, False),
            "edits.undo": (lambda p: self._move_history(-1, p.get('expected_revision')), False),
            "edits.undo_steps": (self.m_edits_undo_steps, False),
            "edits.redo": (lambda p: self._move_history(1, p.get("expected_revision")), False),
            "edits.list": (self.m_edits_list, False),
            "chat.list": (self.m_chat_list, False),
            "chat.send": (self.m_chat_send, False),
            "chat.picture": (self.m_chat_picture, False),
            "chat.cancel": (self.m_chat_cancel, False),
            "chat.clear": (self.m_chat_clear, False),
            "chat.compact": (self.m_chat_compact, False),
            "chat.reply": (self.m_chat_reply, False),
            "chat.job": (self.m_chat_job, False),
            "reference.capture": (self.m_reference_capture, False),
            "reference.resolve": (self.m_reference_resolve, False),
            "review.get": (self.m_review_get, False),
            "review.mark": (self.m_review_mark, False),
            "cut.report": (self.m_cut_report, False),
            "lexicon.get": (self.m_lexicon_get, False),
            "lexicon.save": (self.m_lexicon_save, False),
            "export": (self.m_export, True),
            "shutdown": (self.m_shutdown, False),
        }

    # reads stay allowed while a worker runs (_last swaps are single reference
    # assignments); cancel/shutdown must always get through. initialize counts as
    # a mutator: it can swap the engine and key a running transcription reads.
    _MUTATORS = frozenset({"initialize", "project.open", "edits.apply", "media.add", "media.hide", "media.enable",
                           "motion_graphics.recover", "motion_graphics.brief", "motion_graphics.refit_done",
                           "history.recover", "broll.settings.save", "script.replace",
                           "edits.undo", "edits.undo_steps", "edits.redo",
                           "context.add", "context.remove", "transcript.correct",
                           "lexicon.save", "export", "inset.analyze", "graphics.migrate", "graphics.job.undo",
                           "graphics.discard_unfinished", "sequences.open", "sequences.create", "sequences.duplicate", "sequences.delete"})

    _SEQUENCE_BOUND = frozenset({
        "align", "ai.prepare", "ai.run", "ai.runs", "ai.constraints", "feedback.list", "feedback.save",
        "feedback.dismiss", "render", "render.preflight", "qa.run", "export", "audio.prepare", "media.list",
        "media.add", "media.hide", "motion_graphics.import", "graphics.placed", "broll.run", "broll.keep",
        "broll.emphasize", "broll.sections", "broll.new_files", "broll.stale", "plan.coverage",
        "motion_graphics.brief", "motion_graphics.refit_done", "inset.sources", "inset.analyze", "timeline.get", "script.get", "script.replace",
        "screen_text.sources", "screen_text.save",
        "words.get", "transcript.get", "transcript.correct", "waveform.get", "diagnostics.get", "edits.apply",
        "clipboard.copy", "edits.undo", "edits.undo_steps", "edits.redo", "edits.list", "chat.send", "chat.reply",
        "chat.job", "chat.compact", "reference.capture", "reference.resolve", "review.get", "review.mark", "cut.report",
        "shorts.find", "shorts.ideas", "camera.run"})

    _REFUSED_WHILE_BUILDING = frozenset({"initialize", "project.open", "history.recover", "chat.send", "chat.reply", "chat.compact"})

    _CHAT_SAFE_JOBS = frozenset({"ai.details", "ai.providers", "ai.models", "ai.check", "render", "render.preflight", "qa.run",
                                 "model.download", "media.prepare", "export", "footage.map"})
    _SHORT_BUILD_SAFE_JOBS = _CHAT_SAFE_JOBS - {"ai.check", "footage.map"}
    _SEQUENCE_SAFE_JOBS = frozenset({"media.prepare"})
    _EDITS_BESIDE_SAFE_JOBS = frozenset({"edits.apply", "edits.undo", "edits.undo_steps", "edits.redo",
                                         "transcript.correct", "broll.settings.save"})
    _TIMELINE_JOBS = {"align": "Build cut", "ai.prepare": "the AI edit", "ai.run": "the AI edit",
                      "motion_graphics.import": "the graphics import", "broll.run": "Plan Coverage",
                      "broll.keep": "Keep and add", "plan.coverage": "Plan Coverage", "broll.emphasize": "Zooms and highlights",
                      "shorts.find": "Find shorts", "camera.run": "the camera"}

    # ---- wire I/O ----
    def _write(self, obj: dict) -> None:
        # Redact the whole wire: a caller can echo a key back at us.
        line = credentials.redact(json.dumps(obj))
        with self._wlock:
            self._out.write(line + "\n")
            self._out.flush()

    def _respond(self, rid, result=None, error=None) -> None:
        if rid is None and error is None:
            return                            # nothing to answer a notification with
        msg = {"jsonrpc": "2.0", "id": rid}
        msg["error" if error else "result"] = error if error else result
        self._write(msg)

    def _notify(self, method: str, params: dict) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def _progress(self, message: str) -> None:
        self._cancel.check()
        self._notify("progress", {"message": str(message)})

    # ---- async op runner (align, render) ----
    def _job_name(self, method, params):
        if method == "broll.run" and isinstance(params, dict) and params.get("redo") is not None:
            return "Redo section"
        return self._TIMELINE_JOBS.get(method, "the running job")

    def _start_async(self, rid, fn, method=None, params=None) -> None:
        with self._state_lock:
            refusal = ("an operation is already running" if self._busy
                       else BUILDING_SHORTS if self._builds and method not in self._SHORT_BUILD_SAFE_JOBS
                       else None)
            if refusal:
                self._respond(rid, error={"code": BUSY, "message": refusal})
                return
            self._cancel.reset()
            self._busy = True
            self._job = method
            self._timeline_job = (None if method in self._CHAT_SAFE_JOBS
                                  else self._job_name(method, params))
        self._worker = threading.Thread(target=self._run_async, args=(rid, fn), daemon=True)
        self._worker.start()

    def _run_async(self, rid, fn) -> None:
        result = error = None
        try:
            result = fn()
        except Cancelled:
            error = {"code": CANCELLED, "message": "cancelled"}
        except credentials.MissingAPIKey as e:
            error = {"code": MISSING_API_KEY, "message": str(e)}
        except EngineFailure as e:
            # Never report the user's own stop button as a service outage.
            error = ({"code": CANCELLED, "message": "cancelled"} if self._cancel.cancelled()
                     else {"code": engine_failure_code(e), "message": str(e)})
        except HistoryError as e:
            error = {"code": INVALID_EDIT, "message": str(e)}
        except RpcError as e:
            error = {"code": e.code, "message": e.message}
        except Exception as e:                # noqa: BLE001 — report, don't crash the loop
            traceback.print_exc()
            error = {"code": INTERNAL_ERROR, "message": f"{type(e).__name__}: {e}"}
        finally:
            self._timeline_job = None
            self._busy = False                # even on BaseException: a stuck flag bricks the server
        self._respond(rid, result=result, error=error)

    # ---- method handlers ----
    def _publish(self):
        return self._state_lock

    def _need_session(self):
        if self._session is None:
            raise RpcError(NO_PROJECT, "no project open — call project.open first")
        return self._session

    def _template(self):
        return getattr(self._session, 'template', template.TUTORIAL)

    def _has(self, kind):
        return kind in self._template()['files']

    def _sequence(self):
        return getattr(self._session, 'sequence', MAIN)

    def _sequence_path(self, name):
        return sequence_path(self._session.project, self._sequence(), name)

    def _sequence_name(self, sequence_id):
        try:
            return sequences.entry(self._session.project, sequence_id)['name']
        except (ValueError, OSError, TypeError):
            return sequence_id

    def _stored_size(self):
        history = getattr(self._session, 'history', None)
        return history and sequences.stored_size(self._session.project, self._sequence(), history.active)

    def _start_size(self, history):
        return sequences.start_size(self._session.project, self._sequence(), history.active)

    def _size(self, last):
        return sequence_size(last.assets, self._size_media(last), self._stored_size())

    def _size_settled(self, last):
        return bool(self._stored_size() or (self._has_takes() and self._session.history.active if self._has('talking_head')
                                            else _video_clips(last.layout)))

    def _keeps_size(self, last, size):
        return size == self._size(last) and bool(self._size_settled(last) or sequences.size_problem(*size, self._has('talking_head')))

    def _main_size(self, last):
        if self._sequence() == MAIN:
            return self._size(last)
        try:
            stored = sequences.stored_size(self._session.project, MAIN)
        except HistoryError:
            stored = None
        return sequence_size(last.assets, self._size_media(last), stored)

    def _size_to_keep(self, ctx, state, history, had_clips):
        if self._sequence() != MAIN or ctx.frame_size or state.resized or not history.active:
            return None
        if self._has('talking_head'):
            takes = {key: asset for key, asset in state.assets.items() if not asset.is_external and asset.width > 0}
            return (sequence_size(takes), history.active[0]['id']) if takes else None
        videos = _video_clips(state.layout)
        if not videos:
            return None
        if had_clips:
            return sequence_size(state.assets, self._size_media(state)), history.active[0]['id']
        lanes = [track['id'] for track in state.layout['tracks']]
        first = min(videos, key=lambda clip: (lanes.index(clip['track_id']), clip['start_frame']))
        size = sequence_size({first['asset_id']: state.assets[first['asset_id']]})
        return sequences.within_limits(*size), history.active[-1]['id']

    def _adopt_size(self, base, ctx, state, history, had_clips):
        kept = self._size_to_keep(ctx, state, history, had_clips)
        if kept is None:
            return None, state
        ctx.frame_size = kept[0]
        again = self._replay_history(history, SimpleNamespace(base=base, ctx=ctx))
        if again.log == state.log and (not had_clips or again.layout == state.layout):
            return kept, again
        ctx.frame_size = None
        return None, state

    def _is_tall(self):
        return (self._session is not None and self._sequence() != MAIN and self._has('talking_head')
                and self._stored_size() == sequences.TALL)

    def _shorts_layout(self):
        if not self._is_tall():
            return None
        return _saved_shorts_layout(sequences.entry(self._session.project, self._sequence()))

    def _native_only(self):
        if self._session is None:
            return False
        return self._sequence() != MAIN or sequences.entry(self._session.project, MAIN)['captions']['on']

    def _export_refusals(self, last):
        return export_refusals(last, native_only=self._native_only(), tall=self._is_tall())

    def _refuse_effects_if_tall(self):
        if self._is_tall():
            raise RpcError(INVALID_EDIT, NO_TALL_EFFECTS)

    def _export_name(self):
        return None if self._sequence() == MAIN else self._sequence_name(self._sequence())

    def _first_only(self, thing):
        if self._sequence() != MAIN:
            raise RpcError(INVALID_EDIT, f"{thing} works only in the first sequence.")

    def _job_running(self, allowed_jobs=()):
        if self._busy and self._job not in allowed_jobs:
            return self._job_name(self._job, None)
        if self._chat_worker is not None and self._chat_worker.is_alive():
            return "a chat answer"
        return None

    def _refused_now(self, method):
        return self._busy and method in self._MUTATORS and not (
            self._job in self._SEQUENCE_SAFE_JOBS
            and (method.startswith("sequences.") or method in self._EDITS_BESIDE_SAFE_JOBS))

    def _refuse_while_job(self, allowed_jobs=()):
        job = self._job_running(allowed_jobs)
        if job:
            raise RpcError(BUSY, f"{job[0].upper()}{job[1:]} is running. Wait for it to finish.")
        if graphics := graphics_jobs.live():
            raise RpcError(BUSY, graphics)

    def _sequence_list(self):
        session, last = self._need_session(), self._last
        size = self._main_size(last) if last is not None else (None, None)
        listed = []
        for item in sequences.load_sequences(session.project):
            width, height = size if item["id"] == MAIN else self._listed_size(item)
            entry = {"id": item["id"], "name": item["name"], "width": width, "height": height, "captions": item["captions"]}
            if self._has("talking_head") and (item.get("width"), item.get("height")) == sequences.TALL:
                entry["shorts_layout"] = _saved_shorts_layout(item)
            listed.append(entry)
        return listed

    def _listed_size(self, item):
        if item["id"] == self._sequence():
            return self._stored_size()
        try:
            return sequences.stored_size(self._session.project, item["id"])
        except HistoryError:
            return item["width"], item["height"]

    def m_sequences_sizes(self, p):
        tutorial = p.get("talking_head", self._has("talking_head"))
        problem = sequences.size_problem(p.get("width"), p.get("height"), tutorial) if {"width", "height"} & p.keys() else None
        return {"sizes": [{"name": name, "width": width, "height": height} for name, width, height in sequences.SIZES
                          if not sequences.size_problem(width, height, tutorial)], "problem": problem}

    def m_sequences_list(self, p):
        return {"sequences": self._sequence_list(), "open": self._sequence(),
                "caption_looks": [{"id": look["id"], "name": look["name"]} for look in captions.LOOKS],
                "default_look": captions.DEFAULT_LOOK}

    def _sequence_entry(self, p):
        session = self._need_session()
        try:
            return sequences.entry(session.project, p.get("id"))
        except ValueError as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc

    def _new_build_edit(self):
        session = self._need_session()
        session.bin = change_bin(session.project, lambda media_bin: media_bin)

    def _add_sequence(self, op, name, size, captions, sequence_id=None, *, shorts_layout=None, next_id=1):
        session = self._need_session()
        name = self._sequence_name_param(name)
        self._new_build_edit()
        item = {"id": sequence_id or sequences.new_id(), "name": name, "width": int(size[0]), "height": int(size[1]),
                "captions": dict(captions)}
        if shorts_layout is not None:
            item["shorts_layout"] = shorts_layout
        save_history(session.project, EditHistory(next_id=next_id, source_generation=op["source_generation"]).append(op), 0, item["id"])
        sequences.save_sequences(session.project, [*sequences.load_sequences(session.project), item])
        return {"sequence": item, "sequences": self._sequence_list()}

    @staticmethod
    def _sequence_name_param(name):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
            raise RpcError(INVALID_PARAMS, "A sequence name needs 1 to 100 characters")
        return name.strip()

    def m_sequences_create(self, p):
        shape, size = p.get("shape"), (p.get("width"), p.get("height"))
        if shape not in ("wide", "tall", None):
            raise RpcError(INVALID_PARAMS, "shape must be wide or tall")
        if shape is None and size != sequences.TALL and (problem := sequences.size_problem(*size, self._has("talking_head"))):
            raise RpcError(INVALID_PARAMS, problem)
        self._sequence_name_param(p.get("name"))
        self._refuse_while_job(self._SEQUENCE_SAFE_JOBS)
        last, session = self._need_last(), self._need_session()
        if shape == "tall":
            size = sequences.TALL
        elif shape == "wide":
            w, h = self._main_size(last)
            size = (w, h) if w * 9 == h * 16 else (1920, 1080)
        op = sequence_start_op(ReplayState([], [], {}), last.ctx, last.assets, last.st.script_sha,
                               session.history.source_generation, keep_tracks=False)
        return self._add_sequence(op, p["name"], size, {"on": False, "style": "default"})

    def _refuse_building(self, sequence_id):
        if isinstance(sequence_id, str) and sequence_id in self._builds:
            raise RpcError(BUSY, BUILDING_SHORT.format(self._sequence_name(sequence_id)))

    def m_sequences_duplicate(self, p):
        session = self._need_session()
        self._refuse_building(p.get("id"))
        if p.get("id") != self._sequence():
            raise RpcError(INVALID_EDIT, "Open the sequence to duplicate it.")
        self._refuse_while_job(self._SEQUENCE_SAFE_JOBS)
        last, item = self._need_last(), self._sequence_entry(p)
        state = replay_edits(last.base, session.history.active, replace(last.ctx, graphics=None))
        op = sequence_start_op(state, last.ctx, state.assets, last.st.script_sha,
                               session.history.source_generation, keep_tracks=True)
        size = self._size(last)
        next_id = max(session.history.next_id, *(load_history(session.project, entry["id"]).next_id
                                                 for entry in sequences.load_sequences(session.project)))
        return self._add_sequence(op, f"{item['name'][:95]} copy", size, item["captions"],
                                  shorts_layout=self._shorts_layout(), next_id=next_id)

    def _change_entry(self, p, **fields):
        session, item = self._need_session(), self._sequence_entry(p)
        items = [{**entry, **fields} if entry["id"] == item["id"] else entry
                 for entry in sequences.load_sequences(session.project)]
        try:
            sequences.save_sequences(session.project, items)
        except ValueError as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc
        return {"sequences": self._sequence_list()}

    def m_sequences_rename(self, p):
        name = self._sequence_name_param(p.get("name"))
        self._sequence_entry(p)
        self._new_build_edit()
        return self._change_entry(p, name=name)

    def m_sequences_update(self, p):
        self._sequence_entry(p)
        fields = {"name": self._sequence_name_param(p["name"])} if "name" in p else {}
        setting = p.get("captions")
        if "captions" in p:
            if not isinstance(setting, dict) or set(setting) != {"on", "style"}:
                raise RpcError(INVALID_PARAMS, "captions must have on and style.")
            if setting["style"] not in captions.STYLES:
                raise RpcError(INVALID_PARAMS, f"Unknown caption look “{setting['style']}”. Choose punch, boxed or clean.")
            if type(setting["on"]) is not bool:
                raise RpcError(INVALID_PARAMS, "captions.on must be true or false.")
            fields["captions"] = setting
        resized = self._resize_open(p) if {"width", "height"} & p.keys() else {}
        self._new_build_edit()
        reply = {**resized, **self._change_entry(p, **fields)}
        if p["id"] == self._sequence() and self._last is not None:
            reply["timeline"] = self.m_timeline_get({})
        return reply

    def _resize_open(self, p):
        size = p.get("width"), p.get("height")
        if p["id"] != self._sequence():
            if any(row["id"] == p["id"] and (row["width"], row["height"]) == size for row in self._sequence_list()):
                return {}
            raise RpcError(INVALID_EDIT, "Open the sequence to change its size.")
        if self._keeps_size(self._need_last(), size):
            return self._edit_result()
        self._refuse_while_job(self._SEQUENCE_SAFE_JOBS)
        return self.m_edits_apply({"kind": "resize", **{key: p[key] for key in ("width", "height", "expected_revision") if key in p}})

    def _resize_op(self, last, size):
        from .tracks import scale_positions, validate_layout
        if self._is_tall():
            raise RpcError(INVALID_EDIT, "Only the name can change in a tall tutorial sequence.")
        if problem := sequences.size_problem(*size, self._has("talking_head")):
            raise RpcError(INVALID_PARAMS, problem)
        old, layout = self._size(last), self._track_layout(last)
        clips = [clip for clip in layout["clips"] if clip["kind"] == "video"]
        for clip in scale_positions(sorted(clips, key=lambda clip: clip["start_frame"]), old, size):
            try:
                validate_layout({**layout, "clips": [clip]}, last.assets, TIMEBASE, last.media.values(), size)
            except ValueError as exc:
                seconds = clip["start_frame"] // TIMEBASE
                raise RpcError(INVALID_EDIT, f"“{last.assets[clip['asset_id']].filename}” at {seconds // 60}:{seconds % 60:02d} "
                                             "is scaled too much for this size. Make it smaller first.") from exc
        return {"kind": "resize", "from": list(old), "width": size[0], "height": size[1]}

    def m_sequences_delete(self, p):
        session = self._need_session()
        if p.get("id") == MAIN:
            raise RpcError(INVALID_EDIT, "The first sequence cannot be deleted.")
        self._refuse_building(p.get("id"))
        if p.get("id") == self._sequence():
            raise RpcError(INVALID_EDIT, "Switch to another sequence before deleting this one.")
        self._sequence_entry(p)
        self._refuse_while_job(self._SEQUENCE_SAFE_JOBS)
        sequences.save_sequences(session.project, [item for item in sequences.load_sequences(session.project)
                                                   if item["id"] != p["id"]])
        self._points.pop(p["id"], None)
        warnings = []
        try:
            sequences.move_to_trash(sequences.sequence_folder(session.project, p["id"]))
        except (OSError, subprocess.CalledProcessError) as exc:
            warnings.append(f"The sequence was removed from the list, but its folder could not be moved to the Trash: {exc}")
        return {"sequences": self._sequence_list(), "warnings": warnings}

    def m_sequences_open(self, p):
        session = self._need_session()
        self._sequence_entry(p)
        self._refuse_building(p["id"])
        t0 = time.perf_counter()
        if p["id"] == self._sequence() and self._last is not None:
            return self._opened_reply(t0)
        self._refuse_while_job(self._SEQUENCE_SAFE_JOBS)
        if self._source is None:
            raise RpcError(NO_TIMELINE, "Open the project first.")
        history = load_history(session.project, p["id"])
        self._cancel_waveforms()
        self._close_graphics()
        if not self._busy:
            self._cancel.reset()
        old = session.sequence, session.history, self._last
        session.sequence, session.history = p["id"], history
        try:
            self._open_sequence(self._source, t0)
        except BaseException:
            session.sequence, session.history, self._last = old
            raise
        return self._opened_reply(t0)

    def _opened_reply(self, t0):
        return {"summary": self._last.summary, "warnings": self._last.warnings, "sequence": self._sequence(),
                "seconds": time.perf_counter() - t0}

    def _need_last(self):
        if self._last is None:
            raise RpcError(NO_TIMELINE, "no timeline — run align first")
        return self._last

    def _has_takes(self):
        return bool(getattr(self._session, 'inputs', True))

    def _need_takes(self):
        last = self._need_last()
        if not (last.segments and self._has_takes()):
            raise RpcError(INVALID_PARAMS, REASONS["takes"])
        return last

    def _take_api_keys(self, p) -> dict:
        """Consume `params.apiKeys` into the in-memory store, popping entries so
        no frame still holds them; returns presence only, never the keys."""
        keys = p.get("apiKeys")
        if keys is None:
            keys = {}
        if not isinstance(keys, dict):
            p.pop("apiKeys", None)
            raise RpcError(INVALID_PARAMS, "apiKeys must be an object of engine id -> key")
        engines = sorted({str(k) for k in keys} | set(credentials.ENV_VARS))
        try:
            for engine in list(keys):
                value = keys.pop(engine)
                if value is None:
                    value = ""
                if not isinstance(value, str):
                    raise RpcError(INVALID_PARAMS,
                                   f"apiKeys[{str(engine)!r}] must be a string")
                credentials.set_api_key(str(engine), value)
        finally:
            keys.clear()
            p.pop("apiKeys", None)
        return {e: credentials.has_api_key(e) for e in engines}

    def _select_engine(self, name) -> None:
        """Adopt a client-chosen transcription engine, or refuse by name."""
        name = str(name)
        try:
            asr.get_engine(name)
        except asr.UnknownEngineError as e:
            raise RpcError(INVALID_PARAMS, str(e))
        self._engine = name

    def m_initialize(self, p):
        api_keys = self._take_api_keys(p)
        features = p.get("features")
        self._features = {name for name in features if isinstance(name, str)} if isinstance(features, list) else set()
        if p.get("engine") is not None:
            self._select_engine(p["engine"])
        try:
            from importlib.metadata import version
            v = version("graycut")
        except Exception:                     # noqa: BLE001 — running from source tree
            v = "0.1.0"
        import shutil

        engine = engine_readiness(self._engine, self._model)
        return {"serverInfo": {"name": "graycut", "version": v},
                "capabilities": {"methods": sorted(self._methods),
                                 "engines": engine["available"]},
                "engine": engine,
                "model": engine["model"],
                "apiKeys": api_keys,
                "tools": {name: shutil.which(name) for name in ("ffmpeg", "ffprobe", "brew")}}

    def m_project_open(self, p):
        script, inputs = p.get("script") or None, p.get("inputs")
        project = p.get("project")
        if not (project and isinstance(inputs, list)):
            raise RpcError(INVALID_PARAMS, "project and inputs are required")
        sequence = p.get("sequence", MAIN)
        try:
            known = [item['id'] for item in load_sequences(project)]
        except (ValueError, OSError) as exc:
            raise HistoryError(str(exc)) from exc
        if sequence not in known:
            raise RpcError(INVALID_PARAMS, f"No sequence {sequence} in this project")
        if 'expected_revision' in p and sequence != MAIN:
            raise RpcError(INVALID_EDIT, "Build cut works only in the first sequence.")
        history = load_history(project, sequence)
        if 'expected_revision' in p and (type(p['expected_revision']) is not int or p['expected_revision'] != history.revision):
            raise RpcError(INVALID_EDIT, 'The timeline changed since this was offered.')
        if not history.source_generation:
            try:
                validate_recording_ids(inputs)
            except ValueError as exc:
                raise RpcError(INVALID_PARAMS, str(exc)) from exc
        raw_vocab = p.get("vocabulary", "")
        if not isinstance(raw_vocab, str):
            raise RpcError(INVALID_PARAMS, "vocabulary must be the text the user typed")
        vocab = tuple(parse_vocabulary(raw_vocab))
        if script and not Path(script).exists():
            raise RpcError(INVALID_PARAMS, f"script not found: {script}")
        retell = p.get("retell") if script and inputs else None
        if retell is not None and not isinstance(retell, dict):
            raise RpcError(INVALID_PARAMS, "retell must be an object with a provider and a model")
        retold = Path(project) / RETOLD_MD
        lost_script = (not script and inputs and not only_resizes(history.active) and not history.source_generation
                       and first_cut_had_script(project))
        if lost_script and not ((Path(project) / AUTOSCRIPT_MD).exists() or _provenance_path(project).exists()):
            raise RpcError(INVALID_PARAMS, "This project was cut with a script, but it is opening without one. "
                                           "Add the script again.")
        size = p.get("size")
        if size is not None:
            if not isinstance(size, dict):
                raise RpcError(INVALID_PARAMS, sequences.SIZE_RULE)
            try:
                tutorial = "talking_head" in template.load(project)["files"]
            except ValueError as exc:
                raise HistoryError(str(exc)) from exc
            size = size.get("width"), size.get("height")
            if problem := sequences.size_problem(*size, tutorial):
                raise RpcError(INVALID_PARAMS, problem)
        missing = [x for x in inputs if not Path(x).exists()]
        if missing:
            count = "1 take was" if len(missing) == 1 else f"{len(missing)} takes were"
            raise RpcError(INVALID_PARAMS, "\n".join([f"{count} not found. Is the drive connected?", *missing]))
        Path(project).mkdir(parents=True, exist_ok=True)
        from .broll_media import load_bin, load_initial_media, seed_media
        from .graphics_publish import recover
        try:
            recover(project)
            facts = load_facts(project) or {}
            if not (Path(project) / 'media.json').exists():
                references = p.get('media', [])
                if not isinstance(references, list):
                    raise RpcError(INVALID_PARAMS, 'media must be a list of path and role references')
                entries = {}
                for reference in references:
                    if (not isinstance(reference, dict) or not isinstance(reference.get('path'), str)
                            or not reference['path'] or reference.get('role') not in {'intro', 'screencast', 'motion_graphics'}):
                        raise RpcError(INVALID_PARAMS, 'Invalid initial media reference')
                    imported = register_media([reference['path']], reference['role'], entries, TIMEBASE, inputs)
                    entries.update({entry.id: entry for entry in imported})
                seed_media(project, list(entries.values()))
            load_initial_media(project)
            media_bin = load_bin(project)
            loaded = template.load(project)
        except (ValueError, OSError) as exc:
            raise HistoryError(str(exc)) from exc
        save_history(project, history, history.revision, sequence)
        if size and sequence == MAIN and not history.ops:
            sequences.store_main_size(project, size)
        self._cancel_waveforms()
        self._cancel_chat()
        self._close_graphics()
        self._stop_setup()
        self._session = SimpleNamespace(
            project=project, script=str(retold) if retell is not None and retold.exists() else script,
            guide=script, retell=retell, inputs=list(inputs),
            model=p.get("model", self._model), use_llm=bool(p.get("use_llm", False)),
            use_mfa=bool(p.get("use_mfa", False)), overrides=p.get("overrides"),
            history=history, vocabulary=vocab, bin=media_bin, graphics_state=None, graphics_linked=None,
            sequence=sequence, template=loaded)
        self._last = self._source = None
        self._points = {}
        graphics_jobs.on_project_open(project, self._linked_adapter)
        vocabulary_warnings = []
        if history.source_generation:
            from .source import load_generation
            source, _, _ = load_generation(project, history.source_generation)
            if tuple(source['vocabulary']) != vocab:
                vocabulary_warnings.append("The dictionary has changed. The saved talking-head transcript and edits stay unchanged; start a new project to transcribe those takes again. Screencasts use the new dictionary.")
        return {"project": project, "takes": len(inputs), "model": self._session.model,
                "engine": self._engine, "edits": history.cursor,
                "warnings": [f"Media source is missing: {asset.path}"
                             for asset in (facts.get(entry.asset.id, entry.asset) for entry in visible_media(media_bin.entries, media_bin).values())
                             if asset is not None and not Path(asset.path).is_file()] + vocabulary_warnings
                            + ([LOST_SCRIPT_WARNING] if lost_script else []),
                "vocabulary": len(vocab), "source_generation": history.source_generation, "sequence": sequence}

    def m_history_recovery(self, p):
        from .edits import recovery_options
        return {"options": recovery_options(p["project"], p.get("sequence", MAIN))}

    def m_history_recover(self, p):
        from .edits import recover_history
        sequence = p.get("sequence", MAIN)
        if self._session and Path(self._session.project).resolve() == Path(p["project"]).resolve():
            self._source = None
            if self._sequence() == sequence:
                self._cancel_waveforms()
                self._cancel_chat()
                self._close_graphics()
                self._session = self._last = None
        return recover_history(p["project"], p["revision"], sequence).status()

    def _align(self):
        t0 = time.perf_counter()
        with self._publish():
            self._points = {}
        source = self._prepare_source()
        if self._sequence() != MAIN:
            self._keep_main_size()
        return self._open_sequence(source, t0)

    def _keep_main_size(self):
        try:
            if sequences.stored_size(self._session.project, MAIN) or not load_history(self._session.project).active:
                return
            child = self._short_worker(MAIN)
        except HistoryError:
            return
        try:
            child._open_sequence(child._source, time.perf_counter(), shared=False)
        except (RpcError, ValueError, OSError):
            pass
        finally:
            child._waveform_pool.shutdown(wait=False)
            child._audio_pool.shutdown(wait=False)

    def _prepare_source(self):
        self._cancel.check()
        s = self._need_session()
        # --model is a Whisper repo id and means nothing to a hosted engine; hand
        # it None there rather than a Whisper default it would have to ignore
        model = s.model if self._engine == LOCAL_ENGINE or s.model != TURBO else None
        from .settings import load as load_settings
        load_settings(s.project, self._progress).apply()
        if s.history.source_generation:
            from .source import source_state
            self._progress("Restoring source transcript and edit history…")
            st, base = source_state(s.project, s.history.source_generation, verify_media=True)
            if [str(Path(a.path).resolve()) for a in st.assets] != [str(Path(p).resolve()) for p in s.inputs]:
                raise RpcError(INVALID_EDIT, "These recordings differ from the committed source transcript; start a new AI project")
            span_by_id, mfa_stats, forces = {}, {"used": False}, {}
        elif not s.inputs:
            st, base = AlignState([], {}, [], [], {}, {}, {}, [], None), []
            span_by_id, mfa_stats, forces = {}, {"used": False}, {}
        else:
            if getattr(s, "retell", None) is not None:
                retold = Path(s.project) / RETOLD_MD
                if retold.exists() and (saved_segments(s.project) or not only_resizes(s.history.active)):
                    s.script = str(retold)
                else:
                    from .source import _prepare_in_process
                    try:
                        s.script = _prepare_in_process(retell_script, (s.guide, s.inputs, s.project, model, self._engine,
                                                                       s.vocabulary, s.retell),
                                                       self._engine, self._progress, self._cancel)
                    except RuntimeError as exc:
                        raise RpcError(INVALID_PARAMS, str(exc)) from exc
            st, base, span_by_id, mfa_stats, forces = build_segments(
                s.script, s.inputs, s.project, model, s.use_llm, s.overrides,
                s.use_mfa, log=self._progress, engine=self._engine, vocab=s.vocabulary,
                cancel=self._cancel)
        sections = []
        if s.script:
            script_text = Path(s.script).read_text()
            section_spans = (normalize_script(script_text)[0] if s.history.source_generation or not s.inputs
                             else st.spans)
            sections = parse_sections(script_text, section_spans)
        self._source = deepcopy(SimpleNamespace(st=st, base=base, span_by_id=span_by_id, mfa_stats=mfa_stats,
                                                forces=forces, sections=sections))
        return self._source

    def _open_sequence(self, source, t0, shared=True):
        self._cancel.check()
        s = self._need_session()
        history, first = s.history, self._sequence() == MAIN
        if shared:
            source = deepcopy(source)
        st, base, span_by_id, sections = source.st, source.base, source.span_by_id, source.sections
        mfa_stats, forces = source.mfa_stats, source.forces
        if first and not history.source_generation and st.script_sha:
            check_script_corrections(history.active, st.script_sha)
        ctx = EditContext(st.spoken_by_asset, span_by_id, st.by_id, TIMEBASE,
                          st.regions_by_asset, s.history.source_generation, st.corrected, st.tokens, st.script_sha,
                          initial_media=s.bin.entries, whole_bin=True,
                          sections=sections,
                          retain_orphaned_media=True, attempts=getattr(st, "attempts", []),
                          trim_context=getattr(st, "ctx", None), graphics=load_facts(s.project) if first else None,
                          sequence=self._sequence(), frame_size=self._start_size(history), template=s.template)
        state = self._replay_history(history, SimpleNamespace(base=base, ctx=ctx))
        applied = {entry['id'] for entry in state.log if entry['status'] == 'applied'}
        reserved = [source for op in history.active if op.get('id') in applied
                    for source in talking_head_track_sources(op)]
        if first and reserved and base and not history.source_generation and saved_cut_is_empty(s.project):
            clips = {c['id']: c['asset_id'] for c in state.layout['clips']}
            ids = {clips.get(source, source) for source in reserved}
            raise RpcError(INVALID_EDIT, 'Undo the edits that put these clips on V1 or A1 before building the cut: '
                           + ', '.join(sorted(state.assets[i].filename if i in state.assets else i for i in ids)))
        section_document = self._section_document()
        first_cut = first and bool(state.segments) and not history.source_generation and saved_cut_is_empty(s.project)
        never_edited = not history.ops or only_resizes(history.ops) and (first_cut or history.next_id == len(history.ops) + 1)
        for entry in visible_media(state.media, s.bin).values():
            if not first or section_document is not None or not (first_cut or never_edited) or entry.role != 'intro':
                continue
            placed = any(op.get('kind') == 'intro_place' and op.get('media_id') == entry.id
                         for op in history.ops)
            clips = state.layout['clips'] if state.layout else []
            if (placed or any(segment.asset_id == entry.asset.id for segment in state.segments)
                    or any(clip['asset_id'] == entry.asset.id for clip in clips)):
                continue
            stream = corrected_stream(ctx, state.corrections)
            if history.source_generation:
                stream = associate_source_words(ctx.sections, stream)
            words = output_words(state.segments, stream, TIMEBASE)
            op = intro_operation(entry, ctx.sections, state.segments, history.next_id, words, TIMEBASE)
            if op is not None:
                trial = replay_edits(base, history.active + [op], ctx)
                if trial.log[-1]['status'] != 'applied':
                    raise RpcError(INVALID_EDIT, trial.log[-1]['note'])
                history = history.append(op)
                state = trial
                break
        graphics = [entry.asset for entry in visible_media(ctx.initial_media, s.bin).values() if entry.role == 'motion_graphics']
        if first and never_edited and state.segments and graphics:
            from .motion_graphics import read_setup_files, scene_clips
            scenes = read_setup_files(asset.path for asset in graphics)
            clips = scene_clips(scenes, {asset.path: asset for asset in graphics}, history.next_id, TIMEBASE,
                                layout=state.layout or self._track_layout(state))
            if clips:
                op = {'id': history.next_id, 'kind': 'media_add', 'entries': [], 'separate_layers': True,
                      'clips': [asdict(clip) for clip in clips]}
                trial = replay_edits(base, history.active + [op], ctx)
                if trial.log[-1]['status'] != 'applied':
                    raise RpcError(INVALID_EDIT, trial.log[-1]['note'])
                history = history.append(op)
                state = trial
        if history is not s.history:
            history = replace(history, revision=s.history.revision + 1)
        kept_size, state = self._adopt_size(base, ctx, state, history, True)
        segments, edit_log, assets = state.segments, state.log, state.assets
        st.corrected = corrected_stream(ctx, state.corrections)
        audit_post_edit(segments, st.spoken_by_asset, span_by_id, ctx.tokens)
        st.spans, st.tokens, _ = script_projection(ctx, state.corrections)
        span_by_id = {span.span_id: span for span in st.spans}
        summary = summarize(st, segments, mfa_stats, forces, time.perf_counter() - t0)
        summary["edits_orphaned"] = sum(1 for e in edit_log if e["status"] == "orphaned")
        warnings = [w for e in edit_log if e["kind"] == "sequence_start" for w in e.get("warnings", [])]
        if not first:
            warnings += [f"The word fix in step {e['id']} is switched off: {e['note']}" for e in edit_log
                         if e["kind"] == "correct" and e["status"] == "orphaned"]
        summary.update(sequence=self._sequence(), warnings=warnings)
        pacing_suggestions = pacing.suggest(st.spans)
        last = SimpleNamespace(st=st, base=base, ctx=ctx, segments=segments,
                                     span_by_id=span_by_id, mfa_stats=mfa_stats,
                                     forces=forces, summary=summary, edit_log=edit_log,
                                     pacing=pacing_suggestions, assets=assets, frame_size=state.resized or ctx.frame_size,
                                     corrections=state.corrections, constraints=state.constraints,
                                     media=state.media, overlays=state.overlays, layout=state.layout,
                                     checkpoint=(history, state.checkpoint), behind=state.behind,
                                     hidden_assets=_hidden_assets(s.bin), warnings=warnings)
        transcript = self._update_transcript(last)
        last.original_spans = {w["span_id"] for w in output_words(base, ctx.corrected, TIMEBASE)
                               if w["span_id"] is not None}

        def publish():
            if history is not s.history:
                save_history(s.project, history, s.history.revision, self._sequence())
            if kept_size is not None:
                sequences.store_main_size(s.project, *kept_size)
            if shared and not history.source_generation:
                publish_derived_script(s.project, st)
                self._source.st.derived_script = None
                write_timeline(s.project, base)
            write_edited_transcript(s.project, history.revision, segments, st.corrected, rows=transcript.cues,
                                    sequence=self._sequence())
            if not history.source_generation:
                write_edited_script(s.project, history.revision, st.spans, sequence=self._sequence())
            with self._waveform_lock:
                self._cancel_waveforms()
                self._generation += 1
                s.history, self._last = history, last
            if first_cut:
                from .screencast_update import write_first_cut
                try:
                    write_first_cut(s.project, Path(s.script).read_bytes() if s.script else None,
                                    last.layout, last.overlays, last.media.values())
                except OSError:
                    pass

        with self._publish():
            self._cancel.commit(publish)
            self._remember_history_checkpoint(state)
        return summary

    def _prepare_ai(self, p):
        from .source import prepare_sources

        s = self._need_session()
        if s.history.source_generation:
            return self._align()
        if len(load_sequences(s.project)) > 1:
            raise RpcError(INVALID_EDIT, "The AI edit cannot start once this project has more than one sequence.")
        if not only_resizes(s.history.ops):
            raise RpcError(INVALID_EDIT, "Start raw AI editing in a new project to preserve this edit history")
        model = s.model if self._engine == LOCAL_ENGINE or s.model != TURBO else None
        generation = prepare_sources(s.inputs, s.project, self._engine, model,
                                     s.vocabulary, self._progress, self._cancel)
        self._cancel.check()
        history = replace(s.history, source_generation=generation, revision=s.history.revision + 1)
        with self._publish():
            self._cancel.commit(lambda: save_history(s.project, history, s.history.revision, self._sequence()))
            s.history = history
        return self._align()

    def _run_ai(self, p):
        from .ai_edit import EditRun

        self._first_only("The AI edit")
        if self._last is None and self._need_session().history.source_generation:
            self._align()
        if getattr(self._last, 'behind', False):
            raise RpcError(INVALID_EDIT, GRAPHICS_BEHIND)
        prompt = p.get("prompt", "")
        if not isinstance(prompt, str):
            raise RpcError(INVALID_PARAMS, "AI editing instructions must be text")
        self.m_ai_check(p)
        if not self._need_session().history.source_generation or self._last is None:
            self._prepare_ai({})
        run = EditRun(self._session.project, prompt, self._cancel,
                      lambda event: self._notify("ai.progress", event),
                      allow_reorder=p.get("allow_reorder", False) is True,
                      allow_repeat=p.get("allow_repeat", False) is True)
        if p.get("feedback_only") is True and not run.feedback:
            raise RpcError(INVALID_EDIT, "No pending notes are part of the AI edit")
        result = run.execute(p.get("provider", "claude"), p.get("model"),
                             p.get("executable"), p.get("timeout", 3600), effort=p.get("effort"))
        with self._publish():
            self._session.history = load_history(self._session.project, self._sequence())
            self._reapply()
        return {**self._edit_result(), "ai": result}

    def m_feedback_list(self, p):
        from .feedback import listing
        return {"notes": listing(self._need_session().project, self._session.history,
                                  self._track_layout(self._need_last()), TIMEBASE, self._sequence())}

    def m_ai_constraints(self, p):
        from .edits import constraint_id
        return {"constraints": [{**c, "id": constraint_id(c), "reason": c.get("reason", "Keep this footage")}
                                for c in self._need_last().constraints]}

    def m_feedback_save(self, p):
        from . import references
        from .feedback import save_note
        session, last = self._need_session(), self._need_last()
        reference = None
        history = session.history
        if p.get("target") is not None:
            try:
                reference = references.capture(self._track_layout(last), p["target"], TIMEBASE)
            finally:
                history = session.history
                if type(p.get("expected_revision")) is not int or p["expected_revision"] != history.revision:
                    raise RpcError(INVALID_EDIT, "The timeline changed. Close this note and start it again at the right place.")
        save_note(session.project, history, p.get("text"), identity=p.get("id"), reference=reference,
                  sequence=self._sequence())
        return self.m_feedback_list({})

    def m_feedback_dismiss(self, p):
        from .feedback import dismiss
        dismiss(self._need_session().project, p["id"], self._sequence())
        return self.m_feedback_list({})

    def m_ai_providers(self, p):
        from .ai_provider import detect, signed_in
        found = [detect(name, (p.get("executables") or {}).get(name)) for name in ("claude", "codex")]
        return {"providers": [{**provider, "signed_in": signed_in(provider)} for provider in found]}

    def m_ai_runs(self, p):
        history = self._need_session().history
        active = {op['run_id'] for op in history.active if op['kind'] == 'snapshot'}
        return {"runs": [{"id": op['run_id'], "summary": op.get('summary', ''),
                           "active": op['run_id'] in active}
                          for op in reversed(history.ops) if op['kind'] == 'snapshot']}

    def m_ai_details(self, p):
        from .edits import snapshot_path
        from .models import Asset, EditSegment
        root = snapshot_path(self._need_session().project, p['id'], self._sequence()).parent
        capture = json.loads((root / 'capture.json').read_text())
        result = json.loads((root / 'result.json').read_text())
        validation = json.loads((root / 'validation.json').read_text())
        assets = {aid: Asset(**asset) for aid, asset in capture['assets'].items()}
        before = [EditSegment(**s) for s in capture['current']]
        after = [EditSegment(**s) for s in result['segments']]
        paths = self._preview_audio(self._audio_job({(s.asset_id, s.kind, 0) for s in before + after}, assets), self._cancel)
        return {"before": {**serialize_timeline(before, assets), "audio_paths": paths},
                "after": {**serialize_timeline(after, assets), "audio_paths": paths},
                "summary": result.get('summary', ''), "folder": str(root),
                "warnings": [f"{edge['seg_id']} {edge['edge']}: source-file edge needs playback review"
                             for edge in validation.get('source_edge_limitations', [])]}

    def m_ai_models(self, p):
        from .ai_provider import model_choices, run_provider
        result = run_provider(p["provider"], "", [], None, executable=p.get("executable"),
                              action="models", timeout=60, cancel=self._cancel)
        return {"models": model_choices(p["provider"], result["models"]), "version": result["version"]}

    @staticmethod
    def _preview_audio(request, cancel):
        from .render import SourceChangedError, normalized_audio, prepared_gain
        paths = {}
        for aid, kind in sorted({(aid, kind) for aid, kind, _ in request.pairs}):
            cancel.check()
            asset = request.assets[aid]
            if asset.has_audio:
                with suppress(SourceChangedError):
                    paths.setdefault(aid, {})[kind] = normalized_audio(asset, kind, request.cache, cancel)
        for aid, kind, gain in request.pairs:
            if gain > 0 and kind in paths.get(aid, {}):
                paths[aid][f'{kind}@{gain:.6f}'] = prepared_gain(paths[aid][kind], gain, cancel)
        return paths

    def _audio_request(self, p):
        from .tracks import finite
        assets = self._need_last().assets
        requests = p.get('assets')
        maximum = max(1, len(assets)*3 + (len(self._track_layout(self._last)['clips']) if hasattr(self._last, 'segments') else 0))
        if not isinstance(requests, list) or len(requests) > maximum:
            raise RpcError(INVALID_PARAMS, "Preview audio requires a bounded asset list")
        pairs = set()
        for item in requests:
            if not isinstance(item, dict) or not isinstance(item.get('id'), str) or item.get('kind') not in {'source', 'speech', 'external'}:
                raise RpcError(INVALID_PARAMS, 'Preview audio requires asset IDs and clip kinds')
            gain = item.get('gain_db', 0)
            if not finite(gain) or not 0 <= gain <= 12:
                raise RpcError(INVALID_PARAMS, 'Prepared gain must be between 0 and +12 dB')
            pairs.add((item['id'], item['kind'], gain))
        return self._audio_job(pairs, assets)

    def _audio_job(self, pairs, assets):
        if any(aid not in assets or kind not in {'source', 'speech', 'external'} for aid, kind, _ in pairs):
            raise RpcError(INVALID_PARAMS, "Unknown preview audio source or policy")
        return SimpleNamespace(pairs=pairs, assets={aid: replace(assets[aid]) for aid, _, _ in pairs},
                               cache=Path(self._need_session().project) / 'cache')

    def m_audio_prepare(self, p):
        return {'paths': self._preview_audio(self._audio_request(p), CancelToken())}

    def _start_audio_prepare(self, rid, p):
        request = self._audio_request(p)
        token = CancelToken()
        with self._waveform_lock:
            self._audio_jobs.add(token)
        self._audio_pool.submit(self._preview_audio, request, token).add_done_callback(
            lambda done: self._finish_audio_prepare(rid, token, done))

    def _finish_audio_prepare(self, rid, token, future):
        with self._waveform_lock:
            self._audio_jobs.discard(token)
        result = error = None
        try:
            result = {'paths': future.result()}
        except Cancelled:
            pass
        except Exception as e:
            traceback.print_exc()
            error = {"code": INTERNAL_ERROR, "message": f"{type(e).__name__}: {e}"}
        if token.cancelled() or (result is None and error is None):
            result, error = None, {"code": CANCELLED, "message": "cancelled"}
        self._respond(rid, result=result, error=error)

    def _cancel_audio(self):
        with self._waveform_lock:
            for token in self._audio_jobs:
                token.cancel()

    def m_ai_check(self, p):
        from .ai_provider import detect, preflight
        provider = p.get("provider", "claude")
        effort = p.get("effort")
        if effort is not None and (not isinstance(effort, str) or not effort.strip()):
            raise RpcError(INVALID_PARAMS, "AI effort must be a nonempty supported level or null")
        installation = detect(provider, p.get("executable"))
        key = (provider, installation["path"], installation["version"], p.get("model"), effort)
        if key not in self._ai_checked:
            self._progress("Checking the selected AI model’s text, image, and editing tools…")
            self._ai_checked[key] = preflight(provider, p.get("model"), executable=p.get("executable"),
                                              effort=effort, cancel=self._cancel,
                                              event=lambda event: self._notify("ai.progress", event))
        return self._ai_checked[key]

    def m_context_list(self, p):
        from .context import attachments
        return {"files": [item for item in attachments(self._context_project(p)) if item["active"]]}

    def _context_project(self, p):
        if 'project' not in p:
            return self._need_session().project
        project = p['project']
        if not isinstance(project, str) or not Path(project).is_absolute() or not Path(project).is_dir():
            raise RpcError(INVALID_PARAMS, 'Choose an existing absolute project folder')
        if self._session is not None and Path(project).resolve() != Path(self._session.project).resolve():
            raise RpcError(INVALID_PARAMS, 'Context belongs to another project')
        return project

    def m_context_folder(self, p):
        from .context import list_folder
        return {"files": list_folder(p["path"], p.get("selected_ids", []))}

    def m_context_add(self, p):
        from .context import add_attachments
        paths = p.get("paths")
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
            raise RpcError(INVALID_PARAMS, "Choose reference files to attach")
        add_attachments(self._context_project(p), paths)
        return self.m_context_list(p)

    def m_context_remove(self, p):
        from .context import remove_attachment
        remove_attachment(self._context_project(p), p["id"])
        return self.m_context_list(p)

    def _fetch_model(self, model: str) -> str:
        try:
            return asr.download_model(model, self._progress)
        except Cancelled:
            raise
        except Exception:
            # a cancel raised inside HF's tqdm worker threads can surface wrapped in a
            # pool/download error — normalize it back to a clean CANCELLED response
            self._cancel.check()
            raise

    def _model_download(self, p):
        # not in _MUTATORS: mutates only the HF cache, not the session/timeline
        model = (p or {}).get("model") or (self._session.model if self._session else self._model)
        return {"path": self._fetch_model(model)}

    def _capabilities(self, sections, data) -> dict[str, str | None]:
        last = self._need_last()
        reasons = capabilities(bool(last.segments) and self._has_takes(), bool(sections),
                               any(entry.role == 'screencast' for entry in self._visible_media(last.media).values()))
        if last.overlays or (getattr(last, 'layout', None) or {}).get('clips'):
            reasons['export'] = None
        if data is not None and self._need_session().script:
            reasons['plan_coverage'] = reasons['plan_coverage'] or (
                f"Coverage plans the project's original script, but {data['filename']} replaced it")
        return reasons

    def m_render_preflight(self, p):
        from .render import SourceChangedError, _verify_sources

        last = self._need_last()
        out, asset_ids = p.get("out"), p.get("asset_ids")
        if not isinstance(out, str) or not out:
            raise RpcError(INVALID_PARAMS, "out (mp4 path) is required")
        if (not isinstance(asset_ids, list) or len(asset_ids) > len(last.assets)
                or any(not isinstance(aid, str) or aid not in last.assets for aid in asset_ids)):
            raise RpcError(INVALID_PARAMS, "An MP4 export source is unavailable. Refresh the timeline and try again.")
        try:
            validate_export_paths([out], last.assets)
            _verify_sources([last.assets[aid] for aid in dict.fromkeys(asset_ids)], cancel=self._cancel, verify_content=True)
        except (ValueError, OSError, SourceChangedError) as e:
            raise RpcError(INVALID_PARAMS, str(e)) from e
        return {"ok": True}

    def _render(self, p):
        last = self._need_takes()
        out = p.get("out")
        if not out:
            raise RpcError(INVALID_PARAMS, "out (mp4 path) is required")
        if reason := self._export_refusals(last).get('mp4'):
            raise RpcError(INVALID_PARAMS, reason)
        from .render import SourceChangedError, render  # local: only this path needs ffmpeg wiring
        # the replay registry, not st.by_id: it carries insert-op external assets
        try:
            result = render(last.segments, last.assets, out,
                            str(Path(self._session.project) / "cache"),
                            log=self._progress, cancel=self._cancel, size=self._size(last))
        except SourceChangedError as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc
        appearances, _, warnings = inset_appearances(
            self._session.project, last.segments, getattr(last, "overlays", ()), last.assets, TIMEBASE)
        export_warnings = list(warnings)
        if appearances:
            export_warnings.insert(0, "MP4 export omits the inset picture.")
        if _effects_enabled(last):
            export_warnings.append("MP4 export omits zooms and highlights.")
        if export_warnings:
            result["warnings"] = export_warnings
        return result

    def _qa(self, p):
        """Defect census on a rendered MP4 (chunked-whisper, local). Judges the
        CURRENT post-edit segments. Strict by design (require_stamp defaults True):
        a render stamped with older geometry OR a file no stamp vouches for is
        refused — re-render first; the CLI owns the unverified escape hatch.
        review.get drops the report if edits move on later."""
        last = self._need_last()
        mp4 = p.get("mp4")
        if not mp4 or not Path(mp4).exists():
            raise RpcError(INVALID_PARAMS, f"mp4 not found: {mp4}")
        from .qa import QAStaleRender, run_qa
        # QA always listens with local Whisper, whichever engine cut the take
        if not asr.model_status(TURBO)["present"]:
            self._fetch_model(TURBO)
        try:
            return run_qa(mp4, last.st.spans, last.segments, self._session.project,
                          assets=last.assets, log=self._progress, cancel=self._cancel, sequence=self._sequence())
        except QAStaleRender as e:
            raise RpcError(INVALID_PARAMS, str(e))

    def m_cancel(self, p):
        self._cancel.cancel()
        self._cancel_waveforms()
        self._cancel_audio()
        return {"cancelled": True}

    def _absorbed(self) -> dict[int, str]:
        """{span_id: seg_id} for sentences read inside another surviving clip's
        window (a manual drag absorbed them) — covered, just not by their own clip."""
        st = self._last.st
        return rescue.spans_read_inside(self._last.segments, getattr(st, "spans", []),
                                        getattr(st, "tokens", []),
                                        getattr(st, "spoken_by_asset", {}), self._reads_inside)

    def _inset_wire(self, timeline: dict, overlays=None, layout=None) -> dict:
        from .broll_run import load_settings
        from .render import lost_files_text
        last = self._need_last()
        missing, changed = ([asset['filename'] for asset in timeline['assets'].values() if asset['problem'] == problem]
                            for problem in ('missing', 'changed'))
        if missing or changed:
            timeline['lost_files'] = lost_files_text(missing, changed)
        timeline['include_talking_head'] = load_settings(self._need_session().project).get('include_talking_head', True)
        timeline['export_refusals'] = self._export_refusals(last)
        if self._is_tall():
            timeline['tall'] = self._tall_facts(last, layout)
            return timeline
        appearances, crops, warnings = inset_appearances(
            self._need_session().project, last.segments, getattr(last, "overlays", ()) if overlays is None else overlays,
            last.assets, TIMEBASE, layout=timeline.get('track_layout'))
        if appearances:
            timeline["insets"] = [{"id": item.appearance_id, "start_frame": item.start_frame,
                                   "end_frame": item.end_frame} for item in appearances]
            timeline["inset_crops"] = crops
        if warnings:
            timeline["inset_warnings"] = warnings
        return timeline

    def _track_layout(self, last):
        from .tracks import default_layout
        return getattr(last, 'layout', None) or default_layout(last.segments, getattr(last, 'overlays', ()), last.assets, TIMEBASE, self._template())

    def _tall_facts(self, last, layout=None):
        project = self._session.project
        return tall_facts(layout or self._track_layout(last), last.assets, load_framings(project),
                          shorts_layout=self._shorts_layout())

    def m_timeline_get(self, p):
        last = self._need_last()
        # the replay registry, not st.by_id: it carries insert-op external assets
        return {**self._inset_wire(serialize_timeline(last.segments, last.assets,
                                                      overlays=getattr(last, "overlays", ()), layout=self._track_layout(last),
                                                      media=self._size_media(last),
                                                      size=self._stored_size(), effects=not self._is_tall())),
                "sequence": self._sequence(),
                "absorbed_spans": {str(k): v for k, v in self._absorbed().items()},
                "graphics_behind": getattr(last, 'behind', False), **self._captions(last)}

    def _heard_narration(self, last):
        from . import shorts
        return [segment for segment, heard in shorts.audible_narration(getattr(last, 'layout', None), last.segments) if heard]

    def _captions(self, last):
        setting = sequences.entry(self._need_session().project, self._sequence())["captions"]
        if not setting["on"]:
            return {}
        narration = self._heard_narration(last)
        key = (setting["style"], [dict(vars(segment)) for segment in narration], last.st.corrected)
        cached = self._caption_cache
        if cached is None or cached[0] != key:
            try:
                wire = captions.captions_wire(setting, narration, last.st.corrected)
            except WordStreamError as e:
                raise RpcError(INVALID_PARAMS, str(e)) from e
            cached = self._caption_cache = (key, {} if wire is None else {"captions": wire})
        return cached[1]

    def m_inset_sources(self, p):
        last, session = self._need_last(), self._need_session()
        return inset_sources(session.project, last.segments, last.assets, TIMEBASE)

    def m_inset_analyze(self, p):
        last, session = self._need_last(), self._need_session()
        asset = last.assets.get(p.get("asset_id"))
        if asset is None:
            raise RpcError(INVALID_PARAMS, "Unknown inset source")
        if p.get('source_sha256') != asset.sha256:
            raise RpcError(INVALID_PARAMS, "Inset source changed; refresh and prepare again")
        try:
            info = analyze_source(session.project, asset, p.get("samples"),
                                  p.get("display_width"), p.get("display_height"))
        except (InsetError, TypeError, OverflowError) as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc
        if last is not None:
            self._notify("timeline", {"timeline": self.m_timeline_get({})})
        return {"source": info.__dict__, "warnings": []}

    def _screen_text_scope(self, last):
        return self._need_session().project, self._track_layout(last), getattr(last, 'media', {}), TIMEBASE

    def m_screen_text_sources(self, p):
        return screen_text_state(*self._screen_text_scope(self._need_last()),
                                 set(load_json(self._reviewed_path(), default=[]) or []))

    def m_screen_text_save(self, p):
        last, session = self._need_last(), self._need_session()
        asset = next((e.asset for e in getattr(last, 'media', {}).values() if e.role in ('screencast', 'video') and e.asset.id == p.get('asset_id')), None)
        if asset is None or p.get('source_sha256') != asset.sha256:
            raise RpcError(INVALID_PARAMS, 'The screencast changed. Export again to check it.')
        try:
            save_screen_text(session.project, asset, p.get('start_s'), p.get('end_s'), p.get('hits'))
        except ValueError as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc
        return {}

    def m_script_get(self, p):
        """The full script span set (D1 ground truth) so the shell's script panel
        can show *uncovered* sentences too — those have no EditSegment, so they
        can't come from timeline.get. Pure serialization of already-computed
        spans/tokens; the shell joins coverage/selection by span_id."""
        last = self._need_last()
        st = last.st
        spans = [{"span_id": s.span_id, "section_idx": s.section_idx, "text": s.text,
                  "end_punct": s.end_punct, "para_end": s.para_end,
                  "is_numeral": any(st.tokens[i].is_numeral for i in range(s.lo, s.hi))}
                 for s in st.spans]
        excluded = self._excluded_spans()
        out = {"spans": [span for span in spans if span["span_id"] not in excluded],
               "source": "file" if self._session.script else "auto"}
        if out["source"] == "auto":
            d = derived_script_state(self._session.project) or {}
            out["auto"] = {"path": d.get("path"), "engine": d.get("engine"),
                           "model": d.get("model"), "edited": bool(d.get("edited"))}
        return out

    def m_transcript_get(self, p):
        last = self._need_last()
        if p.get("original"):
            from .models import EditSegment
            segments = [EditSegment(a.id, None, 0, a.duration_s, 0, 0, 1,
                                    seg_id=f"original:{a.id}", kind="source") for a in last.st.assets]
            return {"cues": cues(segments, source_words(last.st.spoken_by_asset))}
        if not self._has_takes() and self._session.script:
            return {"cues": estimated_cues(Path(self._session.script).read_text())}
        return {"cues": self._transcript(last).cues}

    def _excluded_spans(self):
        last = self._need_last()
        if not hasattr(last, "original_spans"):
            last.original_spans = {w["span_id"] for w in output_words(last.base, last.ctx.corrected, TIMEBASE)
                                   if w["span_id"] is not None}
        retained = {w["span_id"] for w in self._words(last)}
        return last.original_spans - retained

    def _cue_correction(self, p):
        last = self._need_last()
        if p.get("revision") != self._session.history.revision:
            raise RpcError(INVALID_EDIT, "The timeline changed; reopen the cue before correcting it")
        cue = next((c for c in self.m_transcript_get({})["cues"] if c["id"] == p.get("id")), None)
        if cue is None:
            raise RpcError(INVALID_EDIT, "This cue is no longer on the timeline")
        if cue.get('estimated'):
            raise RpcError(INVALID_EDIT, "Estimated cues cannot be corrected; add talking-head takes first")
        from .transcript import changed_words, correction_words
        text = p.get("text")
        if isinstance(text, str) and text.strip():
            transcript = self._transcript(last)
            words = [transcript.origins[id(w)] for w in transcript.words
                     if w["seg_id"] == cue["seg_id"] and cue["start_ms"] <= w["start_ms"] < cue["end_ms"]]
            # Two reads of one script sentence share its edited text.
            earlier = [c for c in last.corrections if cue["scripted"] or c["asset_id"] == cue["asset_id"]]
            cue = {**cue, **changed_words(last.ctx, cue, words, text, earlier)}
            text = cue["text"]
        if cue["scripted"]:
            originals = correction_words(last.ctx.corrected[cue["asset_id"]], cue)
        else:
            originals = last.st.spoken_by_asset[cue["asset_id"]][cue["word_lo"]:cue["word_hi"]]
        correction = {key: cue[key] for key in ("asset_id", "word_lo", "word_hi", "scripted",
                                                "source_start", "source_end")}
        correction.update(text=text, original=" ".join(w.text.strip() for w in originals),
                          reason="Manual cue correction")
        if cue["scripted"]:
            correction["script_sha"] = last.ctx.script_sha
        return {"kind": "correct", "correction": correction,
                "source_generation": self._session.history.source_generation}

    def m_transcript_correct(self, p):
        return self.m_edits_apply(self._cue_correction(p))

    def m_words_get(self, p):
        return {"words": self._words()}

    def _words(self, last=None) -> list[dict]:
        return self._transcript(last).words

    def _transcript(self, last=None):
        last = self._need_last() if last is None else last
        try:
            transcript = getattr(last, "transcript", None)
            if (transcript is None or transcript.segments is not last.segments
                    or transcript.streams is not last.st.corrected
                    or transcript.layout is not getattr(last, 'layout', None)):
                return self._update_transcript(last)
            return transcript
        except WordStreamError as e:
            raise RpcError(INVALID_PARAMS, str(e)) from e

    def _update_transcript(self, last):
        last.transcript = None
        segments, streams, layout = last.segments, last.st.corrected, getattr(last, 'layout', None)
        narration = narration_segments(layout, segments)
        origins = {}
        words = output_words(narration, streams, TIMEBASE, origins=origins)
        rows = cues(narration, streams, TIMEBASE, records=words)
        transcript = SimpleNamespace(words=words, cues=rows, origins=origins,
                                     streams=streams, segments=segments, layout=layout)
        if last.segments is segments and last.st.corrected is streams and getattr(last, 'layout', None) is layout:
            last.transcript = transcript
        return transcript

    def _validate_transcript(self, state):
        try:
            candidate = SimpleNamespace(segments=state.segments, layout=state.layout,
                                        st=SimpleNamespace(corrected=corrected_stream(self._last.ctx, state.corrections)))
            return self._update_transcript(candidate)
        except WordStreamError as exc:
            message = str(exc)
            if message.startswith('too many words for millisecond cues in clip '):
                message = 'This clip is too short for its spoken words. Choose a longer duration.'
            raise RpcError(INVALID_EDIT, message) from exc

    def _waveform_source(self, p):
        last, session = self._need_last(), self._need_session()
        aid = str(p.get("asset_id"))
        asset = last.assets.get(aid)
        if asset is None:
            raise RpcError(INVALID_PARAMS, f"unknown asset_id {aid!r}")
        regions = [[round(s, 3), round(e, 3)] for s, e in last.st.regions_by_asset.get(aid, [])]
        return session, last, replace(asset), regions

    def m_waveform_get(self, p):
        session, last, asset, regions = self._waveform_source(p)
        if not asset.has_audio:
            return {"rate": RATE, "peaks": [], "regions": []}
        return {**peaks_for_asset(asset, Path(session.project) / "cache"), "regions": regions}

    def _start_waveform(self, rid, p):
        session, last, asset, regions = self._waveform_source(p)
        cache_dir = Path(session.project) / "cache"
        if asset.has_audio:
            wf = cached_peaks(asset, cache_dir)
        else:
            wf, regions = {"rate": RATE, "peaks": []}, []
        with self._waveform_lock:
            if self._session is not session or self._last is not last:
                self._respond(rid, error={"code": CANCELLED, "message": "cancelled"})
                return
            if wf is not None:
                self._respond(rid, result={**wf, "regions": regions})
                return
            key = (id(last), waveform_cache(asset, cache_dir))
            job = self._waveforms.get(key)
            if job is not None and not job.cancel.cancelled():
                job.requests.append((rid, regions))
                return
            job = SimpleNamespace(cancel=CancelToken(), requests=[(rid, regions)], session=session, last=last)
            self._waveforms[key] = job
            future = self._waveform_pool.submit(peaks_for_asset, asset, cache_dir, job.cancel)
        future.add_done_callback(lambda done: self._finish_waveform(key, job, done))

    def _finish_waveform(self, key, job, future):
        result = error = None
        try:
            result = future.result()
        except Cancelled:
            error = {"code": CANCELLED, "message": "cancelled"}
        except Exception as e:
            traceback.print_exc()
            error = {"code": INTERNAL_ERROR, "message": f"{type(e).__name__}: {e}"}
        with self._waveform_lock:
            if (job.cancel.cancelled() or self._session is not job.session
                    or self._last is not job.last or not self._running):
                error = {"code": CANCELLED, "message": "cancelled"}
            if self._waveforms.get(key) is job:
                del self._waveforms[key]
            for rid, regions in job.requests:
                self._respond(rid, result={**result, "regions": regions} if error is None else None,
                              error=error)

    def _cancel_waveforms(self):
        with self._waveform_lock:
            for job in self._waveforms.values():
                job.cancel.cancel()

    def m_diagnostics_get(self, p):
        return self._need_last().summary

    # ---- manual editing (Phase 5) ----

    def _reapply(self, state=None, transcript=None):
        self._generation += 1
        """Replay the current edit log over the cached base — no reprocess. Updates
        the post-edit segments every export/render/timeline.get already reads from,
        and recomputes the summary so diagnostics/cut counts never go stale."""
        last = self._last
        if state is None:
            state = self._replay_history(self._session.history)
        last.ctx.frame_size = self._start_size(self._session.history)
        kept_size, state = self._adopt_size(last.base, last.ctx, state, self._session.history,
                                            bool(_video_clips(getattr(last, 'layout', None))))
        if kept_size is not None:
            sequences.store_main_size(self._session.project, *kept_size)
        last.frame_size = state.resized or last.ctx.frame_size
        last.checkpoint = (self._session.history, state.checkpoint)
        last.behind = state.behind
        last.transcript = None
        last.segments, last.edit_log, last.assets = state.segments, state.log, state.assets
        last.corrections, last.constraints = state.corrections, state.constraints
        last.media, last.overlays, last.layout = state.media, state.overlays, state.layout
        if transcript is None:
            last.st.corrected = corrected_stream(last.ctx, state.corrections)
            transcript = self._update_transcript(last)
        else:
            last.st.corrected = transcript.streams
            transcript.segments, transcript.layout = last.segments, last.layout
            last.transcript = transcript
        audit_post_edit(last.segments, last.st.spoken_by_asset, last.ctx.span_by_id, last.ctx.tokens)
        last.st.spans, last.st.tokens, _ = script_projection(last.ctx, state.corrections)
        last.span_by_id = {span.span_id: span for span in last.st.spans}
        last.pacing = pacing.suggest(last.st.spans)
        last.summary = summarize(last.st, last.segments, last.mfa_stats, last.forces,
                                 last.summary.get("seconds", 0.0))
        last.summary["edits_orphaned"] = sum(
            1 for e in last.edit_log if e["status"] == "orphaned")
        self._remember_history_checkpoint(state)
        write_edited_transcript(self._session.project, self._session.history.revision, last.segments,
                                last.st.corrected, rows=transcript.cues, sequence=self._sequence())
        if not self._session.history.source_generation:
            write_edited_script(self._session.project, self._session.history.revision, last.st.spans,
                                sequence=self._sequence())

    def _log_entries(self) -> list[dict]:
        """The op log with each op's current replay status (applied/clamped/orphaned)."""
        status = {e["id"]: e for e in (self._last.edit_log or [])}
        history = self._session.history
        return [{"id": op["id"], "kind": op["kind"], "status": status.get(op["id"], {}).get("status", "applied"),
                 "note": status.get(op["id"], {}).get("note", ""), **deepcopy(_log_fields(op))}
                for op in history.ops[:history.cursor]]

    def _edit_result(self, *, include_transcript=True) -> dict:
        return {"timeline": self.m_timeline_get({}),
                **({"words": self._words(), "cues": self.m_transcript_get({})["cues"]} if include_transcript else {}),
                "log": self._log_entries(), "summary": self._last.summary,
                "excluded_spans": list(self._excluded_spans()),
                "media": self.m_media_list({})["media"],
                **self.m_broll_sections({}),
                **self._session.history.status(), "sequence": self._sequence()}

    def _active_media(self):
        session = self._need_session()
        if self._last is not None:
            media, segments, overlays = self._last.media, self._last.segments, self._last.overlays
        else:
            state = replay_media(session.history, session.bin.entries, load_facts(session.project), whole_bin=True)
            media, segments, overlays = state.media, state.segments, state.overlays
        return media, segments, overlays

    def _media_status(self, entry, vocabulary, words=True):
        from .broll_media import screencast_status
        session = self._need_session()
        status = screencast_status(session.project, entry, self._engine, session.model,
                                   vocabulary, words=words)
        active = self._media_progress.get(entry.id)
        if (active is not None and active['cache_key'] == status['cache_key']
                and status['readiness'] == 'pending'):
            return active
        return status

    def m_media_list(self, p):
        from .broll_run import switched_off
        from .focusee import clicks_note
        from .footage_map import map_state
        session = self._need_session()
        if isinstance(p.get('focusee_folder'), str):
            self._focusee_folder = p['focusee_folder']
        vocabulary = tuple(session.vocabulary)
        media, segments, overlays = self._active_media()
        media = self._visible_media(media)
        off = switched_off(session.project)
        return {'media': [{**asdict(entry),
                           'enabled': entry.id not in off or entry.role != 'screencast',
                           'footage_map': (map_state(session.project, entry.asset)
                                           if entry.role == 'screencast' and entry.id not in off else None),
                           'clicks_note': (clicks_note(session.project, entry.asset, self._focusee_folder)
                                           if entry.role == 'screencast' and entry.id not in off else None),
                           **{key: value for key, value in self._media_status(entry, vocabulary, words=False).items()
                              if key not in {'words', 'regions', 'media_id'}},
                           'available': Path(entry.asset.path).is_file(),
                           'usage_count': len({clip.get('link_id') or clip['id'] for clip in self._last.layout['clips'] if clip['asset_id'] == entry.asset.id}) if self._last is not None and getattr(self._last, 'layout', None) is not None else sum(clip.asset_id == entry.asset.id for clip in [*segments, *overlays])}
                          for entry in media.values()]}

    def m_media_enable(self, p):
        from .broll_run import load_settings, save_settings
        session = self._need_session()
        media_id = p.get('media_id')
        entry = self._visible_media().get(media_id) if isinstance(media_id, str) else None
        if entry is None or entry.role != 'screencast' or type(p.get('enabled')) is not bool:
            raise RpcError(INVALID_PARAMS, 'media_id must be a screencast in the media bin, and enabled true or false')
        settings = load_settings(session.project, self._effective_sections() if self._last is not None else None)
        off = [media_id for media_id in settings.get('screencasts_off', []) if media_id != entry.id]
        save_settings(session.project, {**settings, 'screencasts_off': off if p['enabled'] else [*off, entry.id]})
        return self.m_media_list({})

    def _prepare_media(self, p):
        from .broll_media import prepare_screencast
        from .broll_run import switched_off
        session = self._need_session()
        vocabulary = tuple(session.vocabulary)
        ids = p.get('media_ids')
        if (not isinstance(ids, list) or any(not isinstance(media_id, str) or not media_id
                                             for media_id in ids)):
            raise RpcError(INVALID_PARAMS, 'media_ids must be a list of media IDs')
        results, off = [], switched_off(session.project)
        for media_id in dict.fromkeys(ids):
            self._cancel.check()
            entry = self._visible_media().get(media_id)
            if entry is None or entry.role != 'screencast' or not entry.asset.has_audio or media_id in off:
                continue
            def progress(status):
                self._media_progress[media_id] = status
                self._notify('media.progress', {key: value for key, value in status.items()
                                               if key not in {'words', 'regions'}})
            try:
                results.append(prepare_screencast(session.project, entry, self._engine,
                                                  session.model, self._cancel, progress, vocabulary))
            except Cancelled:
                self._media_progress.pop(media_id, None)
                progress(self._media_status(entry, vocabulary))
                raise
            finally:
                self._media_progress.pop(media_id, None)
        return {'media': results}

    def m_shorts_ideas(self, p):
        from .shorts import ideas_reply, load_ideas
        session = self._need_session()
        try:
            return ideas_reply(load_ideas(session.project), self._sequence(), session.history.revision,
                               {item['id'] for item in load_sequences(session.project)})
        except ValueError as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc

    def m_shorts_create(self, p):
        from . import shorts
        idea_id = p.get('idea_id')
        if set(p) - {'idea_id', 'sequence', 'layout'} or not isinstance(idea_id, str) or not idea_id:
            raise RpcError(INVALID_PARAMS, 'shorts.create needs an idea_id and accepts an optional layout')
        layout = p.get('layout', DEFAULT_SHORTS_LAYOUT)
        if not isinstance(layout, str) or layout not in SHORTS_LAYOUTS:
            raise RpcError(INVALID_PARAMS, f'The Shorts layout must be one of: {", ".join(SHORTS_LAYOUTS)}')
        self._refuse_while_job(self._SHORT_BUILD_SAFE_JOBS)
        if self._session is None or self._source is None:
            raise RpcError(NO_TIMELINE, "Open the project first.")
        project, generation = self._session.project, self._session.history.source_generation
        try:
            data = shorts.load_ideas(project)
        except ValueError as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc
        idea = next((idea for idea in data['ideas'] if idea['id'] == idea_id), None)
        if idea is None:
            raise RpcError(INVALID_PARAMS, f"No idea {idea_id} in this project.")
        names = {item['id']: item['name'] for item in load_sequences(project)}
        if reason := shorts.refuse_build(idea, self._source.st.by_id, shorts.digest_context(self._source, generation),
                                         generation, names):
            raise RpcError(INVALID_EDIT, reason)
        sequence_id = sequences.new_id()
        shorts.mark_built(project, idea_id, sequence_id)
        return self._add_sequence(shorts.short_start_op(idea, self._source.st.script_sha, generation,
                                                        self._source.st.by_id),
                                  idea['title'][:100], sequences.TALL, {"on": True, "style": "default"}, sequence_id,
                                  shorts_layout=layout)

    def _short_worker(self, sequence):
        child = Server(_Silent(), self._model, self._engine)
        child._cancel = _ShortBuildCancel(self._state_lock)
        child._features = set(self._features)
        session = self._session
        child._session = SimpleNamespace(
            project=session.project, script=session.script, inputs=tuple(session.inputs), model=session.model,
            vocabulary=session.vocabulary, sequence=sequence, history=load_history(session.project, sequence),
            bin=deepcopy(session.bin), graphics_state=None, graphics_linked=None, template=session.template)
        child._source = deepcopy(self._source)
        return child

    def _start_short_fill(self, rid, p):
        from . import shorts
        if self._session is None or self._source is None:
            raise RpcError(NO_TIMELINE, "Open the project first.")
        timeout = p.get('timeout', 3600)
        if (not isinstance(p.get('provider'), str) or not p['provider'] or not isinstance(p.get('model'), str) or not p['model']
                or any(p.get(k) is not None and not isinstance(p[k], str) for k in ('effort', 'executable'))
                or type(timeout) not in (int, float) or not 0 < timeout <= 86400):
            raise RpcError(INVALID_PARAMS, 'Choose a provider, a model, and a valid time limit.')
        sequence, project = p.get('sequence'), self._session.project
        entry = next((item for item in load_sequences(project) if item['id'] == sequence), None)
        try:
            ideas = shorts.load_ideas(project)['ideas']
        except ValueError as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc
        if (sequence == MAIN or entry is None or (entry['width'], entry['height']) != sequences.TALL
                or not any((idea.get('built') or {}).get('sequence') == sequence for idea in ideas)):
            raise RpcError(INVALID_PARAMS, NOT_A_BUILT_SHORT)
        if sequence == self._sequence():
            raise RpcError(INVALID_EDIT, "Close this short before building it.")
        if job := self._timeline_job or self._job_running(self._SHORT_BUILD_SAFE_JOBS):
            raise RpcError(BUSY, f"{job[0].upper()}{job[1:]} is running. Wait for it to finish.")
        if sequence in self._builds:
            raise RpcError(BUSY, "This short is already being built.")
        if len(self._builds) >= MAX_SHORT_BUILDS:
            raise RpcError(BUSY, "Three shorts are already being built.")
        self._builds[sequence] = self._short_worker(sequence)
        try:
            threading.Thread(target=self._short_fill_job, args=(rid, sequence, p), daemon=True).start()
        except RuntimeError:
            self._builds.pop(sequence)
            raise

    @staticmethod
    def _short_idea(project, sequence):
        from .shorts import load_ideas
        return next(idea for idea in load_ideas(project)['ideas'] if (idea.get('built') or {}).get('sequence') == sequence)

    def _short_fill_job(self, rid, sequence, p):
        from .shorts import record_fill
        child = self._builds[sequence]
        project = child._session.project
        options = {k: p[k] for k in ('provider', 'model', 'effort', 'executable', 'timeout') if k in p}
        filling = False
        try:
            child._open_sequence(child._source, time.perf_counter(), shared=False)
            sections, slots = child._whole_sequence()
            section_ids = [s.id for s in sections if any(slot.section_id == s.id for slot in slots)]
            if not section_ids:
                raise RpcError(INVALID_PARAMS, "This short has no narration to fill.")
            filling = True
            fill = child._run_broll({'section_ids': section_ids, **options})['broll']
            if any(r.get('clips') for r in fill['results']):
                if not child._cancel.cancelled():
                    self._notify('shorts.fill.step', {'sequence': sequence, 'step': 'framing'})
                try:
                    child._run_camera({'fill_run_id': fill['run_id'], 'revision': fill['revision'], **options})
                except Exception:
                    pass
        except Exception as exc:
            cancelled = (isinstance(exc, Cancelled) or isinstance(exc, RpcError) and exc.code == CANCELLED
                         or child._cancel.cancelled())
            if not filling:
                text = exc.message if isinstance(exc, RpcError) else str(exc)
                self._record_short(record_fill, project, sequence, {'status': 'cancelled' if cancelled else 'failed',
                                                                    'clips': 0, 'cost': {},
                                                                    'error': None if cancelled else text})
        finally:
            child._waveform_pool.shutdown(wait=False)
            child._audio_pool.shutdown(wait=False)
            with self._state_lock:
                self._builds.pop(sequence)
                try:
                    built = self._short_idea(project, sequence)['built']
                    self._respond(rid, result={'sequence': sequence, 'built': built})
                except (StopIteration, ValueError, OSError) as exc:
                    self._respond(rid, error={'code': INTERNAL_ERROR, 'message': f'The short could not be read: {exc}'})

    def m_shorts_fill_cancel(self, p):
        with self._state_lock:
            workers = list(self._builds.values())
        for child in workers:
            child._cancel.cancel()
        return {"cancelled": len(workers)}

    def _shorts_inputs(self):
        from .shorts import audible_narration, digest_context, narration_sentences, refuse_narration, sentence_edges, take_envelope
        with self._state_lock:
            session, last = self._need_session(), self._need_last()
            w, h = self._size(last)
            if w <= h:
                raise RpcError(INVALID_EDIT, "Find shorts works on a wide sequence.")
            layout = getattr(last, 'layout', None)
            intro = {e.asset.id for e in last.media.values() if e.role == 'intro'}
            if message := refuse_narration(layout, last.segments, last.assets, intro):
                raise RpcError(INVALID_EDIT, message)
            generation = session.history.source_generation
            snap = SimpleNamespace(
                project=session.project, sequence=self._sequence(), revision=session.history.revision,
                source_generation=generation, corrections=deepcopy(getattr(last, 'corrections', [])),
                narration=audible_narration(layout, last.segments), assets=last.assets, script_sha=last.ctx.script_sha,
                spoken=last.st.spoken_by_asset, digest=digest_context(self._source, generation),
                media=self._visible_media(last.media), sections=self._effective_sections())
            try:
                snap.sentences = narration_sentences(layout, last.segments, last.st.corrected, intro)
            except ValueError as exc:
                raise RpcError(INVALID_EDIT, str(exc)) from exc
        if not snap.sentences:
            raise RpcError(INVALID_EDIT, "No audible narration is left to choose from.")
        envelopes = {}
        for aid in dict.fromkeys(a for s in snap.sentences for a in (s.first_word[0], s.last_word[0])):
            envelopes[aid] = take_envelope(snap.assets[aid], snap.spoken.get(aid, []))
            if envelopes[aid] is None:
                raise RpcError(INVALID_EDIT, f"The sound of {snap.assets[aid].filename} cannot be read.")
        snap.sentences = sentence_edges(snap.sentences, snap.spoken, envelopes,
                                        {aid: a.duration_s for aid, a in snap.assets.items()})
        return snap

    def _shorts_screencasts(self, snap):
        from .broll_media import screencast_status
        from .broll_run import MAX_MAP_CHARS, MAX_TRANSCRIPT_CHARS, switched_off, transcript_text
        from .footage_map import load_maps, map_text
        session, off = self._need_session(), switched_off(snap.project)
        media = {k: e for k, e in snap.media.items() if e.role == 'screencast' and e.asset.id not in off}
        maps = load_maps(snap.project, media)
        statuses = {e.asset.id: screencast_status(snap.project, e, self._engine, session.model, session.vocabulary)
                    for e in media.values()}
        sources = {aid: s for aid, s in statuses.items()
                   if s['readiness'] == 'ready' and s['words'] or s['readiness'] == 'no_audio' and aid in maps}
        transcript = transcript_text(sources, snap.assets)
        if len(transcript) > MAX_TRANSCRIPT_CHARS:
            raise RpcError(INVALID_EDIT, f'Screencast transcripts total {len(transcript):,} characters, over the '
                                         f'{MAX_TRANSCRIPT_CHARS:,} limit. Remove screencasts you do not need and try again.')
        footage = map_text({aid: maps[aid] for aid in sources if aid in maps}, snap.assets)
        if len(footage) > MAX_MAP_CHARS:
            raise RpcError(INVALID_EDIT, f'Footage maps total {len(footage):,} characters, over the {MAX_MAP_CHARS:,} limit. '
                                         'Switch off screencasts you do not need and try again.')
        return {"transcripts": transcript, "maps": footage}

    def _find_shorts(self, p):
        from . import shorts
        if (set(p) - {'notes', 'provider', 'model', 'effort', 'executable', 'timeout'}
                or not isinstance(p.get('provider'), str) or not p['provider']
                or not isinstance(p.get('model'), str) or not p['model']
                or not isinstance(p.get('notes', ''), str) or len(p.get('notes', '')) > 4000):
            raise RpcError(INVALID_PARAMS, 'Find shorts needs a provider, a model and notes of at most 4000 characters')
        snap = self._shorts_inputs()
        context = {"notes": p.get('notes', ''),
                   "sections": [{"title": section.title,
                                 "sentences": [s.number for s in snap.sentences if s.span_id in section.span_ids]}
                                for section in snap.sections],
                   "sentences": shorts.prompt_lines(snap.sentences),
                   "screencasts": self._shorts_screencasts(snap)}
        submissions, kept = 0, None

        def call_tool(name, args):
            nonlocal submissions, kept
            submissions += 1
            if submissions > shorts.MAX_SUBMISSIONS:
                raise ValueError("Too many attempts. Stop now.")
            resolved, errors = shorts.resolve_ideas(args.get('ideas'), snap.sentences, snap.narration, snap.assets)
            if resolved is not None:
                kept = resolved
            return {"content": [{"type": "text", "text": json.dumps({"valid": resolved is not None, "errors": errors})}]}

        result = shorts.run_provider(p['provider'], shorts.FIND_PROMPT + "\n\n" + json.dumps(context, ensure_ascii=False),
                                     [shorts.find_tool()], call_tool, model=p['model'], executable=p.get('executable'),
                                     effort=p.get('effort'), timeout=p.get('timeout', 1800), cancel=self._cancel)
        if kept is None:
            raise RpcError(INVALID_EDIT, "The AI ended without a valid list of ideas.")
        run_id = shorts.new_id('r')
        ideas = []
        for idea in kept:
            ranges = [r for piece in idea['pieces'] for r in piece['ranges']]
            fixes = shorts.overlapping_corrections(snap.corrections, ranges)
            ideas.append({"id": shorts.new_id('i'), "run": run_id, **idea,
                          "source": {"sequence": snap.sequence, "revision": snap.revision},
                          "script_sha": snap.script_sha, "source_generation": snap.source_generation,
                          "corrections": fixes,
                          "takes": {r['asset_id']: snap.assets[r['asset_id']].sha256 for r in ranges},
                          "digest": shorts.word_digest(snap.digest, ranges, fixes), "built": None})
        run = {"id": run_id, "at": shorts.now(), "sequence": snap.sequence, "revision": snap.revision,
               "provider": p['provider'], "model": p['model'], "notes": p.get('notes', ''),
               "attempts": submissions, "cost": shorts.run_cost(result)}
        listed = {item['id'] for item in load_sequences(snap.project)}
        data = shorts.add_run(snap.project, run, ideas, listed)
        return shorts.ideas_reply(data, self._sequence(), self._need_session().history.revision, listed)

    def m_footage_estimate(self, p):
        from .footage_map import estimate
        return estimate(self._need_session().project, self._visible_media().values(), p.get('provider', 'claude'))

    def m_footage_read(self, p):
        from .broll_media import source_problem
        from .footage_map import grid, map_text, read_map
        session, media_id = self._need_session(), p.get('media_id')
        entry = self._visible_media().get(media_id) if isinstance(media_id, str) else None
        if entry is None or entry.role != 'screencast':
            raise RpcError(INVALID_PARAMS, 'media_id must be a screencast in the media bin')
        asset = entry.asset
        stretches = read_map(session.project, asset)
        done = sum(stretch['end_s'] - stretch['start_s'] for stretch in stretches)
        state = 'mapped' if len(stretches) == len(grid(asset.duration_s)) else 'partial' if stretches else 'none'
        entries = [item for stretch in stretches for item in stretch['entries']]
        text = map_text({asset.id: entries}, {asset.id: asset}, readable=True)
        if state == 'partial':
            text = 'This footage is partly mapped. Only saved parts are shown.\n\n' + text
        elif not stretches:
            problem = source_problem(asset)
            text = problem[1].rstrip('.') + '.' if problem else 'This footage has not been mapped yet.'
        return {'state': state, 'done_s': done, 'duration_s': asset.duration_s, 'text': text}

    def _map_footage(self, p):
        from .footage_map import map_footage
        session, executable, provider = self._need_session(), p.get('executable'), p.get('provider', 'claude')
        if provider not in ('claude', 'codex'):
            raise RpcError(INVALID_PARAMS, 'provider must be claude or codex')
        if executable is not None and (not isinstance(executable, str) or not executable):
            raise RpcError(INVALID_PARAMS, 'executable must be the path of the claude or codex tool')
        ids, most = p.get('media_ids'), p.get('stretches')
        if ids is not None and (not isinstance(ids, list) or not all(isinstance(media_id, str) for media_id in ids)):
            raise RpcError(INVALID_PARAMS, 'media_ids must be a list of media ids')
        if most is not None and (type(most) is not int or most < 0):
            raise RpcError(INVALID_PARAMS, 'stretches must be a whole number')
        entries = [entry for entry in self._visible_media().values() if ids is None or entry.id in ids]
        return map_footage(session.project, entries, self._cancel,
                           lambda event: self._notify('footage.progress', event), executable, most, provider)

    def _visible_media(self, media=None):
        media = self._active_media()[0] if media is None else media
        media_bin = getattr(self._session, 'bin', None)
        return media if media_bin is None else visible_media(media, media_bin)

    def _size_media(self, last):
        media = getattr(last, 'media', {})
        return (media if self._has('talking_head') else self._visible_media(media)).values()

    def _rebuild_after_bin_change(self, media_bin):
        self._session.bin = media_bin
        last = self._last
        if last is None:
            return
        last.hidden_assets = _hidden_assets(media_bin)
        last.ctx = replace(last.ctx, initial_media=media_bin.entries)
        last.checkpoint = (None, None)
        self._reapply()

    def m_media_add(self, p):
        self._need_last()
        session = self._session
        paths, role = p.get('paths'), p.get('role')
        if (not isinstance(paths, list) or not paths
                or any(not isinstance(path, str) or not path for path in paths)):
            raise RpcError(INVALID_PARAMS, 'paths must be a nonempty list of source paths')
        try:
            requested = {str(Path(path).expanduser().resolve()) for path in paths}
            failed = [entry for entry in session.bin.entries.values()
                      if entry.asset.path in requested and (source_problem(entry.asset) or ('',))[0] == 'failed']
            replaced = {entry.id: entry.asset.filename for entry in failed
                        if (ingest.external_asset(entry.asset.path, TIMEBASE, allow_audio=True) if entry.role == 'audio'
                            else ingest.external_asset(entry.asset.path, TIMEBASE)).sha256 != entry.asset.sha256}
            edits = replaced and ''.join(path.read_text() for item in load_sequences(session.project)
                                         if (path := sequence_path(session.project, item['id'], EDITS)).exists())
            if names := [name for key, name in replaced.items() if json.dumps(key) in edits]:
                raise RpcError(INVALID_PARAMS, f"{', '.join(names)} changed on disk but the cut still uses the old recording. "
                                               'Put the old file back, or save the new recording under a new name and add that.')
            visible = {key: entry for key, entry in self._visible_media().items() if key not in replaced}
            entries = [entry if entry.id in replaced else session.bin.entries.get(entry.id, entry)
                       for entry in register_media(paths, role, visible, TIMEBASE, session.inputs, session.template)]
            _validate_membership(entries, visible)
        except (ValueError, OSError) as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc
        if not entries:
            return self._edit_result()
        added = {entry.id: entry for entry in entries}
        self._rebuild_after_bin_change(change_bin(session.project, lambda b: Bin(
            b.entries | {key: entry for key, entry in added.items() if key not in b.entries or key in replaced},
            b.hidden - added.keys())))
        intro = next((entry for entry in entries if entry.role == 'intro'), None)
        clips = self._last.layout['clips'] if self._last.layout else []
        if intro and (any(segment.asset_id == intro.asset.id for segment in self._last.segments)
                      or any(clip['asset_id'] == intro.asset.id for clip in clips)):
            return self._edit_result()
        placement = intro and self._intro_placement(intro)
        if not placement:
            return self._edit_result()
        try:
            return self.m_edits_apply(placement)
        except RpcError as exc:
            raise RpcError(exc.code, f'{exc.message} {intro.asset.filename} is in Media; '
                                     'drag it onto the talking-head track to place it.') from exc

    def _intro_placement(self, entry):
        placement = intro_operation(entry, self._effective_sections(), self._last.segments,
                                    self._session.history.next_id, self._broll_words(), TIMEBASE)
        if placement and self._section_document() is not None and 'intro_split' in placement:
            split = placement['intro_split']
            anchor = next(clip for clip in self._last.segments if clip.seg_id == placement['after_seg_id'])
            if anchor.kind == 'speech':
                split['right_span_id'] = anchor.span_id
        return placement and {**placement, 'move_overlays': True}

    def m_media_hide(self, p):
        self._need_last()
        media_id = p.get('media_id')
        if not isinstance(media_id, str) or media_id not in self._visible_media():
            raise RpcError(INVALID_PARAMS, 'media_id must be a file in the media tab')
        entry = self._visible_media()[media_id]
        self._rebuild_after_bin_change(change_bin(self._session.project, lambda b: Bin(
            b.entries | {media_id: b.entries.get(media_id, entry)}, b.hidden | {media_id})))
        return self._edit_result()

    def m_motion_graphics_import(self, p):
        self._first_only("The graphics import")
        folder = p.get('folder')
        before = _published_files(folder) if p.get('staged') is not None else {}
        result = self._import_graphics(p)
        after = _published_files(folder)
        if any(after.get(name) != stat for name, stat in before.items()):
            result['motion_graphics']['note'] = GRAPHICS_REPLACED
        return result

    def _import_graphics(self, p):
        from .broll_timeline import edited_overlay_ids
        from .motion_graphics import (encode_facts, imported_clips, load_record, numbered_files,
                                      read_render_folder, record_facts, scene_clips, untouched, update_record,
                                      write_record)
        from .graphics_publish import check_staged, publish, recover
        last, session = self._need_takes(), self._session
        folder, staged = p.get('folder'), p.get('staged')
        source = staged if staged is not None else folder
        if (not isinstance(folder, str) or not Path(folder).is_absolute()
                or not isinstance(source, str) or not Path(source).is_absolute() or not Path(source).is_dir()):
            raise RpcError(INVALID_PARAMS, 'folder must be an absolute path to a render folder')
        if staged is not None:
            if Path(staged).resolve() != Path(folder).resolve().with_name(Path(folder).name + '.staging'):
                raise RpcError(INVALID_PARAMS, 'staged must be the folder named like the render folder plus .staging, next to it')
            staged = source = str(Path(staged).resolve())
        try:
            recover(session.project)
            if staged is not None:
                check_staged(Path(staged))
            files, scenes = numbered_files(source), read_render_folder(source)
            record, by_source = update_record(load_record(session.project), Path(folder).resolve(), files,
                                              [entry for entry in session.bin.entries.values()
                                               if entry.role == 'motion_graphics'], TIMEBASE)
        except (ValueError, OSError) as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc
        if staged is not None and (late := sorted(set(_folded(Path(staged))) & set(self._placed_scenes(Path(folder))))):
            import shutil
            shutil.rmtree(staged, ignore_errors=True)
            raise RpcError(INVALID_PARAMS, f"{', '.join(late)} {'were' if len(late) > 1 else 'was'} placed after this "
                                           f"render started; the staged graphics were discarded. Render again.")
        facts = record_facts(record)
        ctx = replace(last.ctx, graphics=facts)
        replayed, checkpoint = last.checkpoint
        shown = (replay_edits(last.base, [], ctx, start=checkpoint) if replayed is session.history
                 else replay_edits(last.base, session.history.active, ctx))
        operations = session.history.active
        edited = edited_overlay_ids(operations)
        imported, entries, stale, placed, kept = imported_clips(operations), [], [], set(), set()
        for asset in by_source.values():
            if asset.id not in shown.media:
                entries.append(MediaEntry(asset.id, 'motion_graphics', asset))
            elif not untouched(asset, imported.get(asset.id, []), shown.overlays, shown.layout, shown.assets, TIMEBASE, edited):
                kept.add(asset.id)
                continue
            stale.extend(clip.clip_id for clip in shown.overlays
                         if clip.kind == 'motion_graphics' and clip.asset_id == asset.id)
            placed.add(asset.id)
        added = {entry.id: entry for entry in entries}
        unhidden = {key for key in session.bin.hidden if session.bin.entries[key].asset.id in placed}
        if added:
            ctx = replace(ctx, initial_media={**session.bin.entries, **added})
        from .tracks import default_layout
        timing_layout = deepcopy(shown.layout or default_layout(shown.segments, shown.overlays, shown.assets, TIMEBASE))
        timing_layout['clips'] = [clip for clip in timing_layout['clips']
                                  if clip['origin_id'] not in stale]
        from .keep_mode import unedited_clips
        from .screencast_update import screencast_clips
        views = screencast_clips(shown.layout, shown.overlays, shown.media.values())
        eligible = unedited_clips(session.project, session.history, views, layout=shown.layout)
        edits = [inner for op in operations
                 for inner in (op['ops'] if op['kind'] == 'group' else [op])
                 if inner['kind'] in {*OVERLAY_KINDS, 'timeline_edit'}]
        steps = [step for edit in edits for step in (edit['steps'] if edit.get('action') == 'batch' else [edit])]
        hand = {identity.removeprefix('audio:').removeprefix('overlay:') for step in steps
                for identity in [step.get('clip_id'), *step.get('clip_ids', [])] if identity}
        screencasts = [clip for clip in shown.overlays if 'overlay:' + clip.clip_id in eligible
                      and not any(clip.clip_id == identity or clip.clip_id.startswith((identity + ':', identity + '~'))
                                  for identity in hand)]
        clips = scene_clips([scene for scene in scenes if by_source[scene.path].id in placed], by_source,
                            session.history.next_id, TIMEBASE, layout=timing_layout,
                            screencasts=screencasts, assets=shown.assets)
        stale.extend(clip.clip_id for clip in clips if clip.kind == 'screencast')
        counts = {'placed': sum(clip.kind == 'motion_graphics' for clip in clips), 'kept': len(kept), 'overwritten': 0,
                  'gaps': len(files) - len(scenes),
                  'removed': sum(scene['asset'] is None and scene['asset_id'] in shown.checkpoint.media
                                 for scene in record['folders'][str(Path(folder).resolve())]['scenes'].values())}
        published = []

        def footprint(state):
            return {clip['id']: (clip['asset_id'], clip['track_id'], clip['start_frame'], clip['duration_frames'])
                    for clip in self._track_layout(state)['clips'] if clip['asset_id'] in kept}

        def commit(trial):
            from .tracks import label
            old, new = footprint(shown), footprint(trial)
            overwritten = len({spot[0] for identity, spot in old.items() if new.get(identity) != spot})
            counts.update(kept=len(kept) - overwritten, overwritten=overwritten)
            before, after = self._track_layout(last), trial.layout or {'clips': []}
            for item in before['tracks']:
                lane = [sorted((c for c in layout['clips'] if c['track_id'] == item['id']), key=lambda c: c['id'])
                        for layout in (before, after)]
                if item['locked'] and lane[0] != lane[1]:
                    raise RpcError(INVALID_EDIT, f"{label(before['tracks'], item)} is locked. Unlock it before importing graphics.")
            self._cancel.commit(lambda: publish(session.project, Path(folder).resolve(), Path(staged), record)
                                if staged is not None else write_record(session.project, record))
            published.append(True)
            if added or unhidden:
                session.bin = change_bin(session.project, lambda b: Bin({**b.entries, **added}, b.hidden - unhidden))
                last.hidden_assets = _hidden_assets(session.bin)

        with self._publish():
            previous, history, last.ctx = last.ctx, session.history, ctx
            if added:
                last.checkpoint = (None, None)
            try:
                if not (entries or clips or stale or shown.behind):
                    commit(shown)
                    if last.behind:
                        self._reapply()
                    return {**self._edit_result(), 'motion_graphics': {**counts, 'status': 'placed'}}
                result = self.m_edits_apply({'kind': 'media_add', 'entries': [asdict(entry) for entry in entries],
                                             'clips': [asdict(clip) for clip in clips], 'remove_clip_ids': stale,
                                             'graphics': encode_facts(facts)}, before_save=commit)
            except Exception as exc:
                if not published:
                    last.ctx = previous
                    if isinstance(exc, OSError):
                        raise RpcError(INVALID_PARAMS, f'The graphics could not be published: {exc}') from exc
                    raise
                if session.history is history:
                    last.ctx = replace(last.ctx, initial_media=session.bin.entries)
                    self._reapply()
                    return {**self._edit_result(), 'motion_graphics': {**counts, 'placed': 0, 'kept': 0, 'overwritten': 0,
                                                                       'status': 'published_not_placed',
                                                                       'reason': str(exc)}}
                raise
            result['motion_graphics'] = {**counts, 'status': 'placed'}
            return result

    def _linked_folder(self) -> str | None:
        try:
            linked = json.loads((Path(self._need_session().project) / 'project.json').read_text()).get('videoFolder')
        except (OSError, ValueError, AttributeError):
            return None
        return linked if isinstance(linked, str) else None

    def _open_adapter(self, linked):
        from .graphics_adapter import Refused, open_adapter
        try:
            return open_adapter(linked)
        except Refused as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc

    def _graphics_adapter(self):
        return self._open_adapter(self._linked_folder())

    def _graphics_list(self, linked):
        session = self._need_session()
        return session.graphics_state if session.graphics_linked == linked else None

    def _placed_scenes(self, published: Path) -> list[str]:
        from .motion_graphics import scene_name
        last, published = self._need_last(), published.resolve()
        used = {c['asset_id'] for c in self._track_layout(last)['clips']}
        return sorted({name.removesuffix('__hint') for asset_id in used if (asset := last.assets.get(asset_id))
                       and Path(asset.path).resolve().parent == published and (name := scene_name(asset.path))})

    def _hand_edited_scenes(self) -> set[str]:
        from .broll_timeline import edited_overlay_ids
        from .motion_graphics import imported_clips, scene_name, untouched
        last, operations = self._need_last(), self._need_session().history.active
        published = self._graphics_adapter().published.resolve()
        placed = set(self._placed_scenes(published))
        imported, edited = imported_clips(operations), edited_overlay_ids(operations)
        return {name for asset in last.assets.values()
                if Path(asset.path).resolve().parent == published
                and (name := (scene_name(asset.path) or '').removesuffix('__hint')) in placed
                and not untouched(asset, imported.get(asset.id, []), last.overlays, last.layout, last.assets, TIMEBASE, edited)}

    def m_graphics_placed(self, p):
        return {'placed': self._placed_scenes(self._graphics_adapter().published)}

    def m_graphics_state(self, p):
        linked = self._linked_folder()
        state = self._graphics_list(linked)
        ticket = self._graphics_state.request()
        return {'state': state, 'refreshing': self._graphics_state.running, 'linked': linked, 'ticket': ticket}

    def m_graphics_preview_start(self, p):
        self._first_only("The graphics preview")
        from .graphics_adapter import Refused
        from .graphics_preview import DevServer
        adapter = self._graphics_adapter()
        if self._preview is None or self._preview.proc is None or self._preview.adapter.repo != adapter.repo:
            if self._preview is not None:
                self._preview.stop()
            self._preview = DevServer(adapter, self._notify, self._graphics_state.request)
        try:
            return self._preview.start()
        except Refused as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc

    def m_graphics_preview_stop(self, p):
        if self._preview is None:
            return {"stopped": False}
        self._preview.stop()
        self._preview = None
        return {"stopped": True}

    def m_graphics_migrate(self, p):
        self._first_only("The graphics migration")
        from .graphics_adapter import Refused
        from .graphics_run import Run
        adapter = self._graphics_adapter()
        if not graphics_jobs.claim(adapter.repo, 'migration'):
            raise RpcError(INVALID_PARAMS, graphics_jobs.busy(adapter.repo))
        lock = adapter.lock('migration', uuid.uuid4().hex)
        try:
            lock.acquire()
            brief = Path(self._write_brief(Path(self._session.project) / 'graphics' / 'migration')['json_path'])
        except BaseException as exc:
            if lock.fd is not None:
                lock.release()
            graphics_jobs.release(adapter.repo)
            if isinstance(exc, Refused):
                raise RpcError(INVALID_PARAMS, str(exc)) from exc
            raise

        def after():
            graphics_jobs.release(adapter.repo)
            self._graphics_state.request()

        self._migration = Run()
        threading.Thread(target=graphics_state.migrate, daemon=True,
                         args=(adapter, lock, brief, self._notify, after, self._migration)).start()
        return {'started': True}

    def m_graphics_setup(self, p):
        self._first_only("The motion graphics setup")
        from .graphics_run import Run
        from .graphics_setup import set_up
        project = Path(self._need_session().project)
        if self._setup is not None and self._setup[1].is_alive():
            raise RpcError(INVALID_PARAMS, "Motion graphics are already being set up.")
        run = Run()
        thread = threading.Thread(target=set_up, daemon=True, args=(project, self._linked_folder(), self._notify, run))
        self._setup = (run, thread)
        thread.start()
        return {'started': True}

    def m_graphics_look(self, p):
        linked = self._linked_folder()
        adapter = self._open_adapter(linked)
        self._graphics_job_call(adapter.pick_look, p.get('name'))
        (self._graphics_list(linked) or {}).update(adapter.looks())
        self._graphics_state.request()
        return {'look': p['name']}

    def _stop_setup(self):
        from .graphics_run import stop_group
        if self._setup is None:
            return
        (run, thread), self._setup = self._setup, None
        run.stopping = True
        if run.proc is not None and run.proc.poll() is None:
            stop_group(run.proc)
        thread.join(10)

    def _graphics_job_call(self, call, *args):
        from .graphics_adapter import Refused
        try:
            return call(*args)
        except Refused as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc

    def m_graphics_jobs(self, p):
        chat_id = p.get('chat_id')
        return {'jobs': graphics_jobs.records(self._need_session().project, chat_id if isinstance(chat_id, str) else None)}

    def m_graphics_job_stop(self, p):
        return {'job': self._graphics_job_call(graphics_jobs.stop, self._need_session().project, p.get('job_id'))}

    def m_graphics_job_undo(self, p):
        self._first_only("Undoing a graphics job")
        if not isinstance(p.get('job_id'), str):
            raise RpcError(INVALID_PARAMS, 'graphics.job.undo takes job_id')
        return {'job': self._graphics_job_call(graphics_jobs.undo, graphics_jobs.context(self), None, p['job_id'])}

    def m_graphics_job_choose(self, p):
        self._first_only("Choosing for a graphics job")
        return {'job': self._graphics_job_call(graphics_jobs.choose, p.get('job_id'), p.get('choice_id'), p.get('option'))}

    def m_graphics_discard_unfinished(self, p):
        self._first_only("Discarding unfinished graphics")
        expected = p.get('id')
        return {'discarded': self._graphics_job_call(graphics_jobs.discard_unfinished, self._graphics_adapter(),
                                                     p.get('confirm'), expected if isinstance(expected, str) else None)}

    def _linked_adapter(self):
        try:
            return self._graphics_adapter()
        except RpcError:
            return None

    def _close_graphics(self, reason=graphics_jobs.CLOSED, wait_s=0):
        from .graphics_run import stop_group
        try:
            graphics_jobs.shutdown(reason, wait_s)
        finally:
            migration, self._migration = self._migration, None
            if migration is not None:
                migration.stopping = True
                if migration.proc is not None and migration.proc.poll() is None:
                    stop_group(migration.proc)
            if self._preview is not None:
                self._preview.stop()
                self._preview = None

    def m_motion_graphics_recover(self, p):
        from .graphics_publish import recover
        recover(self._need_session().project)
        return {'ok': True}

    def m_broll_settings_get(self, p):
        from .broll_run import load_settings
        sections = self._effective_sections()
        settings = load_settings(self._need_session().project, sections)
        if self._section_document() is not None:
            ids = {section.id for section in sections}
            settings['selected_section_ids'] = [identity for identity in settings['selected_section_ids']
                                                if identity in ids]
        return settings

    def m_broll_settings_save(self, p):
        from .broll_run import load_settings, save_settings
        ids = {s.id for s in self._effective_sections()}
        try:
            previous = load_settings(self._need_session().project)
            value = {'notes': p.get('notes'), 'selected_section_ids': p.get('selected_section_ids')
                     if self._sequence() == MAIN else previous['selected_section_ids']}
            if 'include_talking_head' in p or 'include_talking_head' in previous:
                value['include_talking_head'] = p.get('include_talking_head', previous.get('include_talking_head', True))
            if 'hide_head_on_zooms' in p or 'hide_head_on_zooms' in previous:
                value['hide_head_on_zooms'] = p.get('hide_head_on_zooms', previous.get('hide_head_on_zooms'))
            if 'screencasts_off' in previous:
                value['screencasts_off'] = previous['screencasts_off']
            if (self._sequence() == MAIN and isinstance(value['selected_section_ids'], list)
                    and any(s not in ids for s in value['selected_section_ids'])):
                raise ValueError('Unknown selected section')
            return save_settings(self._need_session().project, value)
        except (ValueError, TypeError) as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc

    def _section_document(self):
        from .section_script import read_document
        try:
            return read_document(self._need_session().project)
        except (ValueError, OSError) as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc

    def _whole_sequence(self):
        last, sequence = self._need_last(), self._sequence()
        return whole_sequence_section(f'sequence:{sequence}', self._sequence_name(sequence),
                                      narration_segments(getattr(last, 'layout', None), last.segments), TIMEBASE,
                                      self._words(last))

    def _effective_sections(self, data=None):
        from .section_script import sections_for
        if self._sequence() != MAIN:
            return self._whole_sequence()[0]
        data = self._section_document() if data is None else data
        return self._need_last().ctx.sections if data is None else sections_for(data)

    def m_script_replace(self, p):
        from .section_script import document
        self._need_last()
        session = self._need_session()
        path = p.get('path')
        if not isinstance(path, str) or not path or not Path(path).is_absolute():
            raise RpcError(INVALID_PARAMS, 'Choose an absolute Markdown script path')
        try:
            target = Path(session.project) / 'section-script.json'
            previous = target.read_bytes() if target.exists() else None
            source = Path(path)
            data = document(source.name, source.read_text(encoding='utf-8'))
            if not session.inputs and session.script:
                session.script = saved_script(session.project) or session.script
            if (not session.inputs and session.script
                    and Path(session.script).resolve().is_relative_to(Path(session.project).resolve())):
                script = Path(session.script).read_bytes()
                try:
                    atomic_write(session.script, data['text'])
                    target.unlink(missing_ok=True)
                    self._cancel.reset()
                    self._align()
                except BaseException:
                    atomic_write(session.script, script.decode('utf-8'))
                    if previous is not None:
                        atomic_write(target, previous.decode('utf-8'))
                    raise
                return self._edit_result()
            sections = self._effective_sections(data)
            result = self._edit_result()
            result.update(self._section_result(sections, data), capabilities=self._capabilities(sections, data))
            if (target.read_bytes() if target.exists() else None) != previous:
                raise ValueError('Section script changed during replacement')
            atomic_write(target, data)
        except (ValueError, OSError) as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc
        self._graphics_state.request()
        return result

    def _broll_words(self, sections=None, data=None):
        last = self._need_last()
        transcript = self._transcript(last)
        if self._sequence() != MAIN:
            return transcript.words
        data = self._section_document() if data is None else data
        if data is None and not self._session.history.source_generation:
            return transcript.words
        sections = self._effective_sections(data) if sections is None else sections
        key = ([section.span_texts for section in sections], transcript.streams)
        cached = self._match_cache
        if cached is None or cached[0] != key:
            from .section_script import clear_original_owners
            unowned = {aid: [clear_original_owners(word) for word in words]
                       for aid, words in transcript.streams.items()}
            cached = self._match_cache = (key, associate_source_words(sections, unowned))
        stream = cached[1]
        owners = {}

        def collect(original, associated):
            owners[id(original)] = associated.span_id
            for before, after in zip(original.original_words, associated.original_words):
                collect(before, after)

        for aid, words in transcript.streams.items():
            for original, associated in zip(words, stream[aid]):
                collect(original, associated)
        return [{**word, 'span_id': owners[id(transcript.origins[id(word)])]} for word in transcript.words]

    def _broll_slots(self, sections=None, data=None):
        if self._sequence() != MAIN:
            return self._whole_sequence()[1]
        last = self._need_last()
        data = self._section_document() if data is None else data
        sections = self._effective_sections(data) if sections is None else sections
        order = {segment.seg_id: index for index, segment in enumerate(last.segments)}
        segments = sorted((copy(clip) for clip in self._heard_narration(last)),
                          key=lambda clip: (order.get(clip.seg_id, len(order)), getattr(clip, 'timeline_start_frame', 0)))
        if data is not None:
            for clip in segments:
                if clip.kind == 'speech':
                    clip.kind, clip.span_id = 'source', None
        return section_slots(sections, segments, TIMEBASE, self._broll_words(sections, data))

    def _commit_guard(self, session, camera_assets=()):
        background = isinstance(self._cancel, _ShortBuildCancel)
        section_script = None if background else Path(session.project) / 'section-script.json'
        section_contents = section_script.read_bytes() if section_script is not None and section_script.exists() else None
        script = Path(session.script) if session.script else None
        script_contents = script.read_bytes() if script else None
        source_settings = (self._engine, session.model, tuple(session.vocabulary))
        short_media = ({entry.id for entry in self._need_last().media.values()
                        if entry.asset.id in camera_assets} if background and camera_assets else set())
        def guard():
            if section_script is not None:
                current_sections = section_script.read_bytes() if section_script.exists() else None
                if current_sections != section_contents:
                    raise ValueError('Section script changed since this run started')
            if (self._session is not session
                    or (self._engine, session.model, tuple(session.vocabulary)) != source_settings
                    or script is not None and (not script.is_file() or script.read_bytes() != script_contents)):
                raise ValueError('Script or source settings changed since this run started')
            if short_media and short_media.intersection(load_bin(session.project).hidden):
                raise ValueError('A screencast was removed from the media bin since this short started.')
        return guard

    def _plan_protected_clips(self, replaced_sections, on_cut=False):
        from .broll_run import span_frames, word_frames
        from .keep_mode import hand_clips, sentence_maps
        from .screencast_update import estimate_basis, screencast_clips, script_estimates, stale_clips
        last, session = self._need_last(), self._need_session()
        clips = hand_clips(last.layout, last.overlays)
        clips += [c for c in last.overlays if c.run_id and c.owner_section_id not in replaced_sections]
        if on_cut or not clips or not self._has_takes() or not session.script:
            return clips
        script = Path(session.script).read_bytes()
        basis = estimate_basis(session.project, script, self._section_document(), self._sequence())
        views = screencast_clips(last.layout, last.overlays, last.media.values())
        estimated = {v['id'].removeprefix('overlay:'): v for v in
                     stale_clips(session.project, views, basis, last.layout, session.history.active, self._sequence())
                     if v['origin'] == 'ai' and not basis['refusal'] and v['plan_sha256'] == basis['sha']}
        result = []
        for clip in clips:
            if clip.run_id and (estimate := estimated.get(clip.clip_id)) is not None:
                count = estimate['duration_frames']
                result.append(replace(clip, start_frame=estimate['start_frame'], duration_frames=count,
                                      speed=clip.speed*clip.duration_frames/count))
        clips = [c for c in clips if not c.run_id or c.clip_id not in estimated]
        if not clips:
            return result
        maps = sentence_maps(script_estimates(script.decode('utf-8')), span_frames(word_frames(self._broll_words())))
        if not maps:
            raise RpcError(INVALID_PARAMS, 'Build the cut again before planning around hand-placed footage')
        for clip in clips:
            for i, mapping in maps.items():
                lo, hi = max(clip.start_frame, mapping.real[0]), min(clip.end_frame, mapping.real[-1])
                if lo < hi:
                    a, b = math.floor(mapping.to_estimate(lo)), math.ceil(mapping.to_estimate(hi))
                    source_in = clip.source_in_s+(lo-clip.start_frame)*clip.speed/TIMEBASE
                    source_out = clip.source_in_s+(hi-clip.start_frame)*clip.speed/TIMEBASE
                    result.append(replace(clip, clip_id=f'{clip.clip_id}:span:{i}', start_frame=a, duration_frames=b-a,
                        source_in_s=source_in, source_out_s=source_out, speed=(source_out-source_in)*TIMEBASE/(b-a)))
        return result

    def _check_broll_tracks(self, section_ids=(), source_ids=None):
        from .broll_run import load_settings
        from .tracks import label
        last, session = self._need_last(), self._need_session()
        if last.layout is None:
            return
        targets = {'v2'}
        off = load_settings(session.project).get('screencasts_off', [])
        if any(e.role == 'screencast' and e.id not in off and e.asset.has_audio
               and (source_ids is None or e.asset.id in source_ids) for e in self._visible_media(last.media).values()):
            targets.add('a3')
        replacing = {c.clip_id for c in last.overlays if c.run_id and c.owner_section_id in section_ids}
        targets.update(c['track_id'] for c in last.layout['clips']
                       if c['origin_kind'] == 'overlay' and c['origin_id'] in replacing)
        for track in last.layout['tracks']:
            if track['locked'] and track['id'] in targets:
                raise RpcError(INVALID_PARAMS, f'{label(last.layout["tracks"], track)} is locked. Unlock it before planning coverage.')

    def _screencast_moves(self, protected=()):
        from .broll_run import span_frames, word_frames
        from .screencast_update import estimate_basis, plan_moves, screencast_clips, stale_clips
        last, session = self._need_takes(), self._need_session()
        basis = estimate_basis(session.project, Path(session.script).read_bytes() if session.script else None,
                               self._section_document(), self._sequence())
        views = screencast_clips(last.layout, last.overlays, last.media.values())
        stale = [c for c in stale_clips(session.project, views, basis, last.layout, session.history.active, self._sequence())
                 if c['id'] not in protected]
        locked = {t['id'] for t in last.layout['tracks'] if t['locked']} if last.layout is not None else set()
        words = word_frames(self._broll_words())
        unassigned = [(start, end) for start, end, _, span_id in words if span_id is None]
        moves, removals, report = plan_moves(views, stale, basis, span_frames(words), last.layout, last.assets,
                                            locked, last.ctx.sections, unassigned)
        return basis, stale, moves, removals, report

    def m_broll_stale(self, p):
        from .screencast_update import apply_update
        basis, stale, moves, removals, report = self._screencast_moves()
        last, data = self._need_last(), self._section_document()
        sections = self._effective_sections(data)
        op = dict(kind='screencast_update', run_id='preview', moves=moves, removals=removals,
                  report=report, effects=[], results=[], failed=[], elapsed_s=0)
        layout, overlays = apply_update(last.layout, last.overlays, op, last.assets, TIMEBASE, last.media.values(),
                                        self._stored_size())
        targets, _, _ = self._emphasis_targets(sections, self._broll_slots(sections, data), layout, overlays,
                                             'section_ids', [s.id for s in sections])
        return dict(refusal=basis['refusal'], snapshot=basis['snapshot'], stale=len(stale),
                    report=report, moves=len(report['moved']),
                    emphasis_targets={sid: [c.clip_id for c in clips] for sid, clips in targets.items()})

    def _emphasis_targets(self, effective, slots, layout, overlays, field, selected):
        from .broll_timeline import OverlayClip
        from .screencast_update import screencast_clips
        views = screencast_clips(layout, overlays, self._need_last().media.values())
        first = {s.id: min((slot.start_frame for slot in slots if slot.section_id == s.id), default=None) for s in effective}
        ordered = sorted((s for s in effective if first[s.id] is not None), key=lambda s: first[s.id])
        targets, neighbours, skipped = {}, [], []
        locked = {t['id'] for t in layout['tracks'] if t['locked']} if layout is not None else set()
        for view in views:
            section = next((s for s in reversed(ordered) if first[s.id] <= view['start_frame']), ordered[0] if ordered else None)
            chosen = view['id'] in selected if field == 'clip_ids' else section is not None and section.id in selected
            eligible = (view['origin'] == 'ai' and not view['effects'] and view['motion'] is None
                        and not view.get('keyframes') and view['track_id'] not in locked)
            clip = OverlayClip(view['id'], view['asset_id'], view['source_in_s'], view['source_out_s'],
                               view['start_frame'], view['duration_frames'], view['speed'],
                               effects=view['effects'], talking_head=view['talking_head'])
            if chosen and eligible and section is not None:
                targets.setdefault(section.id, []).append(clip)
            else:
                neighbours.append(clip)
                if chosen and not eligible:
                    skipped.append(view['id'])
        return targets, neighbours, skipped

    def _emphasize_broll(self, p):
        from .broll_run import BrollRun, load_settings, result_path
        from .screencast_update import apply_update, screencast_clips
        last, session = self._need_takes(), self._need_session()
        self._refuse_effects_if_tall()
        if getattr(last, 'behind', False):
            raise RpcError(INVALID_EDIT, GRAPHICS_BEHIND)
        effective, data = self._effective_sections(), self._section_document()
        original = screencast_clips(last.layout, last.overlays, last.media.values())
        field = 'section_ids' if 'section_ids' in p else 'clip_ids'
        selected = p.get(field)
        known = {s.id for s in effective} if field == 'section_ids' else {c['id'] for c in original}
        if (set(p)-{'provider', 'model', 'effort', 'executable', 'timeout', field}
                or not isinstance(selected, list) or not selected
                or any(not isinstance(i, str) or i not in known for i in selected)
                or len(set(selected)) != len(selected)
                or any(not isinstance(p.get(k), str) or not p[k] for k in ('provider', 'model'))
                or any(p.get(k) is not None and not isinstance(p[k], str) for k in ('effort', 'executable'))
                or type(p.get('timeout', 3600)) not in (int, float)
                or not math.isfinite(p.get('timeout', 3600)) or not 0 < p.get('timeout', 3600) <= 86400):
            raise RpcError(INVALID_PARAMS, 'Choose unique sections or screencast clips, a provider, and a model')
        guard = self._commit_guard(session)
        revision = session.history.revision
        basis, stale, moves, removals, report = self._screencast_moves()
        update = dict(moves=moves, removals=removals, report=report)
        run_id = uuid.uuid4().hex
        op = dict(kind='screencast_update', run_id=run_id, **update, effects=[], results=[], failed=[], elapsed_s=0)
        layout, overlays = apply_update(last.layout, last.overlays, op, last.assets, TIMEBASE, last.media.values(),
                                        self._stored_size())
        slots = self._broll_slots(effective, data)
        targets, neighbours, skipped = self._emphasis_targets(effective, slots, layout, overlays, field, selected)
        if targets:
            settings = load_settings(session.project)
            run = BrollRun(session.project, [s for s in effective if s.id in targets],
                           [s for s in slots if s.section_id in targets], last.media, last.overlays, session.history,
                           settings['notes'], self._cancel, lambda event: self._notify('broll.progress', event),
                           words=self._broll_words(effective, data), sequence=self._size(last), sequence_id=self._sequence(),
                           script=sections_text(effective), emphasis_targets=targets, neighbours=neighbours,
                           update=update, run_id=run_id, hidden=session.bin.hidden)
            run.update_layout = deepcopy(last.layout)
            run.update_assets = deepcopy(last.assets)
            run.update_segments = deepcopy(last.segments)
            run.update_overlays = deepcopy(last.overlays)
            run.configure_sources(self._engine, session.model, tuple(session.vocabulary))
            run.commit_guard = guard
            result = run.execute(p['provider'], model=p['model'], executable=p.get('executable'),
                                 effort=p.get('effort'), timeout=p.get('timeout', 3600))
            with self._publish():
                session.history = load_history(session.project, self._sequence())
                self._reapply()
        elif moves or removals:
            atomic_write(result_path(session.project, run_id, self._sequence()).parent/'capture.json',
                         dict(mode='emphasis', revision=revision))
            atomic_write(result_path(session.project, run_id, self._sequence()), op)
            def commit():
                guard()
                if load_history(session.project, self._sequence()).revision != revision:
                    raise ValueError('The edit changed since this run started')
                save_history(session.project, session.history.append(op), revision, self._sequence())
            with self._publish():
                self._cancel.commit(commit)
                session.history = load_history(session.project, self._sequence())
                self._reapply()
            result = dict(run_id=run_id, results=[], failed=[], report=report, revision=revision+1)
        else:
            raise RpcError(INVALID_PARAMS, 'Nothing to move, and every clip already has zooms or highlights')
        return {**self._edit_result(), 'broll': {**result, 'skipped': skipped, **self._refresh_plan_files()}}

    def _refresh_plan_files(self):
        if not (self._need_session() and self._sequence() == MAIN and self._sequence_path(COVERAGE).exists()):
            return {}
        try:
            return {'plan_files': self.m_motion_graphics_brief({})}
        except (RpcError, OSError) as exc:
            return {'plan_files_warning': f'The motion-graphics brief or record-this.md could not be saved: {exc}'}

    def m_broll_new_files(self, p):
        import hashlib
        from .broll_media import screencast_status
        from .broll_run import load_settings
        from .keep_mode import effective_plan, seen_assets
        from .screencast_update import estimate_basis
        last, session, data = self._need_last(), self._need_session(), self._section_document()
        script = Path(session.script).read_bytes() if session.script else b''
        known = {s.id for s in parse_sections(script.decode('utf-8'), normalize_script(script.decode('utf-8'))[0])}
        selected = p.get('section_ids', sorted(known))
        if (set(p)-{'section_ids'} or not isinstance(selected, list) or 'section_ids' in p and not selected
                or any(not isinstance(sid, str) or sid not in known for sid in selected)
                or len(selected) != len(set(selected))):
            raise RpcError(INVALID_PARAMS, 'Choose unique sections')
        off = load_settings(session.project).get('screencasts_off', [])
        seen, has_runs = seen_assets(session.project, session.history, selected, self._sequence())
        files = []
        for entry in self._visible_media(last.media).values():
            if entry.role == 'screencast' and entry.id not in off:
                section_ids = [sid for sid in selected if entry.asset.id not in seen[sid]]
                if section_ids:
                    files.append((entry, section_ids))
        plan_script_changed = False
        if data is None or not session.script:
            try:
                plan = json.loads(self._sequence_path(COVERAGE).read_bytes())
                sha = plan.get('script_sha256') if isinstance(plan, dict) else None
                planned = script if data is None else self._brief_script(data)
                plan_script_changed = isinstance(sha, str) and sha != hashlib.sha256(planned).hexdigest()
            except (OSError, ValueError):
                pass
        refusal = None
        if data is not None and not session.script:
            refusal = f"Keep and add needs the project's own script. Use Start over to plan with {data['filename']}."
        elif data is not None:
            refusal = f"Keep plans the project's original script, but {data['filename']} replaced it"
        elif effective_plan(session.project, session.history, script, self._sequence()) is None:
            refusal = ('The script changed after the plan; use Start over' if self._sequence_path(COVERAGE).exists()
                       else 'Nothing has been planned yet')
        elif self._has_takes() and estimate_basis(session.project, script, data, self._sequence())['refusal']:
            refusal = 'The script changed after the plan; use Start over'
        elif not has_runs:
            refusal = 'No run has finished yet'
        elif not files:
            refusal = 'No new footage since the last run'
        return dict(files=[dict(asset_id=e.asset.id, filename=e.asset.filename,
                    section_ids=section_ids,
                    readiness=screencast_status(session.project, e, self._engine, session.model,
                                               tuple(session.vocabulary))['readiness']) for e, section_ids in files], refusal=refusal,
                    plan_script_changed=plan_script_changed)

    def _keep_broll(self, p):
        self._first_only("Keep and add")
        from .broll_run import BrollRun, load_settings, result_path
        from .broll_sections import SectionSlot, sentence_ranges
        from .broll_timeline import OverlayClip, _decode_clip
        from .keep_mode import _subtract, candidate_sentences, effective_plan, map_picks, occupied, open_ranges, sentence_maps, sentence_windows, unedited_clips, unedited_weak, weak_trims, window_parts
        from .screencast_update import apply_update, replay_update, screencast_clips, script_estimates
        from .visual_brief import coverage_for_keep
        last, session = self._need_last(), self._need_session()
        md = Path(session.script).read_bytes().decode('utf-8') if session.script else ''
        sections = parse_sections(md, normalize_script(md)[0])
        selected = p.get('section_ids')
        known = {s.id for s in sections}
        if (set(p)-{'provider', 'model', 'effort', 'executable', 'timeout', 'section_ids'}
                or not isinstance(selected, list) or not selected
                or any(not isinstance(i, str) or i not in known for i in selected) or len(set(selected)) != len(selected)
                or any(not isinstance(p.get(k), str) or not p[k] for k in ('provider', 'model'))
                or any(p.get(k) is not None and not isinstance(p[k], str) for k in ('effort', 'executable'))
                or type(p.get('timeout', 3600)) not in (int, float) or not math.isfinite(p.get('timeout', 3600))
                or not 0 < p.get('timeout', 3600) <= 86400):
            raise RpcError(INVALID_PARAMS, 'Choose unique sections, a provider, and a model')
        availability = self.m_broll_new_files({'section_ids': selected})
        if availability['refusal']:
            raise RpcError(INVALID_PARAMS, availability['refusal'])
        section_assets = {sid: {f['asset_id'] for f in availability['files'] if sid in f['section_ids']} for sid in selected}
        selected = [sid for sid in selected if section_assets[sid]]
        self._check_broll_tracks(source_ids={f['asset_id'] for f in availability['files']})
        if self._has_takes() and getattr(last, 'behind', False):
            raise RpcError(INVALID_EDIT, GRAPHICS_BEHIND)
        guard, revision = self._commit_guard(session), session.history.revision
        options = dict(model=p['model'], executable=p.get('executable'), effort=p.get('effort'), timeout=p.get('timeout', 3600))
        keep_id = uuid.uuid4().hex
        report = dict(moved=[], removed=[], out_of_footage=[], left=[])
        moves, removals, maps, ranges, windows = [], [], {}, {}, {}
        estimates = script_estimates(md)
        cut_words = None
        original_views = screencast_clips(last.layout, last.overlays, last.media.values())
        unedited = unedited_clips(session.project, session.history, original_views, layout=last.layout)
        if self._has_takes():
            basis, stale, moves, removals, report = self._screencast_moves(
                protected={v['id'] for v in original_views if v['id'] not in unedited})
            cut_words = self._broll_words(sections)
            narration = narration_segments(last.layout, last.segments)
            ranges = sentence_ranges(narration, TIMEBASE, cut_words)
            windows = sentence_windows(ranges)
            bounds = {i: (0, pieces[-1][1]) for i, pieces in windows.items()}
            maps = sentence_maps(basis['estimates'], bounds)
            if not maps:
                raise RpcError(INVALID_PARAMS, 'No weak or to-record sentence is open in the ticked sections')
            estimates = {i: basis['estimates'][i] for i in maps}
        update = dict(moves=moves, removals=removals, report=report)
        op = dict(kind='screencast_update', run_id=keep_id, **update, effects=[], results=[], failed=[], elapsed_s=0)
        layout, overlays = apply_update(last.layout, last.overlays, op, last.assets, TIMEBASE, last.media.values(),
                                        self._stored_size())
        views = screencast_clips(layout, overlays, last.media.values())
        weak = unedited & unedited_weak(session.project, session.history, views, moves, layout, self._sequence())
        script = md.encode('utf-8')
        plan = effective_plan(session.project, session.history, script, self._sequence())
        available, graphic_ranges = coverage_for_keep(script, plan, cut_words)
        weak_owners = {'overlay:'+c.clip_id: c.owner_section_id for c in overlays if 'overlay:'+c.clip_id in weak}
        occupied_real = occupied(layout, overlays, TIMEBASE)
        occupied_real.extend((None, *snap(a, b, TIMEBASE)) for a, b in graphic_ranges)
        candidates = candidate_sentences({'passages': available.values()},
                                         [s for s in sections if s.id in selected], estimates)
        blockers_by_section = {sid: [item for item in occupied_real if weak_owners.get(item[0]) != sid]
                               for sid in selected}
        blocked, opened, protected_ranges = {}, {}, {}
        for sid, i, a, b in candidates:
            blockers = blockers_by_section[sid]
            if maps:
                blockers = [(identity, max(start, lo-offset), min(end, hi-offset))
                            for start, end, offset in windows[i] for identity, lo, hi in blockers
                            if max(start, lo-offset) < min(end, hi-offset)]
                mapping = maps[i]
                estimated = [(identity, math.ceil(mapping.to_estimate(lo)), math.floor(mapping.to_estimate(hi)))
                             for identity, lo, hi in blockers]
                estimated = [(identity, lo, hi) for identity, lo, hi in estimated if lo < hi]
            else:
                estimated = [(identity, max(a, lo), min(b, hi)) for identity, lo, hi in blockers
                             if max(a, lo) < min(b, hi)]
            blocked[i] = blockers
            opened.update(open_ranges([(sid, i, a, b)], estimated, set()))
            protected_ranges.update(dict.fromkeys(estimated))
        slots = [SectionSlot(sid, a, b, next(s for s in sections if s.id == sid).span_texts[i])
                 for sid, i, _, _ in candidates for a, b in opened[i]]
        if not slots:
            raise RpcError(INVALID_PARAMS, 'No weak or to-record sentence is open in the ticked sections')
        chosen = [s for s in sections if any(slot.section_id == s.id for slot in slots)]
        components = {c['id']: c for c in layout['clips']} if layout is not None else {
            'overlay:'+c.clip_id: dict(asset_id=c.asset_id, source_in_s=c.source_in_s, source_out_s=c.source_out_s) for c in overlays}
        protected = [OverlayClip(f'{i}:plan:{index}', components[i]['asset_id'], components[i]['source_in_s'], components[i]['source_out_s'],
                         a, b-a, (components[i]['source_out_s']-components[i]['source_in_s'])*30/(b-a))
                     for index, (i, a, b) in enumerate(protected_ranges) if i is not None and a < b]
        words = [dict(span_id=i, start_ms=a*1000/30, end_ms=b*1000/30,
                      text=next(s for s in chosen if s.id == sid).span_texts[i])
                 for sid, i, a, b in candidates if opened[i]]
        run = BrollRun(session.project, chosen, slots, last.media, protected, session.history,
                       load_settings(session.project)['notes'], self._cancel,
                       lambda event: self._notify('broll.progress', {k: v for k, v in event.items() if k != 'clips'}),
                       words=words, sequence=self._size(last), sequence_id=self._sequence(), script=md, plan=True, keep=True, hidden=session.bin.hidden,
                       only_assets={f['asset_id'] for f in availability['files']}, section_assets=section_assets, run_id=keep_id)
        run.configure_sources(self._engine, session.model, tuple(session.vocabulary))
        run.commit_guard = guard
        if not run._sources():
            raise RpcError(INVALID_PARAMS, 'No new screencast is ready yet. Wait for preparation to finish, then try again.')
        picked = run.execute(p['provider'], **options)
        raw_clips = [_decode_clip(c) for r in picked['results'] for c in r['clips']]
        clips = []
        if maps:
            parts = {}
            for sid, i, start, end in candidates:
                matching = []
                for clip in raw_clips:
                    a, b = max(clip.start_frame, start), min(clip.end_frame, end)
                    if clip.owner_section_id == sid and a < b:
                        source_in = clip.source_in_s+(a-clip.start_frame)*clip.speed/TIMEBASE
                        source_out = clip.source_in_s+(b-clip.start_frame)*clip.speed/TIMEBASE
                        matching.append(replace(clip, start_frame=a, duration_frames=b-a,
                                                source_in_s=source_in, source_out_s=source_out))
                clips.extend(map_picks(matching, maps[i], blocked[i], set(), last.assets, parts, windows[i])[0])
        else:
            for sid in selected:
                matching = [clip for clip in raw_clips if clip.owner_section_id == sid]
                clips.extend(map_picks(matching, None, blockers_by_section[sid], set(), last.assets)[0])
        def real_ranges(i):
            if not maps:
                return opened[i]
            mapping = maps[i]
            requested = [(round(mapping.to_real(a)), round(mapping.to_real(b))) for a, b in opened[i]]
            available = _subtract(requested, [(a, b) for _, a, b in blocked[i]])
            return [(a+offset, b+offset) for lo, hi in available for a, b, offset in window_parts(lo, hi, windows[i])]
        keep_path = result_path(session.project, keep_id).parent/'keep.json'
        keep_data = json.loads(keep_path.read_bytes())
        drafts = {r['section_id']: r['draft']['matches'] for r in picked['results']}
        confident = [(c.start_frame, c.end_frame) for c in clips
                     if drafts[c.owner_section_id][int(c.clip_id.rsplit(':', 2)[1])].get('confidence', 'confident') == 'confident']
        placed = []
        for sid, i, a, b in candidates:
            if any(c.owner_section_id == sid and any(c.start_frame < hi and lo < c.end_frame
                   for lo, hi in ranges.get(i, [(a, b)])) for c in clips):
                placed.append(i)
        keep_data['placed'] = placed
        keep_data['resolved'] = [i for i in keep_data['resolved'] if i in placed and not _subtract(real_ranges(i), confident)]
        atomic_write(keep_path, keep_data)
        if not clips and not moves and not removals:
            if any(r['clips'] for r in picked['results']):
                run._log(dict(type='run_end', status='nothing_placed', error=None, elapsed_s=picked['elapsed_s'], revision=revision))
            return {**self._edit_result(), 'broll': {**picked, 'keep_run_id': keep_id, 'added': [], 'trimmed': [],
                                                   'report': report, **self._refresh_plan_files()}}
        trims = weak_trims(views, clips, weak, keep_id, TIMEBASE)
        trimmed_ids = {t['clip_id'] for t in trims}
        update['moves'] = [m for m in moves if m['clip_id'] not in trimmed_ids]
        update.update(clips=[asdict(c) for c in clips], trims=trims, keep_run_id=keep_id)
        op.update(update, results=[dict(section_id=s.id, clip_ids=['overlay:'+c.clip_id for c in clips
            if c.owner_section_id == s.id], effect_count=0) for s in chosen], elapsed_s=picked['elapsed_s'])
        preview, _, preview_overlays = replay_update(last.layout, last.segments, last.overlays, op,
                                                     last.assets, TIMEBASE, last.media.values(), self._stored_size())
        result, warning = None, None
        if self._has_takes() and clips:
            targets = {s.id: [replace(c, clip_id='overlay:'+c.clip_id, owner_section_id=None, run_id=None)
                             for c in clips if c.owner_section_id == s.id] for s in chosen}
            targets = {sid: c for sid, c in targets.items() if c}
            ids = {'overlay:'+c.clip_id for c in clips}
            neighbours = [OverlayClip(v['id'], v['asset_id'], v['source_in_s'], v['source_out_s'], v['start_frame'],
                v['duration_frames'], v['speed'], effects=v['effects'], talking_head=v['talking_head'])
                for v in screencast_clips(preview, preview_overlays, last.media.values()) if v['id'] not in ids]
            emphasis = BrollRun(session.project, [s for s in sections if s.id in targets],
                [s for s in self._broll_slots(sections) if s.section_id in targets], last.media, last.overlays,
                session.history, load_settings(session.project)['notes'], self._cancel,
                lambda event: self._notify('broll.progress', event), sequence=self._size(last), sequence_id=self._sequence(),
                words=self._broll_words(sections), script=md, emphasis_targets=targets, neighbours=neighbours, update=update,
                hidden=session.bin.hidden)
            emphasis.update_layout, emphasis.update_assets = deepcopy(last.layout), deepcopy(last.assets)
            emphasis.update_segments = deepcopy(last.segments)
            emphasis.update_overlays = deepcopy(last.overlays)
            emphasis.configure_sources(self._engine, session.model, tuple(session.vocabulary))
            emphasis.commit_guard = run._guard
            try:
                result = emphasis.execute(p['provider'], **options)
            except Exception as exc:
                if load_history(session.project, self._sequence()).revision != revision:
                    raise
                self._cancel.check()
                warning = str(exc)
                op['run_id'] = uuid.uuid4().hex
        with self._publish():
            if result is None:
                directory = result_path(session.project, op['run_id']).parent
                if op['run_id'] != keep_id:
                    atomic_write(directory/'capture.json', dict(mode='emphasis', revision=revision))
                atomic_write(result_path(session.project, op['run_id']), op)
                def commit():
                    run._guard()
                    replay_update(last.layout, last.segments, last.overlays, op, last.assets, TIMEBASE, last.media.values(),
                                  self._stored_size())
                    save_history(session.project, session.history.append(op), revision, self._sequence())
                self._cancel.commit(commit)
                result = dict(run_id=op['run_id'], results=op['results'], failed=[], report=report)
            session.history = load_history(session.project, self._sequence())
            self._reapply()
        tracks = {c['origin_id']: c['track_id'] for c in self._last.layout['clips'] if c['kind'] == 'video'} if self._last.layout else {}
        added = [dict(clip_id=c.clip_id, track_id=tracks.get(c.clip_id, 'v2'), start_frame=c.start_frame,
                      duration_frames=c.duration_frames, filename=last.assets[c.asset_id].filename) for c in clips]
        return {**self._edit_result(), 'broll': {**result, 'keep_run_id': keep_id, 'added': added,
            'trimmed': [t['clip_id'] for t in trims], **({'emphasis_warning': warning} if warning else {}),
            **self._refresh_plan_files()}}

    @staticmethod
    def _run_cost(run):
        from .shorts import combine_costs, run_cost
        return combine_costs([run_cost(s.provider) for s in run.sessions.values() if s.provider]
                             + [run_cost(s.emphasis.provider) for s in run.sessions.values()
                                if s.emphasis and s.emphasis.provider])

    def _run_broll(self, p):
        from .shorts import record_fill
        runs = []
        if self._sequence() == MAIN:
            return self._fill_sections(p, runs)
        project, sequence = self._need_session().project, self._sequence()
        try:
            reply = self._fill_sections(p, runs)
        except BaseException as exc:
            cancelled = isinstance(exc, Cancelled) or isinstance(exc, RpcError) and exc.code == CANCELLED
            self._record_short(record_fill, project, sequence, {'status': 'cancelled' if cancelled else 'failed', 'clips': 0,
                                                           'cost': self._run_cost(runs[0]) if runs else {},
                                                           'error': None if cancelled else str(exc)})
            raise
        clips = sum(len(r.get('clips', [])) for r in reply['broll']['results'])
        self._record_short(record_fill, project, sequence, {'status': 'placed' if clips else 'nothing', 'clips': clips,
                                                       'cost': reply['broll']['cost'], 'error': None})
        return reply

    @staticmethod
    def _record_short(record, project, sequence, value):
        try:
            record(project, sequence, value)
        except (ValueError, OSError):
            pass

    def _camera_bound(self, session, fill_run_id, revision):
        from .camera import CAMERA_STALE
        history = load_history(session.project, self._sequence())
        last = history.active[-1] if history.cursor else {}
        if (history.revision != revision or session.history.revision != revision
                or last.get('kind') != 'broll_replace' or last.get('run_id') != fill_run_id):
            raise ValueError(CAMERA_STALE)

    def _run_camera(self, p):
        from .camera import CAMERA_STALE
        from .shorts import record_camera, run_cost
        project, sequence = self._need_session().project, self._sequence()
        sessions = []
        try:
            reply = self._frame_short(p, sessions)
        except BaseException as exc:
            cancelled = isinstance(exc, Cancelled) or isinstance(exc, RpcError) and exc.code == CANCELLED
            text = exc.message if isinstance(exc, RpcError) else str(exc)
            self._record_short(record_camera, project, sequence, {
                'status': 'stale' if text == CAMERA_STALE else 'cancelled' if cancelled else 'failed',
                'clips': 0, 'shots': 0, 'cost': run_cost(sessions[0].provider) if sessions and sessions[0].provider else {},
                'error': None if cancelled else text})
            raise
        self._record_short(record_camera, project, sequence, {
            **{k: reply['camera'][k] for k in ('status', 'clips', 'shots', 'cost')}, 'error': None})
        return reply

    def _frame_short(self, p, sessions):
        from .broll_run import result_path
        from .camera import (CAMERA_NO_DRAFT, CAMERA_NOT_TALL, CAMERA_STALE, CameraSession, camera_clips, camera_context,
                             camera_op)
        from .shorts import run_cost
        self._cancel.check()
        if (any(not isinstance(p.get(k), str) or not p[k] for k in ('fill_run_id', 'provider', 'model'))
                or type(p.get('revision')) is not int or p['revision'] < 0
                or any(p.get(k) is not None and not isinstance(p[k], str) for k in ('effort', 'executable'))
                or type(p.get('timeout', 3600)) not in (int, float)
                or not math.isfinite(p.get('timeout', 3600)) or not 0 < p.get('timeout', 3600) <= 86400):
            raise RpcError(INVALID_PARAMS, 'Give the Fill run id, its revision, a provider and a model')
        shorts_layout = self._shorts_layout()
        if shorts_layout is None:
            raise RpcError(INVALID_PARAMS, CAMERA_NOT_TALL)
        last, session = self._need_last(), self._need_session()
        project, sequence, fill_run_id, revision = session.project, self._sequence(), p['fill_run_id'], p['revision']
        try:
            self._camera_bound(session, fill_run_id, revision)
        except ValueError:
            raise RpcError(INVALID_EDIT, CAMERA_STALE) from None
        size, framing = sequences.TALL, SHORTS_LAYOUTS[shorts_layout]
        layout = self._track_layout(last)
        panel_ids = set(tall_facts(layout, last.assets, load_framings(project), shorts_layout=shorts_layout)['panel_clips'])
        clips = camera_clips(layout, last.overlays, last.media.values(), fill_run_id, panel_ids)
        if not clips:
            return {**self._edit_result(), 'camera': {'run_id': None, 'status': 'nothing', 'clips': 0, 'shots': 0, 'cost': {}}}
        guard = self._commit_guard(session, {clip['asset_id'] for clip in clips})
        run_id = uuid.uuid4().hex
        directory = result_path(project, run_id, sequence).parent
        directory.mkdir(parents=True, exist_ok=True)
        camera = CameraSession({c['id']: c for c in clips}, last.assets, size, directory, Path(project) / 'cache',
                               self._cancel, layout=framing)
        sessions.append(camera)
        context = camera_context(clips, last.assets, size, session.history.active[-1], self._broll_words(), framing)
        atomic_write(directory / 'capture.json', {'mode': 'camera', 'fill_run_id': fill_run_id, 'revision': revision,
                                                  'context': context})
        started = time.monotonic()

        def log(event):
            with (directory / 'events.jsonl').open('a') as output:
                output.write(json.dumps({'t': round(time.monotonic() - started, 3), **event}) + '\n')

        camera.run(p['provider'], context, log, model=p['model'], executable=p.get('executable'),
                   effort=p.get('effort'), timeout=p.get('timeout', 3600))
        self._cancel.check()
        if camera.draft is None:
            raise ValueError(CAMERA_NO_DRAFT)
        cost = run_cost(camera.provider)
        if not camera.draft:
            return {**self._edit_result(), 'camera': {'run_id': run_id, 'status': 'nothing', 'clips': 0, 'shots': 0,
                                                      'cost': cost}}
        op = {**camera_op(camera), 'id': session.history.next_id}
        trial = self._replay_appended(op, accepting_op_id=op['id'])
        if trial.log[-1]['status'] != 'applied':
            raise ValueError('The camera keys could not be applied: ' + str(trial.log[-1].get('note')))

        def commit():
            guard()
            self._camera_bound(session, fill_run_id, revision)
            save_history(project, session.history.append(op), revision, sequence)

        with self._publish():
            self._cancel.commit(commit)
            session.history = load_history(project, sequence)
            self._reapply()
        return {**self._edit_result(), 'camera': {'run_id': run_id, 'status': 'framed', 'clips': len(camera.draft),
                                                  'shots': sum(map(len, camera.draft.values())), 'cost': cost}}

    def _fill_sections(self, p, runs):
        from .broll_run import BrollRun, load_settings, plan_project, validate_redo
        from .keep_mode import effective_plan, hand_clips
        from .screencast_update import apply_update
        if p.get('replan_graphics') is True:
            self._first_only('Planning graphics again')
        last, session = self._need_takes(), self._need_session()
        if getattr(last, 'behind', False):
            raise RpcError(INVALID_EDIT, GRAPHICS_BEHIND)
        guard = self._commit_guard(session)
        main = self._sequence() == MAIN
        data = self._section_document() if main else None
        selected = p.get('section_ids')
        effective = self._effective_sections(data)
        known = {s.id for s in effective}
        if (not isinstance(selected, list) or not selected or any(not isinstance(s, str) or s not in known for s in selected)
                or len(set(selected)) != len(selected) or not isinstance(p.get('provider'), str)
                or not isinstance(p.get('model'), str) or not p['model']):
            raise RpcError(INVALID_PARAMS, 'Choose unique sections, a provider, and a model')
        if type(p.get('replan_graphics', False)) is not bool:
            raise RpcError(INVALID_PARAMS, 'replan_graphics must be true or false')
        sections = [s for s in effective if s.id in selected]
        try:
            if p.get('redo') is not None:
                validate_redo(p['redo'], selected, session.history.revision,
                              self._section_result(effective, data)['sections'], self._sequence())
        except ValueError as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc
        settings = load_settings(session.project)
        self._check_broll_tracks(selected)
        added = data if data is not None and not session.script else None
        script_contents = self._brief_script(added) if added or session.script else None
        protected = hand_clips(last.layout, last.overlays)
        only = None
        if main:
            basis, stale, moves, removals, report = self._screencast_moves()
            update = dict(moves=moves, removals=removals, report=report) if moves or removals else None
        else:
            update, off = None, set(settings.get('screencasts_off', []))
            only = {e.asset.id for e in self._visible_media(last.media).values() if e.role == 'screencast' and e.id not in off}
            if not only:
                raise RpcError(INVALID_PARAMS, 'No visible, switched-on screencast to pick from.')
        if p.get('replan_graphics'):
            if data is not None and not added:
                raise RpcError(INVALID_PARAMS, f"The section script {data['filename']} replaced the original script")
            slots = [s for s in self._broll_slots(effective, data) if s.section_id in selected]
            on_cut = ({'cut': (slots, self._broll_words(effective, data)), 'sequence': self._size(last)}
                      if slots and update is None else {})
            try:
                plan_project(session.project, p['provider'], p['model'], script=session.script, added=added,
                    effort=p.get('effort'), executable=p.get('executable'), section_ids=selected, engine=self._engine,
                    transcription_model=session.model, vocabulary=tuple(session.vocabulary), cancel=self._cancel,
                    progress=lambda event: self._notify('broll.progress', event), commit_guard=guard,
                    protected=self._plan_protected_clips(selected, bool(on_cut)), **on_cut,
                    previous_plan=effective_plan(session.project, session.history, script_contents))
                with self._state_lock:
                    graphics_scenes.clear(session.project)
            except (ValueError, OSError) as exc:
                raise RpcError(INVALID_PARAMS, str(exc)) from exc
        layout, overlays = last.layout, last.overlays
        if update:
            op = dict(kind='screencast_update', run_id='preview', **update, effects=[], results=[], failed=[], elapsed_s=0)
            layout, overlays = apply_update(layout, overlays, op, last.assets, TIMEBASE, last.media.values(), self._stored_size())
            if layout is not None:
                from .tracks import project_layout
                _, overlays = project_layout(layout, deepcopy(last.segments), overlays)
        mirrored = {c.clip_id for c in last.overlays}
        run_overlays = [*overlays, *(c for c in protected if c.clip_id not in mirrored)]
        from .tracks import default_layout, sync_layout
        if layout is not None:
            layout = {**layout, 'baseline': default_layout(last.segments, overlays, last.assets, TIMEBASE)}
        previews, preview_lock = {}, threading.Lock()
        def progress(event):
            with preview_lock:
                if 'clips' in event:
                    from .broll_timeline import _decode_clip, overwrite_clip, validate_overlays
                    previews[event['section_id']] = [_decode_clip(clip) for clip in event['clips']]
                    preview_overlays = [clip for clip in overlays if clip.owner_section_id not in previews]
                    for clips in previews.values():
                        for clip in clips:
                            preview_overlays = overwrite_clip(preview_overlays, clip, session.history.next_id, TIMEBASE)
                    validate_overlays(preview_overlays, last.assets, TIMEBASE)
                    baseline = default_layout(last.segments, preview_overlays, last.assets, TIMEBASE)
                    preview_layout = sync_layout(layout, baseline, last.assets) if layout is not None else baseline
                    event = {**event, 'timeline': {**self._inset_wire(
                        serialize_timeline(last.segments, last.assets, overlays=preview_overlays,
                                           layout=preview_layout, media=self._visible_media(last.media).values(),
                                           size=self._stored_size(), effects=not self._is_tall()), preview_overlays, preview_layout),
                        **self._captions(last)}}
                    event.pop('clips')
                self._notify('broll.progress', event)
        run = BrollRun(session.project, sections, [s for s in self._broll_slots(effective, data) if s.section_id in selected],
                       last.media, run_overlays, session.history, settings['notes'], self._cancel,
                       progress, redo=p.get('redo'),
                       words=self._broll_words(effective, data), sequence=self._size(last), sequence_id=self._sequence(),
                       script=sections_text(effective),
                       plan_script=script_contents if main and (data is None or added) else None, update=update,
                       hidden=session.bin.hidden, only_assets=only, emphasis=not self._is_tall(),
                       fixed_settings=settings if isinstance(self._cancel, _ShortBuildCancel) else None)
        runs.append(run)
        run.update_layout, run.update_assets = deepcopy(last.layout), deepcopy(last.assets)
        run.update_segments = deepcopy(last.segments)
        run.update_overlays = deepcopy(last.overlays)
        run.configure_sources(self._engine, session.model, tuple(session.vocabulary))
        run.commit_guard = guard
        try:
            result = run.execute(p['provider'], model=p['model'], executable=p.get('executable'),
                                 effort=p.get('effort'), timeout=p.get('timeout', 3600))
        except Exception as exc:
            if p.get('replan_graphics'):
                self._refresh_plan_files()
                raise RpcError(INVALID_PARAMS, f'The graphics plan was saved, but the screencasts did not change: {exc}') from exc
            raise
        with self._publish():
            session.history = load_history(session.project, self._sequence())
            self._reapply()
        return {**self._edit_result(), 'broll': {**result, 'cost': self._run_cost(run), **self._refresh_plan_files()}}

    def _plan_coverage(self, p):
        self._first_only("Plan Coverage")
        from collections import Counter
        from .broll_run import plan_project
        from .keep_mode import effective_plan
        session, data = self._need_session(), self._section_document()
        reason = self._capabilities(self._effective_sections(data), data)['plan_coverage']
        if reason:
            raise RpcError(INVALID_PARAMS, reason)
        if not isinstance(p.get('provider'), str) or not isinstance(p.get('model'), str) or not p['model']:
            raise RpcError(INVALID_PARAMS, 'Choose a provider and a model')
        if load_history(session.project, self._sequence()).revision != session.history.revision:
            raise RpcError(INVALID_EDIT, 'The edit changed since this operation started; reload before applying it')
        known = {s.id for s in self._effective_sections(data)}
        selected = p.get('section_ids', sorted(known))
        if (not isinstance(selected, list) or not selected or any(not isinstance(i, str) or i not in known for i in selected)
                or len(set(selected)) != len(selected)):
            raise RpcError(INVALID_PARAMS, 'Choose unique known sections')
        replaces, cut, last = None, None, self._last
        slots = [s for s in self._broll_slots() if s.section_id in selected] if last.segments and self._has_takes() else []
        if slots:
            if getattr(last, 'behind', False):
                raise RpcError(INVALID_EDIT, GRAPHICS_BEHIND)
            cut = slots, self._broll_words()
        if not session.inputs or cut:
            replaces = sorted({c.owner_section_id for c in last.overlays if c.owner_section_id}) if set(selected) == known else selected
            self._check_broll_tracks(replaces)
        run_id, unsaved, coverage = uuid.uuid4().hex, {}, self._sequence_path(COVERAGE)
        try:
            added = data if data is not None and not session.script else None
            plan = plan_project(session.project, p['provider'], p['model'], script=session.script, added=added,
                                effort=p.get('effort'), executable=p.get('executable'), engine=self._engine,
                                transcription_model=session.model, vocabulary=tuple(session.vocabulary),
                                progress=lambda event: self._notify('broll.progress', event), cancel=self._cancel,
                                replaces=replaces, commit_guard=self._commit_guard(session), run_id=run_id,
                                section_ids=selected, protected=self._plan_protected_clips(replaces if replaces is not None else selected, cut is not None),
                                **({'cut': cut, 'sequence': self._size(last)} if cut else {}),
                                previous_plan=effective_plan(session.project, session.history, self._brief_script(data)))
            with self._state_lock:
                graphics_scenes.clear(session.project)
        except (ValueError, OSError) as exc:
            plan, unsaved[coverage.name] = {'passages': []}, exc
        finally:
            saved = load_history(session.project, self._sequence())
            committed = any(op['kind'] == 'broll_replace' and op.get('run_id') == run_id for op in saved.ops)
            if saved.revision != session.history.revision:
                with self._publish():
                    session.history = saved
                    try:
                        self._reapply()
                    except OSError as exc:
                        if not committed:
                            raise
                        unsaved['the edited transcript or script'] = exc
        if coverage.name in unsaved and not committed:
            raise RpcError(INVALID_PARAMS, str(unsaved[coverage.name])) from unsaved[coverage.name]
        written = {}
        try:
            written = self.m_motion_graphics_brief({})
        except (RpcError, OSError) as exc:
            if not committed:
                raise
            unsaved['the motion-graphics brief or the record list'] = exc
        warning = '; '.join(f'{name} could not be saved: {exc}' for name, exc in unsaved.items())
        return {**self._edit_result(), 'path': str(coverage),
                'passages': len(plan['passages']),
                'verdicts': dict(Counter(passage['verdict'] for passage in plan['passages'])),
                'brief_path': str(Path(session.project) / 'motion-graphics-brief.md'),
                **({'brief': written} if written else {}),
                **({'warning': f'The clips were placed, but {warning}'} if warning
                   else {'graphics': plan['graphics'], 'cut_short': plan['cut_short'],
                         **({'record': written['record']} if 'record' in written else {})})}

    def _section_result(self, sections, data):
        slots = self._broll_slots(sections, data)
        result = {'sections': [{'id': section.id, 'title': section.title,
                              'heading_index': section.heading_index, 'span_ids': section.span_ids,
                              'spoken_ranges': [{'start_frame': slot.start_frame, 'end_frame': slot.end_frame}
                                                for slot in slots if slot.section_id == section.id],
                              'slots': [asdict(slot) for slot in slots if slot.section_id == section.id]}
                             for section in sections]}
        if data is not None:
            result['section_script_name'] = data['filename']
        return result

    def m_broll_sections(self, p):
        from .screencast_update import script_estimates
        data = self._section_document()
        sections = self._effective_sections(data)
        result = {**self._section_result(sections, data), 'capabilities': self._capabilities(sections, data)}
        if not self._has_takes() and data is None and self._need_session().script:
            result['estimated_ranges'] = {}
            try:
                estimates = script_estimates(Path(self._need_session().script).read_text())
            except (OSError, ValueError):
                return result
            for section in sections:
                ranges = []
                for start, end in sorted(estimates[i] for i in section.span_ids if i in estimates):
                    if ranges and ranges[-1]['end_frame'] == start:
                        ranges[-1]['end_frame'] = end
                    else:
                        ranges.append(dict(start_frame=start, end_frame=end))
                result['estimated_ranges'][section.id] = ranges
        return result

    def m_motion_graphics_brief(self, p):
        self._first_only("The motion graphics brief")
        return self._write_brief(None)

    def m_motion_graphics_refit_done(self, p):
        self._first_only("The graphics refit")
        scenes = p.get('scenes')
        if not isinstance(scenes, list) or not all(isinstance(name, str) for name in scenes):
            raise RpcError(INVALID_PARAMS, 'scenes is a list of scene names')
        try:
            script = self._brief_script(self._section_document())
        except (ValueError, OSError) as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc
        return {'refit': graphics_scenes.refit_done(self._need_session().project, script, scenes)}

    def _brief_script(self, data) -> bytes:
        return data['text'].encode('utf-8') if data else Path(self._need_session().script).read_bytes()

    def _write_brief(self, dest, chat=None):
        from .visual_brief import write_plan_files
        inputs, last = self._brief_inputs(), self._need_last()
        plan, refit = graphics_scenes.apply(inputs.project, inputs.plan, inputs.script, self._sequence(), chat)
        try:
            written = write_plan_files(inputs.project, inputs.script, plan, inputs.words, inputs.stale, dest,
                                       {e.asset.id: e.asset for e in getattr(last, 'media', {}).values()})
        except ValueError as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc
        if inputs.words is not None:
            cues = [(word['start_ms'], word['end_ms'], word['text']) for word in inputs.words]
            written['words_sha256'] = hashlib.sha256(srt_text(cues).encode('utf-8')).hexdigest()
        if refit:
            scenes = json.loads(Path(written['json_path']).read_text())['scenes']
            names = {f"{scene['section']}/{scene['id']}" for scene in scenes}
            if listed := [name for name in refit if name in names]:
                written['refit'] = listed
        return written

    def _brief_inputs(self) -> BriefInputs:
        from .keep_mode import effective_plan
        session, last, data = self._need_session(), self._need_last(), self._section_document()
        project = Path(session.project)
        reason = self._capabilities(self._effective_sections(data), data)['motion_graphics_brief']
        if reason:
            raise RpcError(INVALID_PARAMS, reason)
        coverage, words = self._sequence_path(COVERAGE), None
        try:
            script = self._brief_script(data)
            raw_plan = json.loads(coverage.read_bytes()) if coverage.exists() else None
            plan = effective_plan(project, session.history, script, self._sequence())
            if last.segments and self._has_takes():
                if (data is None and not session.history.source_generation
                        and _text_sha(Path(session.script).read_text()) != last.ctx.script_sha):
                    raise ValueError(SCRIPT_CHANGED)
                md = script.decode('utf-8')
                sections = parse_sections(md, normalize_script(md)[0])
                words = self._broll_words(sections, data)
                if data is not None and not session.script and self._sequence() == MAIN:
                    words = script_words(words, sections)
        except (ValueError, OSError) as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from exc
        stale = isinstance(raw_plan, dict) and raw_plan.get('script_sha256') != hashlib.sha256(script).hexdigest()
        if plan is None and not stale:
            plan = raw_plan
        return BriefInputs(project, script, None if stale else plan, words, stale)

    def _graphics_words(self):
        if self._sequence() != MAIN or self._need_session().script or self._section_document() is None:
            return None
        try:
            return self._brief_inputs().words
        except RpcError:
            return None

    def _canonical_overlay_edit(self, op):
        if op['kind'] not in {'overlay_place', 'overlay_speed'}:
            return op
        data = op.get('clip')
        if data is None and op['kind'] == 'overlay_speed':
            target = next((clip for clip in self._last.overlays if clip.clip_id == op.get('clip_id')), None)
            if target is None:
                raise RpcError(INVALID_EDIT, 'Overlay target no longer exists')
            data = {key: value for key, value in asdict(target).items() if key != 'effects'}
        if not isinstance(data, dict):
            raise RpcError(INVALID_EDIT, 'Overlay clip must be an object')
        data = dict(data)
        if op['kind'] == 'overlay_place':
            graphics = any(entry.role == 'motion_graphics' and entry.asset.id == data.get('asset_id')
                           for entry in self._last.media.values())
            data['kind'] = 'motion_graphics' if graphics else 'screencast'
            if graphics:
                data['talking_head'] = False
        requested = op.get('speed', data.get('speed'))
        try:
            if type(requested) not in (int, float) or not math.isfinite(requested) or requested <= 0:
                raise ValueError('Speed must be positive and finite')
            source_duration = data['source_out_s'] - data['source_in_s']
            if not math.isfinite(source_duration) or source_duration <= 0:
                raise ValueError('Invalid source range')
            data['duration_frames'] = max(1, round(source_duration * TIMEBASE / requested))
            data['speed'] = source_duration * TIMEBASE / data['duration_frames']
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            raise RpcError(INVALID_EDIT, str(exc)) from exc
        canonical = {**op, 'clip': data}
        if 'speed' in canonical:
            canonical['speed'] = data['speed']
        return canonical

    def m_clipboard_copy(self, p):
        from .tracks import clipboard_snapshot
        last, session = self._need_last(), self._session
        if type(p.get('expected_revision')) is not int or p['expected_revision'] != session.history.revision:
            raise RpcError(INVALID_EDIT, 'The timeline changed. Copy the clips again.')
        try:
            snapshot = clipboard_snapshot(self._track_layout(last), p.get('clip_ids'), last.assets, self._size(last))
        except (ValueError, KeyError, TypeError) as exc:
            raise RpcError(INVALID_EDIT, str(exc)) from exc
        return {**snapshot, 'project': str(Path(session.project).resolve()),
                'source_generation': session.history.source_generation, 'revision': session.history.revision}

    def _merge_speed(self, op, last):
        if op.get('kind') == 'merge' and getattr(last, 'layout', None) is not None:
            index = next((i for i, segment in enumerate(last.segments) if segment.seg_id == op.get('seg_id')), None)
            if index is not None and index+1 < len(last.segments):
                identities = {'segment:'+last.segments[i].seg_id for i in (index, index+1)}
                speeds = {c['speed'] for c in self._track_layout(last)['clips'] if c['id'] in identities}
                if len(speeds) > 1:
                    raise RpcError(INVALID_EDIT, 'Cannot merge clips with different speed. Match their speed first.')

    def m_edits_apply(self, p, *, before_save=None):
        last, s = self._need_last(), self._session
        expected = p.get('expected_revision')
        if expected is not None and (type(expected) is not int or expected != s.history.revision):
            raise RpcError(INVALID_EDIT, 'The timeline changed. Start the edit again.')
        op = dict(p.get("op") or p)
        op.pop('expected_revision', None)
        if adds_effect(op):
            self._refuse_effects_if_tall()
        context = op.pop('clipboard_context', None)
        if context is not None and context != dict(project=str(Path(s.project).resolve()), source_generation=s.history.source_generation):
            raise RpcError(INVALID_EDIT, 'The project changed. Copy the clips again.')
        if op.get('kind') == 'timeline_edit' and op.get('action') == 'paste_clips':
            from .tracks import scale_positions, validate_clipboard, semantic_origin
            snapshot = op.get('snapshot')
            try:
                if (not isinstance(snapshot, dict) or snapshot.get('project') != str(Path(s.project).resolve())
                        or snapshot.get('source_generation') != s.history.source_generation):
                    raise ValueError('Copy clips from this project and source generation before pasting')
                if type(snapshot.get('revision')) is not int or snapshot['revision'] < 0 or 'source_generation' not in snapshot:
                    raise ValueError('Invalid clipboard project metadata')
                clips = validate_clipboard(snapshot, self._track_layout(last), last.assets, media=last.media.values(),
                                           frame_size=self._stored_size())
                if any(c['kind'] == 'audio' and semantic_origin(c)['kind'] == 'segment'
                       and c['asset_id'] not in last.st.corrected for c in clips):
                    raise ValueError('Clipboard speech source has no transcript')
            except (ValueError, KeyError, TypeError, OverflowError) as exc:
                raise RpcError(INVALID_EDIT, str(exc)) from exc
            if snapshot.get('frame_size') and (self._has('talking_head') or self._size_settled(last)):
                scaled = scale_positions(snapshot['clips'], snapshot['frame_size'], self._size(last))
                op['snapshot'] = {**snapshot, 'clips': scaled, 'frame_size': None}
        if op.get("kind") in {"snapshot", "broll_replace", "screencast_update"}:
            raise RpcError(INVALID_EDIT, "AI replacements must be committed through a validated AI run")
        if op.get("kind") == "sequence_start":
            raise RpcError(INVALID_EDIT, "An opening step is written only when a sequence is made.")
        if op.get('kind') == 'resize':
            size = op.get('width'), op.get('height')
            if self._keeps_size(last, size):
                return self._edit_result()
            op = self._resize_op(last, size)
        if op.get('kind') == 'put_back':
            note = next((n for n in self._script_notes() if n.get('kind') == 'extra_line' and review.note_key(n) == op.get('key')), None)
            if note is None:
                raise RpcError(INVALID_EDIT, 'This line is not in the Review list any more.')
            op = extra_line_op(note, last.ctx)
        if op.get('kind') in {'overlay_move', 'overlay_trim', 'overlay_speed'} and (getattr(last, 'layout', None) is not None or op.get('track_edit')):
            target_id = 'overlay:' + str(op.get('clip_id', ''))
            if any(c['id'] == target_id for c in self._track_layout(last)['clips']):
                replacement = op.get('clip', {})
                if op['kind'] == 'overlay_move':
                    op = dict(kind='timeline_edit', action='move', clip_id=target_id,
                              start_frame=op.get('start_frame', replacement.get('start_frame')))
                elif op['kind'] == 'overlay_trim':
                    op = dict(kind='timeline_edit', action='trim', clip_id=target_id,
                              source_in_s=replacement.get('source_in_s'), source_out_s=replacement.get('source_out_s'))
                else:
                    op = dict(kind='timeline_edit', action='speed', clip_id=target_id,
                              speed=op.get('speed', replacement.get('speed')))
        if op.get('kind') == 'timeline_edit' and op.get('action') == 'place':
            layout = self._track_layout(last)
            intro = next((entry for entry in self._visible_media().values()
                          if entry.role == 'intro' and entry.asset.id == op.get('asset_id')), None)
            if (intro is not None and not any(c['asset_id'] == intro.asset.id for c in layout['clips'])
                    and any(t['id'] == op.get('track_id') and t['required'] and t['kind'] == 'video' for t in layout['tracks'])):
                op = self._intro_placement(intro) or {**op, 'mode': 'insert'}
        if op.get('kind') == 'group':
            try:
                validate_group(op)
            except ValueError as exc:
                raise RpcError(INVALID_EDIT, str(exc)) from exc
            op['ops'] = [{**inner, 'steps': self._with_policies(inner.get('steps'))}
                         if inner['kind'] == 'timeline_edit' else {**inner, 'separate_layers': True}
                         if inner['kind'] in OVERLAY_KINDS else inner
                         for inner in op['ops']]
        if self._has('talking_head') and talking_head_track_sources(op) and not s.inputs:
            raise RpcError(INVALID_EDIT, 'V1 and A1 are kept for the talking-head takes. Choose another track.')
        if op.get('kind') == 'insert' and not self._has_takes():
            raise RpcError(INVALID_EDIT, 'V1 and A1 are kept for the talking-head takes. Add takes before inserting clips.')
        if op.get('kind') == 'timeline_edit' and op.get('action') == 'place':
            op['policy'] = self._place_policy(op.get('asset_id'))
        if op.get('kind') == 'timeline_edit' and op.get('action') == 'batch' and isinstance(op.get('steps'), list):
            op['steps'] = self._with_policies(op['steps'])
        if op.get('kind') == 'timeline_edit' and op.get('action') == 'default_fades':
            from .tracks import label, resolve_clip_group
            layout = self._track_layout(last)
            try:
                group = resolve_clip_group(layout, op.get('clip_ids'))
            except ValueError as exc:
                raise RpcError(INVALID_EDIT, str(exc)) from exc
            affected = {c['track_id'] for c in group}
            locked = next((t for t in layout['tracks'] if t['locked'] and t['id'] in affected), None)
            if locked is not None:
                raise RpcError(INVALID_EDIT, f'{label(layout["tracks"], locked)} is locked. Unlock it to edit its clips.')
        self._merge_speed(op, last)
        op["id"] = s.history.next_id
        if getattr(last, 'behind', False) and 'graphics' not in op:
            from .motion_graphics import encode_facts
            op['graphics'] = encode_facts(last.ctx.graphics)
        if op.get("kind") in OVERLAY_KINDS:
            op = self._canonical_overlay_edit(op)
        if op.get('kind') in {*OVERLAY_KINDS, 'media_add'}:
            op['separate_layers'] = True
        if op.get("kind") == "insert" and "insert_seg_id" not in op:
            # minted once, persisted in the payload: redo/reopen replays the same
            # identity verbatim, and the app chains multi-drop anchors off it; a
            # colliding id (fresh or client-supplied) rejects in the trial replay
            op["insert_seg_id"] = f"ext:{op['id']}"
        trial = self._replay_appended(op, accepting_op_id=op['id'])
        st = trial.log[-1]
        if st["status"] in ("rejected", "orphaned"):
            raise RpcError(INVALID_EDIT, st["note"] or f"{op['kind']} could not be applied")
        if op['kind'] == 'put_back':
            op['speed'] = next(s.timeline_speed for s in trial.segments if s.seg_id == f"back:{op['id']}")
        if op.get('kind') in OVERLAY_KINDS:
            duration = sum(snap(seg.source_in_s, seg.source_out_s, TIMEBASE)[1]
                           - snap(seg.source_in_s, seg.source_out_s, TIMEBASE)[0] for seg in last.segments)
            target_id = op.get('clip', {}).get('clip_id', op.get('clip_id'))
            if op['kind'] not in {'overlay_delete', 'overlay_split', 'overlay_merge', 'overlay_props', 'overlay_effect',
                                  'overlay_effect_set'} and any(
                    clip.clip_id == target_id and clip.end_frame > duration for clip in trial.overlays):
                raise RpcError(INVALID_EDIT, 'Overlay interval exceeds the main timeline')
        if op.get('kind') == 'timeline_edit' and op.get('action') in {'move_clips', 'clone_clips', 'split_clips', 'rate_stretch'}:
            from .tracks import public_layout
            before, after = public_layout(self._track_layout(last)), public_layout(trial.layout)
            for candidate in (before, after):
                candidate['clips'].sort(key=lambda c: c['id'])
            if after == before:
                return self._edit_result()
        if op['kind'] == 'group':
            inner_ops, segments = [], last.segments
            for inner in op['ops']:
                inner_ops.append(stamp_take(inner, segments, trial.assets))
                stamped = {**op, 'ops': inner_ops}
                trial = self._replay_appended(stamped, accepting_op_id=op['id'])
                if trial.log[-1]['status'] != 'applied':
                    raise RpcError(INVALID_EDIT, trial.log[-1]['note'])
                segments = trial.segments
        else:
            stamped = stamp_take(op, last.segments, trial.assets)
        if stamped is not op or op['kind'] in {'media_add', 'media_remove', 'intro_place'}:
            trial = self._replay_appended(stamped)
        if self._sequence() != MAIN:
            graphics = {entry.asset.id for entry in trial.media.values() if entry.role == 'motion_graphics'}
            before, after = (sum(c['asset_id'] in graphics for c in self._track_layout(state)['clips'])
                             for state in (last, trial))
            if after > before:
                raise RpcError(INVALID_EDIT, graphics_state.FIRST_ONLY)
        slim = (stamped['kind'] == 'timeline_edit' and trial.corrections == getattr(last, 'corrections', None)
                and narration_signature(getattr(last, 'layout', None), last.segments)
                == narration_signature(trial.layout, trial.segments))
        transcript = self._transcript(last) if slim else self._validate_transcript(trial)
        history = s.history.append(stamped)
        if before_save is not None:
            before_save(trial)
        save_history(s.project, history, s.history.revision, self._sequence())
        s.history = history
        self._reapply(trial, transcript)
        res = self._edit_result(include_transcript=not slim)
        if "insert_seg_id" in op:
            res["seg_id"] = op["insert_seg_id"]
        if op.get('kind') == 'timeline_edit' and op.get('action') in {'paste_clips', 'clone_clips'}:
            res['created_clip_ids'] = [c['id'] for c in sorted(trial.layout['clips'], key=lambda c: c['kind'] != 'video')
                                       if c['id'].removeprefix('audio:').startswith(f"copy:{op['id']}:")]
        return res

    def _with_policies(self, steps):
        if not isinstance(steps, list):
            return steps
        return [{**step, **({'policy': self._place_policy(step.get('asset_id'))}
                           if step.get('action') == 'place' else {})}
                if isinstance(step, dict) else step for step in steps]

    def _place_policy(self, asset_id):
        entry = next((entry for entry in self._last.media.values() if entry.asset.id == asset_id), None)
        return entry.role if entry is not None and entry.role in {'screencast', 'motion_graphics', 'video'} else 'source'

    def _replay_appended(self, op, **options):
        last, history = self._last, self._session.history
        replayed, checkpoint = getattr(last, 'checkpoint', (None, None))
        if replayed is history:
            return replay_edits(last.base, [op], last.ctx, start=checkpoint, **options)
        return replay_edits(last.base, history.active + [op], last.ctx, **options)

    def _history_checkpoint_context(self, base, ctx):
        from .render import MICROFADE_FRAMES
        return base, replace(ctx, trim_context=None), MICROFADE_FRAMES

    def _checkpoint_eligible(self, history, ctx):
        return (isinstance(ctx, EditContext)
                and history.source_generation == ctx.source_generation
                and all(op.get('kind') in self._checkpoint_kinds
                        and not (op.get('kind') == 'restore_pause' and 'ms' not in op)
                        and not (op.get('kind') == 'sequence_start'
                                 and any(segment.get('kind') == 'external' for segment in op['segments']))
                        for op in history.ops[:history.cursor]))

    def _saved_points(self, history, base, ctx):
        context, ops, points = self._points.get(self._sequence(), (None, [], {}))
        if context != self._history_checkpoint_context(base, ctx):
            return {}
        same = next((i for i, (old, new) in enumerate(zip(ops, history.ops)) if old != new),
                    min(len(ops), len(history.ops)))
        return {n: point for n, point in points.items() if n <= same}

    def _remember_history_checkpoint(self, state):
        last, history, sequence = self._last, self._session.history, self._sequence()
        if not isinstance(last.ctx, EditContext):
            self._points.pop(sequence, None)
            return
        points = self._saved_points(history, last.base, last.ctx)
        context = self._points[sequence][0] if points else None
        if state.checkpoint is not None and self._checkpoint_eligible(history, last.ctx):
            context = context or deepcopy(self._history_checkpoint_context(last.base, last.ctx))
            points.update({history.cursor - left: mark for left, mark in state.marks})
            points[history.cursor] = pickle.dumps(state.checkpoint)
        while len(points) > 32:
            counts = sorted(points)
            del points[min(zip([0, *counts], counts, counts[1:]),
                           key=lambda near: (near[2] - near[0]) / (1 + abs(history.cursor - near[1])))[1]]
        self._points[sequence] = context, deepcopy(history.ops), points

    def _replay_history(self, history, last=None):
        if last is None:
            last = copy(self._last)
            last.ctx = copy(last.ctx)
            last.ctx.frame_size = self._start_size(history)
        points = self._saved_points(history, last.base, last.ctx) if self._checkpoint_eligible(history, last.ctx) else {}
        count = max((n for n in points if n <= history.cursor), default=0)
        ops = history.active[count:]
        return replay_edits(last.base, ops, last.ctx, start=pickle.loads(points[count]) if count in points else None,
                            mark_every=max(8, len(ops) // 16))

    def _move_history(self, delta, expected=None):
        self._need_last()
        s = self._session
        if expected is not None and (type(expected) is not int or expected != s.history.revision):
            action = 'undone' if delta < 0 else 'redone'
            raise RpcError(INVALID_EDIT, f'The timeline changed. Nothing was {action}.')
        old_cursor = s.history.cursor
        history = s.history.move(delta)
        crossed = s.history.ops[old_cursor-1 if delta < 0 else old_cursor] if history.cursor != old_cursor else {}
        state = self._replay_history(history)
        transcript = self._validate_transcript(state)
        save_history(s.project, history, s.history.revision, self._sequence())
        s.history = history
        self._reapply(state, transcript)
        return {**self._edit_result(), **(self._refresh_plan_files() if crossed.get('kind') in
                                         {'broll_replace', 'screencast_update'} else {})}

    def m_edits_undo_steps(self, p):
        self._need_last()
        s = self._session
        op_ids = p.get('op_ids') if isinstance(p, dict) else None
        if (not isinstance(op_ids, list) or not op_ids or any(type(op_id) is not int for op_id in op_ids)
                or len(set(op_ids)) != len(op_ids)):
            raise RpcError(INVALID_PARAMS, 'op_ids is a list of history step ids')
        expected = p.get('expected_revision')
        if type(expected) is not int or expected != s.history.revision:
            raise RpcError(INVALID_EDIT, 'The timeline changed. Nothing was undone.')
        original = s.history
        active = original.ops[:original.cursor]
        if not set(op_ids).issubset(op['id'] for op in active):
            raise RpcError(INVALID_EDIT, 'Part of this answer was already undone. Use Undo in the Edit menu.')
        crossed = active[-len(op_ids):]
        tags = [op.get('chat') for op in crossed]
        latest = tags[-1]
        question = latest.get('question') if isinstance(latest, dict) else None
        if ([op['id'] for op in crossed] != op_ids or not isinstance(question, str) or not question
                or any(not isinstance(tag, dict) or tag.get('question') != question for tag in tags)):
            raise RpcError(INVALID_EDIT, 'The timeline was also changed by hand. Use Undo in the Edit menu.')
        for op in active[:-len(op_ids)]:
            tag = op.get('chat')
            if isinstance(tag, dict) and tag.get('question') == question:
                raise RpcError(INVALID_EDIT, 'Some changes from this answer are missing. Use Undo in the Edit menu.')

        checked = []
        history = original
        try:
            for _ in op_ids:
                history = history.move(-1)
                state = self._replay_history(history)
                transcript = self._validate_transcript(state)
                checked.append(history)
        except (RpcError, HistoryError) as exc:
            raise RpcError(INVALID_EDIT, f'Nothing was undone. {exc}') from exc

        current = original
        failure = 'The history could not be saved'
        try:
            for history in checked:
                save_history(s.project, history, current.revision, self._sequence())
                current = history
            failure = 'The timeline could not be updated'
            s.history = current
            self._reapply(state, transcript)
            result = self._edit_result()
        except (RpcError, ValueError, OSError) as exc:
            if current is not original:
                try:
                    while current.cursor < original.cursor:
                        history = current.move(1)
                        save_history(s.project, history, current.revision, self._sequence())
                        current = history
                except (HistoryError, OSError) as restore:
                    raise RpcError(INVALID_EDIT, f'The history could not be saved or restored: {exc}. {restore}') from restore
                finally:
                    s.history = current
                    self._reapply()
                    self._notify('timeline.changed', {'result': self._edit_result()})
            raise RpcError(INVALID_EDIT, f'Nothing was undone. {failure}: {exc}') from exc

        refresh = any(op['kind'] in {'broll_replace', 'screencast_update'} for op in crossed)
        return {**result, **(self._refresh_plan_files() if refresh else {})}

    def m_edits_list(self, p):
        self._need_last()
        return {"log": self._log_entries(), **self._session.history.status()}


    def _cancel_chat(self):
        turn = self._chat
        if turn is not None:
            turn.cancel.cancel()
        return turn is not None

    def m_chat_list(self, p):
        from . import chat
        return chat.listing(self, p)

    def m_chat_send(self, p):
        from . import chat
        return chat.send(self, p)

    def m_chat_picture(self, p):
        from . import chat_pictures
        project = self._need_session().project
        try:
            return chat_pictures.store(project, p.get('data'))
        except ValueError as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from None

    def m_chat_cancel(self, p):
        return {"cancelled": self._cancel_chat()}

    def m_chat_compact(self, p):
        from . import chat
        return chat.compact(self, p)

    def m_chat_reply(self, p):
        from . import chat
        return chat.reply(self, p)

    def m_chat_job(self, p):
        from . import chat
        return chat.record_job(self, p)

    def m_chat_clear(self, p):
        from . import chat
        return chat.clear(self)

    def m_reference_capture(self, p):
        from . import chat
        return chat.capture(self, p)

    def m_reference_resolve(self, p):
        from . import chat
        return chat.resolve(self, p)

    # ---- review queue (Phase 7) — everything that wants human eyes, navigable ----

    def _reviewed_path(self):
        return self._sequence_path(REVIEWED)

    def m_review_get(self, p):
        last = self._need_last()
        wire = [s for s in serialize_timeline(last.segments, last.assets)["segments"] if s['kind'] != 'external']
        spans = [{"span_id": sp.span_id, "text": sp.text} for sp in last.st.spans]
        reviewed = set(load_json(self._reviewed_path(), default=[]) or [])
        qa_report = load_json(self._sequence_path(QA_REPORT), default=None)
        qa_sig = None
        if qa_report:
            from .qa import TIMEBASE, timeline_sig
            # sign at the report's recorded timebase — the default here would flag a
            # non-default-timebase render's valid QA as perpetually stale
            qa_sig = timeline_sig(last.segments, qa_report.get("timebase", TIMEBASE),
                                  last.assets)
        status = {e["id"]: e["status"] for e in (last.edit_log or [])}
        dropped = frozenset(op["span_id"] for op in self._session.history.active
                            if op.get("kind") == "drop_span"
                            and op.get("span_id") is not None
                            and status.get(op.get("id")) == "applied")
        dropped |= self._excluded_spans()
        edit_covered = frozenset(self._absorbed())
        report = self.m_cut_report({})
        data = review.assemble(wire, spans, last.edit_log or [], reviewed,
                               qa_report=qa_report, qa_sig=qa_sig,
                               pacing=getattr(last, "pacing", []), dropped_spans=dropped,
                               derived_notes=self._script_notes(),
                               edit_covered=edit_covered,
                               private_text=screen_text_hits(*self._screen_text_scope(last)),
                               cut_items=report["items"])
        return {**data, "cut_numbers": report["line"]}

    def m_cut_report(self, p):
        from .cut_report import cut_report, numbers_line
        last = self._need_last()
        if self._is_tall() or not self._has('talking_head'):
            return {"items": [], "numbers": {}, "line": ""}
        project, layout = self._session.project, self._track_layout(last)
        try:
            sections = self._effective_sections()
            chapters = chapter_starts(sections, self._broll_words(sections))
        except (RpcError, ValueError, OSError):
            chapters = []
        appearances, _, _ = inset_appearances(project, last.segments, getattr(last, "overlays", ()), last.assets,
                                              TIMEBASE, layout=layout)
        modes = graphics_modes(project, last.assets)
        report = cut_report(layout, last.assets, self._size(last),
                            chapters, [(item.start_frame, item.end_frame) for item in appearances],
                            frozenset(asset_id for asset_id, mode in modes.items() if mode == "overlay"))
        return {**report, "line": numbers_line(report["numbers"])}

    def _script_notes(self):
        script, project = self._session.script, self._session.project
        if not script:
            return derived_notes(project)
        if self._sequence() != MAIN:
            return []
        last = self._last
        if Path(script) == Path(project) / RETOLD_MD:
            return retold_notes(project, last.st.assets)
        if not hasattr(last, "extra_lines"):
            ctx = last.ctx
            last.extra_lines = extra_line_notes(ctx.spoken_by_asset, last.st.assets, ctx.span_by_id.values(), ctx.tokens,
                                                ctx.attempts, last.base)
        return last.extra_lines

    def m_review_mark(self, p):
        self._need_session()
        key = p.get("key")
        if not key:
            raise RpcError(INVALID_PARAMS, "key is required")
        reviewed = set(load_json(self._reviewed_path(), default=[]) or [])
        if p.get("reviewed", True):
            reviewed.add(key)
        else:
            reviewed.discard(key)
        atomic_write(self._reviewed_path(), sorted(reviewed))
        return {"key": key, "reviewed": key in reviewed}

    def _lexicon_stored(self):
        from .lexicon import draft_lexicon
        s = self._need_session()
        project = Path(s.project)
        meta_path = project / "project.json"
        meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
        vocabulary = meta.get("vocabulary", ", ".join(s.vocabulary)) or ""
        lexicon = load_json(project / "lexicon.json")
        if lexicon is None and s.script:
            try:
                script = Path(s.script).read_text()
            except (OSError, UnicodeError) as exc:
                raise RpcError(INVALID_EDIT, f'Could not read the script to draft spoken forms: {exc}') from exc
            lexicon = draft_lexicon(normalize_script(script)[1])
        return lexicon or {}, vocabulary

    def m_lexicon_get(self, p):
        from .lexicon import transcription_preview
        s = self._need_session()
        lexicon, vocabulary = self._lexicon_stored()
        proposed = p.get("vocabulary", vocabulary)
        if not isinstance(proposed, str):
            raise RpcError(INVALID_PARAMS, "vocabulary must be text")
        engine = p.get("engine", self._engine)
        if engine not in ("local", "elevenlabs"):
            raise RpcError(INVALID_PARAMS, "Choose local or ElevenLabs transcription")
        media = self._visible_media().values()
        result = {"lexicon": lexicon, "hash": lexicon_hash(lexicon, vocabulary),
                  "vocabulary": parse_vocabulary(vocabulary), "transcription": None}
        try:
            result["transcription"] = transcription_preview(s.project, s.inputs, media, engine, s.model,
                parse_vocabulary(proposed), bool(s.history.source_generation))
        except (OSError, ValueError) as exc:
            result["transcription_error"] = str(exc)
        return result

    def m_lexicon_save(self, p):
        s = self._need_session()
        lex = p.get("lexicon")
        if (not isinstance(lex, dict) or any(not isinstance(k, str) or not k.strip()
                or not isinstance(v, list) or any(not isinstance(x, str) or not x.strip() for x in v)
                for k, v in lex.items())):
            raise RpcError(INVALID_PARAMS, "lexicon must map each word to a list of spoken forms")
        if "vocabulary" in p and not isinstance(p["vocabulary"], str):
            raise RpcError(INVALID_PARAMS, "vocabulary must be text")
        if "base_hash" in p:
            base_hash = p["base_hash"]
            if not isinstance(base_hash, str):
                raise RpcError(INVALID_PARAMS, "base_hash is the hash lexicon.get returned")
            if base_hash != lexicon_hash(*self._lexicon_stored()):
                raise RpcError(INVALID_EDIT, LEXICON_CHANGED)
        meta_path = Path(s.project) / "project.json"
        prior = None
        if "vocabulary" in p:
            prior = meta_path.read_text()
            meta = json.loads(prior)
            meta["vocabulary"] = ", ".join(parse_vocabulary(p["vocabulary"]))
            atomic_write(meta_path, meta)
        try:
            atomic_write(Path(s.project) / "lexicon.json", lex)
        except OSError:
            if prior is not None:
                atomic_write(meta_path, prior)
            raise
        return {"terms": len(lex), "reprocess_required": True}

    def m_export(self, p):
        last = self._need_last()
        out_xml, out_otio = p.get("out_xml"), p.get("out_otio")
        if not (last.segments and self._has_takes()) and (out_otio or out_xml and not (
                getattr(last, 'overlays', ()) or (getattr(last, 'layout', None) or {}).get('clips'))):
            raise RpcError(INVALID_PARAMS, REASONS["takes" if self._has("talking_head") else "clips"])
        if out_otio and (reason := self._export_refusals(last).get('otio')):
            raise RpcError(INVALID_PARAMS, reason)
        style = _subtitle_style(p.get("subtitles"))
        text_writers = {"srt": write_words_srt, "transcript_srt": partial(write_transcript_srt, style=style),
                        "words_txt": write_words_txt, "transcript_txt": partial(write_transcript_txt, style=style)}
        outputs = ("xml", "otio", *text_writers, "chapters", "screencasts", "footage_map")
        if not any(p.get(f"out_{key}") for key in outputs):
            raise RpcError(INVALID_PARAMS, "At least one export output path is required")
        try:
            validate_export_paths([p[f"out_{key}"] for key in outputs if p.get(f"out_{key}")], last.assets)
        except ValueError as e:
            raise RpcError(INVALID_PARAMS, str(e)) from e
        captions_clip = p.get("captions_clip")
        captions_on = self._session is not None and sequences.entry(self._session.project, self._sequence())["captions"]["on"]
        if captions_clip and not out_xml:
            raise RpcError(INVALID_PARAMS, "A caption clip goes with an XML export.")
        if captions_clip and not captions_on:
            raise RpcError(INVALID_PARAMS, "Captions are off in this sequence.")
        look = p.get("look")
        if look is not None and not isinstance(look, dict):
            raise RpcError(INVALID_PARAMS, "The look must be an object.")
        resolve = bool(p.get('resolve'))
        tracked = p.get('track_export') or resolve or getattr(last, 'layout', None) is not None
        track_xml = out_xml and (tracked or self._native_only())
        if out_xml and p.get("finishing_kit") and (kit_path := Path(p["finishing_kit"]).expanduser()).exists() and any(
                companion.exists() and companion.samefile(kit_path)
                for companion in (manifest_path(out_xml), Path(out_xml).with_name(f'{Path(out_xml).stem} redactions.json'))):
            raise RpcError(INVALID_PARAMS, "The finishing kit has the same name as this export’s finishing.json or redactions.json. "
                                           "Rename the kit or export under another name.")
        try:
            kit, skipped = load_kit(p["finishing_kit"]) if track_xml and p.get("finishing_kit") and self._has('talking_head') and not self._is_tall() else (None, {})
        except ValueError as e:
            raise RpcError(INVALID_PARAMS, str(e)) from e
        res = {}
        untranscribed = []
        try:
            from .footage_map import word_list
            words = out_xml and self._session and word_list(self._session.project)
            narration = (narration_segments(getattr(last, 'layout', None), last.segments) if p.get("graphics")
                         else self._heard_narration(last))
            for key, writer in text_writers.items():
                if path := p.get(f"out_{key}"):
                    if key == "srt" and p.get("graphics") and (graphics := self._graphics_words()) is not None:
                        atomic_write(path, srt_text([(w['start_ms'], w['end_ms'], w['text']) for w in graphics]))
                    else:
                        writer(narration, last.st.corrected, path)
                    res[key] = path
            if path := p.get("out_chapters"):
                sections = self._effective_sections()
                write_chapters(sections, self._broll_words(sections), path)
                res["chapters"] = path
            if path := p.get("out_screencasts"):
                from .broll_run import switched_off
                from .export_screencasts import write_screencast_transcripts
                vocabulary = tuple(self._need_session().vocabulary)
                screencasts = [entry for entry in self._visible_media(getattr(last, 'media', {})).values() if entry.role == 'screencast']
                off = switched_off(self._need_session().project)
                on = [entry for entry in screencasts if entry.id not in off]
                if screencasts and not on:
                    raise ValueError('Every screencast is switched off. Switch one on to export its transcript.')
                untranscribed = write_screencast_transcripts(
                    [(entry.asset, self._media_status(entry, vocabulary)) for entry in on], path)
                if left_out := len(screencasts) - len(on):
                    untranscribed.append(f'{left_out} switched-off screencast was left out.' if left_out == 1
                                         else f'{left_out} switched-off screencasts were left out.')
                res["screencasts"] = path
            if path := p.get("out_footage_map"):
                from .footage_map import export_text, load_maps
                media = self._visible_media(getattr(last, 'media', {}))
                maps = load_maps(self._need_session().project, media)
                if not maps:
                    raise ValueError('No switched-on screencast is fully mapped. Map footage first.')
                atomic_write(path, export_text(maps, {e.asset.id: e.asset for e in media.values()}))
                res["footage_map"] = path
        except ValueError as e:
            raise RpcError(INVALID_PARAMS, str(e)) from e
        # the replay registry, not st.by_id: it carries insert-op external assets
        tall = self._tall_facts(last) if self._is_tall() else None
        if self._session is None or tall:
            appearances, crops, inset_omissions = [], {}, []
        else:
            appearances, crops, inset_omissions = inset_appearances(
                self._session.project, last.segments, getattr(last, "overlays", ()),
                last.assets, TIMEBASE, layout=self._track_layout(last))
        nests, cards, starts = [], [], []
        if out_xml and not tall:
            try:
                sections = self._effective_sections() if self._session else []
                slots = self._broll_slots(sections) if sections else []
                nests = section_runs(slots, last.segments, TIMEBASE)
                if sections and self._sequence() == MAIN:
                    starts = section_starts(sections, slots, self._broll_words(sections))
            except (RpcError, ValueError, OSError):
                nests = []
        if track_xml:
            from .export_tracks import write_tracks
            from .render import SourceChangedError
            finishing = Finishing(
                look=look, kit=kit, kit_path=p['finishing_kit'] if kit else None, skipped=skipped,
                graphics_modes=graphics_modes(self._session.project, last.assets) if self._session else {},
                intro_assets=frozenset(e.asset.id for e in getattr(last, 'media', {}).values() if e.role == 'intro'),
                caption_srt=p.get('caption_srt') or None, talking_head=self._has('talking_head'))
            try:
                cards = write_tracks(self._track_layout(last), last.segments, last.assets, out_xml,
                                     p.get('effect_media', []), self._cancel, log=self._progress, nests=nests,
                                     insets=appearances, inset_crops=crops, media=self._size_media(last),
                                     size=self._stored_size(), name=self._export_name(), tall=tall,
                                     captions=captions_clip or None, finishing=finishing,
                                     section_starts=starts, spans=last.span_by_id, resolve=resolve)
            except (ValueError, OSError, SourceChangedError) as exc:
                raise RpcError(INVALID_PARAMS, str(exc)) from exc
            res['xml'] = out_xml
            res['finishing'] = str(manifest_path(out_xml))
        elif out_xml:
            write_xmeml(last.segments, last.assets, last.span_by_id, out_xml,
                        overlays=getattr(last, "overlays", ()),
                        insets=appearances, inset_crops=crops, nests=nests, media=getattr(last, 'media', {}).values(),
                        size=self._stored_size(), name=self._export_name())
            res["xml"] = out_xml
        if out_otio:
            write_otio(last.segments, last.assets, out_otio, overlays=getattr(last, "overlays", ()))
            res["otio"] = out_otio
        if out_xml or out_otio:
            res["warnings"] = [] if tracked else ["NLE exports preserve source cut positions but do not bake in preview audio preparation or fades."]
            res["warnings"].extend(inset_omissions)
            if out_xml and not tracked:
                res["warnings"].append("XML uses source audio channel 1; stereo AI clips can sound different from the preview and MP4.")
            if out_xml and appearances:
                res["warnings"].extend(line.replace("Premiere", "DaVinci Resolve") if resolve else line for line in XML_INSET_WARNINGS)
            if out_otio and appearances:
                res["warnings"].append("OTIO export omits the inset picture.")
            if out_otio and any(clip.opacity < 1 for clip in getattr(last, "overlays", ())):
                res["warnings"].append("OTIO export does not apply screencast opacity.")
            if out_otio and _effects_enabled(last):
                res["warnings"].append("OTIO export omits zooms and highlights.")
            if out_otio:
                res["warnings"].append("OTIO export is video-only and contains no audio track.")
            if cards:
                res["warnings"].append(RESOLVE_CARD_WARNING if resolve else CARD_MASK_WARNING)
            res["warnings"].extend(f"The finishing kit file for {key} does not exist, so the export left it out: {path}"
                                   for key, path in skipped.items())
            if out_xml and p.get("finishing_kit") and not track_xml:
                res["warnings"].append("The finishing kit and finishing.json need the track timeline.")
        private = screen_text_hits(*self._screen_text_scope(last)) if out_xml and self._session else []
        if words or private:
            from .footage_map import redactions, saved_maps
            media = getattr(last, 'media', {})
            report = redactions(words or {'never_show': [], 'fine_to_show': []}, self._track_layout(last), *saved_maps(self._session.project, media),
                                {e.asset.id: e.asset.filename for e in media.values() if e.role == 'screencast'}, TIMEBASE)
            path = Path(out_xml).with_name(f'{Path(out_xml).stem} redactions.json')
            count = len(report['redactions'])
            report['redactions'] += [{key: value for key, value in row.items() if key not in ('key', 'at_s')} for row in private]
            report['redactions'].sort(key=lambda row: row['timeline_frames'][0])
            listed = f' They are listed in {path.name}.'
            try:
                atomic_write(path, report)
                res['redactions'] = str(path)
            except OSError:
                listed = ''
                res['warnings'].append(f'{path.name} could not be saved.')
            if count:
                res['warnings'].append(f'{count} screencast {"stretch shows" if count == 1 else "stretches show"} '
                                       f'never-show words.{listed}')
        if out_xml and captions_on and not captions_clip:
            res["warnings"].append("This XML has no caption clip. Export it from the app to add the captions.")
        if untranscribed:
            res.setdefault("warnings", []).extend(untranscribed)
        return res

    def m_shutdown(self, p):
        self.m_shorts_fill_cancel({})
        self._running = False
        self._cancel_waveforms()
        self._cancel_audio()
        return {"ok": True}

    def _dispatch(self, req: dict) -> None:
        rid = req.get("id")
        method = req.get("method")
        if not isinstance(method, str):
            self._respond(rid, error={"code": INVALID_REQUEST, "message": "method must be a string"})
            return
        params = req.get("params") or {}
        entry = self._methods.get(method)
        if entry is None:
            self._respond(rid, error={"code": METHOD_NOT_FOUND, "message": f"unknown method: {method}"})
            return
        handler, is_async = entry
        if method in self._SEQUENCE_BOUND and isinstance(params, dict):
            params = dict(params)
            wanted = params.pop("sequence", MAIN)
            if self._session is not None and wanted != self._sequence():
                self._respond(rid, error={"code": WRONG_SEQUENCE,
                                          "message": f"This belongs to sequence “{self._sequence_name(wanted)}”, which is not open."})
                return
        if self._builds and method in self._REFUSED_WHILE_BUILDING:
            self._respond(rid, error={"code": BUSY, "message": BUILDING_SHORTS})
            return
        if is_async:
            self._start_async(rid, lambda: handler(params), method, params)
            return
        if method == "chat.cancel":
            self._answer(rid, method, handler, params)
            return
        # sync mutators share session/timeline state with the worker thread; an
        # edit landing mid-align could be lost when the align overwrites _last
        if self._refused_now(method):
            self._respond(rid, error={"code": BUSY,
                                      "message": f"{method} rejected: an operation is running"})
            return
        with self._state_lock:
            self._answer(rid, method, handler, params)

    def _answer(self, rid, method, handler, params) -> None:
        try:
            if method == "waveform.get":
                self._start_waveform(rid, params)
                return
            if method == "audio.prepare":
                self._start_audio_prepare(rid, params)
                return
            if method == "shorts.fill":
                self._start_short_fill(rid, params)
                return
            self._respond(rid, result=handler(params))
        except Cancelled:
            self._respond(rid, error={"code": CANCELLED, "message": "cancelled"})
        except credentials.MissingAPIKey as e:
            self._respond(rid, error={"code": MISSING_API_KEY, "message": str(e)})
        except EngineFailure as e:
            self._respond(rid, error={"code": engine_failure_code(e), "message": str(e)})
        except HistoryError as e:
            self._respond(rid, error={"code": INVALID_EDIT, "message": str(e)})
        except RpcError as e:
            self._respond(rid, error={"code": e.code, "message": e.message})
        except Exception as e:                # noqa: BLE001
            traceback.print_exc()
            self._respond(rid, error={"code": INTERNAL_ERROR, "message": f"{type(e).__name__}: {e}"})

    def run(self, stdin) -> int:
        try:
            for line in stdin:
                line = line.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line)
                except json.JSONDecodeError:
                    self._respond(None, error={"code": PARSE_ERROR, "message": "invalid JSON"})
                    continue
                if not isinstance(req, dict):     # a bare scalar or batch array must not kill the loop
                    self._respond(None, error={"code": INVALID_REQUEST,
                                               "message": "request must be a JSON object"})
                    continue
                self._dispatch(req)
                if not self._running:
                    break
            return 0
        finally:
            self.m_shorts_fill_cancel({})
            self._close_graphics(graphics_jobs.QUIT, wait_s=10)
            self._stop_setup()
            self._cancel_chat()
            if self._chat_worker is not None:
                self._chat_worker.join(timeout=5)
            self._cancel_waveforms()
            self._cancel_audio()
            self._waveform_pool.shutdown(wait=True)
            self._audio_pool.shutdown(wait=True)


def serve(model: str = TURBO, engine: str = DEFAULT_ENGINE) -> int:
    """Entry point for `graycut serve`. Hijacks stdout for the protocol wire and
    reroutes stray library prints to stderr so they can't corrupt the stream."""
    real_out, stdin = sys.stdout, sys.stdin
    sys.stderr = credentials.RedactingStream(sys.stderr)
    sys.stdout = sys.stderr
    server = Server(real_out, model, engine)

    def stop(signum, frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    try:
        return server.run(stdin)
    finally:
        server._cancel.cancel()
        if server._worker is not None:
            server._worker.join(timeout=5)
