from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import groupby

from .export_xmeml import TIMEBASE
from .models import EditSegment
from .store import atomic_write
from .timeutil import snap
from .words import WordStreamError, output_words

PAUSE_BREAK_MS = 250
BREAK_AFTER = tuple(",;:.!?…—–")
WEAK_ENDINGS = frozenset("a an the to of in on at for with by from and or but as that my your its their our is was "
                         "this these those i i'm i've i'd i'll it's we they he she".split())


@dataclass(frozen=True)
class SubtitleStyle:
    max_chars: int = 42
    lines: int = 1
    min_ms: int = 1000
    gap_frames: int = 0


def _stamp(ms: int) -> str:
    s, ms = divmod(ms, 1000)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def word_cues(segments: list[EditSegment],
              by_asset: dict[str, list]) -> list[tuple[int, int, str]]:
    return [(w["start_ms"], w["end_ms"], w["text"])
            for w in output_words(segments, by_asset, TIMEBASE)]


def write_words_srt(segments: list[EditSegment],
                    by_asset: dict[str, list], path: str) -> int:
    return _write_srt(word_cues(segments, by_asset), path)


def write_transcript_srt(segments: list[EditSegment], by_asset: dict[str, list], path: str,
                         style: SubtitleStyle = SubtitleStyle()) -> int:
    return _write_srt(transcript_cues(segments, by_asset, style), path)


def transcript_cues(segments: list[EditSegment], by_asset: dict[str, list],
                    style: SubtitleStyle = SubtitleStyle()) -> list[tuple[int, int, str]]:
    return _retime([(units[0]["start_ms"], units[-1]["end_ms"], "\n".join(_piece_lines(units, style)), clip_end)
                    for units, clip_end in _pieces(segments, by_asset, style)], style)


def caption_cues(segments: list[EditSegment], by_asset: dict[str, list], style: SubtitleStyle) -> list[dict]:
    pieces = _pieces(segments, by_asset, style)
    timed = _retime([(units[0]["start_ms"], units[-1]["end_ms"], "", clip_end) for units, clip_end in pieces], style)
    return [{"start_ms": start, "end_ms": end, "words": _caption_words(units, style)}
            for (units, _), (start, end, _) in zip(pieces, timed)]


def _caption_words(units: list[dict], style: SubtitleStyle) -> list[dict]:
    lines = _piece_lines(units, style)
    first, seen, out = len(lines[0].split(" ")) if len(lines) == 2 else len(units) * 1000, 0, []
    for unit in units:
        out.append({"text": unit["text"], "start_ms": unit["start_ms"], "end_ms": unit["end_ms"], "line": int(seen >= first)})
        seen += len(unit["text"].split(" "))
    return out


def _piece_lines(units: list[dict], style: SubtitleStyle) -> list[str]:
    text = " ".join(u["text"] for u in units)
    return _lines(text, style) or [text]


def _pieces(segments: list[EditSegment], by_asset: dict[str, list],
            style: SubtitleStyle) -> list[tuple[list[dict], int]]:
    clip_ends, cum_f = [], 0
    for seg in segments:
        in_f, out_f = snap(seg.source_in_s, seg.source_out_s, TIMEBASE)
        cum_f = getattr(seg, "timeline_start_frame", cum_f) + getattr(seg, 'timeline_duration_frames', out_f-in_f)
        clip_ends.append(round(cum_f / TIMEBASE * 1000))
    clip_ends.sort()
    words = output_words(segments, by_asset, TIMEBASE)
    pieces = []
    for _, group in groupby(words, key=lambda w: (w["seg_id"], w.get("sentence_key", w["span_id"]))):
        units = [unit for word in _join_hyphenated(group) for unit in _units(word)]
        for piece in _split(units, style):
            pieces.append((piece, clip_ends[bisect_right(clip_ends, piece[0]["start_ms"])]))
    return pieces


def _join_hyphenated(words: Iterable[dict]) -> list[dict]:
    out = []
    for word in words:
        prev = out[-1] if out else {}
        if prev.get("hyphen_next") and word["script_idx"] == prev["script_idx"] + 1:
            out[-1] = {**word, "text": f"{prev['text']}-{word['text']}", "start_ms": prev["start_ms"]}
        else:
            out.append(word)
    return out


