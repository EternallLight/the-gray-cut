"""Dogfood fixes from the first real edit session (2026-07): the four defect
classes the user hand-fixed 200+ times, each now handled in the engine.

  1. Superseded head at a pause/retake split — fumble → pause → restart kept
     BOTH parts; the user deleted the head 24 times. Detected two ways: a
     transcribed re-read of the span opening, or a de-stuttered one (VAD heard
     the re-read as a voiced run-in Whisper never transcribed).
  2. Tail repair — the reconciler's restart heuristic can close a window
     mid-sentence (a mid-sentence 'the' matches the span's first word); the
     trailing clause then never reached the timeline.
  3. Head shave — fixed pads kept up to ~1s of dead lead-in (silence / breath /
     throat-clear) before the first word; the user tightened 23 clip heads.
  4. Continuity prior — a per-span independent max let a 2-word out-of-section
     fragment interrupt a run of clips from one take.

    uv run python tests/test_dogfood_fixes.py
"""
from __future__ import annotations

import os
import sys
from dataclasses import replace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.models import Asset, Attempt, EditSegment, Label, Sentence, ScriptToken, SpokenToken
from graycut.reconciler import (finalize_labels, flag_opposites, reconcile, repair_heads,
                                repair_tails)
from graycut.scorer import ScorerWeights, ScoringContext
from graycut.script_norm import normalize_script
from graycut.selection import select_weighted
from graycut.trim import (HEAD_SHAVE_MIN_S, PAUSE_KEEP_S, _retake_cut_intervals,
                          build_segment, land_in_silence, make_segments, tighten_pauses)


def _spoken(rows, asset="1"):
    return [SpokenToken(idx=i, asset_id=asset, start=s, end=e, text=t, confidence=0.9)
            for i, (t, s, e) in enumerate(rows)]


def _tokens(words):
    return [ScriptToken(idx=i, section_idx=0, sent_idx=0, original=w, canonical=w, display=w)
            for i, w in enumerate(words)]


def _assets():
    return {"1": Asset(id="1", path="/m/1.mp4", filename="1.mp4", duration_s=60.0,
                       r_frame_rate="30/1", avg_frame_rate="30/1", timebase=30, width=1920,
                       height=1080, audio_sample_rate=48000, audio_channels=1, sha256="x",
                       wav_path="/nonexistent.wav")}


# ---- 1. superseded head at a pause / retake split ----

def test_transcribed_restart_drops_head():
    """'the cat [pause] the cat sat on the mat' — the resumed side re-opens the
    span, so the aborted head is dropped and the survivor keeps the parent id."""
    tokens = _tokens(["the", "cat", "sat", "on", "the", "mat"])
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=6, text="the cat sat on the mat")
    spoken = _spoken([("the", 1.0, 1.2), ("cat", 1.3, 1.6),
                      ("the", 5.0, 5.2), ("cat", 5.3, 5.6), ("sat", 5.7, 6.0),
                      ("on", 6.1, 6.3), ("the", 6.4, 6.5), ("mat", 6.6, 7.0)])
    regions = [(0.9, 1.7), (5.0, 7.1)]                 # 3.3s silence between attempts
    seg = build_segment("1", span, spoken, 0, 8, 0.9, _assets(), regions=regions)
    parts = tighten_pauses(seg, span, spoken, 0, 8, regions, tokens=tokens)
    assert len(parts) == 1, parts
    assert parts[0].seg_id == seg.seg_id
    assert "trimmed-restart" in parts[0].markers
    assert parts[0].source_in_s >= 1.7                 # the fumble is gone


def test_destuttered_restart_recovers_untranscribed_reread():
    """'the cat [gap holding an UNTRANSCRIBED re-read] sat on the mat' — Whisper
    folded the re-read away, but the resumed VAD region opens well before the
    first resumed word. Drop the head AND start at the region onset so the
    untranscribed 'the cat' plays (incident B: 'the first evening')."""
    tokens = _tokens(["the", "cat", "sat", "on", "the", "mat"])
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=6, text="the cat sat on the mat")
    spoken = _spoken([("the", 1.0, 1.2), ("cat", 1.3, 1.6),
                      ("sat", 7.0, 7.3), ("on", 7.4, 7.6), ("the", 7.7, 7.8),
                      ("mat", 7.9, 8.3)])
    regions = [(0.9, 1.7), (5.5, 8.4)]                 # re-read lives in 5.5-7.0
    seg = build_segment("1", span, spoken, 0, 6, 0.9, _assets(), regions=regions)
    rcuts = _retake_cut_intervals(spoken, 0, 6, [0, 1, 2, 3, 4, 5], set(), PAUSE_KEEP_S)
    parts = tighten_pauses(seg, span, spoken, 0, 6, regions, retake_cuts=rcuts, tokens=tokens)
    assert len(parts) == 1, parts
    assert "trimmed-restart" in parts[0].markers
    assert abs(parts[0].source_in_s - 5.4) < 0.05, parts[0].source_in_s  # region onset - pre-roll


