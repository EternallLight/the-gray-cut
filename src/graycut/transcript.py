from dataclasses import replace
from bisect import bisect_left
from itertools import groupby

from .models import middle
from .sequences import EDITED_SCRIPT, EDITED_TRANSCRIPT, MAIN, sequence_path
from .store import atomic_write
from .timeutil import snap
from .words import joint_voice, output_words, source_words


class CorrectionSourceChanged(ValueError):
    pass


def validate_correction(correction, ctx):
    aid = correction.get('asset_id')
    if aid not in ctx.spoken_by_asset:
        raise ValueError('Correction references an unknown source')
    lo, hi = correction.get('word_lo'), correction.get('word_hi')
    if type(lo) is not int or type(hi) is not int or not 0 <= lo < hi:
        raise ValueError('Correction requires a nonempty word range')
    text = correction.get('text')
    if not isinstance(text, str) or not text.strip() or len(text) > 12000:
        raise ValueError('Correction must contain 1–12000 characters')
    if correction.get('scripted'):
        if correction.get('script_sha') not in (None, ctx.script_sha):
            raise ValueError('The script changed after this cue correction')
        words = correction_words(ctx.corrected.get(aid, []), correction)
    else:
        if not ctx.source_generation or hi > len(ctx.spoken_by_asset[aid]):
            raise ValueError('Correction is outside the source transcript')
        words = ctx.spoken_by_asset[aid][lo:hi]
    original = ' '.join(w.text.strip() for w in words)
    if not words or original != correction.get('original'):
        raise CorrectionSourceChanged('Correction no longer matches its original words')


def correction_words(words, correction):
    return [w for w in words if correction['word_lo'] <= w.idx < correction['word_hi']
            and correction['source_start'] <= w.start and w.end <= correction['source_end']]


DASHES = ('-', '–', '—')


def changed_words(ctx, cue, words, text, corrections):
    heard = [w.original_words or (w,) for w in words]
    scripted = {(w.idx, w.start): w for w in ctx.corrected[cue['asset_id']]} if cue['scripted'] else {}

    def takes_gap(right, edge_changed):
        if not scripted:
            return False
        before, after = heard[right - 1][-1], heard[right][0]
        start, end = scripted[before.idx, before.start].char_hi, scripted[after.idx, after.start].char_lo
        gap = ctx.span_by_id[cue['span_id']].text[start:end]
        if start > end or gap.isspace():
            return False
        if gap.startswith('-'):
            return True
        pause = gap == '—' or gap != gap.strip() in DASHES
        return edge_changed and (not pause or any(dash in word for word in new[i:j] for dash in DASHES))

    shown, new = [w.text.split() for w in words], text.split()
    a, b, i, j = 0, len(words), 0, len(new)
    while a < b and new[i:j][:len(shown[a])] == shown[a]:
        i += len(shown[a])
        a += 1
    while a < b and new[i:j][-len(shown[b - 1]):] == shown[b - 1]:
        b -= 1
        j -= len(shown[b])
    while True:
        chosen = [original for originals in heard[a:b] for original in originals]
        lo = min((w.idx for w in chosen), default=0)
        hi = max((w.idx + 1 for w in chosen), default=0)
        touched = [c for c in corrections if c['word_lo'] < hi and lo < c['word_hi']]
        empty = a == b or i == j
        if a > 0 and (empty or any(c['word_lo'] < lo for c in touched)
                      or takes_gap(a, new[i:j][:len(shown[a])] != shown[a])):
            a -= 1
            i -= len(shown[a])
        elif b < len(words) and (empty or any(c['word_hi'] > hi for c in touched)
                                  or takes_gap(b, new[i:j][-len(shown[b - 1]):] != shown[b - 1])):
            j += len(shown[b])
            b += 1
        else:
            return {'word_lo': lo, 'word_hi': hi, 'source_start': min(w.start for w in chosen),
                    'source_end': max(w.end for w in chosen), 'text': ' '.join(new[i:j])}


def merge_correction(current, change):
    def overlaps(c):
        return (c['asset_id'] == change['asset_id']
                and bool(c.get('scripted')) == bool(change.get('scripted'))
                and c['word_lo'] < change['word_hi'] and change['word_lo'] < c['word_hi']
                and (not change.get('scripted') or c['source_start'] < change['source_end']
                     and change['source_start'] < c['source_end']))
    conflicting = [c for c in current if overlaps(c)]
    if any(c['word_lo'] < change['word_lo'] or c['word_hi'] > change['word_hi'] for c in conflicting):
        raise ValueError('Edit the complete corrected phrase, including its original anchors')
    return [c for c in current if not overlaps(c)] + [change]


