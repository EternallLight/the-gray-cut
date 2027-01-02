from __future__ import annotations

import json
import re
from dataclasses import dataclass
from math import inf
from pathlib import Path

from .autoscript import heading_lines
from .broll_media import bin_path
from .broll_sections import parse_sections
from .edits import group_ids
from .keep_mode import _subtract
from .pipeline import RETOLD_MD
from .script_norm import _COMMENT, normalize_script
from .sequences import EDITS, MAIN, sequence_path

FRAME_S = 1 / 30 + 1e-6
DEFAULT_FILE = re.compile(r'Clip times without a file name are from "([^"]+)"')
MARKER = re.compile(r'\bClip:|\b(?i:Do\s+not\s+use)\b')
CLOCK = r'\d+(?::[0-5]\d){1,2}'
RANGE = re.compile(rf'(?<![\d:])({CLOCK})\s*[-–]\s*({CLOCK})(?![\d:])')
BANNED = re.compile(rf'\s*{RANGE.pattern}(?:\s*(?:,|,?\s*\b(?:and|or)\b)\s*{RANGE.pattern})*')
NEGATION = re.compile(r"\b(?:not|no|never|don['’]t|avoid|except)\b", re.I)
SAME = re.compile(r'the\s+same(?:\s+\w+)?\s+recording')
CARRIERS = {'broll_replace', 'media_add', 'screencast_update'}
SAME_SECONDS = {'overlay_effect', 'overlay_effect_set', 'overlay_props', 'clip_effect', 'clip_effect_set', 'clip_props',
                'clip_motion', 'clip_keyframes', 'clip_opacity', 'clip_sound', 'audio_enabled', 'link', 'unlink'}
DELETES = {'delete', 'delete_clips', 'overlay_delete', 'ripple_delete'}
CUTS = {'split', 'split_clips', 'overlay_split', 'ripple_delete'}


@dataclass(frozen=True)
class Note:
    line: int
    section_id: str | None
    kind: str
    file: str
    ranges: list[tuple[int, int]]
    explicit: bool


@dataclass(frozen=True)
class Unparsed:
    line: int
    section_id: str | None
    kind: str
    text: str
    reason: str


@dataclass(frozen=True)
class Use:
    section_id: str | None
    file: str
    source_in_s: float
    source_out_s: float


@dataclass(frozen=True)
class Unchecked:
    what: str
    reason: str


@dataclass(frozen=True)
class Clash:
    use: Use
    start_s: float
    end_s: float
    lines: list[int]
    rule: str


def _clock(seconds):
    minutes, tenths = divmod(round(seconds * 10), 600)
    hours, minutes = divmod(minutes, 60)
    return (f'{hours}:{minutes:02}' if hours else f'{minutes}') + f':{tenths // 10:02}.{tenths % 10}'


def _span(start, end):
    return f'{_clock(start)}-{_clock(end)}'


def _quote(ranges):
    return ', '.join(_span(*pair).replace('.0', '') for pair in sorted(set(ranges)))


def _ranges(text):
    def seconds(clock):
        return sum(int(part) * 60 ** power for power, part in enumerate(reversed(clock.split(':'))))
    found = [(seconds(lo), seconds(hi)) for lo, hi in RANGE.findall(text)]
    if any(hi <= lo for lo, hi in found):
        raise ValueError('a time range ends before it starts')
    return found


def parse_notes(script, section_ids, files):
    notes, unparsed, default, named = [], [], None, None

    def known(file):
        if file is None:
            raise ValueError('no file named')
        if file not in files:
            raise ValueError(f'"{file}" is not in this project')
        return file

    for comment in _COMMENT.finditer(script):
        body = comment.group()[4:-3]
        if declared := DEFAULT_FILE.search(body):
            default = declared.group(1)
        marks = list(MARKER.finditer(body))
        parts = [('clip' if mark.group() == 'Clip:' else 'ban', body[mark.end():end], body[mark.start():end].strip())
                 for mark, end in zip(marks, [*(mark.start() for mark in marks[1:]), len(body)])]
        line = script.count('\n', 0, comment.start()) + 1
        section_id = section_ids.get(len(heading_lines(script[:comment.start()])) - 1)
        clip_files = set()
        for kind, text, whole in sorted(parts, key=lambda part: part[0] == 'ban'):
            try:
                explicit = False
                if kind == 'clip':
                    clip_files.add(None)
                    if quoted := re.match(r'\s*"([^"]+)"', text):
                        named = quoted.group(1)
                    times = list(RANGE.finditer(text))
                    if not times:
                        raise ValueError('no time range')
                    head = text[:times[0].start()].strip().removesuffix(',').strip()
                    if quoted and head == quoted.group().strip() or SAME.fullmatch(head):
                        file, explicit = known(named), True
                    elif head:
                        raise ValueError('the words before the time are not a quoted file name')
                    else:
                        file = known(default)
                    ranges = _ranges(text)
                    clip_files = clip_files - {None} | {file}
                    if NEGATION.search(text[times[0].end():times[-1].start()]):
                        raise ValueError('a later time range may be a ban')
                else:
                    if len(clip_files) > 1 or None in clip_files:
                        raise ValueError('the file of its Clip note is unknown')
                    file = known(next(iter(clip_files), default))
                    if not (banned := BANNED.match(text)):
                        raise ValueError('no time range right after "Do not use"')
                    ranges = _ranges(banned.group())
                    if RANGE.search(text, banned.end()):
                        unparsed.append(Unparsed(line, section_id, kind, whole, 'a later time range may be a ban too'))
                notes.append(Note(line, section_id, kind, file, ranges, explicit))
            except ValueError as exc:
                unparsed.append(Unparsed(line, section_id, kind, whole, str(exc)))
    return notes, unparsed


