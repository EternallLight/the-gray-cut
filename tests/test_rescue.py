"""Paraphrase rescue (FIX 8) on real word-lists baked from the openspec-speckit cache.

Each fixture is the ACTUAL script tokens of a span plus the ACTUAL best unclaimed
spoken window (text + Whisper confidence) the rescue matcher finds for it —
extracted once from the warm ASR cache so this test needs no media or cache. The
real script-wide doc-frequency of every span word is baked in too, so the
distinctive-word ("rare") gate behaves exactly as in production.

Covers 4 of the 8 heavily-paraphrased spans that shipped uncovered (they MUST
rescue) and 3 of the 5 never-spoken negatives (they MUST stay out) — including
the tightest cases on every gate: span 16 (lowest coverage that still rescues),
span 65 (tightest density + rare recall), span 91 (highest-scoring negative,
held out by density), span 156 (held out by rare recall).

    uv run python tests/test_rescue.py
"""
from __future__ import annotations

import json
import os
import sys
from collections import Counter
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.models import Attempt, ScriptToken, Sentence, SpokenToken
from graycut.rescue import _accept, _best_window, rescue_uncovered, spans_read_inside
from graycut.script_norm import normalize_script

# One JSON fixture per line: script=[(display, canonical, variants, is_numeral)],
# spoken=[(text, conf)], df={canonical: script-wide count}, exp={cov,dens,rare,accept}.
FIXTURES = [json.loads(line) for line in """
{"grp": "reals", "sid": 16, "script": [["Spec", "spec", [], false], ["Kit", "kit", [], false], ["has", "has", [], false], ["roughly", "roughly", [], false], ["double", "double", [], false], ["the", "the", [], false], ["public", "public", [], false], ["mindshare", "mindshare", [], false]], "spoken": [[" has", 0.998], [" roughly", 0.978], [" double", 0.911], [" the", 0.997], [" public", 0.997], [" mindshare.", 0.85]], "df": {"spec": 42, "kit": 36, "has": 7, "roughly": 4, "double": 4, "the": 198, "public": 2, "mindshare": 1}, "exp": {"cov": 0.75, "dens": 1.0, "rare": 1.0, "accept": true}}
{"grp": "reals", "sid": 37, "script": [["The", "the", [], false], ["catalog", "catalog", [], false], ["has", "has", [], false], ["over", "over", [], false], ["eighty", "80", ["8 0", "8 dot 0"], true], ["community", "community", [], false], ["extensions", "extensions", [], false], ["plus", "plus", [], false], ["a", "a", [], false], ["growing", "growing", [], false], ["set", "set", [], false], ["of", "of", [], false], ["presets", "presets", [], false], ["and", "and", [], false], ["there", "there", [], false], ["is", "is", [], false], ["now", "now", [], false], ["a", "a", [], false], ["discovery", "discovery", [], false], ["CLI", "cli", ["c l i", "see el eye"], false], ["for", "for", [], false], ["browsing", "browsing", [], false], ["them", "them", [], false], ["without", "without", [], false], ["leaving", "leaving", [], false], ["the", "the", [], false], ["terminal", "terminal", [], false]], "spoken": [[" catalog", 0.785], [" has", 0.992], [" over", 0.978], [" 80", 0.942], [" community", 0.931], [" extensions", 0.988], [" plus", 0.886], [" a", 0.996], [" growing", 0.992], [" set", 0.998], [" of", 0.996], [" presets,", 0.991], [" there", 0.993], [" is", 0.92], [" now", 0.966], [" a", 0.989], [" discovery", 0.924], [" CLI", 0.926], [" for", 0.996], [" browsing", 0.999], [" them", 0.995], [" without", 0.99], [" leaving", 0.997], [" the", 0.995], [" terminal.", 0.987]], "df": {"the": 198, "catalog": 1, "has": 7, "over": 2, "80": 2, "community": 2, "extensions": 1, "plus": 2, "a": 76, "growing": 1, "set": 3, "of": 35, "presets": 3, "and": 81, "there": 8, "is": 68, "now": 4, "discovery": 1, "cli": 3, "for": 21, "browsing": 1, "them": 8, "without": 5, "leaving": 2, "terminal": 1}, "exp": {"cov": 0.926, "dens": 1.0, "rare": 1.0, "accept": true}}
{"grp": "reals", "sid": 65, "script": [["Kimi", "kimi", [], false], ["K2.6", "k26", ["K2 6", "K2 dot 6"], false], ["turned", "turned", [], false], ["out", "out", [], false], ["to", "to", [], false], ["be", "be", [], false], ["too", "too", [], false], ["smart", "smart", [], false], ["for", "for", [], false], ["the", "the", [], false], ["test", "test", [], false], ["scenarios", "scenarios", [], false], ["I", "i", [], false], ["had", "had", [], false], ["prepared", "prepared", [], false], ["starting", "starting", [], false], ["in", "in", [], false], ["phase", "phase", [], false], ["two.", "2", ["two"], true]], "spoken": [[" KimiCape", 0.82], [" 2", 0.989], [".6", 1.0], [" turned", 1.0], [" out", 0.999], [" to", 0.999], [" be", 1.0], [" too", 0.995], [" smart", 1.0], [" for", 1.0], [" the", 1.0], [" test", 0.996], [" scenarios", 0.999], [" I", 1.0], [" had", 0.999], [" prepared,", 0.999], [" in", 1.0], [" phase", 0.994], [" 2.", 0.992]], "df": {"kimi": 2, "k26": 1, "turned": 1, "out": 11, "to": 48, "be": 2, "too": 4, "smart": 1, "for": 21, "the": 198, "test": 6, "scenarios": 1, "i": 54, "had": 2, "prepared": 1, "starting": 2, "in": 45, "phase": 9, "2": 15}, "exp": {"cov": 0.895, "dens": 0.895, "rare": 0.778, "accept": true}}
{"grp": "reals", "sid": 121, "script": [["Spec", "spec", [], false], ["Kit's", "kits", [], false], ["choice", "choice", [], false], ["is", "is", [], false], ["more", "more", [], false], ["ambitious", "ambitious", [], false], ["and", "and", [], false], ["produces", "produces", [], false], ["better", "better", [], false], ["retrieval", "retrieval", [], false], ["when", "when", [], false], ["the", "the", [], false], ["provider", "provider", [], false], ["supports", "supports", [], false], ["it", "it", [], false]], "spoken": [[" SpecKit's", 0.573], [" choice", 0.951], [" is", 0.995], [" more", 0.997], [" ambitious", 0.991], [" and", 0.965], [" produces", 0.992], [" better", 0.992], [" retrieval", 0.999], [" when", 0.916], [" the", 0.962], [" provider", 0.983], [" supports", 0.996], [" it.", 0.998]], "df": {"spec": 42, "kits": 4, "choice": 3, "is": 68, "more": 13, "ambitious": 1, "and": 81, "produces": 2, "better": 2, "retrieval": 3, "when": 6, "the": 198, "provider": 5, "supports": 1, "it": 20}, "exp": {"cov": 0.933, "dens": 1.0, "rare": 1.0, "accept": true}}
{"grp": "negs", "sid": 91, "script": [["I", "i", [], false], ["installed", "installed", [], false], ["specify", "specify", [], false], ["through", "through", [], false], ["uv", "uv", [], false], ["tool", "tool", [], false], ["and", "and", [], false], ["got", "got", [], false], ["version", "version", [], false], ["0.8.7.dev0", "087dev0", ["0 8 7 dev0", "0 dot 8 dot 7 dot dev0"], false], ["the", "the", [], false], ["latest", "latest", [], false], ["pre", "pre", [], false], ["release", "release", [], false], ["on", "on", [], false], ["PyPI", "pypi", [], false], ["at", "at", [], false], ["the", "the", [], false], ["time", "time", [], false]], "spoken": [[" installed", 0.996], [" specify", 0.392], [" through", 0.945], [" uvtool", 0.752], [" and", 0.936], [" got", 0.997], [" version", 0.979], [" 0", 0.987], [".8", 0.998], [".7", 0.994], [".dev.", 0.932], [" latest", 0.992], [" pre", 0.69], ["-release", 0.994], [" on", 0.923], [" PyPy", 0.875], [" at", 0.98], [" the", 0.948], [" time.", 0.999]], "df": {"i": 54, "installed": 2, "specify": 4, "through": 5, "uv": 1, "tool": 6, "and": 81, "got": 2, "version": 6, "087dev0": 1, "the": 198, "latest": 2, "pre": 2, "release": 2, "on": 48, "pypi": 1, "at": 12, "time": 5}, "exp": {"cov": 0.789, "dens": 0.789, "rare": 0.75, "accept": false}}
{"grp": "negs", "sid": 156, "script": [["Spec", "spec", [], false], ["Kit's", "kits", [], false], ["sandbox", "sandbox", [], false], ["is", "is", [], false], ["genuinely", "genuinely", [], false], ["harder", "harder", [], false], ["to", "to", [], false], ["escape", "escape", [], false]], "spoken": [[" SpecKit's", 0.75], [" sandbox", 0.949], [" is", 0.994], [" generally", 0.643], [" harder", 0.992], [" to", 0.999], [" escape.", 0.999]], "df": {"spec": 42, "kits": 4, "sandbox": 6, "is": 68, "genuinely": 2, "harder": 1, "to": 48, "escape": 2}, "exp": {"cov": 0.75, "dens": 0.857, "rare": 0.667, "accept": false}}
{"grp": "negs", "sid": 97, "script": [["I", "i", [], false], ["wrote", "wrote", [], false], ["five", "5", ["five"], true], ["principles", "principles", [], false], ["single", "single", [], false], ["provider", "provider", [], false], ["discipline", "discipline", [], false], ["sandbox", "sandbox", [], false], ["safety", "safety", [], false], ["acceptance", "acceptance", [], false], ["test", "test", [], false], ["backed", "backed", [], false], ["delivery", "delivery", [], false], ["inspectable", "inspectable", [], false], ["memory", "memory", [], false], ["and", "and", [], false], ["framework", "framework", [], false], ["neutral", "neutral", [], false], ["PRD", "prd", ["p r d", "pee are dee"], false], ["fidelity", "fidelity", [], false]], "spoken": [[" wrote", 0.982], [" 5", 0.492], [" principles.", 0.97]], "df": {"i": 54, "wrote": 1, "5": 9, "principles": 3, "single": 4, "provider": 5, "discipline": 2, "sandbox": 6, "safety": 1, "acceptance": 5, "test": 6, "backed": 1, "delivery": 1, "inspectable": 1, "memory": 7, "and": 81, "framework": 12, "neutral": 1, "prd": 11, "fidelity": 1}, "exp": {"cov": 0.15, "dens": 1.0, "rare": 0.222, "accept": false}}
""".strip().splitlines()]

