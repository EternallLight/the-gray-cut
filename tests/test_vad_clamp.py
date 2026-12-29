"""FIX 1 — handles must clamp against VAD speech regions, not just words.

Reproduces the user-heard "…per phase. | phase. I hadn't…" leak from asset 1.mp4
(ASR cache key 21177980f9368bf9) with synthesized tokens + regions — no media, no
MLX. A real speech region Whisper transcribed as NOTHING (the re-said "per phase."
pickup) is invisible to the word-only reconciler; build_segment must still keep the
next clip's pre-handle out of it.

    uv run python tests/test_vad_clamp.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.models import Asset, Sentence, SpokenToken
from graycut.trim import ACCURACY_HANDLE_MS, POST_PERIOD_MS, build_segment


def _asset():
    return {"1": Asset(id="1", path="/m/1.mp4", filename="1.mp4", duration_s=30.0,
                       r_frame_rate="30/1", avg_frame_rate="30/1", timebase=30, width=1920,
                       height=1080, audio_sample_rate=48000, audio_channels=1, sha256="x")}


def _tok(i, start, end):
    return SpokenToken(idx=i, asset_id="1", start=start, end=end, text="w", confidence=0.9)


# Whisper words on 1.mp4: "…one per phase." then a 4.7s gap (the re-said pickup is
# untranscribed) then "I hadn't touched the keyboard." Indices 0-7, contiguous.
_SPOKEN = [
    _tok(0, 14.52, 14.78),   # 1
    _tok(1, 14.78, 14.96),   # per
    _tok(2, 14.96, 15.38),   # phase.
    _tok(3, 20.10, 20.66),   # I
    _tok(4, 20.66, 20.98),   # hadn't
    _tok(5, 20.98, 21.26),   # touched
    _tok(6, 21.26, 21.48),   # the
    _tok(7, 21.48, 21.98),   # keyboard.
]
# VAD _regions from the same ASR cache JSON; [16.398, 20.190] is REAL SPEECH
# (the pickup) that Whisper heard as zero words.
_REGIONS = [(4.538, 15.395), (16.398, 20.190), (20.608, 22.013)]


def test_next_clip_prehandle_stops_at_untranscribed_pickup():
    """Clip B ("I hadn't…") pre-handle must not reach into the pickup region:
    src_in clamps to that region's end (20.190), not whisper-I(20.10) − 300ms."""
    span = Sentence(1, 0, 0, 0, text="I hadn't touched the keyboard.")
    seg = build_segment("1", span, _SPOKEN, 3, 8, 0.9, _asset(), regions=_REGIONS)
    assert seg.source_in_s >= 20.19 - 0.01, seg.source_in_s


def test_prev_clip_out_stops_before_pickup():
    """Clip A ("…one per phase.") post-handle must not spill into the pickup:
    src_out stays before region[16.398] (here its full 400ms handle already does)."""
    span = Sentence(0, 0, 0, 0, text="one per phase.")
    seg = build_segment("1", span, _SPOKEN, 0, 3, 0.9, _asset(), regions=_REGIONS)
    assert seg.source_out_s <= 16.40 + 0.01, seg.source_out_s


def test_generous_silence_keeps_full_handles():
    """No over-clamp: wide silence on both sides -> full pre/post handles."""
    spoken = [_tok(0, 6.0, 6.4), _tok(1, 6.5, 6.9), _tok(2, 7.0, 7.4)]
    regions = [(0.0, 1.0), (5.0, 8.0), (12.0, 13.0)]
    span = Sentence(0, 0, 0, 0, text="mid")
    seg = build_segment("1", span, spoken, 0, 3, 0.9, _asset(), regions=regions)
    assert abs(seg.source_in_s - (6.0 - ACCURACY_HANDLE_MS / 1000)) < 1e-6, seg.source_in_s
    assert abs(seg.source_out_s - (7.4 + POST_PERIOD_MS / 1000)) < 1e-6, seg.source_out_s


def test_vad_onset_anchors_tight_preroll():
    """When the region start agrees with the first word (<=0.6s apart), the true
    onset is known -> 100ms pre-roll from the REGION start, not word-300ms.
    Here: words at 20.10 in region (20.608, 22.013) -> src_in = 20.608 - 0.1."""
    span = Sentence(1, 0, 0, 0, text="I hadn't touched the keyboard.")
    seg = build_segment("1", span, _SPOKEN, 3, 8, 0.9, _asset(), regions=_REGIONS)
    assert abs(seg.source_in_s - (20.608 - 0.1)) < 1e-6, seg.source_in_s