def test_short_run_in_keeps_both_parts():
    """A real thinking pause: the resumed region opens right at the resumed word
    (no voiced run-in) — both parts must survive, as before."""
    tokens = _tokens(["the", "cat", "sat", "on", "the", "mat"])
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=6, text="the cat sat on the mat")
    spoken = _spoken([("the", 1.0, 1.2), ("cat", 1.3, 1.6),
                      ("sat", 7.0, 7.3), ("on", 7.4, 7.6), ("the", 7.7, 7.8),
                      ("mat", 7.9, 8.3)])
    regions = [(0.9, 1.7), (6.9, 8.4)]                 # run-in 0.1s < threshold
    seg = build_segment("1", span, spoken, 0, 6, 0.9, _assets(), regions=regions)
    rcuts = _retake_cut_intervals(spoken, 0, 6, [0, 1, 2, 3, 4, 5], set(), PAUSE_KEEP_S)
    parts = tighten_pauses(seg, span, spoken, 0, 6, regions, retake_cuts=rcuts, tokens=tokens)
    assert len(parts) == 2, parts
    assert "trimmed-restart" not in parts[0].markers


def test_scripted_opening_echo_never_fires():
    """Script itself repeats its opening ('the cat sat and the cat slept') — the
    transcribed-restart rule must hold off; the pause split stays a plain split."""
    tokens = _tokens(["the", "cat", "sat", "and", "the", "cat", "slept"])
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=7, text="the cat sat and the cat slept")
    spoken = _spoken([("the", 1.0, 1.1), ("cat", 1.2, 1.4), ("sat", 1.5, 1.8), ("and", 1.9, 2.1),
                      ("the", 6.0, 6.1), ("cat", 6.2, 6.4), ("slept", 6.5, 7.0)])
    regions = [(0.9, 2.2), (6.0, 7.1)]                 # legit long pause mid-sentence
    seg = build_segment("1", span, spoken, 0, 7, 0.9, _assets(), regions=regions)
    parts = tighten_pauses(seg, span, spoken, 0, 7, regions, tokens=tokens)
    assert len(parts) == 2, parts
    assert "trimmed-restart" not in parts[0].markers


def test_prefix_timing_recovers_destuttered_restart():
    words = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mango november oscar".split()
    tokens = _tokens(words)
    span = Sentence(0, 0, 0, len(words), text=" ".join(words))
    spoken = _spoken(
        [(word, 1.0 + i * 0.7, 1.3 + i * 0.7) for i, word in enumerate(words[:5])]
        + [(words[5], 8.0, 8.3)]
        + [(word, 13.0 + (i - 10) * 0.4, 13.3 + (i - 10) * 0.4)
           for i, word in enumerate(words[10:], 10)]
    )
    regions = [(0.9, 4.2), (6.0, 15.0)]
    seg = build_segment("1", span, spoken, 0, len(spoken), 0.9, _assets(), regions=regions)
    cuts = _retake_cut_intervals(
        spoken, 0, len(spoken), list(range(len(spoken))), set(), PAUSE_KEEP_S)
    parts = tighten_pauses(
        seg, span, spoken, 0, len(spoken), regions, retake_cuts=cuts, tokens=tokens)
    assert len(parts) == 1
    assert "trimmed-restart" in parts[0].markers
    assert abs(parts[0].source_in_s - 5.9) < 0.05


def test_short_run_in_keeps_long_prefix():
    words = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mango november oscar papa quebec romeo sierra tango".split()
    tokens = _tokens(words)
    span = Sentence(0, 0, 0, len(words), text=" ".join(words))
    spoken = _spoken(
        [(word, 1.0 + i * 0.35, 1.25 + i * 0.35) for i, word in enumerate(words[:15])]
        + [(word, 9.0 + (i - 15) * 0.35, 9.25 + (i - 15) * 0.35)
           for i, word in enumerate(words[15:], 15)]
    )
    regions = [(0.9, 6.3), (8.5, 10.8)]
    seg = build_segment("1", span, spoken, 0, len(spoken), 0.9, _assets(), regions=regions)
    cuts = _retake_cut_intervals(
        spoken, 0, len(spoken), list(range(len(spoken))), set(), PAUSE_KEEP_S)
    parts = tighten_pauses(
        seg, span, spoken, 0, len(spoken), regions, retake_cuts=cuts, tokens=tokens)
    assert len(parts) == 2
    assert "trimmed-restart" not in parts[0].markers



def test_destuttered_restart_never_rewinds_to_earlier_region():
    tokens = _tokens(["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"])
    span = Sentence(0, 0, 0, 6, text="alpha bravo charlie delta echo foxtrot")
    spoken = _spoken([
        ("alpha", 5.0, 5.3), ("bravo", 5.4, 5.7), ("charlie", 5.8, 6.1),
        ("delta", 9.0, 9.3), ("echo", 9.4, 9.7), ("foxtrot", 9.8, 10.1),
    ])
    regions = [(0.9, 10.2)]
    seg = build_segment("1", span, spoken, 0, 6, 0.9, _assets(), regions=regions)
    cuts = _retake_cut_intervals(spoken, 0, 6, list(range(6)), set(), PAUSE_KEEP_S)
    parts = tighten_pauses(
        seg, span, spoken, 0, 6, regions, retake_cuts=cuts, tokens=tokens)
    assert len(parts) == 1
    assert parts[0].source_in_s >= 4.6
    assert "possible-retake" in parts[0].markers


