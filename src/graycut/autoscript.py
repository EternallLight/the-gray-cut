"""Derive a script from spoken words alone (script-free mode)."""
from __future__ import annotations

import hashlib
import json
import re
from collections import deque
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
from itertools import groupby

from rapidfuzz import fuzz

from .models import Asset, Attempt, EditSegment, ScriptToken, Sentence, SpokenToken, middle, normalize, voice
from .reconciler import FILLERS, START_MIN
from .script_norm import _COMMENT, _SKIP_SECTION, MD_LEADERS

_TERMINALS = ".!?"
RESTART_PAUSE_S = 0.8
OPENER_MAX_TOKENS = 3
OPENERS = FILLERS | {"so", "and", "but", "anyway", "well", "oh", "hey", "fuck"}
_CLOSERS = "\"')]}»”’"


def _alnum(text: str) -> int:
    return sum(1 for c in text if c.isalnum())


def _core(text: str) -> str:
    return text.strip().rstrip(_CLOSERS)


def _ends_sentence(core: str, prev_alnum: int) -> bool:
    if not core or core[-1] not in _TERMINALS:
        return False
    if core[-1] != ".":
        return True
    if core.endswith("..."):
        return False
    stem = core[:-1]
    # 'B.M.A.D.' arrives as '.M' '.A' '.D.'; a one-letter stem is an initialism, not an end.
    return (_alnum(stem) if stem else prev_alnum) >= 2


def split_sentences(spoken: list[SpokenToken]) -> list[list[SpokenToken]]:
    """Split a spoken stream into sentences on the punctuation the ASR word text carries."""
    sentences: list[list[SpokenToken]] = []
    current: list[SpokenToken] = []
    prev_alnum = 0
    for n, token in enumerate(spoken):
        current.append(token)
        core = _core(token.text)
        trailed_off = (core.endswith(("...", "…")) and n + 1 < len(spoken)
                       and spoken[n + 1].start - token.end >= RESTART_PAUSE_S)
        if trailed_off or _ends_sentence(core, prev_alnum):
            sentences.append(current)
            current = []
            prev_alnum = 0
        else:
            prev_alnum = _alnum(core.rstrip(_TERMINALS))
    if current:
        sentences.append(current)
    return sentences


FALSE_START_MIN_TOKENS = 3    # shorter echoes are rhetorical ("very very early"), not restarts
FALSE_START_MAX_TOKENS = 24   # longest abandoned run considered; fixture p95 sentence is 24 tokens
FALSE_START_MAX_LEAD = 1      # words the re-read may open with that the abandoned run never reached


def _is_filler(token: SpokenToken) -> bool:
    return normalize(token.text) in FILLERS


def drop_fillers(sentence: list[SpokenToken]) -> list[SpokenToken]:
    """Strip leading and trailing filler runs; an all-filler sentence comes back empty."""
    lo, hi = 0, len(sentence)
    while lo < hi and _is_filler(sentence[lo]):
        lo += 1
    while hi > lo and _is_filler(sentence[hi - 1]):
        hi -= 1
    return sentence[lo:hi]


def _opener(sentence: list[SpokenToken], n: int) -> bool:
    word = normalize(sentence[n].text)
    after = normalize(sentence[n + 1].text) if n + 1 < len(sentence) else ""
    before = normalize(sentence[n - 1].text) if n else ""
    return (word in OPENERS or sentence[n].text.strip().endswith("-")
            or (word, after) == ("i", "mean") or (before, word) == ("i", "mean"))


def drop_opener(sentence: list[SpokenToken], pause_after: float) -> list[SpokenToken]:
    """Drop a lone "So," / "I mean," / "Fuck" the speaker paused after before starting over."""
    n = 0
    while n < min(len(sentence), OPENER_MAX_TOKENS) and _opener(sentence, n):
        n += 1
    if n == len(sentence):
        return [] if pause_after >= RESTART_PAUSE_S else sentence
    cut = max((m for m in range(1, n + 1)
               if sentence[m].start - voice(sentence[m - 1])[1] >= RESTART_PAUSE_S), default=0)
    return drop_fillers(sentence[cut:]) if cut else sentence


