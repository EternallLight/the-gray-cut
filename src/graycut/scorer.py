"""Weighted best-take scorer (Δ4 / D3, Oracle findings Stage F).

Replaces selection v0's `coverage + 0.3*conf`. Every factor and weight lives in
ONE tunable `ScorerWeights` dataclass (task requirement: not scattered). Audio
sanity is deliberately simple — clipping + RMS from the 16k mono analysis WAV,
NO NISQA/DNSMOS (explicitly out of scope).

Factors are normalized to ~[0,1]; penalties are [0,1] magnitudes subtracted with
their own weights. `score_attempt` fills `attempt.score`/`attempt.breakdown`;
group-relative recency is added by selection (it needs the whole span group)."""
from __future__ import annotations

import wave
from dataclasses import dataclass, field

from .lexicon import is_technical
from .models import Asset, Attempt, Label, Sentence, ScriptToken, SpokenToken


@dataclass(frozen=True)
class ScorerWeights:
    # positive factors (Oracle Stage F)
    coverage: float = 4.0
    confidence: float = 2.0
    term: float = 1.5
    fluency: float = 1.0
    audio: float = 0.5
    recency: float = 0.0     # tuned to 0 on multi-video labels; group-relative rank misorders 10+ named takes
    continuity: float = 0.5  # bonus for staying on a neighbouring span's take — an out-of-section fragment must beat the section's take by more than this to interrupt it
    # delivery (speaker-relative; multi-video tuning left both at 0.0 — no gain on the labels)
    energy: float = 0.0
    pace: float = 0.0
    # penalties (subtracted)
    false_start: float = 2.0
    filler: float = 1.5
    pause: float = 1.0
    clipping: float = 1.0
    # thresholds / tuning knobs
    natural_wps: tuple[float, float] = (2.0, 4.5)   # plausible words/sec band
    max_intra_gap_s: float = 0.7                     # hesitation gap between matched words
    clip_level: float = 0.98                         # |sample| at/above this = clipped
    rms_floor: float = 0.03                          # below -> too quiet
    rms_ceil: float = 0.40                           # above -> too hot
    alt_margin: float = 0.06                         # rivals within this score frac -> alternates