def script_projection(ctx, corrections):
    from .script_norm import MD_LEADERS, normalize_script
    changes = {}
    for correction in corrections:
        if not correction.get('scripted'):
            continue
        words = correction_words(ctx.corrected[correction['asset_id']], correction)
        span_ids = {word.span_id for word in words}
        if len(span_ids) != 1:
            raise ValueError('A script cue correction must stay within one sentence')
        sid = words[0].span_id
        lo, hi = min(w.char_lo for w in words), max(w.char_hi for w in words)
        span = ctx.span_by_id.get(sid)
        if span is None or not 0 <= lo < hi <= len(span.text):
            raise ValueError('This script cue has no stable text anchors; reprocess before correcting it')
        previous = changes.setdefault(sid, [])
        overlap = [item for item in previous if item[0] < hi and lo < item[1]]
        if any(start < lo or end > hi for start, end, _ in overlap):
            raise ValueError('Correct the complete overlapping script phrase')
        changes[sid] = [item for item in previous if item not in overlap] + [(lo, hi, correction['text'])]
    spans = list(ctx.span_by_id.values())
    if not changes:
        return spans, list(ctx.tokens), changes
    projected, tokens = [], []
    for span in spans:
        start = len(tokens)
        if span.span_id not in changes:
            tokens += [replace(token, idx=start + i) for i, token in enumerate(ctx.tokens[span.lo:span.hi])]
            projected.append(replace(span, lo=start, hi=len(tokens)))
            continue
        text = span.text
        for lo, hi, replacement in sorted(changes[span.span_id], reverse=True):
            text = text[:lo] + replacement + text[hi:]
        pieces, words = normalize_script('\\' + text if text[:1] in MD_LEADERS else text)
        if not words:
            raise ValueError('A corrected script sentence must contain narration')
        offsets, cursor = {}, 0
        for piece in pieces:
            at = text.find(piece.text, cursor)
            if at < 0:
                raise ValueError('Use plain narration text when correcting a script cue')
            offsets[piece.span_id] = at
            cursor = at + len(piece.text)
        for word in words:
            offset = offsets[word.sent_idx]
            tokens.append(replace(word, idx=len(tokens), section_idx=span.section_idx, sent_idx=span.span_id,
                                  char_lo=word.char_lo + offset, char_hi=word.char_hi + offset))
        projected.append(replace(span, text=text, lo=start, hi=len(tokens),
                                 end_punct=text[-1] if text[-1] in '.!?' else span.end_punct))
    return projected, tokens, changes


def corrected_stream(ctx, corrections):
    if ctx.source_generation:
        return source_words(ctx.spoken_by_asset, corrections)
    streams = {aid: list(words) for aid, words in ctx.corrected.items()}
    for correction in corrections:
        aid = correction['asset_id']
        originals = correction_words(ctx.corrected[aid], correction)
        chosen = {(w.idx, w.start, w.end) for w in originals}
        replacement = replace(originals[0], text=correction['text'], end=originals[-1].end,
                              char_lo=-1, char_hi=-1, precise=False, original_words=tuple(originals),
                              anchor_midpoints=(), voiced=joint_voice(originals[0], originals[-1]),
                              hyphen_next=originals[-1].hyphen_next)
        streams[aid] = [w for w in streams[aid] if (w.idx, w.start, w.end) not in chosen] + [replacement]
        streams[aid].sort(key=lambda w: (w.start, w.idx))
    spans, tokens, changes = script_projection(ctx, corrections)
    if changes:
        by_id = {s.span_id: s for s in spans}

        def map_word(word):
            originals = word.original_words or (word,)
            lo, hi = min(w.char_lo for w in originals), max(w.char_hi for w in originals)
            edits = changes.get(word.span_id, [])
            shift = sum(len(text) - (end - start) for start, end, text in edits if end <= lo)
            overlap = [(start, end, text) for start, end, text in edits if start < hi and lo < end]
            new_lo, new_hi = lo + shift, hi + shift
            if overlap:
                start, end, text = min(overlap)
                new_lo = start + sum(len(t) - (b - a) for a, b, t in edits if b <= start)
                new_hi = new_lo + len(text)
            span = by_id[word.span_id]
            matches = new_lo >= 0 and span.text[new_lo:new_hi] == word.text
            index = next((t.idx for t in tokens[span.lo:span.hi] if t.char_hi > new_lo), span.hi - 1)
            return replace(word, char_lo=new_lo if matches else -1, char_hi=new_hi if matches else -1,
                           display_idx=index, precise=word.precise and matches,
                           original_words=tuple(map_word(original) for original in word.original_words))

        streams = {aid: [map_word(word) for word in words] for aid, words in streams.items()}
    return streams