REALS = [f for f in FIXTURES if f["grp"] == "reals"]
NEGS = [f for f in FIXTURES if f["grp"] == "negs"]


def mk_scr(script, sent_idx=0, base=0):
    return [ScriptToken(idx=base + k, section_idx=0, sent_idx=sent_idx, original=d,
                        canonical=c, display=d, spoken_variants=v, is_numeral=n)
            for k, (d, c, v, n) in enumerate(script)]


def mk_spoken(spk, asset="A"):
    return [SpokenToken(idx=i, asset_id=asset, start=float(i), end=i + 0.5, text=t, confidence=c)
            for i, (t, c) in enumerate(spk)]


def mk_tokens_with_df(f):
    """Span tokens at [0,n) followed by padding occurrences so each word's script-wide
    doc-frequency matches production — the distinctiveness ('rare') gate depends on it,
    so 'spec'/'kit' must stay common, not become rare in a one-span fixture."""
    scr = mk_scr(f["script"])
    in_span = Counter(t.canonical for t in scr)
    pad = []
    for canon, cnt in f["df"].items():
        for _ in range(max(0, cnt - in_span.get(canon, 0))):
            pad.append(ScriptToken(idx=len(scr) + len(pad), section_idx=9, sent_idx=99,
                                   original=canon, canonical=canon, display=canon))
    return scr, scr + pad


