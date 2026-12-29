"""FIX 5 items 2 & 3 — adjacent same-asset overlap clamp + post-edit audit.

Synthetic tokens, no media/MLX. Item 2: two contiguous same-take clips whose padded
source ranges overlap must be split at a word-safe point (no voiced word cut), while a
degenerate span-inside-span overlap is left for the audit. Item 3: a manual slip that
drags one clip's source over a neighbour's is flagged `possible-repeat` post-edit.

    uv run python tests/test_fix5_overlaps.py
"""
from __future__ import annotations

import copy
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut import audit, trim
from graycut.edits import EditContext, apply_edit_log
from graycut.models import Asset, EditSegment, ScriptToken, Sentence, SpokenToken, normalize
from graycut.trim import _clamp_adjacent_overlaps, audit_post_edit, build_segment


def _asset(aid="1", dur=60.0):
    return Asset(id=aid, path=f"/m/{aid}.mp4", filename=f"{aid}.mp4", duration_s=dur,
                 r_frame_rate="30/1", avg_frame_rate="30/1", timebase=30, width=1920,
                 height=1080, audio_sample_rate=48000, audio_channels=1, sha256="x" * 64)


def _tok(aid, i, s, e, text="w"):
    return SpokenToken(idx=i, asset_id=aid, start=s, end=e, text=text, confidence=0.9)


def _seg(span_id, in_s, out_s, aid="1", seg_id=None):
    return EditSegment(asset_id=aid, span_id=span_id, source_in_s=in_s, source_out_s=out_s,
                       handle_before_ms=100, handle_after_ms=300, confidence=0.9,
                       seg_id=seg_id or str(span_id))


def test_clamp_splits_overlapping_pair_word_safe():
    """A (voiced 1.0-2.0, padded out 2.4) then B (voiced 2.5-3.5, padded in 2.2) overlap
    by 0.2s of handle. After clamp the ranges butt at a point inside the 2.0-2.5 gap —
    neither voiced word touched."""
    sp = [_tok("1", 0, 1.0, 2.0), _tok("1", 1, 2.5, 3.5)]
    a = _seg(0, 0.9, 2.4); b = _seg(1, 2.2, 3.8)
    built = [(a, 0, 1, sp), (b, 1, 2, sp)]
    n = _clamp_adjacent_overlaps(built)
    assert n == 1
    assert abs(a.source_out_s - b.source_in_s) < 1e-9, (a.source_out_s, b.source_in_s)
    assert 2.0 <= a.source_out_s <= 2.5, a.source_out_s      # inside the inter-word gap
    assert a.source_out_s >= sp[0].end and b.source_in_s <= sp[1].start   # no voiced cut


def test_clamp_splits_sub_frame_overlap():
    """Even a 40ms doubled sliver at the cut is audible: split it, do not tolerate it."""
    sp = [_tok("1", 0, 1.0, 2.0), _tok("1", 1, 2.5, 3.5)]
    a = _seg(0, 0.9, 2.24); b = _seg(1, 2.2, 3.8)
    assert _clamp_adjacent_overlaps([(a, 0, 1, sp), (b, 1, 2, sp)]) == 1
    assert abs(a.source_out_s - b.source_in_s) < 1e-9


def test_clamp_skips_disjoint_and_other_asset():
    sp1 = [_tok("1", 0, 1.0, 2.0), _tok("1", 1, 3.0, 4.0)]
    a = _seg(0, 0.9, 2.3); b = _seg(1, 2.9, 4.3)                 # 0.6s gap, no overlap
    assert _clamp_adjacent_overlaps([(a, 0, 1, sp1), (b, 1, 2, sp1)]) == 0
    sp2 = [_tok("2", 0, 2.5, 3.5)]
    c = _seg(2, 2.2, 3.8, aid="2")
    assert _clamp_adjacent_overlaps([(a, 0, 1, sp1), (c, 0, 1, sp2)]) == 0   # different take


def test_clamp_leaves_degenerate_for_audit():
    """B's voiced audio sits fully inside A (span-inside-span) — a real double the clamp
    must NOT cut; the audit surfaces it instead."""
    sp = [_tok("1", 0, 1.0, 9.0), _tok("1", 1, 3.0, 3.6)]       # B (3.0-3.6) inside A (1.0-9.0)
    a = _seg(0, 0.9, 9.4); b = _seg(1, 2.9, 3.9)
    assert _clamp_adjacent_overlaps([(a, 0, 1, sp), (b, 1, 2, sp)]) == 0
    assert a.source_out_s - b.source_in_s > 1.0                 # overlap left intact for audit


