from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import tempfile
from dataclasses import dataclass, replace
from html import escape
from itertools import groupby
from pathlib import Path
from urllib.parse import urlsplit

from .ai_media import inspect_frames
from .broll_sections import ScriptSection, parse_sections
from .models import Sentence
from .script_norm import _COMMENT, normalize_script
from .store import atomic_write

WORD_S = 0.335
LETTER_S = 0.012
SENTENCE_GAP_S = 0.22
PARAGRAPH_GAP_S = 0.67
SECTION_GAP_S = 1.87
INTRO_GAP_S = 6.2
OPENING_WORDS = 5
SCENE_WORDS = 5
SECTION_WORDS = 8
GRAPHICS_CAP = 0.30
CAP_SLACK_S = 1e-6
BRIEF_FILE = "motion-graphics-brief.md"
DATA_FILE = "motion-graphics-brief.json"
RECORD_FILE = "record-this.md"
REFS_DIR = "motion-graphics-refs"
RECORD_INTRO = """\
Record each a little longer than its narration, and say what you show while you record.
Then add the files to the project as screencasts, open Plan Coverage and choose Keep what is placed, add from new footage.
"""
RECORD_KINDS = {"page": "Page", "terminal": "Terminal", "app": "App"}
UNDER = {"talking_head": "beside the big talking head in the 900 px side band",
         "screencast": "over a screencast that stays visible"}
MAX_REFS = 4
RECORD_VERDICTS = ("weak", "talking_head")
RECORD_MAX_CHARS = 300
RECORD_SHAPE = ("record needs kind (page, terminal or app), where and what; where and what are one line each, "
                f"not empty and at most {RECORD_MAX_CHARS} characters")
RECORD_URL = ("record of kind page needs a full URL in where, such as https://github.com/owner/repo; "
              "drop the record if you cannot name the page")
_EMPHASIS = re.compile(r"\*\*|__")
_URL = re.compile(r"https?://\S+")
RUNS = {
    "motion_graphics": ("BUILD", "Build motion graphics here."),
    "screencast": ("SKIP", "The screencast covers this. Do not build graphics here."),
    "weak": ("WEAK", "The screencast only roughly fits. Keep it or the talking head. Do not build graphics here."),
    "talking_head": ("TALKING HEAD", "The talking head carries this. No graphics."),
}
UNASSESSED = ("UNASSESSED", "No coverage verdict. No scene is planned here.")
LAYOUTS = {"full": " (full screen)", "overlay": " (overlay above the talking head or screencast)"}
KINDS = {"full": "full screen", "overlay": "overlay"}
GLOBAL_RULES = f"""\
## Global rules

- Each overlay scene names what is under it: talking_head puts the card beside the big talking head in the 900 px side band; screencast puts the card over footage that stays visible. Only full-screen graphics replace the footage.
- Never show the small talking-head inset over motion graphics.
- Hold each scene for at least 4 seconds, or 6 seconds for more than four labelled parts, unless the next scene starts or the section ends sooner. Finish the animation early and hold the finished picture.
- The first section (the hook) and the last section use the big talking head. A scene in the first or last section is full screen or an `[OVERLAY]` scene in the 900 px side band.
- Middle sections are screencast-first.
- A passage with no screencast is not by itself a reason to build graphics. The big talking head is fine there.
- Times are estimates from the script alone: word {WORD_S} s + {LETTER_S} s per letter over six, sentence gap {SENTENCE_GAP_S} s, paragraph gap {PARAGRAPH_GAP_S} s, section gap {SECTION_GAP_S} s, and a {INTRO_GAP_S} s channel-intro gap after the hook.
"""
CHECKLIST = f"""\
## Checklist

- Build exactly the scenes listed in `{DATA_FILE}`, one file per scene, named by its id. Build no other graphics: a scene file that is not in that list stops the graphics from being aligned.
- A script hint adds no scene by itself; it only says what a BUILD run should show.
- After recording, re-time every scene from `words.srt` instead of these estimates.
- Scene ids come from this brief. Do not rename a scene.
"""


@dataclass(frozen=True)
class ScriptHint:
    section_id: str | None
    text: str


def _heading_count(md: str) -> int:
    count, in_code = 0, False
    for line in _COMMENT.sub(" ", md).splitlines():
        text = line.strip()
        if text.startswith("```"):
            in_code = not in_code
        elif text.startswith("#") and not in_code:
            count += 1
    return count


