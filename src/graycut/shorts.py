import copy
import hashlib
import json
import re
import threading
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path
from types import SimpleNamespace

from . import trim
from .ai_edit import _tool
from .ai_provider import run_provider
from .models import voice
from .scorer import ScoringContext
from .store import atomic_write
from .tracks import narration_segments, semantic_origin
from .transcript import corrected_stream, validate_correction
from .words import output_words, source_words

MIN_FRAMES = 450
MAX_FRAMES = 5400
MAX_IDEAS = 8
MAX_SUBMISSIONS = 8
IDEAS_FILE = ('shorts', 'ideas.json')
FPS = 30
FILL_STATUSES = ('placed', 'nothing', 'failed', 'cancelled')
CAMERA_STATUSES = ('framed', 'nothing', 'stale', 'failed', 'cancelled')
WORDS_CHANGED = ('The words under this idea changed since Find shorts (a script, dictionary or transcription change). '
                 'Run Find shorts again.')

FIND_PROMPT = (
    "You choose ideas for vertical shorts, 15 to 180 seconds long, from a finished long video. "
    "Each idea is one or more pieces in the video's order; a piece is a run of whole sentences, "
    "named by its first and last sentence number. A piece may start only at a sentence flagged S "
    "and end only at one flagged E, and cannot cross a muted-narration line. Each idea must stand "
    "alone: a strong first sentence, a complete thought, a clear end. Return 1 to 8 ideas through "
    "shorts_ideas. Its reply is the verdict: fix every error and submit again until it is valid, then stop.")


@dataclass(frozen=True)
class Sentence:
    number: int | None
    block: int
    text: str
    start_ms: int
    end_ms: int
    clips: tuple
    first_word: tuple
    last_word: tuple
    span_id: int | None = None
    start_edge: float | None = None
    end_edge: float | None = None


def audible_narration(layout, segments):
    if layout is None:
        return [(segment, True) for segment in segments]
    tracks = {t['id']: t for t in layout['tracks']}
    clips = [c for c in layout['clips'] if c['kind'] == 'audio' and semantic_origin(c)['kind'] == 'segment']
    return [(segment, not clip['suppressed'] and not tracks[clip['track_id']]['muted'])
            for segment, clip in zip(narration_segments(layout, segments), clips)]


def narration_sentences(layout, segments, streams, intro_assets):
    narration = audible_narration(layout, segments)
    tagged = []
    for index, (segment, _) in enumerate(narration):
        tagged.append(copy.copy(segment))
        tagged[-1].seg_id = str(index)
    origins = {}
    records = output_words(tagged, streams, FPS, origins=origins)
    reach = {}
    for record in records:
        i = int(record['seg_id'])
        lo, hi = reach.get(i, (record['start_ms'], record['end_ms']))
        reach[i] = (min(lo, record['start_ms']), max(hi, record['end_ms']))
    heard = sorted(span for i, span in reach.items() if narration[i][1])
    if any(later[0] < earlier[1] for earlier, later in zip(heard, heard[1:])):
        raise ValueError("Two narration clips speak at the same time. Mute or move one of them, then find shorts again.")
    under = {i for i, (lo, hi) in reach.items() if not narration[i][1] and any(lo < b and a < hi for a, b in heard)}
    records = [r for r in records if int(r['seg_id']) not in under]

    def key(record):
        if record.get('sentence_key') is not None:
            return ('key', record['sentence_key'])
        if record['span_id'] is not None:
            return ('span', record['span_id'])
        return ('clip', record['seg_id'])

    sentences, number, block, skipped = [], 0, 0, False
    for _, group in groupby(records, key):
        words = list(group)
        clips = tuple(dict.fromkeys(int(w['seg_id']) for w in words))
        offered = all(narration[i][1] and narration[i][0].asset_id not in intro_assets for i in clips)
        if not offered:
            skipped = True
            continue
        if skipped and number:
            block += 1
        skipped = False
        number += 1
        first, last = origins[id(words[0])], origins[id(words[-1])]
        first_asset = narration[int(words[0]['seg_id'])][0].asset_id
        last_asset = narration[int(words[-1]['seg_id'])][0].asset_id
        sentences.append(Sentence(number, block, ' '.join(w['text'] for w in words), words[0]['start_ms'],
                                  words[-1]['end_ms'], clips, (first_asset, first.start, first.end),
                                  (last_asset, last.start, voice(last)[1]), words[0]['span_id']))
    return sentences