@dataclass
class ScoringContext:
    spoken_by_asset: dict[str, list[SpokenToken]]
    tokens: list[ScriptToken]
    span_by_id: dict[int, Sentence]
    assets: dict[str, Asset]
    _audio: dict[str, object] = field(default_factory=dict)   # asset_id -> normalized samples
    _take_rms: dict[str, float | None] = field(default_factory=dict)
    _take_rate: dict[str, float | None] = field(default_factory=dict)

    def samples(self, asset_id: str):
        """Whole WAV as a float array in [-1,1], cached. None if unreadable
        (audio factors then degrade to neutral — never a hard failure)."""
        if asset_id in self._audio:
            return self._audio[asset_id]
        arr = None
        try:
            import numpy as np
            with wave.open(self.assets[asset_id].wav_path, "rb") as wf:
                raw = wf.readframes(wf.getnframes())
                sr = wf.getframerate()
            arr = (np.frombuffer(raw, dtype=np.int16).astype("float32") / 32768.0, sr)
        except Exception:
            arr = None
        self._audio[asset_id] = arr
        return arr

    def take_median_rms(self, asset_id: str) -> float | None:
        """Median per-word RMS across the take — the speaker's own energy norm.
        None if audio unreadable (factor degrades to neutral)."""
        if asset_id in self._take_rms:
            return self._take_rms[asset_id]
        data = self.samples(asset_id)
        out = None
        if data is not None:
            import numpy as np
            samples, sr = data
            vals = []
            for t in self.spoken_by_asset[asset_id]:
                a, b = max(0, int(t.start * sr)), min(len(samples), int(t.end * sr))
                if b > a:
                    seg = samples[a:b]
                    vals.append(float(np.sqrt(np.mean(seg * seg))))
            if vals:
                vals.sort()
                out = vals[len(vals) // 2]
        self._take_rms[asset_id] = out
        return out

    def take_articulation_rate(self, asset_id: str) -> float | None:
        """Words per VOICED second across the take (silence-free, so pauses between
        sentences don't pollute it). None if the take has no voiced time."""
        if asset_id in self._take_rate:
            return self._take_rate[asset_id]
        toks = self.spoken_by_asset[asset_id]
        voiced = sum(t.end - t.start for t in toks)
        out = len(toks) / voiced if voiced > 0 else None
        self._take_rate[asset_id] = out
        return out


def _audio_stats(ctx: ScoringContext, asset_id: str, t0: float, t1: float,
                 clip_level: float) -> tuple[float, float]:
    """(rms, clip_fraction) over source seconds [t0,t1). (0.1, 0.0) if no audio."""
    data = ctx.samples(asset_id)
    if data is None:
        return 0.1, 0.0
    import numpy as np
    samples, sr = data
    a, b = max(0, int(t0 * sr)), min(len(samples), int(t1 * sr))
    if b <= a:
        return 0.1, 0.0
    seg = samples[a:b]
    rms = float(np.sqrt(np.mean(seg * seg)))
    clip = float(np.mean(np.abs(seg) >= clip_level))
    return rms, clip


def _loudness(rms: float, w: ScorerWeights) -> float:
    if rms <= 0:
        return 0.0
    if rms < w.rms_floor:
        return rms / w.rms_floor
    if rms > w.rms_ceil:
        return max(0.0, 1.0 - (rms - w.rms_ceil) / w.rms_ceil)
    return 1.0


def _fluency(span_tokens: list[SpokenToken], w: ScorerWeights) -> float:
    """Speaking-rate plausibility over the matched window (duration sanity)."""
    if len(span_tokens) < 2:
        return 1.0
    dur = span_tokens[-1].end - span_tokens[0].start
    if dur <= 0:
        return 1.0
    wps = len(span_tokens) / dur
    lo, hi = w.natural_wps
    if lo <= wps <= hi:
        return 1.0
    return max(0.0, 1.0 - (lo - wps) / lo) if wps < lo else max(0.0, 1.0 - (wps - hi) / hi)


def _pause_penalty(span_tokens: list[SpokenToken], w: ScorerWeights) -> float:
    gaps = [span_tokens[i + 1].start - span_tokens[i].end for i in range(len(span_tokens) - 1)]
    if not gaps:
        return 0.0
    return sum(1 for g in gaps if g > w.max_intra_gap_s) / len(gaps)


def _energy(rms: float, take_rms: float | None) -> float:
    """Attempt loudness relative to the take's own median word loudness.
    1.0 at/above the norm; falls off linearly for a low-energy (trailing-off,
    mumbled) read. Neutral when the take norm is unknown."""
    if take_rms is None or take_rms <= 0:
        return 1.0
    return min(1.0, rms / take_rms)


def _pace(window: list[SpokenToken], take_rate: float | None) -> float:
    """Attempt articulation rate (words per voiced second) vs the take's own rate.
    1.0 when within ±25% of the norm; falls off linearly beyond. Catches rushed
    re-reads and dragging first attempts without an absolute wps band."""
    if take_rate is None or len(window) < 2:
        return 1.0
    voiced = sum(t.end - t.start for t in window)
    if voiced <= 0:
        return 1.0
    rate = len(window) / voiced
    dev = abs(rate - take_rate) / take_rate
    return 1.0 if dev <= 0.25 else max(0.0, 1.0 - (dev - 0.25))


def score_attempt(a: Attempt, ctx: ScoringContext, w: ScorerWeights = ScorerWeights()) -> None:
    spoken = ctx.spoken_by_asset[a.asset_id]
    window = spoken[a.spoken_lo:a.spoken_hi]
    span = ctx.span_by_id[a.span_id]

    tech = [t for t in ctx.tokens[span.lo:span.hi] if is_technical(t.display) and not t.is_numeral]
    matched = set(a.matched_scr_idxs)
    term = (sum(1 for t in tech if t.idx in matched) / len(tech)) if tech else 1.0

    fluency = _fluency(window, w)
    rms, clip = (_audio_stats(ctx, a.asset_id, window[0].start, window[-1].end, w.clip_level)
                 if window else (0.1, 0.0))
    audio = _loudness(rms, w)
    energy = _energy(rms, ctx.take_median_rms(a.asset_id))
    pace = _pace(window, ctx.take_articulation_rate(a.asset_id))

    span_len = max(1, span.hi - span.lo)
    n_false = sum(1 for t in window if t.label == Label.FALSE_START)
    n_filler = sum(1 for t in window if t.label == Label.FILLER)
    false_start = min(1.0, n_false / span_len)
    filler = min(1.0, n_filler / span_len)
    pause = _pause_penalty(window, w)

    bd = {
        "coverage": w.coverage * a.coverage,
        "confidence": w.confidence * a.mean_conf,
        "term": w.term * term,
        "fluency": w.fluency * fluency,
        "audio": w.audio * audio,
        "energy": w.energy * energy,
        "pace": w.pace * pace,
        "false_start": -w.false_start * false_start,
        "filler": -w.filler * filler,
        "pause": -w.pause * pause,
        "clipping": -w.clipping * clip,
    }
    a.breakdown = {k: round(v, 4) for k, v in bd.items()}
    a.score = round(sum(bd.values()), 4)


def _demo() -> None:
    # fluency ordering: a natural-rate read scores >= a rushed one
    fast = [SpokenToken(i, "1", i * 0.05, i * 0.05 + 0.04, "w", 0.9) for i in range(10)]
    normal = [SpokenToken(i, "1", i * 0.35, i * 0.35 + 0.3, "w", 0.9) for i in range(10)]
    w = ScorerWeights()
    assert _fluency(normal, w) >= _fluency(fast, w)
    # pause penalty fires on a long mid-window gap
    hes = [SpokenToken(0, "1", 0.0, 0.3, "a", 0.9), SpokenToken(1, "1", 2.0, 2.3, "b", 0.9)]
    assert _pause_penalty(hes, w) == 1.0
    assert _pause_penalty(normal, w) == 0.0
    # loudness band
    assert _loudness(0.1, w) == 1.0 and _loudness(0.0, w) == 0.0 and _loudness(0.001, w) < 0.1
    # delivery factors: neutral when norms are unknown; rate deviation penalized
    assert _energy(0.05, None) == 1.0 and _energy(0.05, 0.10) == 0.5 and _energy(0.2, 0.1) == 1.0
    slow = [SpokenToken(i, "1", i * 1.0, i * 1.0 + 0.9, "w", 0.9) for i in range(10)]
    assert _pace(normal, None) == 1.0
    assert _pace(normal, len(normal) / sum(t.end - t.start for t in normal)) == 1.0
    assert _pace(slow, 3.3) < 1.0     # ~1.1 w/voiced-s vs a 3.3 norm -> penalized
    print("scorer ok")


if __name__ == "__main__":
    _demo()
