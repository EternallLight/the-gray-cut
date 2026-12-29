"""Reconciler core on synthetic token streams (the one mandated test surface).

Cases: clean read, retake, filler, false-start, jargon-variant. Run:
    uv run pytest tests/test_reconciler.py -q
or standalone (asserts, no framework needed):
    uv run python tests/test_reconciler.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.models import Label, Sentence, ScriptToken, SpokenToken, normalize
from graycut.reconciler import finalize_labels, reconcile
from graycut.selection import select


def mk_script(sentences, variants=None):
    """sentences: list[list[str]] -> (spans, tokens). variants: {word: [spoken...]}"""
    variants = variants or {}
    tokens, spans = [], []
    for si, words in enumerate(sentences):
        lo = len(tokens)
        for w in words:
            tokens.append(ScriptToken(
                idx=len(tokens), section_idx=0, sent_idx=si, original=w,
                canonical=normalize(w), display=w,
                spoken_variants=variants.get(w, []),
            ))
        spans.append(Sentence(span_id=si, section_idx=0, lo=lo, hi=len(tokens)))
    return spans, tokens


def mk_spoken(words, asset_id="1"):
    return [SpokenToken(idx=i, asset_id=asset_id, start=float(i), end=i + 0.5,
                        text=w, confidence=0.9) for i, w in enumerate(words)]


def labels(spoken):
    return [t.label for t in spoken]


def test_clean_read():
    spans, tokens = mk_script([["today", "i", "want", "to", "show", "you"]])
    spoken = mk_spoken(["today", "i", "want", "to", "show", "you"])
    attempts = reconcile(spans, tokens, spoken)
    assert len(attempts) == 1
    assert attempts[0].coverage == 1.0
    assert all(t.label == Label.MATCH for t in spoken)


def test_negated_word_does_not_match_its_base():
    spans, tokens = mk_script([["without", "the", "graph"]])
    spoken = mk_spoken(["with", "the", "graph"])
    assert reconcile(spans, tokens, spoken)[0].coverage == 2 / 3


def _heard_label(said, heard):
    spans, tokens = mk_script([["the", "agent", said, "me", "today"]])
    spoken = mk_spoken(["the", "agent", heard, "me", "today"])
    reconcile(spans, tokens, spoken)
    return spoken[2].label


def test_negating_prefix_difference_flags_the_word():
    for said, heard in [("misunderstands", "understands"), ("unclear", "clear"),
                        ("disable", "enable"), ("enable", "disable"), ("nonblocking", "blocking"),
                        ("invalid", "valid")]:
        assert _heard_label(said, heard) == Label.AD_LIB, (said, heard)


def test_prefix_lookalikes_still_match():
    for said, heard in [("into", "to"), ("unit", "it"), ("mission", "session"), ("ensure", "insure"),
                        ("inquire", "enquire")]:
        assert _heard_label(said, heard) == Label.MATCH, (said, heard)


def test_retake_collapses_to_one():
    spans, tokens = mk_script([["let", "us", "look", "at", "the", "config"]])
    # read once, then a cleaner second read of the same sentence
    spoken = mk_spoken(["let", "us", "look", "at", "the", "config",
                        "let", "us", "look", "at", "the", "config"])
    attempts = reconcile(spans, tokens, spoken)
    assert len(attempts) == 2, "both reads should surface as attempts"
    chosen = select(attempts)
    assert len(chosen) == 1, "one selected attempt per span (criterion 2)"
    by_asset = {"1": spoken}
    finalize_labels(attempts, by_asset)
    labs = labels(spoken)
    assert Label.REPEATED_READ in labs, "the non-selected read is repeated-read"
    assert Label.MATCH in labs, "the selected read stays match"
    # exactly one read's worth of words survives as MATCH
    assert labs.count(Label.MATCH) == 6


def test_filler_labelled_not_cutting_content():
    spans, tokens = mk_script([["i", "want", "to", "show", "you", "cmux"]])
    spoken = mk_spoken(["i", "want", "uh", "to", "show", "um", "you", "cmux"])
    reconcile(spans, tokens, spoken)
    lab = {t.text: t.label for t in spoken}
    assert lab["uh"] == Label.FILLER
    assert lab["um"] == Label.FILLER
    assert lab["want"] == Label.MATCH and lab["show"] == Label.MATCH


def test_false_start():
    spans, tokens = mk_script([["today", "i", "want", "to", "show", "you"]])
    # "today i—" then restart with the full sentence
    spoken = mk_spoken(["today", "i", "today", "i", "want", "to", "show", "you"])
    attempts = reconcile(spans, tokens, spoken)
    assert len(attempts) == 1, "only the full read is a selectable attempt"
    labs = labels(spoken)
    assert labs[0] == Label.FALSE_START and labs[1] == Label.FALSE_START
    assert labs[4] == Label.MATCH  # 'want' in the real read


def test_jargon_variant_survives_mishearing():
    # script says 'cmux'; ASR heard 'cloud' (the exact phase-0 failure)
    spans, tokens = mk_script(
        [["it", "was", "one", "cmux", "session"]], variants={"cmux": ["cloud"]})
    spoken = mk_spoken(["it", "was", "one", "cloud", "session"])
    attempts = reconcile(spans, tokens, spoken)
    assert len(attempts) == 1 and attempts[0].coverage == 1.0
    lab = {t.text: t.label for t in spoken}
    assert lab["cloud"] == Label.MATCH, "variant match rescues the misheard term"


def test_multiword_variant():
    # 'cloud.md' spoken as three words 'cloud dot md'
    spans, tokens = mk_script(
        [["open", "the", "cloudmd", "file"]], variants={"cloudmd": ["cloud dot md"]})
    spoken = mk_spoken(["open", "the", "cloud", "dot", "md", "file"])
    attempts = reconcile(spans, tokens, spoken)
    assert attempts and attempts[0].coverage == 1.0


def test_first_word_alone_mid_sentence_is_not_a_restart():
    spans, tokens = mk_script([["for", "another", "approach", "to", "helping", "claude", "read"]])
    spoken = mk_spoken(["for", "another", "approach", "for", "helping", "claude", "read"])
    attempts = reconcile(spans, tokens, spoken)
    assert len(attempts) == 1
    assert (attempts[0].spoken_lo, attempts[0].spoken_hi) == (0, 7)


def test_equal_windows_prefer_the_tighter_read():
    spans, tokens = mk_script([["claude", "code", "reads", "the", "proxy"]])
    spoken = mk_spoken(["claude", "code", "re", "claude", "code", "reads", "the", "proxy"])
    attempts = reconcile(spans, tokens, spoken)
    assert [(a.spoken_lo, a.spoken_hi) for a in attempts if a.coverage == 1.0] == [(3, 8)]


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