def test_post_edit_slip_flags_repeat():
    """A −slip drags clip B's source back over clip A's voiced audio → same source plays
    twice. audit_post_edit must flag it (item 3), where the pre-edit audit could not."""
    assets = {"1": _asset()}
    sp = {"1": [_tok("1", i, float(i) * 1.5, float(i) * 1.5 + 1.0, chr(97 + i)) for i in range(6)]}
    spans = {0: Sentence(0, 0, 0, 1, text="a"), 1: Sentence(1, 0, 1, 2, text="b")}
    base = [build_segment("1", spans[0], sp["1"], 0, 1, 0.9, assets),
            build_segment("1", spans[1], sp["1"], 3, 4, 0.9, assets)]
    assert base[0].source_out_s <= base[1].source_in_s          # disjoint before edit
    ctx = EditContext(sp, spans, assets, 30)
    # slip clip "1" (span 1) back by 4.5s so its window lands on span 0's audio
    post, plog, _ = apply_edit_log(base, [{"id": 1, "kind": "adjust", "seg_id": "1",
                                        "edge": "slip", "delta_ms": -4500}], ctx)
    assert plog[0]["status"] in ("applied", "clamped"), plog
    n = audit_post_edit(post, sp, spans, None)
    assert n >= 1, "slip-induced overlap not flagged"
    assert any("possible-repeat" in s.markers for s in post)


def test_post_edit_clean_timeline_no_flag():
    """No slip → disjoint clips → no possible-repeat added."""
    assets = {"1": _asset()}
    sp = {"1": [_tok("1", i, float(i) * 1.5, float(i) * 1.5 + 1.0, chr(97 + i)) for i in range(6)]}
    spans = {0: Sentence(0, 0, 0, 1, text="a"), 1: Sentence(1, 0, 1, 2, text="b")}
    base = [build_segment("1", spans[0], sp["1"], 0, 1, 0.9, assets),
            build_segment("1", spans[1], sp["1"], 3, 4, 0.9, assets)]
    ctx = EditContext(sp, spans, assets, 30)
    post, _, _ = apply_edit_log(base, [{"id": 1, "kind": "mark", "span_id": 0, "mark": "keep-exactly"}], ctx)
    assert audit_post_edit(post, sp, spans, None) == 0


def _brute_overlapping_source(clips):
    out = []
    for i, c in enumerate(clips):
        for d in clips[i + 1:]:
            if c["asset"] != d["asset"] or c["span"] == d["span"]:
                continue
            if min(c["vout"], d["vout"]) - max(c["vin"], d["vin"]) > audit.OVERLAP_EPS_S:
                out.append((c["id"], d["span"]))
                out.append((d["id"], c["span"]))
    return out


def _frozen_repeat_flags(segments, spoken_by_asset, tokens):
    from graycut.export_xmeml import TIMEBASE
    from graycut.timeutil import snap
    counts = trim._script_ngram_counts(tokens, trim.AUDIT_MIN_RUN)
    clips, t = [], 0.0
    for s in segments:
        sp = spoken_by_asset.get(s.asset_id) or []
        inside = [w for w in sp if w.end > s.source_in_s and w.start < s.source_out_s]
        toks = [n for w in inside if (n := normalize(w.text))]
        clips.append({"id": s.seg_id, "span": s.span_id, "at_s": t, "toks": toks})
        if s.kind == 'source':
            clips[-1]['times'] = [t + max(0, w.start - s.source_in_s) for w in inside if normalize(w.text)]
            clips[-1]['span'] = s.seg_id
        in_f, out_f = snap(s.source_in_s, s.source_out_s, TIMEBASE)
        t += (out_f - in_f) / TIMEBASE
    flags = {}
    for cid, other, run in audit.repeated_runs(clips, counts, trim.AUDIT_MIN_RUN, trim.AUDIT_WINDOW_S):
        flags[cid] = f"'{run}' also plays near span {other} — same sentence twice"
    return flags


def _frozen_audit_post_edit(segments, spoken_by_asset, span_by_id, tokens):
    clips = []
    for s in segments:
        sp = spoken_by_asset.get(s.asset_id) or []
        inside = [w for w in sp if w.end > s.source_in_s and w.start < s.source_out_s]
        if inside:
            vin, vout = max(s.source_in_s, inside[0].start), min(s.source_out_s, inside[-1].end)
            head, tail = normalize(inside[0].text), normalize(inside[-1].text)
        else:
            vin, vout, head, tail = s.source_in_s, s.source_out_s, "", ""
        clips.append({"id": s.seg_id, "asset": s.asset_id, "span": s.span_id if s.span_id is not None else s.seg_id,
                      "vin": vin, "vout": vout, "head": head, "tail": tail})
    legit = trim._legit_boundaries([s.span_id for s in segments], span_by_id, tokens)
    flags = {}
    for cid, other in _brute_overlapping_source(clips):
        flags[cid] = f"same source audio as span {other} — verify it doesn't play twice"
    for cid, other, word in audit.boundary_echoes(clips, legit):
        flags.setdefault(cid, f"'{word.strip()}' also ends span {other} — verify it isn't repeated")
    for seg_id, detail in _frozen_repeat_flags(segments, spoken_by_asset, tokens).items():
        flags.setdefault(seg_id, detail)
    n = 0
    for s in segments:
        if s.seg_id in flags and "possible-repeat" not in s.markers:
            s.markers.append("possible-repeat")
            s.reasons.append(f"possible-repeat (post-edit): {flags[s.seg_id]}")
            n += 1
    return n