def test_tail_clamp_never_clips_last_word():
    """Span-85 regression (test recording): a long voiced struggle between "style"
    and the re-said final word "tweaks." puts w1 in a LATER region than the
    majority of the last-3 words. The neighbouring-region clamp then lands INSIDE
    the selected range — it must floor at w1.end, never dropping the last word."""
    spoken = [_tok(0, 90.94, 91.38), _tok(1, 91.38, 91.81), _tok(2, 102.66, 103.10)]
    regions = [(88.0, 92.0), (92.5, 102.5), (102.6, 103.3)]
    span = Sentence(0, 0, 0, 0, text="subtle style tweaks.")
    seg = build_segment("1", span, spoken, 0, 3, 0.9,
                        {"1": Asset(id="1", path="/m/1.mp4", filename="1.mp4", duration_s=120.0,
                                    r_frame_rate="30/1", avg_frame_rate="30/1", timebase=30,
                                    width=1920, height=1080, audio_sample_rate=48000,
                                    audio_channels=1, sha256="x")},
                        regions=regions)
    assert seg.source_out_s >= 103.10 - 1e-6, seg.source_out_s


def test_head_clamp_never_clips_first_word():
    """Mirror of the tail guard: when the first word sits in an EARLIER region
    than the majority of the first-3 words, the previous-region clamp must cap
    at w0.start, never cutting into the first selected word."""
    spoken = [_tok(0, 10.0, 10.4), _tok(1, 21.0, 21.4), _tok(2, 21.4, 21.8)]
    regions = [(9.8, 10.5), (11.0, 20.5), (20.9, 22.0)]
    span = Sentence(0, 0, 0, 0, text="one two three")
    seg = build_segment("1", span, spoken, 0, 3, 0.9,
                        {"1": Asset(id="1", path="/m/1.mp4", filename="1.mp4", duration_s=120.0,
                                    r_frame_rate="30/1", avg_frame_rate="30/1", timebase=30,
                                    width=1920, height=1080, audio_sample_rate=48000,
                                    audio_channels=1, sha256="x")},
                        regions=regions)
    assert seg.source_in_s <= 10.0 + 1e-6, seg.source_in_s


def test_head_handle_stops_at_unclaimed_neighbour_token():
    """FIX 12 ('…cat' fragment, test recording): in continuous speech the 300ms
    pre-handle can cover the tail of an unclaimed token right before the read —
    src_in floors at that token's end, so no half-word opens the clip."""
    spoken = [_tok(0, 23.10, 23.56), _tok(1, 23.60, 23.90), _tok(2, 23.90, 24.30)]
    regions = [(22.0, 25.0)]                    # one region: VAD gives no boundary
    span = Sentence(0, 0, 0, 0, text="it works")
    seg = build_segment("1", span, spoken, 1, 3, 0.9, _asset(), regions=regions)
    assert seg.source_in_s >= 23.56 - 1e-6, seg.source_in_s


def test_tail_handle_stops_at_unclaimed_neighbour_token():
    """FIX 12 mirror (doubled 'That's' at the cut): the 240ms tail handle must not
    cover the onset of the unclaimed token right after the read."""
    spoken = [_tok(0, 27.80, 28.10), _tok(1, 28.10, 28.42), _tok(2, 28.52, 28.90)]
    regions = [(27.0, 30.0)]
    span = Sentence(0, 0, 0, 0, text="and yours.")
    seg = build_segment("1", span, spoken, 0, 2, 0.9, _asset(), regions=regions)
    assert seg.source_out_s <= 28.52 + 1e-6, seg.source_out_s


def test_claimed_neighbour_does_not_shrink_handles():
    """A neighbour token owned by an adjacent selected clip is genuine content —
    the overlap clamp owns that cut, so the handle stays as placed."""
    spoken = [_tok(0, 27.80, 28.10), _tok(1, 28.10, 28.42), _tok(2, 28.52, 28.90)]
    regions = [(27.0, 30.0)]
    span = Sentence(0, 0, 0, 0, text="and yours.")
    seg = build_segment("1", span, spoken, 0, 2, 0.9, _asset(), regions=regions,
                        claimed_idxs={2})
    assert seg.source_out_s > 28.52 + 1e-6, seg.source_out_s


def test_missing_regions_is_todays_behaviour():
    """Older cache without _regions -> no clamp, plain handles as before."""
    span = Sentence(1, 0, 0, 0, text="I hadn't touched the keyboard.")
    seg = build_segment("1", span, _SPOKEN, 3, 8, 0.9, _asset(), regions=None)
    assert abs(seg.source_in_s - (20.10 - 0.3)) < 1e-6, seg.source_in_s


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