def _align(flat: list[SpokenToken], a: int, j: int, skip: int) -> int:
    """Content tokens of flat[a:j] re-spoken from j onward, 0 if the re-read is partial."""
    p, q, matched = a, j, 0
    while skip and q < len(flat):
        if not _is_filler(flat[q]):
            skip -= 1
        q += 1
    while p < j:
        if _is_filler(flat[p]):
            p += 1
            continue
        while q < len(flat) and _is_filler(flat[q]):
            q += 1
        if q >= len(flat):
            break
        na, nb = normalize(flat[p].text), normalize(flat[q].text)
        if not na or not nb or fuzz.ratio(na, nb) / 100.0 < START_MIN:
            break
        p, q, matched = p + 1, q + 1, matched + 1
    # one trailing content word may survive the restart: it is the word they gave up on
    if sum(1 for t in flat[p:j] if not _is_filler(t)) > 1:
        return 0
    return matched


def _restart_len(flat: list[SpokenToken], a: int, j: int) -> int:
    # the re-read may open with a word the abandoned run never reached ("That's the kind of...")
    return max(_align(flat, a, j, skip) for skip in range(FALSE_START_MAX_LEAD + 1))


def _find_restart(flat: list[SpokenToken], a: int) -> int | None:
    limit = min(a + FALSE_START_MAX_TOKENS, len(flat))
    best, best_j = 0, None
    # longest re-read wins: a shorter head only fits by letting the re-read swallow a real word
    for j in range(a + FALSE_START_MIN_TOKENS, limit + 1):
        n = _restart_len(flat, a, j)
        if n > best:
            best, best_j = n, j
    return best_j if best >= FALSE_START_MIN_TOKENS else None


Read = tuple[str, int, int]
Aliases = dict[tuple[str, int], list[Read]]


def _alias(aliases: Aliases | None, dropped: list[SpokenToken], kept: SpokenToken) -> None:
    if aliases is not None:
        moved = [r for t in dropped for r in aliases.pop((t.asset_id, t.idx), [])]
        aliases.setdefault((kept.asset_id, kept.idx), []).extend(
            [(dropped[0].asset_id, dropped[0].idx, dropped[-1].idx + 1), *moved])


def drop_false_starts(sentences: list[list[SpokenToken]], aliases: Aliases | None = None,
                      repeats: list[list[SpokenToken]] | None = None) -> list[list[SpokenToken]]:
    """Drop runs the speaker abandoned and immediately re-read from the top."""
    flat = [t for s in sentences for t in s]
    starts, i = deque(), 0
    for s in sentences:
        starts.append(i)
        i += len(s)
    dropped: set[int] = set()
    while starts:
        a = starts.popleft()
        if a in dropped:
            continue
        j = _find_restart(flat, a)
        if j is None:
            continue
        dropped.update(range(a, j))
        _alias(aliases, flat[a:j], next(t for t in flat[j:] if not _is_filler(t)))
        starts.appendleft(j)
    out, i = [], 0
    for s in sentences:
        kept = [t for n, t in enumerate(s, i) if n not in dropped]
        i += len(s)
        if kept:
            out.append(kept)
        elif repeats is not None:
            repeats.append(s)
    return out


def clean_sentences(sentences: list[list[SpokenToken]], aliases: Aliases | None = None,
                    repeats: list[list[SpokenToken]] | None = None) -> list[list[SpokenToken]]:
    """Sentences with abandoned re-reads and edge fillers removed; empties disappear."""
    kept = drop_false_starts(sentences, aliases, repeats)
    pauses = [b[0].start - voice(a[-1])[1] for a, b in zip(kept, kept[1:])] + [float("inf")]
    cleaned = (drop_opener(drop_fillers(s), pause) for s, pause in zip(kept, pauses))
    return [s for s in cleaned if s]


REPEAT_SIMILARITY = 75.0      # rapidfuzz ratio at or above which two reads are the same sentence
REPEAT_WINDOW_S = 30.0        # repeats farther apart than this are deliberate, not retakes
REPEAT_AMBIGUOUS_MIN = 65.0   # below REPEAT_SIMILARITY but too close to call: keep and flag
REPEAT_MIN_CONTENT = 2        # a one-word sentence carries too little signal to compare


@dataclass(frozen=True)
class DerivedNote:
    """Something the derivation refused to decide, addressed to the Review queue."""
    kind: str
    asset_id: str
    start: float
    end: float
    reason: str


def _content(sentence: list[SpokenToken]) -> list[str]:
    return [n for t in sentence if not _is_filler(t) and (n := normalize(t.text))]


def _similarity(a: list[str], b: list[str]) -> float:
    return fuzz.ratio(" ".join(a), " ".join(b))