def test_short_destuttered_prefix_restart_drops_head():
    tokens = _tokens(["and", "it", "installs", "a", "hook"])
    span = Sentence(0, 0, 0, 5, text="and it installs a hook")
    spoken = _spoken([
        ("and", 1.0, 1.2), ("it", 1.3, 1.6), ("installs", 2.55, 2.8),
        ("a", 2.9, 3.0), ("hook", 3.1, 3.4),
    ])
    spoken[1].label = Label.FALSE_START
    regions = [(0.9, 1.7), (2.3, 3.5)]
    seg = build_segment("1", span, spoken, 0, 5, 0.9, _assets(), regions=regions)
    cuts = _retake_cut_intervals(spoken, 0, 5, list(range(5)), set(), PAUSE_KEEP_S)
    parts = tighten_pauses(
        seg, span, spoken, 0, 5, regions, retake_cuts=cuts, tokens=tokens)
    assert len(parts) == 1
    assert abs(parts[0].source_in_s - 2.2) < 0.05


def test_long_single_prefix_restart_drops_head():
    tokens = _tokens(["that", "ones", "from", "docs"])
    span = Sentence(0, 0, 0, 4, text="that ones from docs")
    spoken = _spoken([
        ("that", 1.0, 1.3), ("ones", 6.0, 6.2),
        ("from", 6.3, 6.5), ("docs", 6.6, 6.9),
    ])
    regions = [(0.9, 1.4), (5.8, 7.0)]
    seg = build_segment("1", span, spoken, 0, 4, 0.9, _assets(), regions=regions)
    cuts = _retake_cut_intervals(spoken, 0, 4, list(range(4)), set(), PAUSE_KEEP_S)
    parts = tighten_pauses(
        seg, span, spoken, 0, 4, regions, retake_cuts=cuts, tokens=tokens)
    assert len(parts) == 1
    assert abs(parts[0].source_in_s - 5.7) < 0.05


# ---- 2. tail repair ----

def _attempt(span_id, lo, hi, scr, asset="1", conf=0.9, cov=0.6):
    return Attempt(asset_id=asset, span_id=span_id, spoken_lo=lo, spoken_hi=hi,
                   mean_conf=conf, coverage=cov, matched_idxs=list(range(lo, hi)),
                   matched_scr_idxs=list(scr))


def test_tail_repair_extends_closed_window():
    """Window closed after 'sat'; the take keeps reading 'on the mat' — the
    repair walks forward and reclaims the tail (incident C)."""
    tokens = _tokens(["the", "cat", "sat", "on", "the", "mat"])
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=6)
    spoken = _spoken([("the", 1.0, 1.1), ("cat", 1.2, 1.4), ("sat", 1.5, 1.8),
                      ("on", 1.9, 2.1), ("the", 2.2, 2.3), ("mat", 2.4, 2.8)])
    a = _attempt(0, 0, 3, [0, 1, 2])
    n = repair_tails([a], tokens, {0: span}, {"1": spoken})
    assert n == 1 and a.spoken_hi == 6, (n, a.spoken_hi)
    assert a.coverage == 1.0 and 5 in a.matched_scr_idxs


def test_tail_repair_skips_omitted_script_word():
    """The reader skipped one script word ('on') — the walk treats it as an
    omission and still recovers the rest ('designer[, and] the quality…')."""
    tokens = _tokens(["the", "cat", "sat", "on", "the", "mat"])
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=6)
    spoken = _spoken([("the", 1.0, 1.1), ("cat", 1.2, 1.4), ("sat", 1.5, 1.8),
                      ("the", 2.2, 2.3), ("mat", 2.4, 2.8)])
    a = _attempt(0, 0, 3, [0, 1, 2])
    assert repair_tails([a], tokens, {0: span}, {"1": spoken}) == 1
    assert a.spoken_hi == 5 and 5 in a.matched_scr_idxs


def test_tail_repair_stops_at_next_selected_window():
    """Extension never runs into another selected clip's tokens on the asset."""
    tokens = _tokens(["the", "cat", "sat", "on", "the", "mat"])
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=6)
    spoken = _spoken([("the", 1.0, 1.1), ("cat", 1.2, 1.4), ("sat", 1.5, 1.8),
                      ("on", 1.9, 2.1), ("the", 2.2, 2.3), ("mat", 2.4, 2.8)])
    a = _attempt(0, 0, 3, [0, 1, 2])
    b = _attempt(1, 4, 6, [10, 11])            # next selected clip claims 4+
    repair_tails([a, b], tokens, {0: span, 1: Sentence(1, 0, 10, 12)}, {"1": spoken})
    assert a.spoken_hi == 4, a.spoken_hi       # extended one word, stopped at b


def test_tail_repair_noop_when_take_stops_reading():
    """The reader never said the tail — nothing matches, nothing changes."""
    tokens = _tokens(["the", "cat", "sat", "on", "the", "mat"])
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=6)
    spoken = _spoken([("the", 1.0, 1.1), ("cat", 1.2, 1.4), ("sat", 1.5, 1.8),
                      ("banana", 1.9, 2.1), ("guitar", 2.2, 2.5)])
    a = _attempt(0, 0, 3, [0, 1, 2])
    assert repair_tails([a], tokens, {0: span}, {"1": spoken}) == 0
    assert a.spoken_hi == 3


