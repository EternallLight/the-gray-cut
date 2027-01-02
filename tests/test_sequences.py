import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from graycut.edits import (EditContext, EditHistory, HistoryError, check_script_corrections, load_history,
                           replay_edits, sequence_start_op)
from graycut.broll_timeline import OverlayClip
from graycut.models import Asset, EditSegment
from graycut.script_norm import normalize_script
from graycut.sequences import FPS, MAIN, PER_SEQUENCE, load_sequences, save_sequences, sequence_path
from graycut.tracks import default_layout
from graycut.words import CorrectedWord

ID = '3f9c0a1b2c4d'


def entries(**extra):
    return [{'id': MAIN, 'name': 'Main', 'captions': {'on': False, 'style': 'default'}},
            {'id': ID, 'name': 'Short 1', 'width': 1080, 'height': 1920,
             'captions': {'on': False, 'style': 'default'}, **extra}]


class ResolverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_resolver_keeps_main_at_root_and_others_in_their_folder(self):
        for name in (*PER_SEQUENCE, 'broll/runs/x/result.json'):
            self.assertEqual(sequence_path(self.root, MAIN, name), self.root / name)
            self.assertEqual(sequence_path(self.root, ID, name), self.root / 'sequences' / ID / name)
        for name in ('cache/asr/x.json', 'bin.json', 'sources/x.json', 'chats/c.json'):
            self.assertEqual(sequence_path(self.root, MAIN, name), self.root / name)
            self.assertEqual(sequence_path(self.root, ID, name), self.root / name)

    def test_resolver_refuses_a_bad_id(self):
        for bad in ('../x', 'Main', ''):
            with self.assertRaises(ValueError):
                sequence_path(self.root, bad, 'edits.json')

    def test_missing_sequences_file_means_one_main(self):
        self.assertEqual([(e['id'], e['name']) for e in load_sequences(self.root)], [(MAIN, 'Main')])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_sequences_file_rules(self):
        main = entries()[0]
        broken = [
            list(reversed(entries())),
            [{**main, 'width': 1920, 'height': 1080}, entries()[1]],
            [{**main, 'size': [1920, 1080]}, entries()[1]],
            [{**main, 'size': {'width': 1920, 'height': 0, 'step': 1}}, entries()[1]],
            entries(fps={'num': 25, 'den': 1}),
            entries() + [entries()[1]],
            entries(name='  '),
            entries(name='x' * 101),
            entries(captions={'on': 'yes', 'style': 'default'}),
        ]
        for value in broken:
            (self.root / 'sequences.json').write_text(json.dumps({'schema_version': 1, 'sequences': value}))
            with self.assertRaises(ValueError):
                load_sequences(self.root)
        save_sequences(self.root, entries())
        self.assertEqual(load_sequences(self.root), [{**item, 'fps': FPS} for item in entries()])

    def test_only_the_resolver_names_per_sequence_files(self):
        names = ('edits.json', 'edits.required', 'edits.lock', 'transcript.edited.md', 'script.edited.md',
                 'first-cut.json', 'coverage.json', 'feedback.json', 'reviewed.json', 'qa_report.json')
        for path in (Path(__file__).parent.parent / 'src' / 'graycut').glob('*.py'):
            if path.name == 'sequences.py':
                continue
            text = path.read_text()
            for name in names:
                for quote in ("'", '"'):
                    self.assertFalse(f'{quote}{name}{quote}' in text, f'{path.name} names {name}')


SCRIPT = 'First sentence. Second sentence. Third sentence.'


def take(sha='a' * 64):
    return Asset('1', '/takes/1.mp4', '1.mp4', 20, '30/1', '30/1', 30, 32, 32, 48000, 1, sha)