def parse_hints(md: str, sections: list[ScriptSection]) -> list[ScriptHint]:
    owners = {section.heading_index: section.id for section in sections}
    return [ScriptHint(owners.get(_heading_count(md[:match.start()]) - 1), match.group()[4:-3].strip())
            for match in _COMMENT.finditer(md)]


def estimate_words(sections: list[ScriptSection], spans: list[Sentence]) -> list[tuple[int, float, float, str]]:
    para_end = {span.span_id: span.para_end for span in spans}
    words, t, previous = [], 0.0, None
    for index, section in enumerate(sections):
        for position, span_id in enumerate(section.span_ids):
            if previous is not None:
                if position == 0:
                    t += SECTION_GAP_S
                    if index == 1:
                        t += INTRO_GAP_S
                elif para_end[previous]:
                    t += PARAGRAPH_GAP_S
            for token in _EMPHASIS.sub("", section.span_texts[span_id]).split():
                start = t
                t += WORD_S + LETTER_S * max(0, len(re.sub(r"\W", "", token)) - 6)
                words.append((span_id, round(start, 3), round(t, 3), token))
                if token[-1] in ".?!;":
                    t += SENTENCE_GAP_S
            previous = span_id
    return words


def _sentence_times(words: list[tuple[int, float, float, str]]) -> dict[int, tuple[float, float]]:
    times: dict[int, tuple[float, float]] = {}
    for span_id, start, end, _ in words:
        times[span_id] = (times.get(span_id, (start,))[0], end)
    return times


def estimate_times(sections: list[ScriptSection], spans: list[Sentence]) -> dict[int, tuple[float, float]]:
    return _sentence_times(estimate_words(sections, spans))


def _name(text: str, words: int) -> str:
    plain = re.sub(r"[^A-Za-z0-9]+", " ", re.sub(r"['’]", "", _EMPHASIS.sub("", text)))
    return "".join(word[:1].upper() + word[1:] for word in plain.split()[:words])


def _allot(bases: list[str]) -> list[str]:
    natural, taken, names = {base.lower() for base in bases}, set(), []
    for base in bases:
        name, number = base, 1
        while name.lower() in taken or number > 1 and name.lower() in natural:
            number += 1
            name = f"{base}{number}"
        taken.add(name.lower())
        names.append(name)
    return names


def scene_names(sections: list[ScriptSection]) -> tuple[dict[int, str], dict[str, str]]:
    order = [(section, span_id) for section in sections for span_id in section.span_ids]
    ids = _allot(["Scene" + (_name(section.span_texts[span_id], SCENE_WORDS) or str(span_id))
                  for section, span_id in order])
    keys = _allot([_name(section.title, SECTION_WORDS) or f"Section{place}"
                   for place, section in enumerate(sections, 1)])
    return ({span_id: name for (_, span_id), name in zip(order, ids)},
            {section.id: key for section, key in zip(sections, keys)})


def narration_seconds(times: dict[int, tuple[float, float]]) -> float:
    return sum(end - start for start, end in times.values())


def graphic_minimum(idea: str) -> float:
    counts = {'five': 5, 'six': 6, 'seven': 7, 'eight': 8, 'nine': 9, 'ten': 10}
    numbered = re.findall(r'\b(\d+|five|six|seven|eight|nine|ten)\s+(?:(?:labelled|labeled)\s+)?'
                          r'(?:parts|boxes|steps|rows|numbers|nodes|cards|labels|icons)\b', idea.lower())
    parts = re.split(r'\s*(?:→|->)\s*', idea)
    quoted = re.findall(r'["“]([^"”]+)["”]', idea)
    busy = any((int(n) if n.isdigit() else counts[n]) > 4 for n in numbered)
    return 6.0 if busy or len(parts) > 4 or len(quoted) > 4 else 4.0