def collapse_repeats(
    sentences: list[list[SpokenToken]],
    aliases: Aliases | None = None,
    repeats: list[list[SpokenToken]] | None = None,
) -> tuple[list[list[SpokenToken]], list[DerivedNote]]:
    """Collapse re-read sentences onto the last read; flag the ones too close to call."""
    keys = [_content(s) for s in sentences]
    dropped: set[int] = set()
    pending: dict[int, tuple[float, DerivedNote]] = {}
    for j, later in enumerate(sentences):
        if len(keys[j]) < REPEAT_MIN_CONTENT:
            continue
        for i in range(j - 1, -1, -1):
            earlier = sentences[i]
            if earlier[0].asset_id != later[0].asset_id:
                break
            if later[0].start - earlier[-1].end > REPEAT_WINDOW_S:
                break
            if i in dropped or len(keys[i]) < REPEAT_MIN_CONTENT:
                continue
            score = _similarity(keys[i], keys[j])
            if score >= REPEAT_SIMILARITY:
                dropped.add(i)
                _alias(aliases, earlier, later[0])
                if repeats is not None:
                    repeats.append(earlier)
            elif score >= REPEAT_AMBIGUOUS_MIN and score > pending.get(i, (0.0,))[0]:
                pending[i] = (score, DerivedNote(
                    kind="ambiguous_repeat",
                    asset_id=earlier[0].asset_id,
                    start=earlier[0].start,
                    end=earlier[-1].end,
                    reason=(f"similar ({score:.1f}) to the read at "
                            f"{later[0].start:.1f}s but below the {REPEAT_SIMILARITY:g} "
                            f"collapse threshold; both reads kept"),
                ))
    notes = [note for i, (_, note) in sorted(pending.items()) if i not in dropped]
    return [s for n, s in enumerate(sentences) if n not in dropped], notes


def _superseding(keys: list[list[str]], later: list[list[str]]) -> list[int] | None:
    """Each sentence's distinct later re-read on collapse-strength evidence, or None."""
    claimed: list[int] = []
    for key in keys:
        if len(key) < REPEAT_MIN_CONTENT:
            return None
        match = next((n for n, other in enumerate(later)
                      if n not in claimed and _similarity(key, other) >= REPEAT_SIMILARITY),
                     None)
        if match is None:
            return None
        claimed.append(match)
    return claimed


def drop_abandoned_takes(
    sentences: list[list[SpokenToken]],
    aliases: Aliases | None = None,
) -> tuple[list[list[SpokenToken]], list[DerivedNote]]:
    """Drop a take whose every sentence is re-read in one later take; one note per take."""
    takes = [(aid, list(group))
             for aid, group in groupby(sentences, key=lambda s: s[0].asset_id)]
    keys = [[_content(s) for s in group] for _, group in takes]
    dropped: set[int] = set()
    notes: list[DerivedNote] = []
    # last take first: similarity is not transitive, so a dropped take may supersede nothing
    for i in range(len(takes) - 1, -1, -1):
        asset_id, group = takes[i]
        later, matches = next(((j, m) for j in range(i + 1, len(takes)) if j not in dropped
                               and (m := _superseding(keys[i], keys[j])) is not None),
                              (None, None))
        if later is None:
            continue
        dropped.add(i)
        for sentence, n in zip(group, matches):
            _alias(aliases, sentence, takes[later][1][n][0])
        notes.append(DerivedNote(
            kind="abandoned_take",
            asset_id=asset_id,
            start=group[0][0].start,
            end=group[-1][-1].end,
            reason=(f"every one of its {len(group)} sentences is re-read in "
                    f"{takes[later][0]}; the take was dropped wholesale"),
        ))
    kept = [s for n, (_, group) in enumerate(takes) if n not in dropped for s in group]
    return kept, notes[::-1]


PARAGRAPH_PAUSE_S = 1.2       # silence at or above which the speaker started a new thought


def _words(sentence: list[SpokenToken]) -> str:
    return " ".join("".join(t.text for t in sentence).split())


def _text(sentence: list[SpokenToken]) -> str:
    text = _words(sentence)
    # normalize_script drops lines opening like markdown structure, so escape them
    return "\\" + text if text and text[0] in MD_LEADERS else text


def _paragraphs(sentences: list[list[SpokenToken]]) -> list[list[str]]:
    paras: list[list[str]] = []
    prev: list[SpokenToken] | None = None
    for s in sentences:
        fresh = (prev is None
                 or prev[0].asset_id != s[0].asset_id
                 or s[0].start - prev[-1].end >= PARAGRAPH_PAUSE_S)
        if fresh:
            paras.append([])
        paras[-1].append(_text(s))
        prev = s
    return paras


