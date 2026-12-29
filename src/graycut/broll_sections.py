from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field, replace
from difflib import SequenceMatcher
from itertools import groupby

from .broll_media import MediaEntry
from .models import EditSegment, Sentence, normalize
from .numerals import _ONES, _TENS, take_number
from .reconciler import FILLERS
from .script_norm import _COMMENT, _SKIP_SECTION, _TOKEN, _split_sentences, spoken_line
from .timeutil import snap


@dataclass
class ScriptSection:
    id: str
    title: str
    heading_index: int
    span_ids: list[int]
    span_texts: dict[int, str] = field(default_factory=dict)


@dataclass
class SectionSlot:
    section_id: str
    start_frame: int
    end_frame: int
    text: str


def parse_sections(md: str, spans: list[Sentence]) -> list[ScriptSection]:
    sections: list[ScriptSection] = []
    current: ScriptSection | None = None
    hierarchy: list[tuple[int, int]] = []
    paragraph: list[str] = []
    heading_index = -1
    span_index = 0
    in_code = in_skip = False

    def flush():
        nonlocal span_index
        for sentence in _split_sentences(" ".join(paragraph)):
            if not _TOKEN.search(sentence):
                continue
            if span_index < len(spans) and current is not None:
                span = spans[span_index]
                current.span_ids.append(span.span_id)
                current.span_texts[span.span_id] = span.text
            span_index += 1
        paragraph.clear()

    for line in _COMMENT.sub(" ", md).splitlines():
        text = line.strip()
        if text.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if text.startswith("#"):
            flush()
            heading_index += 1
            level = len(text) - len(text.lstrip("#"))
            while hierarchy and hierarchy[-1][0] >= level:
                hierarchy.pop()
            hierarchy.append((level, heading_index))
            in_skip = bool(_SKIP_SECTION.match(text))
            current = None
            if not in_skip:
                identity = "section:" + "/".join(str(index) for _, index in hierarchy)
                current = ScriptSection(identity, text[level:].strip(), heading_index, [])
                sections.append(current)
            continue
        spoken = spoken_line(text, in_skip)
        if spoken is None:
            flush()
            continue
        paragraph.append(spoken)
    flush()
    return [section for section in sections if section.span_ids]


def sections_text(sections: list[ScriptSection]) -> str:
    return '\n\n'.join(f'# {s.title}\n' + ' '.join(s.span_texts.values()) for s in sections)


def _speech_keys(raw):
    keys = []
    for index, token in enumerate(raw):
        money = re.sub(r"^(\$[\d,]*\d\.\d)[./'’]*$", r"\g<1>0", token)
        number = token.lstrip('$')[:1].isdigit() and take_number([money], 0)
        keys += [(normalize(word), index) for word in (number[3][0].split() if number else [token])]
    out = []
    for i, (key, index) in enumerate(keys):
        after = keys[i + 1][0] if i + 1 < len(keys) else ''
        before = out[-1][0] if out else ''
        if key == 'a' and after in ('hundred', 'thousand'):
            key = 'one'
        elif (raw[index] == 'and' and before in ('hundred', 'thousand') and not raw[out[-1][1]].endswith('.')
              and (after in _ONES or after in _TENS)):
            continue
        if key not in FILLERS:
            out.append((key, index))
    return out


LOOSE_MIN_WORDS = 6
_NUMBER_WORDS = {*_ONES, *_TENS, 'hundred', 'thousand', 'point', 'dollar', 'dollars', 'cent', 'cents', 'percent', 'minus'}


def _one_word_apart(window, phrase):
    short, long = sorted((window, phrase), key=len)
    if len(long) - len(short) != 1:
        return False
    at = 0
    while at < len(short) and short[at] == long[at]:
        at += 1
    return (0 < at < len(short) and short[at:] == long[at + 1:]
            and long[at] not in _NUMBER_WORDS and not long[at].isdigit())


def _raw_tokens(text):
    text = re.sub(r"(?<![\w$])[-−](?=\$?\d)", ' minus ', text.replace('%', ' percent'))
    return [match.group() for match in _TOKEN.finditer(text)]


def _keyed(texts):
    raw = [(token, n) for n, text in enumerate(texts) for token in _raw_tokens(text)]
    return [(key, raw[at][1]) for key, at in _speech_keys([token for token, _ in raw])]


