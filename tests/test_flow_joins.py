"""Neighbour sentences read in one flow play as one take: no cut, the pause plays.

    uv run python tests/test_flow_joins.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.models import Asset, Attempt, EditSegment, Sentence, ScriptToken, SpokenToken
from graycut.trim import _butted, join_flowing, make_segments

WORDS = [("one", 1.0, 1.4), ("two", 1.5, 1.9), ("three", 2.4, 2.8), ("four", 2.9, 3.2)]


class _Ctx:
    def __init__(self, samples):
        self.data = None if samples is None else (np.asarray(samples, dtype="float32"), 1000)

    def samples(self, asset_id):
        return self.data

    def take_median_rms(self, asset_id):
        return 0.1


def _spoken(rows, asset="1"):
    return [SpokenToken(idx=i, asset_id=asset, start=s, end=e, text=t, confidence=0.9)
            for i, (t, s, e) in enumerate(rows)]


def _audio(rows, total_s=8.0):
    x = np.zeros(int(total_s * 1000), dtype="float32")
    for _, s, e in rows:
        x[round(s * 1000):round(e * 1000)] = 0.1
    return x


def _seg(span_id, t0, t1, asset="1", kind="speech"):
    return EditSegment(asset_id=asset, span_id=span_id, source_in_s=t0, source_out_s=t1,
                       handle_before_ms=0, handle_after_ms=0, confidence=0.9, kind=kind)


def _pair(**b):
    return [_seg(0, 0.9, 2.1), replace(_seg(1, 2.3, 3.4), **b)]


def _join(segs, rows=WORDS, samples=...):
    spoken = {"1": _spoken(rows), "2": _spoken(rows, "2")}
    join_flowing(segs, spoken, _Ctx(_audio(rows) if samples is ... else samples))
    return segs


def test_flowing_pair_is_butted_inside_the_pause():
    a, b = _join(_pair())
    assert _butted(a, b), (a, b)
    assert 1.9 <= a.source_out_s <= 2.4, a.source_out_s
    assert (a.source_in_s, b.source_out_s) == (0.9, 3.4)


def test_different_take_is_not_joined():
    assert not _butted(*_join(_pair(asset_id="2")))


def test_word_between_is_not_joined():
    rows = WORDS[:2] + [("uh", 2.15, 2.25)] + WORDS[2:]
    assert not _butted(*_join(_pair(), rows, _audio(WORDS)))


def test_pause_over_the_limit_is_not_joined():
    rows = WORDS[:2] + [("three", 2.8, 3.1), ("four", 3.15, 3.3)]
    assert not _butted(*_join(_pair(source_in_s=2.7), rows))


def test_loud_gap_is_not_joined():
    x = _audio(WORDS)
    x[2150:2250] = 0.1
    assert not _butted(*_join(_pair(), samples=x))


def test_rewind_is_not_joined():
    a, b = _join(_pair(source_in_s=2.0))
    assert (a.source_out_s, b.source_in_s) == (2.1, 2.0)


def test_external_clips_are_not_joined():
    assert not _butted(*_join([_seg(0, 0.9, 2.1, kind="external"), _seg(1, 2.3, 3.4, kind="external")]))


def test_missing_envelope_skips_the_join():
    assert not _butted(*_join(_pair(), samples=None))


def _tokens(words):
    return [ScriptToken(idx=i, section_idx=0, sent_idx=0, original=w, canonical=w, display=w)
            for i, w in enumerate(words)]


def _make(rows, smooth):
    asset = Asset(id="1", path="/m/1.mp4", filename="1.mp4", duration_s=10.0, r_frame_rate="30/1",
                  avg_frame_rate="30/1", timebase=30, width=1920, height=1080,
                  audio_sample_rate=48000, audio_channels=1, sha256="x", wav_path="/nonexistent.wav")
    spans = [Sentence(span_id=0, section_idx=0, lo=0, hi=2, text="one two."),
             Sentence(span_id=1, section_idx=0, lo=2, hi=4, text="three four.")]
    chosen = [Attempt(asset_id="1", span_id=k, spoken_lo=2 * k, spoken_hi=2 * k + 2, mean_conf=0.9,
                      coverage=1.0, matched_idxs=[2 * k, 2 * k + 1], matched_scr_idxs=[2 * k, 2 * k + 1])
              for k in range(2)]
    return make_segments(chosen, {"1": _spoken(rows)}, spans, {"1": asset},
                         tokens=_tokens([w for w, _, _ in rows]), ctx=_Ctx(_audio(rows)), smooth=smooth)


def test_make_segments_joins_flowing_sentences_with_and_without_smoothing():
    for smooth in (False, True):
        a, b = _make(WORDS, smooth)
        assert _butted(a, b) and 1.9 <= a.source_out_s <= 2.4, (smooth, a, b)


def test_make_segments_keeps_the_cut_after_a_long_pause():
    rows = WORDS[:2] + [("three", 3.1, 3.5), ("four", 3.6, 3.9)]
    for smooth in (False, True):
        a, b = _make(rows, smooth)
        assert not _butted(a, b), (smooth, a, b)


def test_otio_writes_one_clip_per_run_with_markers_at_their_sentence():
    import opentimelineio as otio
    from graycut.export_otio import write_otio
    asset = Asset(id="1", path="/m/1.mp4", filename="1.mp4", duration_s=10.0, r_frame_rate="30/1",
                  avg_frame_rate="30/1", timebase=30, width=1920, height=1080,
                  audio_sample_rate=48000, audio_channels=1, sha256="x")
    segs = [_seg(0, 1.0, 2.0), replace(_seg(1, 2.0, 3.5), markers=["ad-lib"]), _seg(2, 4.0, 5.0)]
    out = Path(tempfile.mkdtemp()) / "cut.otio"
    write_otio(segs, {"1": asset}, str(out))
    track = otio.adapters.read_from_file(str(out)).tracks[0]
    clips = list(track)
    assert [(c.source_range.start_time.value, c.source_range.duration.value) for c in clips] == [(30, 75), (120, 30)]
    assert [(m.name, clips[0].transformed_time(m.marked_range.start_time, track).value, m.marked_range.duration.value)
            for m in clips[0].markers] == [("ad-lib", 30, 45)]


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