def _derive(spoken_by_asset: dict[str, list[SpokenToken]], assets: list[Asset],
            repeats: list[list[SpokenToken]] | None = None,
            ) -> tuple[list[list[SpokenToken]], str, list[DerivedNote], Aliases]:
    sentences: list[list[SpokenToken]] = []
    aliases: Aliases = {}
    for asset in assets:
        spoken = spoken_by_asset.get(asset.id)
        if spoken:
            sentences += clean_sentences(split_sentences(spoken), aliases, repeats)
    sentences, notes = collapse_repeats(sentences, aliases, repeats)
    sentences, take_notes = drop_abandoned_takes(sentences, aliases)
    markdown = "\n\n".join("\n".join(p) for p in _paragraphs(sentences))
    return sentences, (markdown + "\n" if markdown else ""), notes + take_notes, aliases


def derive_script(spoken_by_asset: dict[str, list[SpokenToken]],
                  assets: list[Asset]) -> tuple[str, list[DerivedNote]]:
    """Transcript -> derived script markdown + per-sentence provenance.

    Conservative: an ambiguous repeat is kept and noted, never dropped (D5)."""
    _, markdown, notes, _ = _derive(spoken_by_asset, assets)
    return markdown, notes


_RETOLD = re.compile(r"<!-- graycut:retold((?: \d+)+) -->")
PLACE = {"name": "place", "description": "Submit the kept sentences for each heading and get the verdict.",
         "inputSchema": {"type": "object", "properties": {"sections": {"type": "array", "items": {
             "type": "object", "properties": {"heading": {"type": "integer"},
                                              "keep": {"type": "array", "items": {"type": "integer"}}},
             "required": ["heading", "keep"], "additionalProperties": False}}},
             "required": ["sections"], "additionalProperties": False}}


def retold_ids(markdown: str) -> list[int] | None:
    marker = _RETOLD.fullmatch(markdown.split("\n", 1)[0])
    return [int(n) for n in marker.group(1).split()] if marker else None


def heading_lines(markdown: str) -> list[str]:
    lines, in_code = [], False
    for line in _COMMENT.sub(" ", markdown).splitlines():
        text = line.strip()
        if text.startswith("```"):
            in_code = not in_code
        elif not in_code and text.startswith("#"):
            lines.append(text)
    return lines


def place_errors(sections, n_sentences: int, headings: list[str]) -> list[str]:
    if not isinstance(sections, list):
        return ["sections must be a list"]
    errors, last_heading, last_kept = [], -2, -1
    for n, section in enumerate(sections):
        if (not isinstance(section, dict) or type(section.get("heading")) is not int
                or not isinstance(section.get("keep"), list)
                or any(type(i) is not int for i in section["keep"])):
            return [f"section {n} needs a heading number and a keep list of sentence numbers"]
        heading = section["heading"]
        if not -1 <= heading < len(headings):
            errors.append(f"section {n}: there is no heading {heading}; use -1 to {len(headings) - 1}")
        elif heading <= last_heading:
            errors.append(f"section {n}: heading {heading} must come after heading {last_heading}")
        else:
            last_heading = heading
            if heading >= 0 and section["keep"] and _SKIP_SECTION.match(headings[heading]):
                errors.append(f"section {n}: nothing under {headings[heading]!r} is spoken; keep no sentence there")
        for i in section["keep"]:
            if not 0 <= i < n_sentences:
                errors.append(f"section {n}: there is no sentence {i}; use 0 to {n_sentences - 1}")
            elif i <= last_kept:
                errors.append(f"section {n}: sentence {i} must come after sentence {last_kept}; "
                              "sentence numbers rise through the whole answer")
            else:
                last_kept = i
    if not errors and last_kept < 0:
        errors.append("keep at least one sentence")
    return errors


def retold_markdown(guide_md: str, sentences: list[list[SpokenToken]], sections: list[dict]) -> str:
    kept = {section["heading"]: [sentences[i] for i in section["keep"]] for section in sections}
    marker = f"<!-- graycut:retold {' '.join(str(i) for section in sections for i in section['keep'])} -->"
    blocks = []
    for n, heading in enumerate([marker, *heading_lines(guide_md)], -1):
        body = "\n\n".join("\n".join(p) for p in _paragraphs(kept.get(n, [])))
        blocks.append(f"{heading}\n{body}" if body else heading)
    return "\n\n".join(blocks) + "\n"