# ---- 3. head shave ----

class _FakeCtx:
    """Duck-typed stand-in for ScoringContext: synthetic samples at 1kHz."""
    def __init__(self, samples, sr=1000):
        import numpy as np
        self._data = (np.asarray(samples, dtype="float32"), sr)

    def samples(self, asset_id):
        return self._data

    def take_median_rms(self, asset_id):
        return 0.1


def _lead_in_samples(speech_from_s, sr=1000, total_s=10.0):
    import numpy as np
    x = np.zeros(int(total_s * sr), dtype="float32")
    x[int(speech_from_s * sr):] = 0.1
    return x


def test_head_shave_cuts_dead_lead_in():
    """Silence fills the 300ms accuracy handle before the first word — the
    in-point moves to onset minus pre-roll (the ~1s-of-silence complaint)."""
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=2)
    spoken = _spoken([("hello", 2.0, 2.4), ("world", 2.5, 3.0)])
    ctx = _FakeCtx(_lead_in_samples(2.0))              # dead until the word itself
    seg = build_segment("1", span, spoken, 0, 2, 0.9, _assets(), ctx=ctx)
    assert abs(seg.source_in_s - 1.9) < 0.03, seg.source_in_s   # w0.start - pre-roll


def test_head_shave_keeps_running_speech():
    """The lead-in is real speech (continuous energy) — never shaved."""
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=2)
    spoken = _spoken([("hello", 2.0, 2.4), ("world", 2.5, 3.0)])
    ctx = _FakeCtx(_lead_in_samples(1.5))              # voiced through the whole handle
    seg = build_segment("1", span, spoken, 0, 2, 0.9, _assets(), ctx=ctx)
    assert abs(seg.source_in_s - 1.7) < 1e-6, seg.source_in_s   # untouched 300ms handle


def test_head_shave_excludes_detached_noise_blob():
    """A throat-clear blob separated from the word by silence is cut with the
    silence — the onset run must lead INTO the first word."""
    import numpy as np
    x = _lead_in_samples(2.0)
    x[1700:1800] = 0.1                                 # blob at 1.7-1.8s, silence to 2.0
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=2)
    spoken = _spoken([("hello", 2.0, 2.4), ("world", 2.5, 3.0)])
    seg = build_segment("1", span, spoken, 0, 2, 0.9, _assets(), ctx=_FakeCtx(x))
    assert seg.source_in_s >= 1.85, seg.source_in_s    # blob excluded


def test_head_shave_needs_minimum_gain():
    """A shave under HEAD_SHAVE_MIN_S is churn, not a fix — skip it."""
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=2)
    spoken = _spoken([("hello", 2.0, 2.4), ("world", 2.5, 3.0)])
    ctx = _FakeCtx(_lead_in_samples(1.7 + HEAD_SHAVE_MIN_S - 0.05))
    seg = build_segment("1", span, spoken, 0, 2, 0.9, _assets(), ctx=ctx)
    assert abs(seg.source_in_s - 1.7) < 1e-6, seg.source_in_s


def test_head_shave_keeps_untranscribed_script_prefix():
    """Whisper starts at the second script word; earlier voiced audio may be the
    missing opening, so the RMS shave must not remove it."""
    tokens = _tokens(["the", "cat"])
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=2)
    spoken = _spoken([("cat", 2.0, 2.4)])
    seg = build_segment("1", span, spoken, 0, 1, 0.9, _assets(),
                        script_tokens=tokens, ctx=_FakeCtx(_lead_in_samples(2.0)))
    assert abs(seg.source_in_s - 1.7) < 1e-6, seg.source_in_s


def test_cuts_land_in_silence_and_short_gaps_play():
    import numpy as np
    x = np.zeros(10_000, dtype="float32")
    for a, b in ((1000, 1400), (3000, 3400), (5000, 5400), (5600, 6000), (7000, 7600)):
        x[a:b] = 0.1
    x[1400:1600] = 0.03
    spoken = _spoken([("one", 1.0, 1.4), ("two", 3.0, 3.4), ("three", 5.0, 5.4),
                      ("four", 5.6, 6.0), ("um", 7.0, 7.3), ("five", 7.3, 7.6)])
    segs = [EditSegment(asset_id="1", span_id=n, source_in_s=i, source_out_s=o,
                        handle_before_ms=0, handle_after_ms=0, confidence=0.9)
            for n, (i, o) in enumerate([(0.9, 1.4), (2.96, 3.5), (4.9, 5.45), (5.55, 6.2),
                                        (7.3, 7.8)])]
    land_in_silence(segs, {"1": spoken}, _FakeCtx(x))
    assert 1.6 < segs[0].source_out_s < 1.75, segs[0]
    assert segs[1].source_in_s <= 2.94, segs[1]
    assert segs[2].source_out_s == segs[3].source_in_s, (segs[2], segs[3])
    assert segs[4].source_in_s <= 6.94, segs[4]


