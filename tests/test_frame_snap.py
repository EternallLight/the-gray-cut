"""Rational-time frame-snapping audit (PLAN Phase 3 / D12).

Proves the anti-drift property: because every cut snaps its source boundary
ABSOLUTELY (`frames(source_time)`), not incrementally from the previous cut, the
boundary error stays <= half a frame no matter how many segments precede it. An
incremental accumulator over the same 150 cuts drifts past a whole frame — that
is the bug D12 exists to prevent.

    uv run python tests/test_frame_snap.py
"""
from __future__ import annotations

import os
import sys
from fractions import Fraction

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.timeutil import frames, snap

T = 30                                   # nominal timeline timebase (xmeml)
FPS = Fraction(30000, 1001)              # 29.97 — genuinely rational source grid
N = 150                                  # >100 consecutive segments


def _cuts():
    """150 consecutive source cut times on the rational camera grid (~0.5s reads)."""
    return [Fraction(15 * i, 1) / FPS for i in range(N + 1)]   # frame 15*i / fps


def test_absolute_snap_error_never_exceeds_half_frame():
    cuts = _cuts()
    errs = [abs(frames(float(t), T) / T - float(t)) for t in cuts]
    worst = max(errs)
    assert worst <= 0.5 / T + 1e-9, f"absolute-snap error {worst*T:.3f} frames > 0.5"


def test_error_does_not_grow_with_segment_index():
    cuts = _cuts()
    errs = [abs(frames(float(t), T) / T - float(t)) * T for t in cuts]   # in frames
    first20, last20 = max(errs[:20]), max(errs[-20:])
    # no cumulative drift: the tail is no worse than the head (both <= 0.5 frame)
    assert last20 <= 0.5 + 1e-9 and last20 <= first20 + 1e-9, (first20, last20)


def test_incremental_accumulator_would_drift():
    """Contrast: rounding each segment's duration and summing drifts past a frame."""
    cuts = _cuts()
    acc = 0
    for a, b in zip(cuts, cuts[1:]):
        acc += round(float(b - a) * T)              # naive per-segment rounding
    incremental_err = abs(acc / T - float(cuts[-1])) * T
    absolute_err = abs(frames(float(cuts[-1]), T) / T - float(cuts[-1])) * T
    assert incremental_err > 1.0, incremental_err   # the drift bug is real…
    assert absolute_err <= 0.5 + 1e-9               # …and absolute snapping avoids it


def test_snap_invariants():
    # never zero-length; dur matches the exporters' math; monotonic in source time
    for in_s, out_s in [(1.0, 4.0), (0.0, 0.001), (10.5, 10.5), (2.0, 2.02)]:
        in_f, out_f = snap(in_s, out_s, T)
        assert out_f >= in_f + 1, (in_s, out_s, in_f, out_f)
        assert out_f - in_f == max(1, frames(out_s, T) - frames(in_s, T))


def test_100_segment_timeline_is_frame_exact():
    """A 100+ segment concatenation: timeline length is the integer sum of snapped
    durations — exact, no float in the accumulation (the xmeml/otio invariant)."""
    cuts = _cuts()
    total = 0
    for a, b in zip(cuts, cuts[1:]):
        in_f, out_f = snap(float(a), float(b), T)
        total += out_f - in_f
    assert isinstance(total, int) and total > 0
    # equals the whole-span snap within the per-boundary half-frame, not N*half
    span = frames(float(cuts[-1]), T) - frames(float(cuts[0]), T)
    assert abs(total - span) <= 1, (total, span)


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