def retell_prompt(guide_md: str, sentences: list[list[SpokenToken]]) -> str:
    headings = "\n".join(f"{n}: {line}" for n, line in enumerate(heading_lines(guide_md)))
    said = "\n".join(f"{n} (take {s[0].asset_id}): {_text(s)}" for n, s in enumerate(sentences))
    return (
        "A presenter read each paragraph of the script below and then said it on camera in their own words, "
        "often more than once. Below the script are the numbered sentences they really said, in the order "
        "they said them. Sort those sentences under the script's headings.\n\n"
        "- Put each sentence you keep under the heading whose part of the script it tells. Heading -1 holds "
        "what belongs before the first heading.\n"
        "- When the same idea is told more than once, keep only its last complete telling and leave out the "
        "earlier ones, even when the words differ.\n"
        "- Leave out talk that is not meant for the video, such as notes to self or remarks to someone off "
        "camera.\n"
        "- Keep a sentence that is on topic even when the script does not have it. When you are unsure, keep "
        "it.\n"
        "- Heading numbers and sentence numbers both rise through your answer. A sentence said out of script "
        "order stays under the heading that keeps the numbers rising.\n"
        "- Keep nothing under a Sources, References, Links, Further reading or Credits heading.\n\n"
        'Call place once, with only the headings that keep a sentence: {"sections": [{"heading": 1, "keep": '
        "[5, 6, 9]}]}. Its reply is the verdict. Fix every error and call place again until it is valid.\n\n"
        f"<script>\n{guide_md}\n</script>\n\n<headings>\n{headings}\n</headings>\n\n"
        f"<sentences>\n{said}\n</sentences>")


def _reads_as(markdown: str, sentences: list[list[SpokenToken]]) -> bool:
    lines = [line for line in markdown.splitlines()[1:] if line and not line.startswith("#")]
    return lines == [_text(s) for s in sentences]


def _middles(sentence: list[SpokenToken]) -> list[float]:
    return [round(middle(t), 3) for t in sentence if not _is_filler(t)]


def left_out_notes(markdown: str, spoken_by_asset: dict[str, list[SpokenToken]],
                   assets: list[Asset]) -> list[dict] | None:
    repeats: list[list[SpokenToken]] = []
    sentences, _, notes, _ = _derive(spoken_by_asset, assets, repeats)
    kept = retold_ids(markdown) or []
    if not _reads_as(markdown, [sentences[i] for i in kept if i < len(sentences)]):
        return None
    order = [a.id for a in assets]
    told = [*((s, [n]) for n, s in enumerate(sentences)), *((s, []) for s in repeats)]
    told.sort(key=lambda t: (order.index(t[0][0].asset_id), t[0][0].start))
    left_out: list[dict] = []
    last: dict | None = None
    for said, ids in told:
        asset_id, start, end = said[0].asset_id, said[0].start, said[-1].end
        words = _middles(said)
        if ids and ids[0] in kept:
            last = None
        elif (last and last["asset_id"] == asset_id and bool(last["ids"]) == bool(ids)
                and start - last["end"] < PARAGRAPH_PAUSE_S):
            last.update(end=end, reason=f"{last['reason']} {_words(said)}", ids=last["ids"] + ids,
                        words=[*last["words"], words])
        else:
            last = {**asdict(DerivedNote("left_out", asset_id, start, end, _words(said))),
                    "ids": ids, "words": [words]}
            left_out.append(last)
    left_out += [{**asdict(n), "reason": "a later take says every sentence again, so this take is not in the retold script"}
                 for n in notes if n.kind == "abandoned_take"]
    shas = {a.id: a.sha256 for a in assets}
    return [{**n, "sha": shas[n["asset_id"]]} for n in left_out]


EXTRA_LINE_MIN_WORDS = 3
_RETAKE_TALK = re.compile(r"\b(?:let me(?: \S+){0,5}? )?(?:again|start over|one more time)\b")