def _sentence_words(said, sentence):
    parts = []
    for part in re.sub(r"\*\*|__", "", sentence).split():
        if parts and not _raw_tokens(part):
            parts[-1] += ' ' + part
        else:
            parts.append(part)
    written, spoken = _keyed(parts), _keyed([word['text'] for word in said])
    blocks = SequenceMatcher(None, [key for key, _ in written], [key for key, _ in spoken], autojunk=False).get_matching_blocks()
    if sum(block.size for block in blocks) < max(len(written), len(spoken)) - (len(written) >= LOOSE_MIN_WORDS):
        return said
    owners = [set() for _ in parts]
    for block in blocks:
        for offset in range(block.size):
            owners[written[block.a + offset][1]].add(spoken[block.b + offset][1])
    out, at, n = [], said[0]['start_ms'], 0
    for owned, group in groupby(owners, key=frozenset):
        size = len(list(group))
        lo = max(at, min((said[i]['start_ms'] for i in owned), default=at))
        hi = max(lo, max((said[i]['end_ms'] for i in owned), default=lo))
        word = said[min(owned, default=0)]
        out += [{**word, 'text': parts[n + k], 'start_ms': lo + (hi - lo) * k // size,
                 'end_ms': lo + (hi - lo) * (k + 1) // size} for k in range(size)]
        at, n = hi, n + size
    return out


def script_words(words, sections):
    texts = {span_id: text for section in sections for span_id, text in section.span_texts.items()}
    out, i = [], 0
    while i < len(words):
        span_id, last = words[i]['span_id'], i
        for k in range(i + 1, len(words) if span_id is not None else i + 1):
            if words[k]['span_id'] not in (span_id, None):
                break
            if words[k]['span_id'] == span_id:
                last = k
        out += [words[i]] if span_id is None else _sentence_words(words[i:last + 1], texts[span_id])
        i = last + 1
    return out


def associate_source_words(sections, by_asset):
    phrases = {}
    for section in sections:
        for span_id, text in section.span_texts.items():
            phrase = tuple(key for key, _ in _speech_keys(_raw_tokens(text)))
            if phrase:
                phrases.setdefault(phrase, set()).add(span_id)
    associated = {}
    for aid, words in by_asset.items():
        tokens = _keyed([word.text for word in words])
        claims = [set() for _ in words]
        starts = {}
        for offset, (token, _) in enumerate(tokens):
            starts.setdefault(token, []).append(offset)
        exact, loose = [], []
        for phrase, spans in phrases.items():
            sizes = (len(phrase), len(phrase) - 1, len(phrase) + 1) if len(phrase) >= LOOSE_MIN_WORDS else (len(phrase),)
            for offset in starts.get(phrase[0], ()):
                for size in sizes:
                    window = tuple(token for token, _ in tokens[offset:offset + size])
                    if window != phrase and (len(window) != size or size == len(phrase)
                                             or not _one_word_apart(window, phrase)):
                        continue
                    indices = {index for _, index in tokens[offset:offset + size]}
                    if (offset > 0 and tokens[offset - 1][1] in indices
                            or offset + size < len(tokens) and tokens[offset + size][1] in indices):
                        continue
                    (exact if window == phrase else loose).append((indices, spans))
                    break
        for indices, spans in exact:
            for index in indices:
                claims[index].update(spans)
        for indices, spans in [(indices, spans) for indices, spans in loose
                               if all(claims[index] <= spans for index in indices)
                               and not any(other != spans and indices & taken for taken, other in loose)]:
            for index in indices:
                claims[index].update(spans)
        associated[aid] = [replace(word, span_id=next(iter(claims[index])) if len(claims[index]) == 1 else None)
                           for index, word in enumerate(words)]
    return associated


def _word_groups(owners, words):
    groups = []
    for word in words:
        section = owners.get(word['span_id'])
        if not groups or groups[-1][0] != section:
            groups.append((section, []))
        groups[-1][1].append(word)
    return groups


def section_slots(sections: list[ScriptSection], segments: list[EditSegment],
                  timebase: int, words: list[dict] | None = None) -> list[SectionSlot]:
    owners = {span_id: section for section in sections for span_id in section.span_ids}
    fallback = {i: section.span_texts.get(i, '') for i, section in owners.items()} if words is None else {}
    return [SectionSlot(section.id, lo, hi, text)
            for section, lo, hi, text in _narration_slots(owners, segments, timebase, words, fallback)]


def sentence_ranges(segments, timebase, words):
    owners = {w['span_id']: w['span_id'] for w in words if w['span_id'] is not None}
    ranges = {}
    for span_id, lo, hi, _ in _narration_slots(owners, segments, timebase, words, {}):
        ranges.setdefault(span_id, []).append((lo, hi))
    return ranges


def _narration_slots(owners, segments, timebase, words, fallback):
    by_segment = {}
    for word in words or []:
        by_segment.setdefault(word['seg_id'], []).append(word)
    start_frame = 0
    for segment in segments:
        source_in, source_out = snap(segment.source_in_s, segment.source_out_s, timebase)
        start_frame = getattr(segment, "timeline_start_frame", start_frame)
        end_frame = start_frame + getattr(segment, 'timeline_duration_frames', source_out-source_in)
        owner = owners.get(segment.span_id) if segment.kind == "speech" else None
        retained = by_segment.get(segment.seg_id, [])
        if retained and segment.kind in {'speech', 'source'}:
            groups = _word_groups(owners, retained)
            for index, (owner, group) in enumerate(groups):
                lo = start_frame if index == 0 else round(group[0]['start_ms'] * timebase / 1000)
                hi = (end_frame if index + 1 == len(groups)
                      else round(group[-1]['end_ms'] * timebase / 1000) if segment.kind == 'source'
                      else round(groups[index + 1][1][0]['start_ms'] * timebase / 1000))
                lo, hi = max(start_frame, lo), min(end_frame, hi)
                if owner is not None and lo < hi:
                    yield owner, lo, hi, ' '.join(w['text'] for w in group)
        elif owner is not None and start_frame < end_frame:
            yield owner, start_frame, end_frame, fallback.get(segment.span_id, '')
        start_frame = end_frame


def section_runs(slots: list[SectionSlot], segments: list[EditSegment], timebase: int) -> list[range]:
    runs: list[tuple[str, range]] = []
    start_frame = 0
    for index, segment in enumerate(segments):
        source_in, source_out = snap(segment.source_in_s, segment.source_out_s, timebase)
        start_frame = getattr(segment, "timeline_start_frame", start_frame)
        end_frame = start_frame + getattr(segment, 'timeline_duration_frames', source_out-source_in)
        overlaps = {}
        if segment.kind != "external":
            for slot in slots:
                overlap = min(end_frame, slot.end_frame) - max(start_frame, slot.start_frame)
                if overlap > 0:
                    overlaps[slot.section_id] = overlaps.get(slot.section_id, 0) + overlap
        owner = max(overlaps, key=overlaps.get) if overlaps else None
        if owner is not None and runs and runs[-1][0] == owner and runs[-1][1].stop == index:
            runs[-1] = (owner, range(runs[-1][1].start, index + 1))
        elif owner is not None:
            runs.append((owner, range(index, index + 1)))
        start_frame = end_frame
    return [run for _, run in runs]


def hook_anchor(sections: list[ScriptSection], segments: list[EditSegment]) -> str | None:
    if not sections:
        return None
    hook_spans = set(sections[0].span_ids)
    return next((segment.seg_id for segment in reversed(segments)
                 if segment.kind == "speech" and segment.span_id in hook_spans), None)


def intro_operation(entry: MediaEntry, sections: list[ScriptSection], segments: list[EditSegment], op_id: int,
                    words: list[dict] | None = None, timebase: int = 30) -> dict | None:
    anchor = hook_anchor(sections, segments)
    split = None
    if words:
        slots = [slot for slot in section_slots(sections, segments, timebase, words)
                 if sections and slot.section_id == sections[0].id]
        anchor = None
        if slots:
            boundary = slots[-1].end_frame
            start = 0
            for clip in segments:
                source_in, source_out = snap(clip.source_in_s, clip.source_out_s, timebase)
                start = getattr(clip, 'timeline_start_frame', start)
                end = start + getattr(clip, 'timeline_duration_frames', source_out - source_in)
                if start < boundary <= end:
                    anchor = clip.seg_id
                    at_frame = source_in + round((boundary - start) * clip.timeline_speed)
                    if boundary < end and source_in < at_frame < source_out:
                        owners = {span_id: section for section in sections for span_id in section.span_ids}
                        groups = _word_groups(owners, [w for w in words if w['seg_id'] == clip.seg_id])
                        next_word = next((group[0] for section, group in groups
                                          if section != sections[0]
                                          and round(group[0]['start_ms'] * timebase / 1000) == boundary), None)
                        split = {'source_at_s': at_frame / timebase,
                                 'right_seg_id': f'{clip.seg_id}:intro:{op_id}',
                                 'right_span_id': next_word['span_id'] if next_word else None}
                    break
                start = end
    if entry.role != 'intro' or anchor is None:
        return None
    segment = EditSegment(entry.asset.id, None, 0, entry.asset.duration_s, 0, 0, 1,
                          seg_id=f'intro:{op_id}', kind='external', boundary_source='external')
    op = {'kind': 'intro_place', 'id': op_id, 'media_id': entry.id,
          'intro_segment': asdict(segment), 'after_seg_id': anchor}
    if split is not None:
        op['intro_split'] = split
    return op


def whole_sequence_section(section_id: str, title: str, segments: list[EditSegment], timebase: int,
                           words: list[dict]) -> tuple[list[ScriptSection], list[SectionSlot]]:
    ends, start_frame = [], 0
    for segment in segments:
        source_in, source_out = snap(segment.source_in_s, segment.source_out_s, timebase)
        start_frame = getattr(segment, "timeline_start_frame", start_frame)
        end_frame = start_frame + getattr(segment, 'timeline_duration_frames', source_out - source_in)
        if segment.kind in {'speech', 'source'}:
            ends.append(end_frame)
        start_frame = end_frame
    if not ends:
        return [], []
    span_ids = list(dict.fromkeys(w['span_id'] for w in words if w['span_id'] is not None))
    return ([ScriptSection(section_id, title, 0, span_ids)],
            [SectionSlot(section_id, 0, max(ends), ' '.join(w['text'] for w in words))])