def cues(segments, streams, timebase=30, *, records=None):
    by_id = {s.seg_id: s for s in segments}
    if records is None:
        records = output_words(segments, streams, timebase)
    indexed = {}
    result = []
    for (seg_id, sentence), group in groupby(records, key=lambda w: (w['seg_id'], w.get('sentence_key', w['span_id']))):
        words = list(group)
        segment = by_id[seg_id]
        indices = [w.get('source_lo', w.get('anchor_idx', w['script_idx'])) for w in words]
        end_indices = [w.get('source_hi', w.get('correction_hi', w.get('anchor_idx', w['script_idx']) + 1)) for w in words]
        lo_idx, hi_idx = min(indices), max(end_indices)
        if segment.asset_id not in indexed:
            originals = [original for word in streams[segment.asset_id]
                         for original in (word.original_words or (word,))]
            indexed[segment.asset_id] = sorted(enumerate(originals), key=lambda item: item[1].idx)
        stream = indexed[segment.asset_id]
        start = bisect_left(stream, lo_idx, key=lambda item: item[1].idx)
        end = bisect_left(stream, hi_idx, key=lambda item: item[1].idx)
        selected = [word for _, word in sorted(stream[start:end])]
        lo, hi = snap(segment.source_in_s, segment.source_out_s, timebase)
        if hasattr(segment, 'timeline_duration_frames'):
            lo, hi = segment.source_in_s*timebase, segment.source_out_s*timebase
        selected = [w for w in selected if lo / timebase <= middle(w) < hi / timebase]
        if not selected:
            continue
        result.append({'id': f'{seg_id}:{sentence}:{lo_idx}:{hi_idx}',
                       'seg_id': seg_id, 'asset_id': segment.asset_id,
                       'span_id': words[0]['span_id'], 'word_lo': lo_idx, 'word_hi': hi_idx,
                       'start_ms': words[0]['start_ms'], 'end_ms': words[-1]['end_ms'],
                       'source_start': selected[0].start, 'source_end': selected[-1].end,
                       'text': ' '.join(w['text'] for w in words), 'scripted': segment.kind == 'speech'})
    return result


def estimated_cues(script):
    from .broll_sections import parse_sections
    from .script_norm import normalize_script
    from .visual_brief import estimate_times
    spans = normalize_script(script)[0]
    times = estimate_times(parse_sections(script, spans), spans)
    return [{'id': f'estimated:{span.span_id}', 'seg_id': '', 'asset_id': '', 'span_id': span.span_id,
             'start_ms': round(times[span.span_id][0] * 1000), 'end_ms': round(times[span.span_id][1] * 1000),
             'source_start': 0, 'source_end': 0, 'text': span.text, 'estimated': True}
            for span in spans if span.span_id in times]


def write_edited_transcript(project, revision, segments, streams, *, rows=None, sequence=MAIN):
    if rows is None:
        rows = cues(segments, streams)
    text = f'# Edited transcript\n\nGenerated from edit history revision {revision}. Edit cues in the app to save changes.\n\n'
    text += '\n\n'.join(f"**{row['start_ms'] / 1000:.2f}s** {row['text']}" for row in rows) + '\n'
    atomic_write(sequence_path(project, sequence, EDITED_TRANSCRIPT), text)


def write_edited_script(project, revision, spans, *, sequence=MAIN):
    text = f'# Edited script\n\nGenerated from edit history revision {revision}. Edit cues in the app; use Reprocess for changes to the original script.\n\n'
    text += ''.join(span.text + ('\n\n' if span.para_end else ' ') for span in spans).strip() + '\n'
    atomic_write(sequence_path(project, sequence, EDITED_SCRIPT), text)