def extra_line_notes(spoken_by_asset: dict[str, list[SpokenToken]], assets: list[Asset],
                     spans: Iterable[Sentence], tokens: list[ScriptToken],
                     attempts: list[Attempt], cut: list[EditSegment]) -> list[dict]:
    scripted = [{w for t in tokens[s.lo:s.hi] for form in t.match_forms for w in form} for s in spans]
    if not scripted:
        return []
    read = {(a.asset_id, i) for a in attempts for i in range(a.spoken_lo, a.spoken_hi)}
    clips = {a.id: [(s.source_in_s, s.source_out_s) for s in cut if s.asset_id == a.id] for a in assets}
    shas = {a.id: a.sha256 for a in assets}
    plays = lambda t: any(lo <= middle(t) < hi for lo, hi in clips[t.asset_id])
    notes: list[dict] = []
    for sentence in (s for a in assets for s in clean_sentences(split_sentences(spoken_by_asset.get(a.id, [])))):
        for played, group in groupby(sentence, key=plays):
            said = list(group)
            unread = " ".join(_content([t for t in said if (t.asset_id, t.idx) not in read]))
            new = set(_RETAKE_TALK.sub("", unread).split())
            if played or min(len(new - line) for line in scripted) < EXTRA_LINE_MIN_WORDS:
                continue
            asset_id, start, end, lo, hi = said[0].asset_id, said[0].start, said[-1].end, said[0].idx, said[-1].idx + 1
            last = notes[-1] if notes else None
            if (last and last["asset_id"] == asset_id and start - last["end"] < PARAGRAPH_PAUSE_S
                    and all(_is_filler(t) for t in spoken_by_asset[asset_id][last["hi"]:lo])):
                last.update(end=end, hi=hi, reason=f"{last['reason']} {_words(said)}",
                            words=[*last["words"], _middles(said)])
            else:
                notes.append({**asdict(DerivedNote("extra_line", asset_id, start, end, _words(said))),
                              "words": [_middles(said)], "lo": lo, "hi": hi, "sha": shas[asset_id]})
    texts = [[normalize(w) for w in n["reason"].split()] for n in notes]

    def order(i: int) -> tuple[float, int]:
        note = notes[i]
        gaps = (max(lo - note["end"], note["start"] - hi, 0) for lo, hi in clips[note["asset_id"]])
        return min(gaps, default=float("inf")), -i

    kept: list[int] = []
    for i in sorted(range(len(notes)), key=order):
        if all(_similarity(texts[i], texts[k]) < REPEAT_SIMILARITY
               or len(set(texts[i]) - set(texts[k])) >= EXTRA_LINE_MIN_WORDS for k in kept):
            kept.append(i)
    return [notes[i] for i in sorted(kept)]


def anchor_spans(markdown: str, tokens: list[ScriptToken],
                 spoken_by_asset: dict[str, list[SpokenToken]],
                 assets: list[Asset]) -> dict[int, list[Read]]:
    """span_id -> spoken ranges that read it; empty once the script was hand-edited."""
    sentences, derived, _, aliases = _derive(spoken_by_asset, assets)
    kept = retold_ids(markdown)
    if kept is None:
        untouched = derived == markdown
    else:
        sentences = [sentences[i] for i in kept if i < len(sentences)]
        untouched = _reads_as(markdown, sentences)
    if not untouched:
        return {}
    flat = [(n, t) for n, s in enumerate(sentences) for t in s]
    earlier = [[r for t in s for r in aliases.get((t.asset_id, t.idx), [])] for s in sentences]
    matcher = SequenceMatcher(None, [t.canonical for t in tokens],
                              [normalize(t.text) for _, t in flat], autojunk=False)
    own: dict[int, Read] = {}
    source: dict[int, set[int]] = {}
    for i, j, n in matcher.get_matching_blocks():
        for scr, (sn, said) in zip(tokens[i:i + n], flat[j:j + n]):
            aid, lo, hi = own.get(scr.sent_idx, (said.asset_id, said.idx, said.idx + 1))
            if aid == said.asset_id:
                own[scr.sent_idx] = (aid, min(lo, said.idx), max(hi, said.idx + 1))
                source.setdefault(scr.sent_idx, set()).add(sn)
    return {sid: [read, *(r for sn in sorted(source[sid]) for r in earlier[sn])]
            for sid, read in own.items()}


_TUNING = ("FALSE_START_MIN_TOKENS", "FALSE_START_MAX_TOKENS", "FALSE_START_MAX_LEAD",
           "REPEAT_SIMILARITY", "REPEAT_WINDOW_S", "REPEAT_AMBIGUOUS_MIN",
           "REPEAT_MIN_CONTENT", "PARAGRAPH_PAUSE_S", "RESTART_PAUSE_S", "OPENER_MAX_TOKENS")


def tuning_hash() -> str:
    """Live values, not import-time: settings.apply() rebinds these before prepare runs."""
    payload = json.dumps({k: globals()[k] for k in _TUNING}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]
