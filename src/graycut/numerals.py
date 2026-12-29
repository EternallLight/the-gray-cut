"""Numeral / spoken-form bridging (Phase 2, closes the 6 numeral gaps).

ASR emits digits ("29", "90") where the script spells them ("Twenty-nine",
"Ninety") and vice-versa. We model a number as ONE script token whose canonical
is the digit form and whose spoken variants carry the spelled words, so the
reconciler's existing match_forms machinery bridges both directions —
including the multi-token case ("twenty" + "nine" -> "29").

Digit tokens up to 999,999 (with thousands commas), decimals like 19.1 / 13.38
and dollar amounts ("$5.16" -> "five dollars and sixteen cents") get spoken
variants; spelled script numbers collapse only for 0-99, so a long spelled number
does not shrink a short sentence's coverage denominator."""
from __future__ import annotations

import re

from .models import normalize

_DECIMAL = re.compile(r"(\d{1,3}(?:,\d{3})*)\.(\d{1,2})")
_INTEGER = re.compile(r"\d{1,3}(?:,\d{3})*|\d+")
_VERSION = re.compile(r"\d{1,3}(?:\.\d{1,3}){2,}")

_ONES = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
         "seventy": 70, "eighty": 80, "ninety": 90}
_DIGIT_WORD = {v: k for k, v in {**_ONES, **_TENS}.items()}   # 20 -> "twenty"
_MAX = 999_999


def _spell(value: int) -> str:
    """Digit value -> spoken words ('29' -> 'twenty nine', '219' -> 'two hundred nineteen')."""
    if value in _DIGIT_WORD:
        return _DIGIT_WORD[value]
    if value < 100:
        tens, ones = divmod(value, 10)
        return f"{_DIGIT_WORD[tens * 10]} {_DIGIT_WORD[ones]}"
    if value < 1000:
        hundreds, rest = divmod(value, 100)
        return f"{_DIGIT_WORD[hundreds]} hundred" + (f" {_spell(rest)}" if rest else "")
    thousands, rest = divmod(value, 1000)
    return f"{_spell(thousands)} thousand" + (f" {_spell(rest)}" if rest else "")


def _spelled_variants(value: int) -> list[str]:
    plain = _spell(value)
    variants = [plain, re.sub(r" (hundred|thousand) (?=\S)", r" \1 and ", plain)]
    if plain.startswith(("one hundred", "one thousand")):
        variants += ["a" + v[3:] for v in variants]
    if 1000 < value < 10000 and value % 100:
        variants.append(f"{_spell(value // 100)} {_spell(value % 100)}")
    return list(dict.fromkeys(variants))


def _decimal_variants(whole: int, frac: str) -> list[str]:
    # readers say either the fraction as a group ("thirty eight") or
    # digit-wise ("three eight"); leading zero only works digit-wise
    digitwise = " ".join(_DIGIT_WORD[int(c)] for c in frac)
    variants = [f"{_spell(whole)} point {digitwise}"]
    if not frac.startswith("0"):
        variants.insert(0, f"{_spell(whole)} point {_spell(int(frac))}")
    return variants


def _version_variants(raw: str) -> list[str]:
    parts = [int(p) for p in raw.split(".")]
    grouped = " point ".join(_spell(p) for p in parts)
    digitwise = " point ".join(" ".join(_DIGIT_WORD[int(c)] for c in p) for p in raw.split("."))
    return list(dict.fromkeys([grouped, digitwise]))


def _money_variants(whole: int, cents: int) -> list[str]:
    dollars = f"{_spell(whole)} {'dollar' if whole == 1 else 'dollars'}"
    if not cents:
        return [dollars]
    cent_words = "one cent" if cents == 1 else f"{_spell(cents)} cents"
    if not whole:
        return [cent_words]
    return [f"{dollars} and {cent_words}", f"{dollars} {cent_words}",
            f"{_spell(whole)} {_spell(cents)}"]


def _parse_spelled(words: list[str], i: int) -> tuple[int, int] | None:
    """(n_words_consumed, value) for a spelled cardinal 0-99, or the 'hundred' of 'a hundred', at words[i]."""
    w = normalize(words[i])
    if w in ("hundred", "thousand") and i and normalize(words[i - 1]) == "a":
        return 1, 100 if w == "hundred" else 1000
    if w in _TENS:
        nxt = normalize(words[i + 1]) if i + 1 < len(words) else ""
        if 1 <= _ONES.get(nxt, 0) <= 9:
            return 2, _TENS[w] + _ONES[nxt]
        return 1, _TENS[w]
    if w in _ONES:
        return 1, _ONES[w]
    return None