def refuse_narration(layout, segments, assets, intro_assets):
    from_take = False
    for segment, audible in audible_narration(layout, segments):
        asset = assets.get(segment.asset_id)
        external = segment.kind == 'external' or asset is None or asset.is_external
        if external and audible and segment.asset_id not in intro_assets:
            name = asset.filename if asset is not None else segment.asset_id
            return f"Part of the narration comes from {name}, not from a take. Find shorts reads only talking-head takes."
        from_take = from_take or not external
    return None if from_take else "This sequence has no talking-head pieces."


def take_envelope(asset, spoken):
    return trim._envelope(ScoringContext(spoken_by_asset={asset.id: spoken}, tokens=[], span_by_id={},
                                         assets={asset.id: asset}), asset.id)


def _pick(env, lo, hi, prefer, side):
    if env is None:
        return None
    legal = [k / FPS for k in range(int(lo * FPS) - 1, int(hi * FPS) + 2)
             if lo <= k / FPS <= hi and trim._loudness(env, k / FPS, side) <= trim.SILENCE_DB]
    return min(legal, key=lambda t: (abs(t - prefer), t), default=None)


def start_edge(env, spoken, word_start):
    before = [w.end for w in spoken if w.end <= word_start + 0.001]
    return _pick(env, max(before, default=0.0), word_start, word_start - trim.PRE_ROLL_MS / 1000, 'in')


def end_edge(env, spoken, word_end, duration):
    after = [w.start for w in spoken if w.start >= word_end - 0.001]
    return _pick(env, word_end, min(after, default=duration), word_end + trim.POST_PERIOD_MS / 1000, 'out')


def sentence_edges(sentences, spoken_by_asset, envelopes, durations):
    out = []
    for s in sentences:
        aid, word_start, _ = s.first_word
        last_aid, _, word_end = s.last_word
        out.append(replace(s, start_edge=start_edge(envelopes.get(aid), spoken_by_asset.get(aid, []), word_start),
                           end_edge=end_edge(envelopes.get(last_aid), spoken_by_asset.get(last_aid, []), word_end,
                                             durations[last_aid])))
    return out


def _clock(ms):
    tenths = round(ms / 100)
    return f"{tenths // 600}:{tenths % 600 / 10:04.1f}"


def prompt_lines(sentences):
    lines = []
    for previous, s in zip([None, *sentences], sentences):
        if previous is not None and previous.block != s.block:
            lines.append('-- muted narration: a piece cannot cross this line --')
        flags = ('S' if s.start_edge is not None else '') + ('E' if s.end_edge is not None else '') or '-'
        lines.append(f"{s.number} | {_clock(s.start_ms)} | {(s.end_ms - s.start_ms) / 1000:.1f} s | {flags} | {s.text}")
    return '\n'.join(lines)


def find_tool():
    string, integer = {"type": "string"}, {"type": "integer"}
    piece = {"type": "object", "properties": {"first": integer, "last": integer},
             "required": ["first", "last"], "additionalProperties": False}
    idea = {"type": "object", "properties": {"title": string, "hook": string, "reason": string,
                                             "pieces": {"type": "array", "items": piece}},
            "required": ["title", "hook", "reason", "pieces"], "additionalProperties": False}
    return _tool('shorts_ideas', "Submit 1 to 8 short ideas and get the verdict. Each piece is a run of whole "
                 "sentences by number. Fix every error and submit again until valid.",
                 {"ideas": {"type": "array", "items": idea}})


