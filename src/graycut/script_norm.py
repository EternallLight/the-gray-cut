"""Script normalization (Oracle findings §3B): markdown -> sections/sentences/tokens.

The script is ground truth (D1). Keep punctuation as pause priors (D4); attach
spoken variants from the lexicon so matching survives ASR mishearings (Δ5)."""
from __future__ import annotations

import re

from .lexicon import is_technical
from .models import Sentence, ScriptToken, normalize
from .numerals import take_number

# token = word core keeping internal dots/apostrophes/slashes (cloud.md, don't),
# splitting on hyphens/space so compounds (grill-me-codex) become matchable words.
_TOKEN = re.compile(r"\$?[A-Za-z0-9][A-Za-z0-9.'’/]*(?:,[0-9]{3})*")
_SENT_END = re.compile(r"[.!?]+[\"')]?\s")
_COMMENT = re.compile(r"<!--.*?-->", re.S)
# whole-line editor directions: [VISUAL: ...] / *[Insert clip: ...]* / (Outro Music).
# A parenthetical ending in sentence punctuation is treated as spoken ("(I tried that.)").
_DIRECTION = re.compile(r"^(\*{0,2}\[[^\]]*\]\*{0,2}|\([^)]*[^.!?)]\))$")
# sections that are research notes, never narration — skip everything under them
_SKIP_SECTION = re.compile(r"^#{1,6}\s*(sources?|references?|links|further reading|credits)\s*:?\s*#*\s*$", re.I)
MD_LEADERS = "#|>-*\\"
_EMPHASIS_LEAD = re.compile(r"(\*+)[^*\s](?:[^*]*[^*\s])?\1.*\w")


def spoken_line(s: str, in_skip: bool) -> str | None:
    if in_skip or not s:
        return None
    if len(s) > 1 and s[0] == "\\" and s[1] in MD_LEADERS:
        return s[1:]
    if s.startswith(("|", ">", "-")) or _DIRECTION.match(s) or s.startswith("*") and not _EMPHASIS_LEAD.match(s):
        return None
    return s


def _prose_blocks(md: str) -> list[tuple[int, list[str]]]:
    """(section_idx, [paragraph, ...]); drops headings/code/tables/comments/
    stage directions (never spoken)."""
    section, blocks, para = -1, [], []
    in_code = in_skip = False
    for line in _COMMENT.sub(" ", md).splitlines():
        s = line.strip()
        if s.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if s.startswith("#"):
            if para:
                blocks.append((max(section, 0), " ".join(para))); para = []
            section += 1
            in_skip = bool(_SKIP_SECTION.match(s))
            continue
        spoken = spoken_line(s, in_skip)
        if spoken is None:
            if para:
                blocks.append((max(section, 0), " ".join(para))); para = []
            continue
        para.append(spoken)
    if para:
        blocks.append((max(section, 0), " ".join(para)))
    return blocks


def _split_sentences(paragraph: str) -> list[str]:
    out, start = [], 0
    for m in _SENT_END.finditer(paragraph + " "):
        out.append(paragraph[start:m.end()].strip())
        start = m.end()
    tail = paragraph[start:].strip()
    if tail:
        out.append(tail)
    return [s for s in out if s]


_TRAILING_PUNCT = ",.!?;:…)\"'’"


def _with_trailing_punct(sent: str, end: int) -> int:
    while end < len(sent) and sent[end] in _TRAILING_PUNCT:
        end += 1
    return end


def normalize_script(md_text: str, lexicon: dict[str, list[str]] | None = None) -> tuple[list[Sentence], list[ScriptToken]]:
    lexicon = lexicon or {}
    lex = {normalize(k): v for k, v in lexicon.items()}
    tokens: list[ScriptToken] = []
    spans: list[Sentence] = []
    for section_idx, paragraph in _prose_blocks(md_text):
        sents = _split_sentences(paragraph)
        for local_i, sent in enumerate(sents):
            lo = len(tokens)
            matches = list(_TOKEN.finditer(sent))
            words = [m.group() for m in matches]
            i = 0
            while i < len(words):
                num = take_number(words, i)
                if num:                         # spelled<->digit bridge (Phase 2)
                    consumed, canon, display, variants = num
                    variants = variants + [v for v in lex.get(normalize(canon), [])
                                           if v not in variants]
                    tokens.append(ScriptToken(
                        idx=len(tokens), section_idx=section_idx, sent_idx=len(spans),
                        original=display, canonical=canon, display=display,
                        spoken_variants=variants, is_numeral=True,
                        char_lo=matches[i].start(),
                        char_hi=_with_trailing_punct(sent, matches[i + consumed - 1].end())))
                    i += consumed
                    continue
                w = words[i].rstrip("./'’")       # trailing punctuation, not part of the term
                char_lo, char_hi = matches[i].start(), matches[i].start() + len(w)
                i += 1
                canon = normalize(w)
                if not canon:
                    continue
                tokens.append(ScriptToken(
                    idx=len(tokens), section_idx=section_idx, sent_idx=len(spans),
                    original=w, canonical=canon, display=w,
                    spoken_variants=lex.get(canon, []),
                    char_lo=char_lo, char_hi=_with_trailing_punct(sent, char_hi),
                ))
            if len(tokens) == lo:
                continue
            end = next((c for c in reversed(sent) if c in ".!?"), ".")
            spans.append(Sentence(
                span_id=len(spans), section_idx=section_idx, lo=lo, hi=len(tokens),
                text=sent, end_punct=end, para_end=(local_i == len(sents) - 1),
            ))
    for span, nxt in zip(spans, spans[1:] + [None]):
        span.section_end = nxt is None or nxt.section_idx != span.section_idx
        span.final = nxt is None
    return spans, tokens


# Whisper's initial_prompt window is ~224 tokens; 180 words leaves room for the
# hand-typed hints merge_vocab puts in front of this.
PROMPT_WORDS = 180


def vocab_prompt(spans: list[Sentence], tokens: list[ScriptToken],
                 limit: int = PROMPT_WORDS) -> str:
    """Distinct technical terms + mid-sentence proper nouns to bias ASR decoding
    (initial_prompt). Sentence-initial capitals are excluded — they are just
    grammar, not vocabulary."""
    initial = {s.lo for s in spans}
    seen, out = set(), []
    for t in tokens:
        key = t.display.lower()
        proper = t.display[:1].isupper() and len(t.display) >= 4 and t.idx not in initial
        if key not in seen and (is_technical(t.display) or proper):
            seen.add(key); out.append(t.display)
        if len(out) >= limit:
            break
    return " ".join(out)


def parse_vocabulary(text: str) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()
    for raw in re.split(r"[,;\t\n\r]", text or ""):
        term = " ".join(raw.split()).strip("\"'“”‘’ ")
        term = re.sub(r"^(?:(?:[-*•]|\d+[.)])(?:\s+|$)|[\"'“”‘’]\s*)+", "", term)
        key = term.lower()
        if term and key not in seen:
            seen.add(key)
            terms.append(term)
    return terms