def readable_plan(plan: dict[int, dict], times, sections) -> dict[int, dict]:
    plan = {i: dict(passage) for i, passage in plan.items()}
    starts = {i for i, passage in plan.items() if passage.get('verdict') == 'motion_graphics'
              and passage.get('scene_span_id', i) == i}
    for section in sections:
        ids = sorted((i for i in section.span_ids if i in times), key=lambda i: times[i][0])
        positions = {span_id: index for index, span_id in enumerate(ids)}
        for index, span_id in enumerate(ids):
            if span_id not in starts:
                continue
            passage = plan[span_id]
            end = index
            original_index = positions.get(passage.pop('end_span_id', span_id), index)
            target = times[span_id][0] + graphic_minimum(passage.get('idea') or '')
            while (end + 1 < len(ids) and ids[end + 1] not in starts
                   and (end < original_index or times[ids[end]][1] < target - 1e-9)):
                end += 1
            if end > index:
                passage['end_span_id'] = ids[end]
                for following in ids[index + 1:end + 1]:
                    plan[following] = {**passage, 'span_id': following, 'scene_span_id': span_id}
    return plan


def graphics_seconds(plan: dict[int, dict], times: dict[int, tuple[float, float]]) -> float:
    return sum(times[passage.get('end_span_id', span_id)][1] - times[span_id][0]
               for span_id, passage in plan.items() if passage.get("verdict") == "motion_graphics"
               and passage.get('scene_span_id', span_id) == span_id)


def over_cap(seconds: float, allowed_s: float) -> bool:
    return seconds > allowed_s + CAP_SLACK_S


def share_percent(seconds: float, narration_s: float) -> float:
    return 100 * seconds / narration_s if narration_s else 0.0


def graphics_share(plan: dict[int, dict], times: dict[int, tuple[float, float]]) -> dict:
    return {"seconds": round(graphics_seconds(plan, times), 3), "narration_s": round(narration_seconds(times), 3),
            "cap": GRAPHICS_CAP}


def record_error(record) -> str | None:
    if (not isinstance(record, dict) or set(record) != {"kind", "where", "what"}
            or record["kind"] not in list(RECORD_KINDS)):
        return RECORD_SHAPE
    for text in (record["where"], record["what"]):
        if (not isinstance(text, str) or not text.strip() or len(text) > RECORD_MAX_CHARS
                or len(text.splitlines()) != 1):
            return RECORD_SHAPE
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            return RECORD_SHAPE
    if record["kind"] == "page":
        try:
            url = urlsplit(record["where"].strip())
            if not _URL.fullmatch(record["where"].strip()) or not url.hostname or url.port == 0:
                return RECORD_URL
        except ValueError:
            return RECORD_URL
    return None


def _valid_refs(refs) -> bool:
    return isinstance(refs, list) and all(
        isinstance(ref, dict) and isinstance(ref.get("asset_id"), str) and ref["asset_id"]
        and type(ref.get("source_s")) in (int, float) and math.isfinite(ref["source_s"]) and ref["source_s"] >= 0
        for ref in refs)


def _under(passage: dict) -> str | None:
    return passage.get("under") if passage.get("mode") == "overlay" else None


def parse_plan(data, script: bytes, span_ids: set[int]) -> dict[int, dict]:
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("coverage plan: expected an object with schema_version 1")
    if data.get("script_sha256") != hashlib.sha256(script).hexdigest():
        raise ValueError("coverage plan: script_sha256 does not match this script; rerun the coverage plan")
    if not isinstance(data.get("passages"), list):
        raise ValueError("coverage plan: passages must be a list")
    plan: dict[int, dict] = {}
    for passage in data["passages"]:
        span_id = passage.get("span_id") if isinstance(passage, dict) else None
        if type(span_id) is not int or span_id not in span_ids:
            raise ValueError(f"coverage plan: unknown span_id {span_id!r}")
        if span_id in plan:
            raise ValueError(f"coverage plan: duplicate span_id {span_id}")
        verdict = passage.get("verdict")
        if not isinstance(verdict, str) or verdict not in RUNS:
            raise ValueError(f"coverage plan: span {span_id} has unknown verdict {verdict!r}")
        if not isinstance(passage.get("reason"), str):
            raise ValueError(f"coverage plan: span {span_id} needs a reason")
        source = passage.get("source_in_s"), passage.get("source_out_s")
        numeric = all(type(value) in (int, float) for value in source)
        if verdict == "screencast" and not (numeric and source[0] < source[1]):
            raise ValueError(f"coverage plan: screencast span {span_id} needs source_in_s < source_out_s")
        if passage.get('idea') is not None and not isinstance(passage['idea'], str):
            raise ValueError(f"coverage plan: span {span_id} idea must be a string")
        for field in ('scene_span_id', 'end_span_id'):
            if field in passage and (type(passage[field]) is not int or passage[field] not in span_ids):
                raise ValueError(f"coverage plan: span {span_id} has an invalid {field}")
        if passage.get("mode") not in (None, *LAYOUTS):
            raise ValueError(f"coverage plan: span {span_id} has unknown mode {passage['mode']!r}")
        if passage.get("under") is not None and (not isinstance(passage["under"], str) or passage["under"] not in UNDER):
            raise ValueError(f"coverage plan: span {span_id} has unknown under {passage['under']!r}")
        if passage.get("refs") is not None and not _valid_refs(passage["refs"]):
            raise ValueError(f"coverage plan: span {span_id} refs must be a list of {{asset_id, source_s}}")
        record = passage.get("record")
        if record is not None and verdict not in RECORD_VERDICTS:
            raise ValueError(f"coverage plan: span {span_id} is {verdict} and cannot carry a record")
        if record is not None and (problem := record_error(record)):
            raise ValueError(f"coverage plan: span {span_id}: {problem}")
        plan[span_id] = passage
    return plan


