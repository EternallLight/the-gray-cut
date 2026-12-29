"""Rational time + frame snapping (PLAN D12: no float drift on cut boundaries)."""
from __future__ import annotations

from fractions import Fraction
from functools import lru_cache


def rate(r: str) -> float:
    """Parse an ffprobe rational rate string ('30/1', '2181600/72721') to float."""
    num, _, den = r.partition("/")
    d = int(den) if den else 1
    return int(num) / d if d else 0.0


@lru_cache(maxsize=8192)
def frames(sec: float, timebase: int) -> int:
    """Timeline-frame count at an integer timebase (xmeml uses nominal 30)."""
    return round(Fraction(sec).limit_denominator(1_000_000) * timebase)


def snap(source_in_s: float, source_out_s: float, timebase: int) -> tuple[int, int]:
    """Frame-snapped [in, out) for a source range. THE cut math (D12): xmeml, OTIO
    and the renderer all route through this — no parallel snapping anywhere else.
    Each boundary is snapped absolutely from source time, so per-cut error is
    bounded (<=0.5 frame) and never accumulates across a long timeline."""
    in_f = frames(source_in_s, timebase)
    out_f = max(in_f + 1, frames(source_out_s, timebase))
    return in_f, out_f


def rational(seconds: float) -> dict:
    value = Fraction(str(seconds)).limit_denominator(10**9)
    return {"num": value.numerator, "den": value.denominator}
