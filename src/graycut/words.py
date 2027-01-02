from __future__ import annotations

import math
from bisect import bisect_left
from dataclasses import dataclass

from .models import Attempt, EditSegment, ScriptToken, Sentence, SpokenToken, middle, normalize, voice
from .numerals import take_number
from .timeutil import snap


class WordStreamError(ValueError):
    pass


@dataclass(frozen=True)
class CorrectedWord:
    idx: int
    asset_id: str
    span_id: int | None
    start: float
    end: float
    text: str
    char_lo: int
    char_hi: int
    anchor_midpoints: tuple[float, ...] = ()
    sentence_key: str | None = None
    source_lo: int | None = None
    source_hi: int | None = None
    precise: bool = True
    original_words: tuple[CorrectedWord, ...] = ()
    display_idx: int | None = None
    hyphen_next: bool = False
    voiced: tuple[float, float] | None = None


def joint_voice(first, last) -> tuple[float, float] | None:
    return first.voiced and (first.voiced[0], voice(last)[1])


def source_words(spoken_by_asset, corrections=()):
    from .autoscript import split_sentences

    by_asset = {}
    for aid, spoken in spoken_by_asset.items():
        keys = {word.idx: f"{aid}:{sentence[0].idx}" for sentence in split_sentences(spoken)
                for word in sentence}
        changes = sorted((c for c in corrections if c["asset_id"] == aid), key=lambda c: c["word_lo"])
        previous = 0
        for change in changes:
            lo, hi = change["word_lo"], change["word_hi"]
            if type(lo) is not int or type(hi) is not int or not previous <= lo < hi <= len(spoken):
                raise WordStreamError("Corrections require non-overlapping contiguous source-word ranges")
            if not isinstance(change["text"], str) or not change["text"].strip():
                raise WordStreamError("A text correction cannot delete source speech")
            previous = hi
        changes = {c["word_lo"]: c for c in changes}
        words, index = [], 0
        while index < len(spoken):
            word = spoken[index]
            change = changes.get(index)
            end = change["word_hi"] if change else index + 1
            words.append(CorrectedWord(index, aid, None, word.start, spoken[end - 1].end,
                                       change["text"] if change else word.text, -1, -1,
                                       sentence_key=keys[index], source_lo=index, source_hi=end,
                                       precise=change is None,
                                       voiced=joint_voice(word, spoken[end - 1]),
                                       original_words=tuple(
                                           CorrectedWord(w.idx, aid, None, w.start, w.end, w.text,
                                                         -1, -1, sentence_key=keys[w.idx],
                                                         source_lo=w.idx, source_hi=w.idx + 1,
                                                         voiced=w.voiced)
                                           for w in spoken[index:end]) if change else ()))
            index = end
        by_asset[aid] = words
    return by_asset


def _text_of(tok: ScriptToken, span: Sentence) -> str:
    if 0 <= tok.char_lo < tok.char_hi <= len(span.text):
        return span.text[tok.char_lo:tok.char_hi]
    return tok.display


def _word(tok: ScriptToken, span: Sentence, asset_id: str,
          start: float, end: float, anchor_midpoints: tuple[float, ...] = (),
          voiced: tuple[float, float] | None = None) -> CorrectedWord:
    joint = span.text[tok.char_hi:tok.char_hi + 2]
    return CorrectedWord(idx=tok.idx, asset_id=asset_id, span_id=span.span_id,
                         start=start, end=end, text=_text_of(tok, span),
                         char_lo=tok.char_lo, char_hi=tok.char_hi,
                         anchor_midpoints=anchor_midpoints, voiced=voiced,
                         hyphen_next=joint[:1] == "-" and joint[1:].isascii() and joint[1:].isalnum())


def _interpolate(words: dict[int, CorrectedWord], tokens: list[ScriptToken],
                 span: Sentence, asset_id: str) -> list[CorrectedWord]:
    anchors = sorted(words)
    out: list[CorrectedWord] = []
    for prev_idx, next_idx in zip(anchors, anchors[1:]):
        missing = [i for i in range(prev_idx + 1, next_idx) if span.lo <= i < span.hi]
        if not missing or words[next_idx].start <= words[prev_idx].end:
            continue
        anchor_midpoints = tuple(middle(words[i]) for i in (prev_idx, next_idx))
        out += _spread([tokens[i] for i in missing], words[prev_idx].end, words[next_idx].start,
                       span, asset_id, anchor_midpoints, joint_voice(words[prev_idx], words[next_idx]))
    return out


def _spread(toks: list[ScriptToken], start: float, end: float, span: Sentence, asset_id: str,
            anchor_midpoints: tuple[float, ...] = (),
            voiced: tuple[float, float] | None = None) -> list[CorrectedWord]:
    def part(i: int, lo: float, hi: float) -> tuple[float, float]:
        step = (hi - lo) / len(toks)
        return lo + i * step, lo + (i + 1) * step
    return [_word(tok, span, asset_id, *part(i, start, end), anchor_midpoints, voiced and part(i, *voiced))
            for i, tok in enumerate(toks)]


