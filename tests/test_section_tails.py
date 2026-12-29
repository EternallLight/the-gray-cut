from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.models import Asset, Attempt, SpokenToken
from graycut.script_norm import normalize_script
from graycut.trim import make_segments

SCRIPT = "# Title\n\n### One\n\nAlpha beta. Gamma delta.\n\nEpsilon zeta.\n\n### Two\n\nEta theta.\n"
WORDS = ["Alpha", "beta.", "Gamma", "delta.", "Epsilon", "zeta.", "Eta", "theta."]
STARTS = (2.0, 6.0, 10.0, 14.0)


def _cut(starts=STARTS, duration=30.0, regions=None):
    spans, tokens = normalize_script(SCRIPT)
    rows = [(WORDS[2 * k + j], t + 0.5 * j, t + 0.4 + 0.6 * j) for k, t in enumerate(starts) for j in (0, 1)]
    spoken = [SpokenToken(idx=i, asset_id="1", start=s, end=e, text=w, confidence=0.9)
              for i, (w, s, e) in enumerate(rows)]
    chosen = [Attempt(asset_id="1", span_id=k, spoken_lo=2 * k, spoken_hi=2 * k + 2, mean_conf=0.9,
                      coverage=1.0, matched_idxs=[2 * k, 2 * k + 1]) for k in range(len(starts))]
    asset = Asset(id="1", path="/m/1.mp4", filename="1.mp4", duration_s=duration, r_frame_rate="30/1",
                  avg_frame_rate="30/1", timebase=30, width=1920, height=1080,
                  audio_sample_rate=48000, audio_channels=1, sha256="x")
    return make_segments(chosen, {"1": spoken}, spans, {"1": asset},
                         {"1": regions} if regions else None, tokens)


def test_section_ends_and_the_final_sentence_keep_longer_pauses():
    tails = {s.span_id: round(s.source_out_s - (STARTS[s.span_id] + 1.0), 3) for s in _cut()}
    assert tails == {0: 0.24, 1: 0.24, 2: 0.87, 3: 1.65}, tails


def test_final_pause_stops_at_the_end_of_the_media():
    assert _cut(duration=15.5)[-1].source_out_s == 15.5


def test_section_end_pause_stops_before_the_next_clips_words():
    section_end, next_section = _cut(starts=(2.0, 6.0, 10.0, 11.5))[2:]
    assert 11.0 <= section_end.source_out_s <= next_section.source_in_s <= 11.5, (section_end, next_section)


def test_final_pause_plays_as_one_clip_up_to_a_later_noise():
    regions = [(t - 0.05, t + 1.05) for t in STARTS] + [(16.2, 16.5)]
    final = [s for s in _cut(regions=regions) if s.span_id == 3]
    assert [(s.seg_id, s.source_out_s) for s in final] == [("3", 16.2)], final


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