def _units(word: dict) -> list[dict]:
    parts, room = word["text"].split(), word["end_ms"] - word["start_ms"]
    if len(parts) > room:
        parts = parts[:room - 1] + [" ".join(parts[room - 1:])]
    if len(parts) == 1:
        return [word]
    total, seen, t, out = sum(map(len, parts)), 0, word["start_ms"], []
    for i, part in enumerate(parts):
        seen += len(part)
        end = min(max(word["start_ms"] + room * seen // total, t + 1), word["end_ms"] - (len(parts) - 1 - i))
        out.append({**word, "text": part, "start_ms": t, "end_ms": end})
        t = end
    return out


def _lines(text: str, style: SubtitleStyle) -> list[str] | None:
    if len(text) <= style.max_chars:
        return [text]
    if style.lines == 1:
        return None
    words = text.split(" ")
    splits = [[" ".join(words[:k]), " ".join(words[k:])] for k in range(1, len(words))]
    return min((s for s in splits if max(map(len, s)) <= style.max_chars),
               key=lambda s: abs(len(s[0]) - len(s[1])), default=None)


def _break_cost(before: dict, after: dict) -> tuple[int, int]:
    if before["text"].rstrip("\"')]»”’").endswith(BREAK_AFTER):
        return 0, 0
    if before["text"].lower().replace("’", "'") in WEAK_ENDINGS:
        return 1, 0
    return 0, after["start_ms"] - before["end_ms"] < PAUSE_BREAK_MS


def _split(units: list[dict], style: SubtitleStyle) -> list[list[dict]]:
    best = [((0, 0, 0, 0), 0)]
    for i in range(1, len(units) + 1):
        options = []
        for j in range(i - 1, -1, -1):
            text = " ".join(u["text"] for u in units[j:i])
            if i - j > 1 and _lines(text, style) is None:
                break
            weak, unpaused = _break_cost(units[j - 1], units[j]) if j else (0, 0)
            lone = i - j == 1 and len(units) > 1
            pieces, awkward, rough, spread = best[j][0]
            options.append(((pieces + 1, awkward + weak + lone, rough + unpaused, spread + len(text) ** 2), j))
        best.append(min(options))
    out, i = [], len(units)
    while i:
        j = best[i][1]
        out.append(units[j:i])
        i = j
    return out[::-1]


def _retime(pieces: list[tuple[int, int, str, int]], style: SubtitleStyle) -> list[tuple[int, int, str]]:
    gap = round(style.gap_frames * 1000 / TIMEBASE)
    cues = []
    for i, (start, end, text, clip_end) in enumerate(pieces):
        limit = pieces[i + 1][0] - gap if i + 1 < len(pieces) else clip_end
        end = max(end, min(start + style.min_ms, clip_end, limit))
        if i + 1 < len(pieces) and limit - end < PAUSE_BREAK_MS:
            end = limit
        cues.append((start, max(start + 1, min(end, limit)), text))
    return cues


def write_transcript_txt(segments: list[EditSegment], by_asset: dict[str, list], path: str,
                         style: SubtitleStyle = SubtitleStyle()) -> int:
    return _write_txt(transcript_cues(segments, by_asset, style), path)


def write_words_txt(segments: list[EditSegment],
                    by_asset: dict[str, list], path: str) -> int:
    return _write_txt(word_cues(segments, by_asset), path)


def _write_txt(cues: list[tuple[int, int, str]], path: str) -> int:
    atomic_write(path, "".join(f"[{_stamp(a)} --> {_stamp(b)}] {' '.join(text.splitlines())}\n"
                               for a, b, text in cues))
    return len(cues)


def srt_text(cues: list[tuple[int, int, str]]) -> str:
    return "".join(f"{i}\n{_stamp(a)} --> {_stamp(b)}\n{text}\n\n"
                   for i, (a, b, text) in enumerate(cues, 1))


def _write_srt(cues: list[tuple[int, int, str]], path: str) -> int:
    atomic_write(path, srt_text(cues))
    return len(cues)


def chapter_starts(sections, words: list[dict]) -> list[tuple]:
    owners = {span_id: index for index, section in enumerate(sections) for span_id in section.span_ids}
    first: dict[int, int] = {}
    for word in words:
        index = owners.get(word["span_id"])
        if index is not None:
            first[index] = min(first.get(index, word["start_ms"]), word["start_ms"])
    chapters = sorted((start_ms, index) for index, start_ms in first.items())
    return [(start_ms if position else 0, sections[index]) for position, (start_ms, index) in enumerate(chapters)]


def chapter_lines(sections, words: list[dict]) -> list[str]:
    return [f"{_clock(start_ms)} {section.title}" for start_ms, section in chapter_starts(sections, words)]


def section_starts(sections, slots, words: list[dict]) -> list[tuple[int, str]]:
    edges = {slot.section_id: slot.start_frame for slot in sorted(slots, key=lambda slot: -slot.start_frame)}
    starts = []
    for start_ms, section in chapter_starts(sections, words):
        frame, chapter = edges.get(section.id), (start_ms + 500) // 1000 * TIMEBASE
        if frame is None or abs(frame - chapter) > TIMEBASE:
            frame = round(start_ms * TIMEBASE / 1000)
        starts.append((frame, section.title))
    return starts


def _clock(ms: int) -> str:
    minutes, seconds = divmod((ms + 500) // 1000, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def write_chapters(sections, words: list[dict], path: str) -> int:
    lines = chapter_lines(sections, words)
    if not lines:
        raise ValueError("No chapter times to export: no script section has narration on the timeline")
    atomic_write(path, "".join(f"{line}\n" for line in lines))
    return len(lines)