def _check(f, expect_accept):
    scr = mk_scr(f["script"])
    spoken = mk_spoken(f["spoken"])
    df = Counter(f["df"])
    w = _best_window(scr, spoken, set())
    assert w is not None, f["sid"]
    e = f["exp"]
    assert abs(w.cov - e["cov"]) < 0.01, (f["sid"], "cov", w.cov, e["cov"])
    assert abs(w.density - e["dens"]) < 0.01, (f["sid"], "dens", w.density, e["dens"])
    assert _accept(w, scr, df) is expect_accept, (f["sid"], "accept", _accept(w, scr, df))


def test_real_paraphrases_rescue():
    for f in REALS:
        _check(f, True)


def test_never_spoken_negatives_stay_out():
    for f in NEGS:
        _check(f, False)


def test_rescue_uncovered_emits_marked_attempt():
    """End-to-end: an uncovered span whose paraphrase lives in unclaimed audio comes
    back as a selected, rescued Attempt (make_segments then marks it rescued-paraphrase)."""
    f = REALS[0]
    scr, tokens = mk_tokens_with_df(f)
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=len(scr))
    spoken_by_asset = {"A": mk_spoken(f["spoken"])}
    rescued = rescue_uncovered([], [span], tokens, spoken_by_asset)
    assert len(rescued) == 1, rescued
    a = rescued[0]
    assert a.span_id == 0 and a.selected and a.rescued
    assert a.matched_idxs and a.reasons and a.reasons[0].startswith("rescued-paraphrase:")