def _steps(ops):
    for op in ops:
        for inner in group_ids(op) if op['kind'] == 'group' else [op]:
            if inner.get('action') == 'batch':
                yield from ({**step, 'kind': 'timeline_edit', 'id': f"{inner['id']}.{index}"}
                            for index, step in enumerate(inner['steps']))
            else:
                yield inner


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _strings(item)


def _bare(name):
    return name.removeprefix('audio:').removeprefix('overlay:')


# ponytail: edits naming no clip are not followed; replay the edits to upgrade
def shown_clips(ops):
    clips, copying = {}, {}
    for step in _steps(ops):
        kind, added, scanned = step['kind'], [], step
        action = step['action'] if kind == 'timeline_edit' else kind
        if kind in CARRIERS:
            fill = step if kind == 'broll_replace' else step.get('fill', {})
            removed = {_bare(name) for name in [*step.get('remove_clip_ids', []), *step.get('removals', [])]}
            clips = {key: clip for key, clip in clips.items()
                     if key not in removed and clip.get('owner_section_id') not in fill.get('section_ids', [])}
            added = [*step.get('clips', []), *(fill.get('clips', []) if fill is not step else [])]
            scanned = [step.get('moves', []), step.get('trims', [])]
        elif kind == 'overlay_place':
            added, scanned = [step['clip']], []
        elif action == 'place':
            added, scanned = [{**step, 'clip_id': f"placed:{step['id']}", 'kind': step.get('policy')}], []
        elif action == 'paste_clips' and any(clip['kind'] == 'video' and clip['policy'] == 'screencast'
                                             for clip in step['snapshot']['clips']):
            copying[step['id']] = True
        for name in sorted(set(_strings(scanned))):
            exact = _bare(name) in clips
            key = _bare(name) if exact else _bare(name).partition('~')[0]
            clip = clips.get(key)
            if clip is None:
                continue
            if action in SAME_SECONDS:
                look = {field: step[field] for field in ('visible', 'opacity') if field in step}
                if step.get('setting') == 'opacity' and (step.get('keys') or clip.get('opacity_keys')):
                    # clearing the keys leaves the first key's value as the opacity
                    look = ({'opacity_keys': step['keys']} if step.get('keys')
                            else {'opacity_keys': [], 'opacity': clip['opacity_keys'][0][1]})
                if exact and not clip.get('cut'):
                    clip.update(look)
                elif look:
                    # one piece changed look; the other pieces may still show
                    clip['shown'] = True
            elif (action in DELETES and exact and not name.startswith('audio:') and not clip.get('cut')
                  and not (clip.get('reason') and 'source_in_s' in step)
                  and step.get('source_in_s', 0) <= clip.get('source_in_s', 0) + 1e-6
                  and step.get('source_out_s', inf) >= clip.get('source_out_s', inf) - 1e-6):
                del clips[key]
            else:
                clip['reason'] = f"changed later by {action} in edit {step['id']}"
                clip['cut'] = clip.get('cut') or not exact or action in CUTS
                if action == 'clone_clips':
                    copying[step['id']] = True
        clips.update({clip['clip_id']: dict(clip) for clip in added if clip['kind'] == 'screencast'})
    # export plays opacity keys and ignores the base opacity
    return [clip for clip in clips.values() if clip.get('shown') or clip.get('visible', True)
            and max([key[1] for key in clip.get('opacity_keys') or []] or [clip.get('opacity', 1)]) > 0], list(copying)