def range_frames(r):
    return max(1, round((r['source_out_s'] - r['source_in_s']) * FPS / r['speed']))


def _nearest(sentences, n, block, has_edge):
    earlier = [s.number for s in sentences if s.number < n and s.block == block and has_edge(s)]
    later = [s.number for s in sentences if s.number > n and s.block == block and has_edge(s)]
    return [*earlier[-1:], *later[:1]]


def _edge_error(sentences, s, side, assets):
    is_start = side == 'start'
    aid = (s.first_word if is_start else s.last_word)[0]
    words = s.text.split()
    quoted = ' '.join(words[:3] if is_start else words[-3:])
    near = _nearest(sentences, s.number, s.block,
                    (lambda x: x.start_edge is not None) if is_start else (lambda x: x.end_edge is not None))
    verb = 'start' if is_start else 'end'
    if len(near) == 2:
        tail = f"The nearest sentences that can {verb} one are {near[0]} and {near[1]}."
    elif near:
        tail = f"The nearest sentence that can {verb} one is {near[0]}."
    else:
        tail = f"No sentence in this part can {verb} one."
    where = 'before' if is_start else 'after'
    return (f"Sentence {s.number} cannot {verb} a piece: there is no quiet frame {where} “{quoted}” in "
            f"{assets[aid].filename}. {tail}")


def _ranges(sentences, narration):
    indices = sorted({i for s in sentences for i in s.clips},
                     key=lambda i: (getattr(narration[i][0], 'timeline_start_frame', i), i))
    ranges = []
    for i in indices:
        seg = narration[i][0]
        ranges.append({"asset_id": seg.asset_id, "span_id": seg.span_id, "kind": seg.kind, "seg_id": seg.seg_id,
                       "source_in_s": seg.source_in_s, "source_out_s": seg.source_out_s,
                       "speed": getattr(seg, 'timeline_speed', 1.0)})
    ranges[0]["source_in_s"] = sentences[0].start_edge
    ranges[-1]["source_out_s"] = sentences[-1].end_edge
    for r in ranges:
        if r["speed"] != 1:
            r["speed"] = (r["source_out_s"] - r["source_in_s"]) * FPS / range_frames(r)
    return ranges


def _is_number(value):
    return type(value) is int