def _fill_edge(side: int, mine: dict[int, CorrectedWord], at: dict[int, tuple[int, int]],
               tokens: list[ScriptToken], span: Sentence, spoken: list[SpokenToken],
               claimed: set[int], asset_id: str) -> list[CorrectedWord]:
    anchor = max(mine) if side > 0 else min(mine)
    missing = list(range(anchor + 1, span.hi) if side > 0 else range(anchor - 1, span.lo - 1, -1))
    if not missing:
        return []
    sp, n = at[anchor]
    word = mine[anchor]
    heard = " ".join(w.text.strip() for w in spoken[sp:sp + n])
    number = take_number([heard], 0)
    forms = {normalize(heard), *(normalize(v) for v in (number[3] if number else []))}
    inside = [anchor]
    for k in range(len(missing), 0, -1):
        idxs = sorted([anchor, *missing[:k]])
        if normalize("".join(tokens[i].display for i in idxs)) in forms:
            inside = idxs
            break
    mine.update(zip(inside, _spread([tokens[i] for i in inside], word.start, word.end, span, asset_id,
                                    voiced=word.voiced)))
    rest = sorted(missing[len(inside) - 1:])
    run, j = [], sp + n if side > 0 else sp - 1
    while (rest and len(run) < len(rest) and 0 <= j < len(spoken) and j not in claimed
           and not spoken[j - 1 if side > 0 else j].text.rstrip().endswith((".", "!", "?"))):
        run.append(j)
        j += side
    if not run:
        return []
    start, end = (word.end, spoken[run[-1]].end) if side > 0 else (spoken[run[-1]].start, word.start)
    if end <= start:
        return []
    claimed.update(run)
    voiced = spoken[run[-1]].voiced if side < 0 else None
    return _spread([tokens[i] for i in rest], start, end, span, asset_id, (middle(word),),
                   (voiced[0], end) if voiced and voiced[0] < end else None)


def corrected_by_asset(attempts: list[Attempt], tokens: list[ScriptToken],
                       span_by_id: dict[int, Sentence],
                       spoken_by_asset: dict[str, list[SpokenToken]],
                       ) -> dict[str, list[CorrectedWord]]:
    order = sorted(attempts, key=lambda a: (not a.selected, -a.coverage, a.asset_id, a.spoken_lo))
    owner: dict[str, set[int]] = {}
    by_asset: dict[str, list[CorrectedWord]] = {aid: [] for aid in spoken_by_asset}
    reads = []
    for a in order:
        span = span_by_id.get(a.span_id)
        spoken = spoken_by_asset.get(a.asset_id)
        if span is None or not spoken:
            continue
        claimed = owner.setdefault(a.asset_id, set())
        mine: dict[int, CorrectedWord] = {}
        at: dict[int, tuple[int, int]] = {}
        for scr_idx, sp_idx, n in a.matched_pairs:
            if not (0 <= scr_idx < len(tokens) and 0 <= sp_idx and sp_idx + n <= len(spoken)):
                continue
            if any(k in claimed for k in range(sp_idx, sp_idx + n)):
                continue
            w = _word(tokens[scr_idx], span, a.asset_id,
                      spoken[sp_idx].start, spoken[sp_idx + n - 1].end,
                      voiced=joint_voice(spoken[sp_idx], spoken[sp_idx + n - 1]))
            claimed.update(range(sp_idx, sp_idx + n))
            mine[scr_idx] = w
            at[scr_idx] = (sp_idx, n)
        if mine:
            reads.append((a, mine, at))
    for a, mine, at in reads:
        span, spoken = span_by_id[a.span_id], spoken_by_asset[a.asset_id]
        edges = [w for side in (1, -1) for w in _fill_edge(
            side, mine, at, tokens, span, spoken, owner[a.asset_id], a.asset_id)]
        by_asset[a.asset_id] += edges + list(mine.values()) + _interpolate(mine, tokens, span, a.asset_id)
    return {aid: sorted(words, key=lambda w: (w.start, w.idx))
            for aid, words in by_asset.items()}


def _where(seg: EditSegment, w) -> str:
    return f"word {w.idx} {w.text!r} of asset {seg.asset_id} in clip {seg.seg_id}"


def _ms(seconds: float) -> int:
    return round(seconds * 1000)


def _record(seg: EditSegment, w, text: str, start_ms: int, end_ms: int) -> dict:
    record = {"start_ms": start_ms, "end_ms": end_ms, "text": text,
            "seg_id": seg.seg_id, "span_id": getattr(w, "span_id", seg.span_id),
            "script_idx": w.idx,
            "char_lo": getattr(w, "char_lo", -1), "char_hi": getattr(w, "char_hi", -1)}
    if getattr(w, "sentence_key", None) is not None:
        record.update(sentence_key=w.sentence_key, source_lo=w.source_lo, source_hi=w.source_hi,
                      asset_id=seg.asset_id, precise=w.precise)
    if getattr(w, "original_words", ()):
        record["correction_hi"] = w.original_words[-1].idx + 1
        record["precise"] = False
    if getattr(w, "display_idx", None) is not None:
        record.update(script_idx=w.display_idx, anchor_idx=w.idx, precise=w.precise)
    if getattr(w, "hyphen_next", False):
        record["hyphen_next"] = True
    return record