def test_landing_stays_inside_the_take_and_never_replays_untranscribed_audio():
    import numpy as np
    x = np.zeros(4_000, dtype="float32")
    for a, b in ((10, 600), (1000, 1400), (1500, 1700), (1800, 2200), (3700, 4000)):
        x[a:b] = 0.1
    spoken = _spoken([("hi", 0.2, 0.6), ("one", 1.0, 1.4), ("two", 1.8, 2.2), ("end", 3.7, 4.0)])
    segs = [EditSegment(asset_id="1", span_id=n, source_in_s=i, source_out_s=o,
                        handle_before_ms=0, handle_after_ms=0, confidence=0.9)
            for n, (i, o) in enumerate([(0.1, 0.6), (0.95, 1.45), (1.75, 2.25), (3.65, 4.0)])]
    land_in_silence(segs, {"1": spoken}, _FakeCtx(x))
    assert segs[0].source_in_s >= 0.0, segs[0]
    assert segs[1].source_out_s <= 1.5 and segs[2].source_in_s >= 1.7, (segs[1], segs[2])
    assert segs[3].source_out_s <= 4.0, segs[3]


def test_reconciler_keeps_head_before_split_compound():
    tokens = _tokens(["the", "demo", "project", "is", "thegraycut", "works"])
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=len(tokens))
    spoken = _spoken([(w, i * 0.2, i * 0.2 + 0.1)
                      for i, w in enumerate(["the", "demo", "project", "is",
                                             "the", "gray", "cut", "works"])])
    attempts = reconcile([span], tokens, spoken)
    assert len(attempts) == 1 and attempts[0].spoken_lo == 0
    assert attempts[0].coverage == 1.0


def test_reconciler_keeps_spoken_head_after_leading_asr_omission():
    tokens = _tokens(["what", "i", "got", "was", "shorter", "comments", "remain"])
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=len(tokens))
    spoken = _spoken([(w, i * 0.2, i * 0.2 + 0.1)
                      for i, w in enumerate(["i", "got", "was", "shorter",
                                             "comments", "remain"])])
    attempts = reconcile([span], tokens, spoken)
    assert len(attempts) == 1 and attempts[0].spoken_lo == 2
    assert repair_heads(attempts, tokens, {0: span}, {"1": spoken}) == 1
    assert attempts[0].spoken_lo == 0
    assert attempts[0].matched_scr_idxs[:2] == [1, 2]


# ---- 4. continuity prior ----

def _sel_ctx():
    tokens = _tokens(["a", "b", "c", "d", "e", "f"])
    spans = {i: Sentence(span_id=i, section_idx=0, lo=2 * i, hi=2 * i + 2) for i in range(3)}
    assets = {aid: Asset(id=aid, path=f"/m/{aid}.mp4", filename=f"{aid}.mp4", duration_s=60.0,
                         r_frame_rate="30/1", avg_frame_rate="30/1", timebase=30, width=1920,
                         height=1080, audio_sample_rate=48000, audio_channels=1, sha256="x",
                         wav_path="/nonexistent.wav") for aid in ("1", "2")}
    sp1 = _spoken([("a", 1.0, 1.2), ("b", 1.3, 1.5), ("c", 2.0, 2.2), ("d", 2.3, 2.5),
                   ("e", 3.0, 3.2), ("f", 3.3, 3.5)], asset="1")
    sp2 = _spoken([("c", 9.0, 9.2), ("d", 9.3, 9.5)], asset="2")
    return ScoringContext({"1": sp1, "2": sp2}, tokens, spans, assets)


def _sel_attempts():
    return [
        _attempt(0, 0, 2, [0, 1], asset="1", conf=0.9, cov=1.0),
        _attempt(1, 2, 4, [2, 3], asset="1", conf=0.85, cov=1.0),   # section take
        _attempt(1, 0, 2, [2, 3], asset="2", conf=0.90, cov=1.0),   # slightly "better" fragment
        _attempt(2, 4, 6, [4, 5], asset="1", conf=0.9, cov=1.0),
    ]


def test_continuity_keeps_the_section_take():
    """A marginally higher-scoring out-of-section fragment no longer interrupts
    a run of clips from one take (the misplaced take-3 clip)."""
    chosen = select_weighted(_sel_attempts(), _sel_ctx(), ScorerWeights(continuity=0.5))
    assert [a.asset_id for a in chosen] == ["1", "1", "1"]


def test_zero_continuity_swaps_source_island_for_ordered_take():
    attempts = _sel_attempts()
    chosen = select_weighted(attempts, _sel_ctx(), ScorerWeights(continuity=0.0))
    assert [(a.span_id, a.asset_id) for a in chosen] == [(0, "1"), (1, "1"), (2, "1")]
    assert not attempts[2].selected


def test_zero_continuity_drops_source_island_without_ordered_take():
    attempts = [a for i, a in enumerate(_sel_attempts()) if i != 1]
    chosen = select_weighted(attempts, _sel_ctx(), ScorerWeights(continuity=0.0))
    assert [a.span_id for a in chosen] == [0, 2]
    assert any("source-order drop:" in reason for reason in attempts[1].reasons)