def _tc(seconds: float) -> str:
    return f"{int(seconds // 60)}:{seconds % 60:06.3f}"


def _opening(text: str) -> str:
    words = _EMPHASIS.sub("", text).split()
    return '"' + " ".join(words[:OPENING_WORDS]) + ("…" if len(words) > OPENING_WORDS else "") + '"'


def _quote(text: str) -> list[str]:
    return [f"> {line}".rstrip() for line in text.splitlines() or [""]] + [""]


def _ref_line(ref: dict) -> str:
    place = f"`{ref['path']}`: " if "path" in ref else ""
    return f"    - ref {place}`{ref['asset_id']}` at {ref['source_s']:.2f} s"


def _run_lines(section: ScriptSection, plan: dict[int, dict], times: dict[int, tuple[float, float]],
               names: dict[int, str], refs: dict[int, list[dict]]) -> list[str]:
    lines = []
    for verdict, group in groupby(section.span_ids, key=lambda span_id: plan.get(span_id, {}).get("verdict")):
        ids = list(group)
        label, guidance = RUNS.get(verdict, UNASSESSED)
        span_range = f"span {ids[0]}" if len(ids) == 1 else f"spans {ids[0]}–{ids[-1]}"
        excerpt = _opening(section.span_texts[ids[0]])
        if len(ids) > 1:
            excerpt += " … " + _opening(section.span_texts[ids[-1]])
        lines.append(f"- **{label}** {_tc(times[ids[0]][0])}–{_tc(times[ids[-1]][1])}, {span_range}: "
                     f"{excerpt}. {guidance}")
        if verdict == "screencast":
            sources = dict.fromkeys((plan[i].get("asset"), plan[i]["source_in_s"], plan[i]["source_out_s"]) for i in ids)
            lines += [f"  - {f'`{asset}` ' if asset else ''}{_tc(lo)}–{_tc(hi)}" for asset, lo, hi in sources]
        else:
            if verdict == "motion_graphics":
                for i in ids:
                    if plan[i].get("scene_span_id", i) == i:
                        layout = f"overlay {UNDER[_under(plan[i])]}" if _under(plan[i]) else KINDS[plan[i].get('mode') or 'full']
                        lines += [f"  - scene `{names[i]}`, span {i}, {layout}", *map(_ref_line, refs.get(i, []))]
            lines += [f"  - span {i} idea"
                      + (f" (overlay {UNDER[_under(plan[i])]})" if _under(plan[i]) else LAYOUTS.get(plan[i].get('mode'), ''))
                      + f": {plan[i]['idea']}"
                      for i in ids if plan.get(i, {}).get("idea") and plan[i].get('scene_span_id', i) == i]
    return lines + [""]