def resolve_ideas(ideas, sentences, narration, assets):
    errors = []
    by_number = {s.number: s for s in sentences}

    def fail(i, j, text):
        errors.append({"idea": i, "piece": j, "error": text})

    if not isinstance(ideas, list) or not 1 <= len(ideas) <= MAX_IDEAS:
        fail(None, None, f"Submit 1 to {MAX_IDEAS} ideas.")
        return None, errors
    resolved = []
    for i, idea in enumerate(ideas, 1):
        before = len(errors)
        if not isinstance(idea, dict):
            fail(i, None, "An idea must be an object with title, hook, reason and pieces.")
            continue
        for field in ('title', 'hook', 'reason'):
            if not isinstance(idea.get(field), str) or not idea[field].strip():
                fail(i, None, f"Idea {i} needs a {field}.")
        pieces = idea.get('pieces')
        if not isinstance(pieces, list) or not pieces:
            fail(i, None, f"Idea {i} needs at least one piece.")
            continue
        spans = []
        for j, piece in enumerate(pieces, 1):
            a, b = (piece.get('first'), piece.get('last')) if isinstance(piece, dict) else (None, None)
            if not (_is_number(a) and _is_number(b) and a in by_number and b in by_number):
                fail(i, j, f"Piece {j} must name sentence numbers from 1 to {len(sentences)}.")
                spans.append(None)
            elif a > b:
                fail(i, j, f"Piece {j} starts at sentence {a}, after it ends at sentence {b}.")
                spans.append(None)
            else:
                spans.append((a, b))
        for j in range(1, len(spans)):
            if spans[j - 1] and spans[j] and spans[j - 1][1] >= spans[j][0]:
                fail(i, j + 1, f"Piece {j + 1} starts at sentence {spans[j][0]}, before piece {j} ends at sentence "
                               f"{spans[j - 1][1]}. Pieces keep the video's order and do not overlap.")
        out = []
        for j, span in enumerate(spans, 1):
            if span is None:
                continue
            chosen = [by_number[n] for n in range(span[0], span[1] + 1)]
            if len({s.block for s in chosen}) > 1:
                fail(i, j, f"Sentences {span[0]} to {span[1]} cross muted narration. Split the piece at the muted part.")
                continue
            ok = True
            if chosen[0].start_edge is None:
                fail(i, j, _edge_error(sentences, chosen[0], 'start', assets))
                ok = False
            if chosen[-1].end_edge is None:
                fail(i, j, _edge_error(sentences, chosen[-1], 'end', assets))
                ok = False
            if not ok:
                continue
            ranges = _ranges(chosen, narration)
            if any(r['source_in_s'] >= r['source_out_s'] for r in ranges):
                fail(i, j, f"Piece {j} has no sound left between its edges.")
                continue
            out.append({"first": span[0], "last": span[1], "text": ' '.join(s.text for s in chosen), "ranges": ranges})
        if len(errors) > before:
            continue
        frames = sum(range_frames(r) for piece in out for r in piece['ranges'])
        if not MIN_FRAMES <= frames <= MAX_FRAMES:
            fail(i, None, f"Idea {i} is {frames / FPS:.2f} s long; a short must be 15 to 180 s.")
            continue
        resolved.append({"title": idea['title'].strip(), "hook": idea['hook'].strip(),
                         "reason": idea['reason'].strip(), "frames": frames, "pieces": out})
    return (None, errors) if errors else (resolved, errors)


def digest_context(source, source_generation):
    return SimpleNamespace(spoken_by_asset=source.st.spoken_by_asset, corrected=source.st.corrected,
                           script_sha=source.st.script_sha, source_generation=source_generation,
                           span_by_id=source.span_by_id, tokens=source.st.tokens)


def _inside(value, r):
    return r['source_in_s'] <= value < r['source_out_s']