def _source_order_case(wrong_words):
    tokens = _tokens(["opening", "line", "and", "that", "worked", "next", "line"])
    spans = {
        0: Sentence(0, 0, 0, 2),
        1: Sentence(1, 0, 2, 5),
        2: Sentence(2, 0, 5, 7),
    }
    rows = [
        ("opening", 1.0, 1.2), ("line", 1.3, 1.5),
        ("that", 2.0, 2.2), ("worked", 2.3, 2.5),
        ("next", 3.0, 3.2), ("line", 3.3, 3.5),
        (wrong_words[0], 10.0, 10.2), (wrong_words[1], 10.3, 10.5),
        (wrong_words[2], 10.6, 10.8),
    ]
    spoken = _spoken(rows)
    ctx = ScoringContext({"1": spoken}, tokens, spans, _assets())
    attempts = [
        _attempt(0, 0, 2, [0, 1]),
        _attempt(1, 2, 4, [3, 4], conf=0.99, cov=2 / 3),
        _attempt(1, 6, 9, [2, 3, 4], conf=0.9, cov=1.0),
        _attempt(2, 4, 6, [5, 6]),
    ]
    return ctx, attempts


def test_source_order_repairs_low_fidelity_match():
    ctx, attempts = _source_order_case(["mind", "because", "more"])
    chosen = select_weighted(attempts, ctx)
    assert chosen[1].spoken_lo == 2
    assert any("source-order repair" in reason for reason in chosen[1].reasons)


def test_source_order_keeps_exact_out_of_order_read():
    ctx, attempts = _source_order_case(["and", "that", "worked"])
    chosen = select_weighted(attempts, ctx)
    assert chosen[1].spoken_lo == 6


def test_near_tie_read_that_is_not_shared_wins():
    attempts = [
        _attempt(0, 0, 2, [0, 1], cov=1.0),
        _attempt(1, 2, 4, [2, 3], cov=1.0),
        _attempt(1, 4, 6, [2, 3], conf=0.92, cov=1.0),
        _attempt(2, 4, 6, [4, 5], cov=1.0),
    ]
    chosen = select_weighted(attempts, _sel_ctx(), ScorerWeights(continuity=0.0))
    assert [(a.span_id, a.spoken_lo) for a in chosen] == [(0, 0), (1, 2), (2, 4)]


CHEAP_MODELS_TAKE4 = [
    ('without', 71.5, 71.9, 0.99998),
    ('CodeGraph.', 71.94, 72.5, 0.999),
    ('The', 76.08, 76.46, 0.731),
    ('extra', 76.54, 76.94, 0.99994),
    ('usage', 77.02, 77.3, 0.99998),
    ('came', 77.44, 77.8, 1.0),
    ('almost', 77.88, 78.18, 0.99979),
    ('entirely', 78.26, 78.76, 1.0),
    ('while', 79.04, 79.42, 0.99999),
    ('writing', 79.6, 80.14, 0.99999),
    ('the', 80.2, 80.3, 0.99999),
    ('code.', 80.36, 80.698, 0.99982),
    ('The', 81.04, 81.18, 0.99999),
    ('reporting', 81.32, 81.78, 0.99996),
    ('script', 81.88, 82.18, 1.0),
    ('counted', 82.26, 82.64, 0.99997),
    ('the', 82.66, 82.74, 0.99999),
    ('model', 82.78, 83.02, 0.99996),
    ('responses', 83.08, 83.82, 0.99999),
    ('during', 83.86, 84.2, 0.99999),
    ('that', 84.24, 84.46, 1.0),
    ('phase.', 84.54, 84.799, 0.99993),
    ('Without', 85.12, 85.44, 0.99997),
    ('CodeGraph,', 85.48, 86.04, 0.99936),
    ('there', 86.16, 86.32, 1.0),
    ('were', 86.5, 86.84, 0.99974),
    ('100.', 87.0, 87.5, 0.99936),
    ('With', 87.84, 88.1, 0.99999),
    ('CodeGraph,', 88.2, 88.76, 0.99954),
    ('there', 88.86, 88.96, 1.0),
    ('were', 89.08, 89.42, 0.99998),
    ('224.', 89.58, 91.08, 0.99995),
    ('Each', 94.36, 94.46, 0.99918),
]


def test_sentence_keeps_its_own_read_not_the_next_sentences():
    script = ("The reporting script counted the model responses during that phase. "
              "Without CodeGraph, there were a hundred. "
              "With CodeGraph, there were two hundred twenty-four.")
    spans, tokens = normalize_script(script)
    spoken = [SpokenToken(idx=i, asset_id="1", start=s, end=e, text=t, confidence=c)
              for i, (t, s, e, c) in enumerate(CHEAP_MODELS_TAKE4)]
    ctx = ScoringContext({"1": spoken}, tokens, {s.span_id: s for s in spans}, _assets())
    chosen = select_weighted(reconcile(spans, tokens, spoken), ctx)
    without = next(a for a in chosen if a.span_id == 1)
    assert (without.spoken_lo + 158, without.spoken_hi + 158) == (180, 185)


