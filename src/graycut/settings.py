"""Per-project engine tuning: `<project>/settings.json`, written by the app's
Engine Tuning sheet (app/Sources/thegraycut/Settings.swift — key strings must
match verbatim) or edited by hand. Loaded and applied on EVERY build_segments
run, so deleting the file reverts a long-lived `serve` session and settings
never leak across projects. Missing file / missing keys = the pristine
defaults below, so goldens are untouched.

`apply()` rebinds module-level constants on trim/rescue/render — cheaper than
threading a config object through every signature, but it means consumers must
import the MODULE, not the name (a `from .trim import POST_PERIOD_MS` captures
the pre-rebind value forever). Durations in the JSON are integer milliseconds;
conversion to the engine's `*_S` seconds happens here, once.

A settings change taken between align and render leaves the render on the
align-time values until the next align — acceptable for a solo tool."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, fields, replace
from pathlib import Path

from . import autoscript, render, rescue, trim
from .scorer import ScorerWeights

FILE_NAME = "settings.json"


@dataclass(frozen=True)
class EngineSettings:
    # field defaults are read FROM the modules at import time (before any
    # rebind), so there is no second copy of the tuned numbers to drift
    pause_after_sentence_ms: float = trim.POST_PERIOD_MS
    pause_after_paragraph_ms: float = trim.POST_PARAGRAPH_MS
    pre_roll_ms: float = trim.PRE_ROLL_MS
    cut_handle_ms: float = trim.ACCURACY_HANDLE_MS
    max_pause_ms: float = trim.PAUSE_MAX_S * 1000
    kept_pause_ms: float = trim.PAUSE_KEEP_S * 1000
    kept_pause_paragraph_ms: float = trim.PAUSE_KEEP_PARA_S * 1000
    restart_slack_words: float = trim.RESTART_SLACK
    retake_gap_ms: float = trim.RETAKE_GAP_S * 1000
    redo_pause_ms: float = trim.REDO_PAUSE_S * 1000
    rescue_coverage: float = rescue.R_COVERAGE
    rescue_density: float = rescue.R_DENSITY
    rescue_rare_recall: float = rescue.R_RARE_RECALL
    alternate_margin: float = ScorerWeights.alt_margin
    hesitation_gap_ms: float = ScorerWeights.max_intra_gap_s * 1000
    repeat_min_run_words: float = trim.AUDIT_MIN_RUN
    repeat_window_ms: float = trim.AUDIT_WINDOW_S * 1000
    microfade_frames: float = render.MICROFADE_FRAMES
    ai_max_quiet_db: float = -42
    ai_noise_margin_db: float = 6
    derived_repeat_similarity: float = autoscript.REPEAT_SIMILARITY
    derived_repeat_window_ms: float = autoscript.REPEAT_WINDOW_S * 1000

    def apply(self) -> None:
        trim.POST_PERIOD_MS = self.pause_after_sentence_ms
        trim.POST_PARAGRAPH_MS = self.pause_after_paragraph_ms
        trim.PRE_ROLL_MS = self.pre_roll_ms
        trim.ACCURACY_HANDLE_MS = self.cut_handle_ms
        trim.PAUSE_MAX_S = self.max_pause_ms / 1000
        trim.PAUSE_KEEP_S = self.kept_pause_ms / 1000
        trim.PAUSE_KEEP_PARA_S = self.kept_pause_paragraph_ms / 1000
        trim.RESTART_SLACK = int(self.restart_slack_words)
        trim.RETAKE_GAP_S = self.retake_gap_ms / 1000
        trim.REDO_PAUSE_S = self.redo_pause_ms / 1000
        trim.AUDIT_MIN_RUN = int(self.repeat_min_run_words)
        trim.AUDIT_WINDOW_S = self.repeat_window_ms / 1000
        rescue.R_COVERAGE = self.rescue_coverage
        rescue.R_DENSITY = self.rescue_density
        rescue.R_RARE_RECALL = self.rescue_rare_recall
        render.MICROFADE_FRAMES = int(self.microfade_frames)
        autoscript.REPEAT_SIMILARITY = self.derived_repeat_similarity
        autoscript.REPEAT_WINDOW_S = self.derived_repeat_window_ms / 1000

    def merge_weights(self, base: ScorerWeights) -> ScorerWeights:
        return replace(base, alt_margin=self.alternate_margin,
                       max_intra_gap_s=self.hesitation_gap_ms / 1000)


RANGES: dict[str, tuple[float, float]] = {
    "pause_after_sentence_ms": (0, 2000),
    "pause_after_paragraph_ms": (0, 3000),
    "pre_roll_ms": (0, 1000),
    "cut_handle_ms": (0, 1000),
    "max_pause_ms": (100, 5000),
    "kept_pause_ms": (0, 5000),
    "kept_pause_paragraph_ms": (0, 5000),
    "restart_slack_words": (0, 10),
    "retake_gap_ms": (500, 10000),
    "redo_pause_ms": (0, 2000),
    "rescue_coverage": (0.5, 1.0),
    "rescue_density": (0.5, 1.0),
    "rescue_rare_recall": (0.5, 1.0),
    "alternate_margin": (0.0, 0.5),
    "hesitation_gap_ms": (100, 3000),
    "repeat_min_run_words": (2, 8),
    "repeat_window_ms": (1000, 60000),
    "microfade_frames": (0, 10),
    "ai_max_quiet_db": (-70, -20),
    "ai_noise_margin_db": (0, 20),
    "derived_repeat_similarity": (50, 100),
    "derived_repeat_window_ms": (1000, 120000),
}


def load(project: str | Path, log=print) -> EngineSettings:
    path = Path(project) / FILE_NAME
    if not path.exists():
        return EngineSettings()
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        log(f"      {FILE_NAME} ignored (unreadable: {e})")
        return EngineSettings()
    if not isinstance(data, dict):
        log(f"      {FILE_NAME} ignored (expected an object)")
        return EngineSettings()

    known = {f.name for f in fields(EngineSettings)}
    vals: dict[str, float] = {}
    for k, v in data.items():
        if k not in known:
            log(f"      {FILE_NAME}: unknown key '{k}' ignored")
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            log(f"      {FILE_NAME}: '{k}' must be a finite number, ignored")
            continue
        lo, hi = RANGES[k]
        c = min(max(float(v), lo), hi)
        if c != v:
            log(f"      {FILE_NAME}: '{k}'={v} clamped to {c}")
        vals[k] = c

    s = EngineSettings(**vals)
    # a kept pause longer than the compression threshold would re-insert
    # silence the compressor just removed — clamp the kept side down
    kept = {k: s.max_pause_ms for k in ("kept_pause_ms", "kept_pause_paragraph_ms")
            if getattr(s, k) > s.max_pause_ms}
    if kept:
        for k in kept:
            log(f"      {FILE_NAME}: '{k}' clamped to max_pause_ms ({s.max_pause_ms:g})")
        s = replace(s, **kept)
    if vals:
        log(f"      {FILE_NAME}: {len(vals)} tuning override(s) active")
    return s