def word_digest(ctx, ranges, corrections):
    base = source_words(ctx.spoken_by_asset) if ctx.source_generation else ctx.corrected
    kept = [[[w.idx, w.span_id, w.text.strip(), round(w.start, 3), round(w.end, 3)]
             for w in base.get(r['asset_id'], []) if _inside((w.start + w.end) / 2, r)] for r in ranges]
    fixes = [dict(fix, script_sha=ctx.script_sha) if fix.get('scripted') else dict(fix) for fix in corrections]
    fixed = None
    for index, fix in enumerate(fixes):
        try:
            validate_correction(fix, ctx)
        except ValueError:
            fixed = ["stale", index]
            break
    if fixed is None:
        try:
            stream = corrected_stream(ctx, fixes)
        except ValueError:
            fixed = ["stale", len(fixes)]
        else:
            fixed = [[w.text.strip() for w in stream.get(r['asset_id'], []) if _inside(w.start, r)] for r in ranges]
    payload = json.dumps({"words": kept, "fixed": fixed}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def overlapping_corrections(corrections, ranges):
    return [copy.deepcopy(c) for c in corrections
            if any(r['asset_id'] == c['asset_id'] and c['source_start'] < r['source_out_s']
                   and r['source_in_s'] < c['source_end'] for r in ranges)]


def run_cost(result):
    cost = result.get('total_cost_usd')
    if type(cost) in (int, float):
        return {"usd": float(cost)}
    usage = result.get('usage') or {}
    if 'inputTokens' in usage:
        return {"input_tokens": usage['inputTokens'], "output_tokens": usage.get('outputTokens')}
    if usage:
        return {"input_tokens": sum(usage.get(k) or 0 for k in
                                    ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens')),
                "output_tokens": usage.get('output_tokens')}
    return {}


def _path(project):
    return Path(project).joinpath(*IDEAS_FILE)


def _check(data):
    if not isinstance(data, dict) or data.get('schema_version') != 1:
        raise ValueError('unknown schema_version')
    if not isinstance(data.get('runs'), list) or not isinstance(data.get('ideas'), list):
        raise ValueError('runs and ideas must be lists')
    for run in data['runs']:
        if not isinstance(run, dict) or not isinstance(run.get('id'), str) or not isinstance(run.get('cost'), dict):
            raise ValueError('a run needs an id and a cost')
    for idea in data['ideas']:
        if not isinstance(idea, dict) or not all(isinstance(idea.get(k), str) for k in ('id', 'run', 'title', 'hook')):
            raise ValueError('an idea needs an id, run, title and hook')
        if type(idea.get('frames')) is not int or not MIN_FRAMES <= idea['frames'] <= MAX_FRAMES:
            raise ValueError('an idea must be 15 to 180 seconds long')
        if not isinstance(idea.get('pieces'), list) or not idea['pieces'] or not all(
                isinstance(p, dict) and isinstance(p.get('text'), str) and isinstance(p.get('ranges'), list) and p['ranges']
                for p in idea['pieces']):
            raise ValueError('an idea needs pieces with text and ranges')
        if not isinstance(idea.get('source'), dict) or not isinstance(idea.get('digest'), str):
            raise ValueError('an idea needs a source and a digest')
        if idea.get('built') is not None:
            _check_built(idea['built'])


def _check_built(built):
    if (not isinstance(built, dict) or not isinstance(built.get('sequence'), str)
            or not re.fullmatch(r'[a-f0-9]{12}', built['sequence']) or not isinstance(built.get('at'), str)):
        raise ValueError('built needs a sequence id and a time')
    fill = built.get('fill')
    if fill is not None and (
            not isinstance(fill, dict) or fill.get('status') not in FILL_STATUSES
            or type(fill.get('clips')) is not int or fill['clips'] < 0 or not isinstance(fill.get('cost'), dict)
            or not (fill.get('error') is None or isinstance(fill['error'], str)) or not isinstance(fill.get('at'), str)):
        raise ValueError('a fill needs a status, a clip count, a cost and a time')
    camera = built.get('camera')
    if camera is not None and (
            not isinstance(camera, dict) or camera.get('status') not in CAMERA_STATUSES
            or any(type(camera.get(k)) is not int or camera[k] < 0 for k in ('clips', 'shots'))
            or not isinstance(camera.get('cost'), dict) or not (camera.get('error') is None or isinstance(camera['error'], str))
            or not isinstance(camera.get('at'), str)):
        raise ValueError('a camera needs a status, clip and shot counts, a cost and a time')


_IDEAS_LOCK = threading.Lock()


def load_ideas(project):
    path = _path(project)
    if not path.exists():
        return {"schema_version": 1, "runs": [], "ideas": []}
    try:
        data = json.loads(path.read_text())
        _check(data)
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot load shorts/ideas.json; the file was preserved: {exc}") from exc
    return data


def save_ideas(project, data):
    _check(data)
    atomic_write(_path(project), data)


def new_id(prefix):
    return prefix + uuid.uuid4().hex[:12]


def now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def add_run(project, run, ideas, listed):
    with _IDEAS_LOCK:
        data = load_ideas(project)
        data = {**data, "runs": [*data['runs'], run],
                "ideas": [*(idea for idea in data['ideas'] if built_sequence(idea, listed)), *ideas]}
        save_ideas(project, data)
    return data


def ideas_reply(data, sequence, revision, listed):
    current = {"sequence": sequence, "revision": revision}
    last = data['runs'][-1] if data['runs'] else None
    return {"ideas": [{"id": idea['id'], "title": idea['title'], "hook": idea['hook'], "seconds": idea['frames'] / FPS,
                       "pieces": [{"text": p['text']} for p in idea['pieces']],
                       "older": idea['source']['sequence'] == sequence and idea['source'] != current,
                       "built": idea['built'] if built_sequence(idea, listed) else None} for idea in data['ideas']],
            "last_run": None if last is None else {k: last.get(k) for k in ('provider', 'model', 'at', 'cost')}}


def built_sequence(idea, sequence_ids):
    built = idea.get('built')
    return built['sequence'] if built and built['sequence'] in sequence_ids else None


def _on_disk(asset):
    from .render import SourceChangedError, _verify_sources
    try:
        _verify_sources([asset])
    except (SourceChangedError, OSError):
        return False
    return True


def refuse_build(idea, assets, ctx, source_generation, names):
    if sid := built_sequence(idea, names):
        return f"This idea is already built as “{names[sid]}”."
    for aid, sha in sorted(idea['takes'].items()):
        if aid not in assets:
            return f"The take {aid} is no longer in this project. Run Find shorts again."
        if assets[aid].sha256 != sha or not _on_disk(assets[aid]):
            return f"The take {assets[aid].filename} changed since Find shorts. Run Find shorts again."
    ranges = [r for piece in idea['pieces'] for r in piece['ranges']]
    if idea['source_generation'] != source_generation or word_digest(ctx, ranges, idea['corrections']) != idea['digest']:
        return WORDS_CHANGED
    return None


def short_start_op(idea, script_sha, source_generation, assets):
    from .edits import sequence_start_op
    from .models import EditSegment
    from .tracks import default_layout
    ranges = [r for piece in idea['pieces'] for r in piece['ranges']]
    segments = [EditSegment(r['asset_id'], r['span_id'] if r['kind'] == 'speech' else None, r['source_in_s'],
                            r['source_out_s'], 0, 0, 1.0, seg_id=f"short-{k}", kind=r['kind'], timeline_speed=r['speed'])
                for k, r in enumerate(ranges, 1)]
    fixes = [dict(fix, script_sha=script_sha) if fix.get('scripted') else copy.deepcopy(fix) for fix in idea['corrections']]
    takes = {aid: SimpleNamespace(sha256=sha) for aid, sha in idea['takes'].items()}
    op = sequence_start_op(SimpleNamespace(segments=segments, corrections=fixes, constraints=[]), None, takes,
                           script_sha, source_generation, keep_tracks=False)
    layout = default_layout(segments, [], assets, FPS)
    return {**op, 'layout': {**layout, 'baseline': layout}}


def _change_idea(project, match, change):
    with _IDEAS_LOCK:
        data = load_ideas(project)
        for idea in data['ideas']:
            if match(idea):
                change(idea)
                save_ideas(project, data)
                return True
    return False


def mark_built(project, idea_id, sequence_id):
    if not _change_idea(project, lambda idea: idea['id'] == idea_id,
                        lambda idea: idea.update(built={"sequence": sequence_id, "at": now(), "fill": None})):
        raise ValueError(f"No idea {idea_id} in this project.")


def record_fill(project, sequence_id, fill):
    if not _path(project).exists():
        return False
    return _change_idea(project, lambda idea: (idea.get('built') or {}).get('sequence') == sequence_id,
                        lambda idea: (idea['built'].update(fill={**fill, "at": now()}), idea['built'].pop('camera', None)))


def record_camera(project, sequence_id, camera):
    if not _path(project).exists():
        return False
    return _change_idea(project, lambda idea: (idea.get('built') or {}).get('sequence') == sequence_id,
                        lambda idea: idea['built'].update(camera={**camera, "at": now()}))


def combine_costs(costs):
    if costs and all('usd' in c for c in costs):
        return {"usd": sum(c['usd'] for c in costs)}
    if costs and all('input_tokens' in c for c in costs):
        outputs = [c.get('output_tokens') for c in costs]
        return {"input_tokens": sum(c['input_tokens'] for c in costs),
                "output_tokens": None if None in outputs else sum(outputs)}
    return {}