def test_no_op_when_span_already_covered():
    """Fully-covered span -> rescue is a no-op (the guarantee that keeps covered
    videos byte-identical; the cmux golden pins the end-to-end version)."""
    f = REALS[0]
    scr = mk_scr(f["script"])
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=len(scr))
    spoken = mk_spoken(f["spoken"])
    chosen = [Attempt(asset_id="A", span_id=0, spoken_lo=0, spoken_hi=len(spoken),
                      mean_conf=0.9, coverage=1.0, selected=True)]
    assert rescue_uncovered(chosen, [span], scr, {"A": spoken}) == []


def test_never_steals_claimed_audio():
    """A second, uncovered span whose only match IS the audio another clip already
    claimed must stay uncovered — rescue never re-uses claimed spoken tokens."""
    f = REALS[0]
    spoken = mk_spoken(f["spoken"])
    scr0 = mk_scr(f["script"], sent_idx=0, base=0)
    scr1 = mk_scr(f["script"], sent_idx=1, base=len(scr0))
    tokens = scr0 + scr1
    spans = [Sentence(0, 0, 0, len(scr0)), Sentence(1, 0, len(scr0), len(tokens))]
    chosen = [Attempt(asset_id="A", span_id=0, spoken_lo=0, spoken_hi=len(spoken),
                      mean_conf=0.9, coverage=1.0, selected=True)]
    rescued = rescue_uncovered(chosen, spans, tokens, {"A": spoken})
    assert all(a.span_id != 1 for a in rescued), "stole claimed audio for span 1"


WARMUP_SCRIPT = ("Most editors make you scrub through every take by hand. Exactly. "
                 "That is the problem this tool solves for creators. "
                 "It reads your script and finds the best take of each sentence automatically.")