def render_brief(script: bytes, plan_data=None, refs: dict[int, list[dict]] | None = None) -> str:
    md = script.decode("utf-8")
    spans = normalize_script(md)[0]
    sections = parse_sections(md, spans)
    times = estimate_times(sections, spans)
    plan = parse_plan(plan_data, script, set(times)) if plan_data is not None else {}
    plan = readable_plan(plan, times, sections)
    hints = parse_hints(md, sections)
    narration, build = narration_seconds(times), graphics_seconds(plan, times)
    allowed = GRAPHICS_CAP * narration
    if over_cap(build, allowed):
        raise ValueError(f"coverage plan: graphics are {share_percent(build, narration):.1f}% of the narration, "
                         f"over the {GRAPHICS_CAP:.0%} cap; plan coverage again")
    names = scene_names(sections)[0]
    if refs is None:
        refs = {i: passage["refs"] for i, passage in plan.items() if passage.get("refs")}
    lines = ["# Motion-graphics brief", "", GLOBAL_RULES, "## Graphics budget", "",
             f"- Cap: {GRAPHICS_CAP:.0%} of the narration, {allowed:.0f} s of {narration:.0f} s. "
             "Graphics include their holds and pauses; narration seconds exclude pauses.",
             f"- BUILD runs below: {build:.0f} s, {share_percent(build, narration):.1f}%.", ""]
    document_hints = [hint.text for hint in hints if hint.section_id is None]
    if document_hints:
        lines += ["## Document-wide hints", ""]
        for text in document_hints:
            lines += _quote(text)
    for section in sections:
        start, end = times[section.span_ids[0]][0], times[section.span_ids[-1]][1]
        lines += [f"## {section.title}", "", f"`{section.id}`, estimated {_tc(start)}–{_tc(end)}", ""]
        for hint in hints:
            if hint.section_id == section.id:
                lines += _quote(hint.text)
        lines += _run_lines(section, plan, times, names, refs)
    return "\n".join(lines + [CHECKLIST])


def brief_data(script: bytes, plan_data=None, cut_words=None, stale: bool = False) -> dict:
    return _timed_brief(script, plan_data, cut_words, stale)[0]


def _timed_brief(script: bytes, plan_data, cut_words, stale: bool = False):
    md = script.decode("utf-8")
    spans = normalize_script(md)[0]
    sections = parse_sections(md, spans)
    words = estimate_words(sections, spans)
    plan = parse_plan(plan_data, script, {word[0] for word in words}) if plan_data is not None else {}
    if cut_words is not None:
        words = [(word["span_id"], word["start_ms"] / 1000, word["end_ms"] / 1000, word["text"]) for word in cut_words]
    owners = [word[0] for word in words]
    times = {}
    for i, group in groupby(words, key=lambda word: word[0]):
        group = list(group)
        times.setdefault(i, (group[0][1], group[-1][2]))
    runs = [i for i, _ in groupby(owners)]
    unsplit = [replace(section, span_ids=list(ids)) for section in sections
               for whole, ids in groupby(section.span_ids, key=lambda i: runs.count(i) <= 1) if whole]
    timed = readable_plan(plan, times, unsplit)
    names, keys = scene_names(sections)
    starts = {i for i, passage in timed.items() if passage.get('verdict') == 'motion_graphics'
              and passage.get('scene_span_id', i) == i}
    scenes, not_found, split = [], [], []
    for section in sections:
        for span_id in section.span_ids:
            if span_id not in starts:
                continue
            passage = timed[span_id]
            if span_id not in owners:
                not_found.append(names[span_id])
                continue
            first = last = owners.index(span_id)
            while last + 1 < len(owners) and owners[last + 1] == span_id:
                last += 1
            if span_id in owners[last + 1:]:
                split.append(names[span_id])
            else:
                end_span = passage.get('end_span_id', span_id)
                while (last + 1 < len(owners) and owners[last + 1] in [None, *section.span_ids]
                       and owners[last + 1] not in starts and owners[last] != end_span):
                    last += 1
                while last + 1 < len(owners) and owners[last + 1] == end_span:
                    last += 1
            scenes.append({"id": names[span_id], "section": keys[section.id], "section_title": section.title,
                           "span": span_id, "mode": passage.get("mode") or "full",
                           **({"under": _under(passage)} if _under(passage) else {}), "idea": passage.get("idea") or "",
                           "sentence": " ".join(_EMPHASIS.sub("", section.span_texts[span_id]).split()),
                           "at": [first, last], "voiceover": " ".join(word[3] for word in words[first:last + 1]),
                           **({"refs": [{"asset_id": ref["asset_id"], "source_s": ref["source_s"]} for ref in passage["refs"]]}
                              if passage.get("refs") else {})})
    data = {"version": 1, "plan": "used" if plan_data is not None else "stale" if stale else "none",
            "timing": "estimated" if cut_words is None else "recorded",
            "scenes": sorted(scenes, key=lambda scene: scene["at"][0]), "not_found": not_found, "split": split,
            "words": [[start, end, text] for _, start, end, text in words]}
    return data, sections, words, plan