def take_number(words: list[str], i: int) -> tuple[int, str, str, list[str]] | None:
    """If words[i:] begins a cardinal number, return
    (n_words_consumed, canonical_digit, display, spoken_variants); else None.

    Also bridges a script token already written as digits ("29") to its spelled
    form, so the bridge is symmetric."""
    raw = words[i].rstrip("./'’")
    money = raw.startswith("$")
    raw = raw.lstrip("$")
    if _VERSION.fullmatch(raw):
        return 1, raw, words[i], _version_variants(raw)
    m = _DECIMAL.fullmatch(raw)
    if m:                                            # decimal: "19.1", "13.38", "$5.16"
        whole, frac = int(m.group(1).replace(",", "")), m.group(2)
        if whole > _MAX:
            return None
        variants = _decimal_variants(whole, frac)
        if money:
            variants = _money_variants(whole, int(frac)) + variants
        return 1, raw, words[i], list(dict.fromkeys(variants))
    if _INTEGER.fullmatch(raw):                      # script wrote a digit
        digits = raw.replace(",", "")
        value = int(digits)
        if value > _MAX:
            return None
        variants = _spelled_variants(value)
        if money:
            variants = _money_variants(value, 0) + variants
        if digits != str(value):                     # "001": keep the zeros, still bridge "1"
            variants.append(str(value))
        return 1, digits, words[i], variants
    parsed = _parse_spelled(words, i)
    if parsed:
        n, value = parsed
        display = "-".join(words[i:i + n])
        return n, str(value), display, [normalize(display)] if value >= 100 else _spelled_variants(value)
    return None


def _demo() -> None:
    # multi-token bridge: two script words -> one digit token, both forms matchable
    n, canon, disp, var = take_number(["Twenty", "nine"], 0)
    assert (n, canon, var) == (2, "29", ["twenty nine"]), (n, canon, var)
    # single spelled -> digit variant
    assert take_number(["Ninety"], 0) == (1, "90", "Ninety", ["ninety"])
    assert take_number(["fifteen"], 0) == (1, "15", "fifteen", ["fifteen"])
    # symmetric: digit -> spelled variant
    assert take_number(["29"], 0) == (1, "29", "29", ["twenty nine"])
    # "twenty" + non-unit does not over-consume
    assert take_number(["twenty", "tests"], 0) == (1, "20", "twenty", ["twenty"])
    assert take_number(["tests"], 0) is None
    # decimals: group and digit-wise fraction spellings, both directions cacheable
    assert take_number(["19.1"], 0) == (1, "19.1", "19.1", ["nineteen point one"])
    assert take_number(["13.38."], 0) == (1, "13.38", "13.38.",
                                          ["thirteen point thirty eight",
                                           "thirteen point three eight"])
    assert take_number(["1.05"], 0) == (1, "1.05", "1.05", ["one point zero five"])
    assert take_number(["0.46.0"], 0) == (1, "0.46.0", "0.46.0", ["zero point forty six point zero", "zero point four six point zero"])
    assert take_number(["219"], 0) == (1, "219", "219",
                                       ["two hundred nineteen", "two hundred and nineteen"])
    assert take_number(["230,000"], 0)[1:] == ("230000", "230,000",
                                               ["two hundred thirty thousand",
                                                "two hundred and thirty thousand"])
    assert take_number(["001"], 0) == (1, "001", "001", ["one", "1"])
    v = take_number(["$5.16"], 0)
    assert v[:3] == (1, "5.16", "$5.16") and v[3][:3] == [
        "five dollars and sixteen cents", "five dollars sixteen cents", "five sixteen"], v
    assert "five point sixteen" in v[3]
    assert take_number(["$2.30"], 0)[3][0] == "two dollars and thirty cents"
    assert take_number(["$1.01"], 0)[3][0] == "one dollar and one cent"
    assert take_number(["$0.14"], 0)[3][0] == "fourteen cents"
    assert take_number(["$5"], 0)[3] == ["five dollars", "five"]
    print("numerals ok")


if __name__ == "__main__":
    _demo()