def sort_clips(clips, titles, assets, named):
    uses, unchecked = [], []
    for clip in clips:
        owner, asset = clip.get('owner_section_id'), assets.get(clip['asset_id'])
        if asset is None:
            unchecked.append(Unchecked(f"{_place(owner, titles)} | {clip['asset_id']}", 'its file is not in this project'))
            continue
        use = Use(owner, asset['filename'], clip.get('source_in_s', 0), clip.get('source_out_s', asset['duration_s']))
        reason = clip.get('reason')
        if not reason:
            uses.append(use)
            if owner and owner not in titles:
                reason = 'its section is not in the script, Clip range not checked'
            elif not owner and use.file in named:
                reason = 'section unknown, Clip range not checked'
        if reason:
            seconds = _span(use.source_in_s, use.source_out_s)
            unchecked.append(Unchecked(f'{_place(owner, titles)} | {use.file} | {seconds}', reason))
    return uses, unchecked


def _place(owner, titles):
    return titles.get(owner, owner) or 'placed by hand'


def find_clashes(notes, unsure, uses):
    clashes = []
    for use in uses:
        for note in notes:
            for lo, hi in note.ranges if note.kind == 'ban' and note.file == use.file else []:
                start, end = max(lo, use.source_in_s), min(hi, use.source_out_s)
                if end - start > FRAME_S:
                    clashes.append(Clash(use, start, end, [note.line], f'inside "Do not use {_quote([(lo, hi)])}"'))
        allowing = [note for note in notes if note.kind == 'clip' and (note.section_id, note.file) == (use.section_id, use.file)]
        if not use.section_id or not any(note.explicit for note in allowing) or use.section_id in unsure:
            continue
        allowed = [pair for note in allowing for pair in note.ranges]
        left = _subtract([(use.source_in_s, use.source_out_s)], allowed)
        clashes += [Clash(use, a, b, sorted({note.line for note in allowing}), f'outside "Clip: {_quote(allowed)}"')
                    for a, b in left if b - a > FRAME_S]
    return clashes


def _load(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except ValueError as exc:
        raise ValueError(f'{path.name} is not valid JSON: {exc}') from exc


def check(project):
    root = Path(project)
    media_file = bin_path(root) if bin_path(root).exists() else root / 'media.json'
    meta, history, media = map(_load, (root / 'project.json', sequence_path(root, MAIN, EDITS), media_file))
    if not meta.get('script'):
        raise ValueError('project.json names no script')
    written = (root / meta['script']).read_text(encoding='utf-8')
    retold = root / RETOLD_MD
    cut = retold.read_text(encoding='utf-8') if meta.get('retell') and retold.exists() else written
    if heading_lines(written) != heading_lines(cut):
        raise ValueError(f"{meta['script']} and {RETOLD_MD} have different headings")
    sections = parse_sections(cut, normalize_script(cut)[0])
    titles = {section.id: section.title for section in sections}
    assets = {entry['id']: entry['asset'] for entry in media['entries']}
    files = {asset['filename'] for asset in assets.values()}
    notes, unparsed = parse_notes(written, {section.heading_index: section.id for section in sections}, files)
    if not notes and not unparsed:
        return ['no notes found'], 0
    named = {note.file for note in notes if note.explicit}
    clips, copying = shown_clips(history['ops'][:history['cursor']])
    uses, unchecked = sort_clips(clips, titles, assets, named)
    unchecked += [Unchecked(f'edit {step_id}', 'it copied screencast clips, the copies are not checked') for step_id in copying]
    unchecked += [Unchecked(file, 'Clip notes that name no file mark single paragraphs, the outside check skips them')
                  for file in sorted({note.file for note in notes if note.kind == 'clip' and not note.explicit})]
    unchecked += [Unchecked(f"{meta['script']}:{note.line}", 'this Clip note is not under a section of the cut, Clip range not checked')
                  for note in notes if note.explicit and note.section_id is None]
    unsure = ({note.section_id for note in unparsed if note.kind == 'clip'}
              & {note.section_id for note in notes if note.explicit})
    unchecked += [Unchecked(title, 'an unparsed Clip note turns off the outside check for this section')
                  for section_id, title in titles.items() if section_id in unsure]
    clashes = find_clashes(notes, unsure, uses)
    lines = []
    for clash in clashes:
        used, bad = _span(clash.use.source_in_s, clash.use.source_out_s), _span(clash.start_s, clash.end_s)
        lines.append(' | '.join([f"clash: {meta['script']}:{','.join(map(str, clash.lines))}", _place(clash.use.section_id, titles),
                                 clash.use.file, f'uses {used}', *([bad] if bad != used else []), clash.rule]))
    for note in unparsed:
        text = ' '.join(note.text.split())
        lines.append(f"unparsed: {meta['script']}:{note.line} | {text if len(text) <= 100 else text[:99] + '…'} | {note.reason}")
    lines += [f'unchecked: {item.what} | {item.reason}' for item in unchecked]
    lines.append(f'{len(clashes)} clashes, {len(unparsed)} unparsed notes, {len(unchecked)} unchecked')
    return lines, 1 if clashes else 0