class _WordIndex:
    def __init__(self, stream):
        self.stream = stream
        self.entries = []
        self.invalid = set()

        def add(word, position):
            if not (math.isfinite(word.start) and math.isfinite(word.end)):
                self.invalid.add(position)
            else:
                self.entries.append((middle(word), position))
            for original in getattr(word, "original_words", ()):
                add(original, position)

        for position, word in enumerate(stream):
            add(word, position)
        self.entries.sort()

    def between(self, start, end):
        lo = bisect_left(self.entries, (start, -1))
        hi = bisect_left(self.entries, (end, -1))
        positions = self.invalid | {position for _, position in self.entries[lo:hi]}
        return [self.stream[position] for position in sorted(positions)]


def _words_for_clip(seg: EditSegment, stream, in_f: int, out_f: int, cum_f: int,
                    timebase: int, origins=None) -> list[dict]:
    clip_in_s, clip_out_s = in_f / timebase, out_f / timebase
    speed = getattr(seg, 'timeline_speed', 1.0)
    duration = getattr(seg, 'timeline_duration_frames', out_f-in_f)
    lo_ms, hi_ms = _ms(cum_f / timebase), _ms((cum_f + duration) / timebase)
    out: list[dict] = []
    for w in stream:
        if getattr(w, "original_words", ()) and not all(
                clip_in_s <= middle(original) < clip_out_s for original in w.original_words):
            out.extend(_words_for_clip(seg, w.original_words, in_f, out_f, cum_f, timebase, origins))
            continue
        if not (math.isfinite(w.start) and math.isfinite(w.end)):
            raise WordStreamError(f"non-finite timing on {_where(seg, w)}: {w.start} -> {w.end}")
        if not (clip_in_s <= middle(w) < clip_out_s):
            continue
        if any(not clip_in_s <= anchor < clip_out_s
               for anchor in getattr(w, "anchor_midpoints", ())):
            continue
        if w.end <= w.start:
            raise WordStreamError(f"reversed timing on {_where(seg, w)}: {w.start} -> {w.end}")
        text = " ".join(w.text.split())
        if not text:
            continue
        start_ms = _ms(cum_f/timebase + (min(max(w.start, clip_in_s), clip_out_s)-clip_in_s)/speed)
        end_ms = _ms(cum_f/timebase + (min(max(voice(w)[1], clip_in_s), clip_out_s)-clip_in_s)/speed)
        end_ms = max(end_ms, start_ms + 1)
        if end_ms > hi_ms:
            start_ms, end_ms = min(start_ms, hi_ms - 1), hi_ms
        if not (lo_ms <= start_ms < end_ms <= hi_ms):
            raise WordStreamError(
                f"{_where(seg, w)} cannot be represented as a cue inside its clip: "
                f"{start_ms}..{end_ms} ms outside {lo_ms}..{hi_ms} ms")
        record = _record(seg, w, text, start_ms, end_ms)
        out.append(record)
        if origins is not None:
            origins[id(record)] = w
    out.sort(key=lambda w: w["start_ms"])
    if len(out) > hi_ms - lo_ms:
        raise WordStreamError(f"too many words for millisecond cues in clip {seg.seg_id}")
    earliest = lo_ms
    for i, w in enumerate(out):
        w["start_ms"] = max(earliest, min(w["start_ms"], hi_ms - len(out) + i))
        w["end_ms"] = max(w["end_ms"], w["start_ms"] + 1)
        earliest = w["start_ms"] + 1
    for prev, cur in zip(out, out[1:]):
        if prev["end_ms"] > cur["start_ms"]:
            cur["end_ms"] = max(cur["end_ms"], prev["end_ms"])
            prev["end_ms"] = cur["start_ms"]
    return out


def output_words(segments: list[EditSegment], by_asset: dict[str, list],
                 timebase: int, *, origins=None) -> list[dict]:
    out: list[dict] = []
    cum_f = 0
    indexed = {}
    for seg in segments:
        in_f, out_f = snap(seg.source_in_s, seg.source_out_s, timebase)
        if hasattr(seg, 'timeline_duration_frames'):
            in_f, out_f = seg.source_in_s*timebase, seg.source_out_s*timebase
        cum_f = getattr(seg, "timeline_start_frame", cum_f)
        if seg.kind != "external":
            stream = by_asset.get(seg.asset_id)
            if stream is None:
                raise WordStreamError(f"no word stream for retained speech on asset "
                                      f"{seg.asset_id} in clip {seg.seg_id}")
            if seg.asset_id not in indexed:
                indexed[seg.asset_id] = _WordIndex(stream)
            selected = indexed[seg.asset_id].between(in_f / timebase, out_f / timebase)
            out += _words_for_clip(seg, selected, in_f, out_f, cum_f, timebase, origins)
        cum_f += getattr(seg, 'timeline_duration_frames', out_f-in_f)
    return sorted(out, key=lambda word: (word["start_ms"], word["end_ms"]))
