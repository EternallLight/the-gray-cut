"""Internal edit model (Oracle findings §1). Boring dataclasses, script is truth (D1)."""
from __future__ import annotations

import functools
import re
from dataclasses import dataclass, field
from enum import Enum


class Label(str, Enum):
    MATCH = "match"
    FILLER = "filler"
    FALSE_START = "false-start"
    AD_LIB = "ad-lib"
    REPEATED_READ = "repeated-read"
    UNCERTAIN = "uncertain"


@functools.cache
def normalize(s: str) -> str:
    """Lowercase, strip everything but a-z0-9 (comparison key for tokens)."""
    return re.sub(r"[^a-z0-9]", "", s.lower())


@dataclass
class Asset:
    id: str
    path: str
    filename: str
    duration_s: float
    r_frame_rate: str          # exact rational, e.g. "30/1"
    avg_frame_rate: str        # differs iff VFR (phase-0 watch-item)
    timebase: int              # nominal integer fps for the timeline (30)
    width: int
    height: int
    audio_sample_rate: int
    audio_channels: int
    sha256: str
    wav_path: str = ""
    is_vfr: bool = False       # genuine VFR (r vs avg fps differ beyond tolerance) -> conform to CFR
    has_audio: bool = True
    rotation: int = 0          # display rotation from stream metadata, degrees CW
    mtime: float = 0.0         # stat at probe time; render re-stats to catch swapped media
    size: int = 0
    is_external: bool = False  # External Clip (dropped file), never a transcribed Take


@dataclass
class ScriptToken:
    idx: int
    section_idx: int
    sent_idx: int
    original: str
    canonical: str
    display: str
    spoken_variants: list[str] = field(default_factory=list)
    punct_before: str = ""
    punct_after: str = ""
    is_numeral: bool = False    # bridged spelled<->digit number (Phase 2)
    char_lo: int = -1
    char_hi: int = -1

    @property
    def match_forms(self) -> list[list[str]]:
        """Each accepted spoken form as a list of normalized word-tokens.

        Single-word canonical + variants collapse to length-1 lists; multi-word
        variants ('cloud dot em dee') stay multi-token so the reconciler can
        consume several spoken words for one script token (D1/Δ5)."""
        forms = [[normalize(self.canonical)]]
        for v in self.spoken_variants:
            toks = [normalize(w) for w in v.split() if normalize(w)]
            if toks:
                forms.append(toks)
        return [f for f in forms if any(f)]


@dataclass
class Sentence:
    span_id: int
    section_idx: int
    lo: int                    # script token index range [lo, hi)
    hi: int
    text: str = ""             # display text (diagnostics)
    end_punct: str = "."       # sentence-final punctuation (pause prior, D4)
    para_end: bool = False     # ends a paragraph -> preserve a longer pause
    section_end: bool = False
    final: bool = False


@dataclass
class SpokenToken:
    idx: int                   # index within its asset's spoken stream
    asset_id: str
    start: float
    end: float
    text: str
    confidence: float
    label: Label = Label.UNCERTAIN
    via_numeral: bool = False  # matched a script token through numeral bridging
    voiced: tuple[float, float] | None = None


def voice(word) -> tuple[float, float]:
    return getattr(word, "voiced", None) or (word.start, word.end)


def middle(word) -> float:
    start, end = voice(word)
    return (start + end) / 2


@dataclass
class Attempt:
    asset_id: str
    span_id: int
    spoken_lo: int             # spoken index range [lo, hi) within asset
    spoken_hi: int
    mean_conf: float
    coverage: float
    selected: bool = False
    reasons: list[str] = field(default_factory=list)
    matched_scr_idxs: list[int] = field(default_factory=list)  # script tokens this read covered
    matched_idxs: list[int] = field(default_factory=list)      # spoken tokens genuinely matched (overlap resolution, FIX 4)
    matched_pairs: list[tuple[int, int, int]] = field(default_factory=list)
    score: float = 0.0                                  # weighted best-take score (Phase 2)
    breakdown: dict[str, float] = field(default_factory=dict)  # per-factor contribution
    forced: bool = False                                # picked by a forceTake override
    rescued: bool = False                               # recovered by the paraphrase rescue pass (FIX 8)
    # (asset_id, spoken_lo, spoken_hi, score) of near-tie rivals — emitted, never silently dropped
    alternates: list[tuple[str, int, int, float]] = field(default_factory=list)


def speech_segments(segs):
    """Only Span-backed segments. External Clips have no Span, so every
    Span-derived consumer (review queue, QA census, span coverage) must filter
    through here; total counts and the cut list keep the full list. Accepts
    EditSegments or their wire dicts."""
    return [s for s in segs
            if (s.get("kind", "speech") if isinstance(s, dict)
                else getattr(s, "kind", "speech")) == "speech"]


@dataclass
class EditSegment:
    asset_id: str
    span_id: int | None        # None for External Clips (no script sentence)
    source_in_s: float
    source_out_s: float
    handle_before_ms: int
    handle_after_ms: int
    confidence: float
    reasons: list[str] = field(default_factory=list)
    markers: list[str] = field(default_factory=list)
    alternates: list[tuple[str, int, int, float]] = field(default_factory=list)
    boundary_source: str = "whisper"    # "mfa" once precision-aligned (Phase 2)
    # Stable per-clip id for manual edits (Phase 5): base = str(span_id); a split
    # mints "<parent>:<op_id>". Ops target this so undo/reprocess replay is stable.
    seg_id: str = ""
    kind: str = "speech"       # "external" = dropped-in media with no Span/Take/transcript
    quiet_in_s: float | None = None
    quiet_out_s: float | None = None
    timeline_speed: float = 1.0