def brief_json(data: dict) -> str:
    head = json.dumps({key: value for key, value in data.items() if key != "words"}, indent=2, ensure_ascii=False)
    words = ",\n".join("    " + json.dumps(word, ensure_ascii=False) for word in data["words"])
    return f'{head[:-2]},\n  "words": [\n{words}\n  ]\n}}\n'


def write_brief_files(brief_path: Path, brief: str, data: dict) -> None:
    outputs = ((brief_path.with_suffix(".json"), brief_json(data)), (brief_path, brief))
    outputs = [(path, text) for path, text in outputs if not path.exists() or path.read_bytes() != text.encode('utf-8')]
    if not outputs:
        return
    staged = Path(tempfile.mkdtemp(prefix=".motion-graphics-brief-", dir=brief_path.parent))
    published, cleanup = [], True
    try:
        for path, text in outputs:
            atomic_write(staged / path.name, text)
            if path.exists() or path.is_symlink():
                shutil.copy2(path, staged / f"{path.name}.previous", follow_symlinks=False)
        for path, _ in outputs:
            (staged / path.name).replace(path)
            published.append(path)
    except BaseException:
        try:
            for path in reversed(published):
                backup = staged / f"{path.name}.previous"
                if backup.exists() or backup.is_symlink():
                    backup.replace(path)
                else:
                    path.unlink()
        except OSError as exc:
            cleanup = False
            raise OSError(f"Could not restore the brief files; saved copies are in {staged}: {exc}") from exc
        raise
    finally:
        if cleanup:
            shutil.rmtree(staged, ignore_errors=True)


def _record_entries(sections: list[ScriptSection], times: dict[int, tuple[float, float]],
                    plan: dict[int, dict]) -> list[tuple[dict, str, float]]:
    entries = {}
    for section in sections:
        for record, group in groupby(section.span_ids, key=lambda span_id: plan.get(span_id, {}).get("record") if span_id in times else None):
            ids = list(group)
            if record is None:
                continue
            excerpt = _opening(section.span_texts[ids[0]])
            if len(ids) > 1:
                excerpt += " … " + _opening(section.span_texts[ids[-1]])
            seconds = sum(times[i][1] - times[i][0] for i in ids)
            about = max(5, math.ceil(round(seconds, 3) / 5) * 5)
            key = (record["kind"], record["where"], " ".join(record["what"].split()).casefold())
            entry = entries.setdefault(key, [record, [], 0.0, 0])
            entry[1].append(f"For {excerpt} ({section.title}, {_tc(times[ids[0]][0])[:-4]}), about {about} s.")
            entry[2] += seconds
            entry[3] += about
    return [(record, "\n  ".join(lines + ([f"One recording, about {total} s in all."] if len(lines) > 1 else [])), seconds)
            for record, lines, seconds, total in entries.values()]


def _markdown_text(text: str) -> str:
    return re.sub(r"([\\`*_\[\]#|~])", r"\\\1", escape(text.strip(), quote=False))


def _record_list(entries: list[tuple[dict, str, float]]) -> str:
    if not entries:
        return "# Record this\n\nNothing to record.\n"
    places: dict[tuple[str, str], list[str]] = {}
    for record, serves, _ in entries:
        places.setdefault((record["kind"], record["where"]), []).append(
            f"- [ ] {_markdown_text(record['what'])}\n  {serves}")
    lines = ["# Record this", "",
             f"{len(entries)} recording{'s' * (len(entries) != 1)} in {len(places)} place{'s' * (len(places) != 1)}, "
             f"for about {sum(seconds for *_, seconds in entries):.0f} s of narration that has no good footage yet.",
             RECORD_INTRO]
    for (kind, where), items in places.items():
        lines += [f"## {RECORD_KINDS[kind]}: {_markdown_text(where)}", "", *items, ""]
    return "\n".join(lines)


def _unreserved_words(words, scenes):
    reserved = {i for scene in scenes for i in range(scene['at'][0], scene['at'][1] + 1)}
    return [word for i, word in enumerate(words) if i not in reserved]