def _warmup_take(lines):
    words, t = [], 0.0
    for line in lines:
        for w in line.split():
            words.append(SpokenToken(idx=len(words), asset_id="A", start=round(t, 2),
                                     end=round(t + 0.3, 2), text=w, confidence=0.95))
            t += 0.35
        t += 0.55
    return words


def _rescue_exactly(lines, chosen_reads, anchors=None):
    spans, tokens = normalize_script(WARMUP_SCRIPT)
    chosen = [Attempt(asset_id="A", span_id=sid, spoken_lo=lo, spoken_hi=hi,
                      mean_conf=0.95, coverage=1.0, selected=True)
              for sid, (lo, hi) in chosen_reads.items()]
    rescued = rescue_uncovered(chosen, spans, tokens, {"A": _warmup_take(lines)}, anchors)
    return [(a.spoken_lo, a.spoken_hi) for a in rescued if a.span_id == 1]


WARMUP_LINES = ["Okay exactly, let me start again."] + [
    s.strip() + "." for s in WARMUP_SCRIPT.split(".") if s.strip()]


def test_one_word_line_is_taken_between_its_neighbors_not_from_the_warmup():
    assert _rescue_exactly(WARMUP_LINES, {0: (6, 16), 2: (17, 26), 3: (26, 39)}) == [(16, 17)]


def test_one_word_line_falls_back_without_both_neighbors():
    assert _rescue_exactly(WARMUP_LINES, {0: (6, 16), 3: (26, 39)}) == [(1, 2)]


def test_one_word_line_falls_back_when_the_gap_has_no_exact_match():
    lines = WARMUP_LINES[:2] + ["Precisely."] + WARMUP_LINES[3:]
    assert _rescue_exactly(lines, {0: (6, 16), 2: (17, 26), 3: (26, 39)}) == [(1, 2)]


def test_one_word_line_never_reuses_a_claimed_word():
    assert _rescue_exactly(WARMUP_LINES, {0: (6, 17), 2: (17, 26), 3: (26, 39)}) == [(1, 2)]


def test_one_word_line_anchor_still_wins():
    reads = _rescue_exactly(WARMUP_LINES, {0: (6, 16), 2: (17, 26), 3: (26, 39)},
                            anchors={1: [("A", 0, 3)]})
    assert reads == [(1, 2)]


class _NoWindows(dict):
    def get(self, *a):
        raise AssertionError("built a clip window with no line missing")


def test_read_inside_skips_window_work_when_every_line_has_its_clip():
    spans = [Sentence(span_id=i, section_idx=0, lo=i, hi=i + 1) for i in range(2)]
    segments = [SimpleNamespace(seg_id=f"s{i}", span_id=i, asset_id="A",
                                source_in_s=0.0, source_out_s=1.0) for i in range(2)]
    known = {("stale",): {(): True}}
    assert spans_read_inside(segments, spans, [], _NoWindows(), known) == {}
    assert known == {}


class _TakesRead(dict):
    def __init__(self, **takes):
        super().__init__(**takes)
        self.read = []

    def get(self, key, *a):
        self.read.append(key)
        return super().get(key, *a)


def test_read_inside_stops_reading_takes_once_a_clip_reads_the_line():
    words = ["open", "the", "door", "bring", "my", "cat", "feed", "the", "fish"]
    tokens = mk_scr([(w, w, [], False) for w in words])
    spans = [Sentence(span_id=i, section_idx=0, lo=3 * i, hi=3 * i + 3) for i in range(3)]
    segments = [SimpleNamespace(seg_id="s0", span_id=0, asset_id="A", source_in_s=0.0, source_out_s=6.0),
                SimpleNamespace(seg_id="s2", span_id=2, asset_id="B", source_in_s=0.0, source_out_s=3.0)]
    takes = _TakesRead(A=mk_spoken([(w, 1.0) for w in words[:6]]),
                       B=mk_spoken([(w, 1.0) for w in words[6:]], asset="B"))
    assert spans_read_inside(segments, spans, tokens, takes) == {1: "s0"}
    assert takes.read == ["A"]


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