def context(script=SCRIPT, sha='a' * 64, sequence=ID, script_sha='sha', shift=0):
    spans, tokens = normalize_script(script)
    words = [CorrectedWord(i, '1', span.span_id, (i - shift) * 2, (i - shift) * 2 + 2, span.text, 0, len(span.text))
             for i, span in enumerate(spans)]
    words.append(CorrectedWord(len(words), '1', None, 10, 12, 'aside', 0, 5))
    return EditContext({'1': []}, {s.span_id: s for s in spans}, {'1': take(sha)}, corrected={'1': words},
                       tokens=tokens, script_sha=script_sha, sequence=sequence)


def base():
    return [EditSegment('1', i, i * 2, i * 2 + 2, 0, 0, 1, seg_id=str(i)) for i in range(3)]


def fix(script_sha='sha', original='First sentence.'):
    return {'asset_id': '1', 'word_lo': 0, 'word_hi': 1, 'scripted': True, 'script_sha': script_sha,
            'source_start': 0, 'source_end': 2, 'original': original, 'text': 'Fixed sentence.', 'reason': 'test'}


def opening(segments=None, corrections=(), constraints=(), layout=None, script_sha='sha'):
    state = replay_edits(segments if segments is not None else base(), [], context(sequence=MAIN))
    state = replace(state, corrections=list(corrections), constraints=list(constraints))
    op = sequence_start_op(state, context(sequence=MAIN), state.assets, script_sha, None, keep_tracks=False)
    return {**op, 'id': 1, 'layout': layout}


def write_history(root, ops, sequence):
    path = sequence_path(root, sequence, 'edits.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'schema_version': 1, 'ops': ops, 'cursor': len(ops),
                                'next_id': len(ops) + 1, 'revision': len(ops)}))


class OpeningStepTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def replay(self, op, **kwargs):
        state = replay_edits(base(), [op], context(**kwargs))
        return state, state.log[0]

    def test_opening_step_only_first_and_never_in_main(self):
        start = opening()
        mark = {'id': 2, 'kind': 'mark', 'seg_id': '0', 'mark': 'needs-review'}
        write_history(self.root, [{**mark, 'id': 1}, {**start, 'id': 2}], ID)
        with self.assertRaises(HistoryError):
            load_history(self.root, ID)
        write_history(self.root, [start], MAIN)
        with self.assertRaises(HistoryError):
            load_history(self.root, MAIN)
        write_history(self.root, [{**mark, 'id': 1}], ID)
        with self.assertRaisesRegex(HistoryError, 'no opening step'):
            load_history(self.root, ID)
        write_history(self.root, [start, mark], ID)
        self.assertEqual(load_history(self.root, ID).ops[0]['kind'], 'sequence_start')

    def test_undo_stops_above_the_opening_step(self):
        history = EditHistory().append(opening())
        with self.assertRaisesRegex(HistoryError, 'Nothing to undo'):
            history.move(-1)
        self.assertFalse(history.status()['can_undo'])
        history = history.append({'kind': 'mark', 'seg_id': '0', 'mark': 'needs-review'})
        self.assertTrue(history.status()['can_undo'])

    def test_opening_step_leaves_out_a_changed_take_and_brings_it_back(self):
        layout = default_layout(base(), [], {'1': take()})
        op = opening(layout={**layout, 'baseline': layout}, constraints=[{'asset_id': '1', 'start': 0, 'end': 2}])
        state, entry = self.replay(op, sha='b' * 64)
        self.assertEqual((state.segments, state.constraints), ([], []))
        self.assertFalse([c for c in state.layout['clips'] if c['asset_id'] == '1'])
        self.assertEqual(entry['status'], 'applied')
        self.assertIn('Take 1.mp4 changed since this sequence was made; 3 piece(s) were left out.', entry['warnings'][0])
        state, entry = self.replay(op)
        self.assertEqual([s.seg_id for s in state.segments], ['0', '1', '2'])
        self.assertEqual(len(state.constraints), 1)
        self.assertEqual((entry['status'], entry['warnings']), ('applied', []))

    def test_opening_step_leaves_out_a_changed_take_used_only_by_a_placed_clip(self):
        state = replay_edits([], [], context(sequence=MAIN))
        state = replace(state, overlays=[OverlayClip('placed', '1', 0.0, 1.0, 0, 30, 1.0)])
        op = {**sequence_start_op(state, context(sequence=MAIN), state.assets, 'sha', None, keep_tracks=True), 'id': 1}
        state, entry = self.replay(op, sha='b' * 64)
        self.assertEqual((state.overlays, entry['status']), ([], 'applied'))
        self.assertIn('Take 1.mp4 changed since this sequence was made; 1 piece(s) were left out.', entry['warnings'][0])
        state, entry = self.replay(op)
        self.assertEqual(([c.clip_id for c in state.overlays], entry['warnings']), (['placed'], []))

    def test_opening_step_leaves_out_a_range_outside_its_take(self):
        op = opening()
        op['segments'][2]['source_out_s'] = 25
        state, entry = self.replay(op)
        self.assertEqual([s.seg_id for s in state.segments], ['0', '1'])
        self.assertIn('1 piece(s) were left out', entry['warnings'][0])

    def test_script_change_relinks_pieces_by_source_time(self):
        segments = base() + [EditSegment('1', 2, 10, 12, 0, 0, 1, seg_id='aside')]
        op = opening(segments, script_sha='old')
        state, entry = self.replay(op, script='Zero sentence. ' + SCRIPT, script_sha='new', shift=1)
        speech = [(s.seg_id, s.kind, s.span_id, s.source_in_s, s.source_out_s) for s in state.segments]
        self.assertEqual(speech, [('0', 'speech', 1, 0, 2), ('1', 'speech', 2, 2, 4), ('2', 'speech', 3, 4, 6),
                                  ('aside', 'source', None, 10, 12)])
        self.assertEqual(entry['warnings'], ['A piece of 1.mp4 at 00:10 no longer matches a script sentence; it stays '
                                             'as a plain source piece, so its sound mix and word fixes changed with it.'])

    def test_stale_word_fix_is_switched_off_not_an_error(self):
        state, entry = self.replay(opening(corrections=[fix('old')]), script_sha='new')
        self.assertEqual(state.corrections, [])
        self.assertEqual(entry['warnings'], ['The word fix “First sentence.” → “Fixed sentence.” no longer matches '
                                             'its words and is switched off.'])
        state, entry = self.replay(opening(corrections=[fix()]))
        self.assertEqual((len(state.corrections), entry['warnings']), (1, []))
        later = {'id': 2, 'kind': 'correct', 'source_generation': None, 'correction': fix('old')}
        state = replay_edits(base(), [opening(), later], context(script_sha='new'))
        self.assertEqual(state.log[1]['status'], 'orphaned')
        with self.assertRaisesRegex(HistoryError, 'The script changed after cue corrections'):
            check_script_corrections([later], 'new')
        moved = {**later, 'correction': fix(original='Other words.')}
        state = replay_edits(base(), [opening(), moved], context())
        self.assertEqual(state.log[1]['status'], 'orphaned')
        with self.assertRaises(HistoryError):
            replay_edits(base(), [{**moved, 'id': 1}], context(sequence=MAIN))

    def test_other_sequences_replay_without_graphics_facts(self):
        def facts(segs, overlays, layout, media, assets, graphics, timebase):
            return segs, overlays, layout, media, assets, True
        with patch('graycut.motion_graphics.apply_facts', side_effect=facts) as applied:
            state = replay_edits(base(), [opening()], replace(context(), graphics={'scenes': []}))
            self.assertFalse(state.behind)
            self.assertFalse(applied.called)
            state = replay_edits(base(), [], replace(context(sequence=MAIN), graphics={'scenes': []}))
            self.assertTrue(state.behind)


if __name__ == '__main__':
    unittest.main()