HOW_I_WORK_TAKE7 = [
    ('I', 109.36, 109.4, 1.0), ('can', 109.44, 109.62, 1.0), ('watch', 109.68, 109.92, 1.0),
    ('the', 109.96, 110.04, 0.99999), ('work', 110.1, 110.34, 1.0),
    ('without', 110.38, 110.72, 1.0), ('directing', 110.78, 111.32, 0.99994),
    ('each', 111.38, 111.54, 1.0), ('small', 111.62, 111.84, 1.0), ('step.', 111.92, 112.24, 0.99997),
    ('This', 112.64, 112.8, 0.99995), ('time,', 112.86, 113.06, 0.93927),
    ('the', 113.16, 113.34, 0.99999), ('agent', 113.42, 113.86, 0.99957),
    ('understands', 113.94, 114.52, 0.99996), ('me', 114.58, 114.76, 1.0),
    ('and', 114.82, 115.02, 1.0), ('runs', 115.14, 115.54, 1.0), ('the', 115.6, 115.74, 1.0),
    ('ship', 115.86, 116.08, 0.99798), ('pipeline', 116.14, 116.66, 0.99997),
    ('in', 116.74, 116.94, 0.99999), ('three', 117.02, 117.32, 0.99998),
    ('sub-agents.', 117.5, 118.12, 0.99883),
]

CAVEMAN_TAKE1_WHISPER = [
    ('the', 33.34, 33.74, 0.97217), ('5', 33.74, 33.94, 0.92822), ('hour', 33.94, 34.22, 0.60889),
    ('limit', 34.22, 34.58, 0.99756), ("isn't", 34.58, 35.02, 0.8916),
    ('changed.', 35.02, 35.44, 0.99268), ('So', 36.82, 37.2, 0.94531),
]


def _cut(script, rows):
    spans, tokens = normalize_script(script)
    by_id = {s.span_id: s for s in spans}
    assets = {"1": replace(_assets()["1"], duration_s=rows[-1][2] + 5)}
    spoken = {"1": [SpokenToken(idx=i, asset_id="1", start=s, end=e, text=t, confidence=c)
                    for i, (t, s, e, c) in enumerate(rows)]}
    attempts = reconcile(spans, tokens, spoken["1"])
    chosen = select_weighted(attempts, ScoringContext(spoken, tokens, by_id, assets))
    repair_heads(chosen, tokens, by_id, spoken)
    finalize_labels(attempts, spoken)
    repair_tails(chosen, tokens, by_id, spoken)
    flag_opposites(chosen, tokens, by_id, spoken)
    return make_segments(chosen, spoken, spans, assets, tokens=tokens)


def _evenly(text, t0=1.0):
    return [(w, t0 + 0.4 * i, t0 + 0.4 * i + 0.3, 0.99) for i, w in enumerate(text.split())]


def test_word_heard_as_its_opposite_flags_the_sentence_and_stays_in_the_cut():
    segs = _cut("I can watch the work without directing each small step. "
                "This time, the agent misunderstands me and runs the ship pipeline in three subagents.",
                HOW_I_WORK_TAKE7)
    seg = next(s for s in segs if s.span_id == 1)
    assert "ad-lib" in seg.markers, seg.markers
    assert seg.source_in_s <= 113.94 and seg.source_out_s >= 114.52


def test_sentence_end_heard_as_isnt_changed_stays_in_the_cut():
    seg, = _cut("The five-hour limit is unchanged.", CAVEMAN_TAKE1_WHISPER)
    assert "ad-lib" in seg.markers, seg.markers
    assert seg.source_out_s >= 35.44


def test_opening_word_heard_as_its_opposite_stays_in_the_cut():
    seg, = _cut("Disable the cache before the run.",
                [('Enable', 1.0, 1.4, 0.99), ('the', 1.5, 1.6, 0.99), ('cache', 1.7, 2.1, 0.99),
                 ('before', 2.2, 2.5, 0.99), ('the', 2.6, 2.7, 0.99), ('run.', 2.8, 3.1, 0.99)])
    assert "ad-lib" in seg.markers, seg.markers
    assert seg.source_in_s <= 1.0


def test_opposite_word_is_flagged_when_another_sentence_shares_it():
    segs = _cut("The agent misunderstands me and runs the ship pipeline today. "
                "The agent understands the plan and writes the code.",
                _evenly("The agent understands me and runs the ship pipeline today. "
                        "The agent understands the plan and writes the code."))
    seg = next(s for s in segs if s.span_id == 0)
    assert "ad-lib" in seg.markers, seg.markers


def test_isnt_with_a_filler_keeps_the_rest_of_the_sentence():
    rows = _evenly("The limit isn't uh changed for the next release.")
    seg, = _cut("The limit is unchanged for the next release.", rows)
    assert "ad-lib" in seg.markers, seg.markers
    assert seg.source_out_s >= rows[-1][2]


def test_opposite_after_an_omitted_word_stays_in_the_cut():
    rows = _evenly("Run the cache and it is changed.")
    seg, = _cut("Run the cache and it is really unchanged.", rows)
    assert "ad-lib" in seg.markers, seg.markers
    assert seg.source_out_s >= rows[-1][2]


def test_far_away_opposite_is_not_pulled_into_the_opening():
    rows = [('Enable', 1.0, 1.4, 0.99)] + _evenly("the cache before the run.", t0=9.0)
    segs = _cut("Disable the cache before the run.", rows)
    assert [round(s.source_in_s, 1) >= 8.0 for s in segs] == [True], segs