_VOCAB = ["the", "cut", "Take,", "script", "clip", "word", "audio", "..."]


def _random_words(rng, aid, n, shuffle):
    sp, t = [], 0.0
    for i in range(n):
        dur = rng.uniform(2, 6) if rng.random() < .03 else rng.choice([.1, .2, .25, .4])
        sp.append(SpokenToken(i, aid, round(t, 2), round(t + dur, 2), rng.choice(_VOCAB), .9))
        t += rng.choice([.1, .2, .25, .3, .5])
    if shuffle:
        for _ in range(3):
            i = rng.randrange(n - 1)
            sp[i], sp[i + 1] = sp[i + 1], sp[i]
    return sp


def _random_layout(rng):
    spoken = {"A": _random_words(rng, "A", rng.randint(5, 120), False),
              "U": _random_words(rng, "U", rng.randint(5, 60), True)}
    segs = []
    for k in range(rng.randint(1, 60)):
        aid = rng.choice("AAU")
        end = spoken[aid][-1].end
        start = round(rng.uniform(-1, end), 1)
        length = round(rng.uniform(0, 3) if rng.random() > .2 else rng.uniform(3, 12), 1)
        span = rng.choice([k, k, k % 4, None])
        seg = EditSegment(aid, span, max(0.0, start), start + length, 0, 0, .9, seg_id=f"s{k}",
                          kind=rng.choice(["speech", "speech", "source"]))
        if rng.random() < .05:
            seg.markers.append("possible-repeat")
        segs.append(seg)
    segs.insert(rng.randrange(len(segs) + 1), EditSegment("X", None, 0, 5, 0, 0, .9, seg_id="ext", kind="external"))
    for _ in range(len(segs) // 4):
        i, j = rng.randrange(len(segs)), rng.randrange(len(segs))
        segs[i], segs[j] = segs[j], segs[i]
    words = [rng.choice(_VOCAB) for _ in range(12)]
    tokens = [ScriptToken(i, 0, i // 4, w, w, w) for i, w in enumerate(words)] if rng.random() < .5 else None
    spans = {i: Sentence(i, 0, i * 4 % 12, i * 4 % 12 + 4) for i in range(30)} if tokens else {}
    return segs, spoken, spans, tokens


def test_post_edit_audit_matches_brute_force_on_random_layouts():
    rng = random.Random(283)
    flagged = 0
    for _ in range(400):
        segs, spoken, spans, tokens = _random_layout(rng)
        clips = [{"id": s.seg_id, "asset": s.asset_id, "span": s.span_id, "vin": s.source_in_s,
                  "vout": s.source_out_s} for s in segs]
        assert audit.overlapping_source(clips) == _brute_overlapping_source(clips)
        want, got = copy.deepcopy(segs), copy.deepcopy(segs)
        n_want = _frozen_audit_post_edit(want, spoken, spans, tokens)
        assert audit_post_edit(got, spoken, spans, tokens) == n_want
        assert [(s.seg_id, s.markers, s.reasons) for s in got] == [(s.seg_id, s.markers, s.reasons) for s in want]
        flagged += n_want
    assert flagged > 400, flagged


def test_clip_overlapping_two_others_names_the_last_pair():
    sp = {"1": [_tok("1", 0, 0.0, 0.5, "a"), _tok("1", 1, 1.0, 1.5, "b"), _tok("1", 2, 5.0, 5.5, "c"),
                _tok("1", 3, 9.0, 9.5, "d")]}
    wide, late, early = _seg(0, 0.0, 10.0), _seg(1, 5.0, 6.0), _seg(2, 1.0, 2.0)
    assert audit_post_edit([wide, late, early], sp, {}, None) == 3
    assert wide.reasons == ["possible-repeat (post-edit): same source audio as span 2 — verify it doesn't play twice"]
    assert late.reasons == ["possible-repeat (post-edit): same source audio as span 0 — verify it doesn't play twice"]


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
