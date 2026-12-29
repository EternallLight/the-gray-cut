"""Numeral / spoken-form normalization (Phase 2).

Covers the binding requirement: digits<->spelled bridging, including
multi-token<->single-token, and that a formerly-uncovered numeral sentence now
gets a covering attempt. Run:
    uv run python tests/test_numerals.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.lexicon import apply_lexicon
from graycut.models import Label, SpokenToken
from graycut.numerals import take_number
from graycut.reconciler import reconcile
from graycut.script_norm import normalize_script
from graycut.trim import resolve_overlaps


def mk_spoken(words, asset_id="1"):
    return [SpokenToken(idx=i, asset_id=asset_id, start=float(i), end=i + 0.5,
                        text=w, confidence=0.9) for i, w in enumerate(words)]


def test_take_number_single_and_compound():
    assert take_number(["Ninety"], 0) == (1, "90", "Ninety", ["ninety"])
    assert take_number(["Twenty", "nine"], 0) == (2, "29", "Twenty-nine", ["twenty nine"])
    assert take_number(["forty", "five"], 0) == (2, "45", "forty-five", ["forty five"])
    # tens word not followed by a unit stays a single number
    assert take_number(["twenty", "tests"], 0) == (1, "20", "twenty", ["twenty"])
    assert take_number(["hello"], 0) is None


def test_symmetric_digit_to_spelled():
    # script wrote a digit; bridge exposes the spelled form as a variant
    assert take_number(["29"], 0) == (1, "29", "29", ["twenty nine"])


def test_normalize_script_makes_numeral_token():
    spans, tokens = normalize_script("Twenty-nine tests passing.")
    num = tokens[0]
    assert num.is_numeral and num.canonical == "29"
    forms = num.match_forms                      # bridges BOTH spoken forms
    assert ["29"] in forms and ["twenty", "nine"] in forms


def test_digit_spoken_matches_spelled_script():
    # script spells it, ASR emitted the digit "29" -> must still cover the span
    spans, tokens = normalize_script("Twenty-nine tests passing.")
    spoken = mk_spoken(["29", "tests", "passing"])
    attempts = reconcile(spans, tokens, spoken)
    assert attempts and attempts[0].coverage == 1.0
    assert spoken[0].via_numeral, "the digit token is flagged as a numeral bridge"


def test_multitoken_spelled_spoken_matches():
    # ASR spelled it as two words "twenty nine" -> one numeral script token
    spans, tokens = normalize_script("Twenty-nine tests passing.")
    spoken = mk_spoken(["twenty", "nine", "tests", "passing"])
    attempts = reconcile(spans, tokens, spoken)
    assert attempts and attempts[0].coverage == 1.0


def test_hundreds_spoken_with_and_cover_span():
    spans, tokens = normalize_script("It detected 219 files and started building.")
    spoken = mk_spoken(["It", "detected", "two", "hundred", "and", "nineteen", "files",
                        "and", "started", "building"])
    attempts = reconcile(spans, tokens, spoken)
    assert attempts and attempts[0].coverage == 1.0
    assert all(spoken[i].label == Label.MATCH for i in range(2, 6)), "numeral words are matches, not ad-libs"


def test_thousands_with_comma_cover_span():
    spans, tokens = normalize_script("Gemini used around 230,000 tokens.")
    assert tokens[3].canonical == "230000" and tokens[3].is_numeral
    spoken = mk_spoken(["Gemini", "used", "around", "two", "hundred", "and", "thirty",
                        "thousand", "tokens"])
    attempts = reconcile(spans, tokens, spoken)
    assert attempts and attempts[0].coverage == 1.0


def test_dollar_amounts_spoken_as_dollars_and_cents():
    spans, tokens = normalize_script("The cost went from $5.16 to $4.29.")
    spoken = mk_spoken(["The", "cost", "went", "from", "five", "dollars", "sixteen", "cents",
                        "to", "four", "dollars", "and", "twenty-nine", "cents"])
    attempts = reconcile(spans, tokens, spoken)
    assert attempts and attempts[0].coverage == 1.0


def test_hyphenated_asr_fraction_matches_decimal():
    spans, tokens = normalize_script("Plain Claude used 6.55 million.")
    spoken = mk_spoken(["Plain", "Claude", "used", "six", "point", "fifty-five", "million"])
    attempts = reconcile(spans, tokens, spoken)
    assert attempts and attempts[0].coverage == 1.0


def test_lexicon_merges_into_numeral_variants():
    spans, tokens = normalize_script("Plain Claude used 6.55 million.")
    apply_lexicon(tokens, {"6.55": ["6 55", "6 dot 55"]})
    num = tokens[3]
    assert "six point fifty five" in num.spoken_variants and "6 dot 55" in num.spoken_variants


def test_leading_zeros_keep_matching_literally():
    spans, tokens = normalize_script("Then 001 and 002.")
    spoken = mk_spoken(["Then", "001", "and", "002"])
    attempts = reconcile(spans, tokens, spoken)
    assert attempts and attempts[0].coverage == 1.0


def test_a_hundred_bridges_the_digit_both_ways():
    spans, tokens = normalize_script("Without it, there were a hundred.")
    spoken = mk_spoken(["Without", "it", "there", "were", "100."])
    assert (5, 4, 1) in reconcile(spans, tokens, spoken)[0].matched_pairs
    spans, tokens = normalize_script("There were 100 runs.")
    spoken = mk_spoken(["There", "were", "a", "hundred", "runs"])
    assert reconcile(spans, tokens, spoken)[0].coverage == 1.0


def test_a_hundred_keeps_later_script_word_ids():
    _, tokens = normalize_script("There were a hundred files. We checked them again.")
    assert [t.display for t in tokens[:6]] == ["There", "were", "a", "hundred", "files", "We"]


def test_a_hundred_alone_keeps_its_whole_read():
    spans, tokens = normalize_script("How many runs? A hundred.")
    spoken = mk_spoken(["How", "many", "runs", "a", "hundred"])
    reads = [(a.span_id, a.spoken_lo, a.spoken_hi) for a in reconcile(spans, tokens, spoken)]
    assert (1, 3, 5) in reads, reads


def test_overlap_split_never_cuts_inside_a_spelled_number():
    spans, tokens = normalize_script("A hundred. There were a hundred.")
    attempts = reconcile(spans, tokens, mk_spoken(["There", "were", "a", "hundred."]))
    full = next(a for a in attempts if a.span_id == 1 and (a.spoken_lo, a.spoken_hi) == (0, 4))
    alone = next(a for a in attempts if a.span_id == 0)
    assert resolve_overlaps([full, alone])[id(full)] == (0, 4)


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