def test_opposite_opening_matched_by_an_unchosen_read_stays_in_the_cut():
    segs = _cut("Unclear wording slows the review. Clear wording speeds the review.",
                _evenly("Clear wording slows the review. Clear wording speeds the review."))
    seg = next(s for s in segs if s.span_id == 0)
    assert "ad-lib" in seg.markers, seg.markers
    assert seg.source_in_s <= 1.0


def test_opposite_ending_matched_by_an_unchosen_read_stays_in_the_cut():
    rows = _evenly("The plan is changed plans slow review. Changed plans slow the review.")
    seg = next(s for s in _cut("The plan is unchanged. Changed plans slow the review.", rows)
               if s.span_id == 0)
    assert "ad-lib" in seg.markers, seg.markers
    assert seg.source_out_s >= rows[3][2]


def _picks(script, rows=None, overrides=None):
    spans, tokens = normalize_script(script)
    rows = rows or _evenly(script)
    spoken = {"1": [SpokenToken(idx=i, asset_id="1", start=s, end=e, text=t, confidence=c)
                    for i, (t, s, e, c) in enumerate(rows)]}
    ctx = ScoringContext(spoken, tokens, {s.span_id: s for s in spans}, _assets())
    return {a.span_id: (a.spoken_lo, a.spoken_hi)
            for a in select_weighted(reconcile(spans, tokens, spoken["1"]), ctx,
                                     overrides=overrides)}


def test_closing_line_that_repeats_the_opener_keeps_its_own_read():
    script = ("Subscribe to the channel for more videos. Today we build a video editor from scratch. "
              "It reads the script and cuts the takes. Then it exports the timeline to Premiere for "
              "finishing. That is the whole idea behind the project. "
              "Subscribe to the channel for more videos.")
    picks = _picks(script)
    assert (picks[0], picks[5]) == ((0, 7), (40, 47)), picks
    assert [s.span_id for s in _cut(script, _evenly(script))] == [0, 1, 2, 3, 4, 5]


def test_short_line_that_repeats_an_earlier_opening_keeps_its_own_read():
    script = ("Let me show you how the editor cuts a whole video. First it reads your script. "
              "Then it listens to every take you recorded. Now the fun part. Let me show you. "
              "It picks the best read of each sentence.")
    picks = _picks(script)
    assert (picks[0], picks[4]) == ((0, 11), (28, 32)), picks
    assert [s.span_id for s in _cut(script, _evenly(script))] == [0, 1, 2, 3, 4, 5]


def test_line_read_three_times_keeps_three_reads():
    script = "Keep going. Keep going. Keep going."
    assert sorted(_picks(script).values()) == [(0, 2), (2, 4), (4, 6)]
    assert [s.span_id for s in _cut(script, _evenly(script))] == [0, 1, 2]


def test_repeated_pair_keeps_every_line_once_a_later_pick_moves():
    script = "Keep going. Try harder. Keep going. Try harder."
    assert _picks(script) == {0: (0, 2), 1: (2, 4), 2: (4, 6), 3: (6, 8)}
    assert [s.span_id for s in _cut(script, _evenly(script))] == [0, 1, 2, 3]


def _read_once(lines, confidences):
    rows = []
    for line, conf in zip(lines, confidences):
        rows += [(w, t0, t1, conf) for w, t0, t1, _ in _evenly(line, t0=1.0 + 0.4 * len(rows))]
    return " ".join(lines), rows


def test_alternating_repeats_keep_every_line():
    script = "Keep going. Try harder. Keep going. Try harder. Keep going."
    assert _picks(script) == {0: (0, 2), 1: (2, 4), 2: (4, 6), 3: (6, 8), 4: (8, 10)}


def test_longer_and_shorter_repeats_keep_every_line():
    script, rows = _read_once(["Keep going now."] * 3 + ["Keep going."] * 2,
                              [0.91] * 3 + [0.99] * 2)
    assert _picks(script, rows) == {0: (0, 3), 1: (3, 6), 2: (6, 9), 3: (9, 11), 4: (11, 13)}


def test_forced_read_stays_with_its_sentence_when_others_repeat_it():
    script, rows = _read_once(["Keep going."] * 3 + ["Keep going now."] * 2,
                              [0.99, 0.91, 0.91, 0.99, 0.99])
    picks = _picks(script, rows, overrides={"4": "1"})
    assert picks[4] == (6, 9) and len(set(picks.values())) == 5, picks


def _picks_recorded(script, recorded, overrides=None):
    return _picks(script, [(w, t0, t1, c) for w, t0, t1, c in _evenly(recorded)], overrides)


def test_line_inside_a_longer_line_recorded_first_keeps_both():
    assert _picks_recorded("Keep going. Please keep going.",
                           "Please keep going. Keep going.") == {0: (3, 5), 1: (0, 3)}


def test_forced_read_is_never_shared_with_a_far_sentence():
    script = "Keep going. Try harder. Keep going."
    picks = _picks_recorded(script, script, overrides={"2": "1"})
    assert picks[2] == (0, 2) and picks[0] != (0, 2), picks


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