def coverage_for_keep(script: bytes, plan_data, cut_words=None):
    data, _, words, plan = _timed_brief(script, plan_data, cut_words)
    available = {word[0] for word in _unreserved_words(words, data['scenes'])}
    reserved = [(words[first][1], words[last][2]) for first, last in (scene['at'] for scene in data['scenes'])]
    return {i: passage for i, passage in plan.items() if i in available}, reserved


def render_record_list(script: bytes, plan_data) -> str:
    data, sections, words, plan = _timed_brief(script, plan_data, None)
    times = _sentence_times(_unreserved_words(words, data['scenes']))
    return _record_list(_record_entries(sections, times, plan))


def _ref_frames(scenes: list[dict], assets: dict, cache: Path, scratch: str) -> dict[str, Path]:
    frames = {}
    for scene in scenes:
        kept = []
        for ref in scene.pop("refs", []):
            if (asset := assets.get(ref["asset_id"])) is None:
                continue
            try:
                image = inspect_frames(asset, ref["source_s"], ref["source_s"], scratch, cache=cache)["inspected"][0]
            except (OSError, RuntimeError, ValueError):
                continue
            path = f"{REFS_DIR}/{scene['id']}-{len(kept) + 1}.jpg"
            frames[path] = Path(scratch) / "frames" / f"{image['image_id']}.jpg"
            kept.append({**ref, "path": path})
        if kept:
            scene["refs"] = kept
    return frames


def _publish_refs(folder: Path, frames: dict[str, Path]) -> None:
    refs = folder / REFS_DIR
    if not frames and not refs.exists():
        return
    refs.mkdir(parents=True, exist_ok=True)
    for path, frame in frames.items():
        shutil.copyfile(frame, folder / path)
    for old in refs.glob("*.jpg"):
        if f"{REFS_DIR}/{old.name}" not in frames:
            old.unlink()


def write_plan_files(project, script: bytes, plan_data=None, cut_words=None, stale: bool = False, dest=None,
                     assets=None) -> dict:
    data, sections, words, plan = _timed_brief(script, plan_data, cut_words, stale)
    if assets is None:
        brief = render_brief(script, plan_data)
    else:
        with tempfile.TemporaryDirectory() as scratch:
            frames = _ref_frames(data["scenes"], assets, Path(project) / "cache", scratch)
            brief = render_brief(script, plan_data, {scene["span"]: scene.get("refs", []) for scene in data["scenes"]})
            _publish_refs(Path(dest or project), frames)
    build = sum(words[last][2] - words[first][1] for first, last in (scene['at'] for scene in data['scenes']))
    warning = None
    if cut_words is not None:
        narration = 0.0
        for _, group in groupby(cut_words, key=lambda word: word['span_id']):
            group = list(group)
            narration += (group[-1]['end_ms'] - group[0]['start_ms']) / 1000
        if over_cap(build, GRAPHICS_CAP * narration):
            warning = (f"Graphics cover {share_percent(build, narration):.1f}% of the recorded narration, "
                       f"over the {GRAPHICS_CAP:.0%} cap.")
    else:
        narration = narration_seconds(_sentence_times(words))
    share = {'seconds': round(build, 3), 'narration_s': round(narration, 3), 'cap': GRAPHICS_CAP}
    brief_path, data_path, record_path = (Path(dest or project) / name for name in (BRIEF_FILE, DATA_FILE, RECORD_FILE))
    brief_path.parent.mkdir(parents=True, exist_ok=True)
    write_brief_files(brief_path, brief, data)
    written = {"path": str(brief_path), "json_path": str(data_path), "plan": data["plan"], "timing": data["timing"],
               "scenes": len(data["scenes"]), "not_found": data["not_found"], "split": data["split"],
               "graphics": share}
    if warning:
        written["warning"] = warning
    if plan_data is not None and dest is None:
        times = _sentence_times(_unreserved_words(words, data['scenes']))
        entries = _record_entries(sections, times, plan)
        text = _record_list(entries)
        if not record_path.exists() or record_path.read_bytes() != text.encode('utf-8'):
            atomic_write(record_path, text)
        written["record"] = {"path": str(record_path), "items": len(entries),
                             "seconds": round(sum(seconds for *_, seconds in entries), 3)}
    return written
