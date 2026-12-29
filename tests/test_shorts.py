import json
import shutil
import tempfile
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from graycut import shorts
from graycut.models import Asset, EditSegment, SpokenToken
from graycut.server import RpcError
from graycut.shorts import (Sentence, add_run, digest_context, end_edge, load_ideas, narration_sentences,
                            refuse_narration, resolve_ideas, run_cost, start_edge, word_digest)
from graycut.words import CorrectedWord
from test_shorts_server import ShortsFixture, idea

ASSET = {'1': Asset('1', '/1.mp4', '1.mp4', 600, '30/1', '30/1', 30, 1920, 1080, 48000, 1, 'a' * 64)}


def server_inputs(test):
    return test.server._shorts_inputs()


def hand(lengths, *, blocks=None, starts=None, ends=None):
    narration, sentences, at = [], [], 0.0
    for n, length in enumerate(lengths, 1):
        segment = EditSegment('1', n, at, at + length, 0, 0, 1, seg_id=str(n), kind='speech')
        narration.append((segment, True))
        sentences.append(Sentence(n, (blocks or [0] * len(lengths))[n - 1], f'word{n} a b c', 0, 0, (n - 1,),
                                  ('1', at + 0.1, at + 0.2), ('1', at + length - 0.2, at + length - 0.1), n,
                                  at if starts is None or n in starts else None,
                                  at + length if ends is None or n in ends else None))
        at += length
    return sentences, narration


def errors(answer, sentences, narration):
    resolved, found = resolve_ideas(answer, sentences, narration, ASSET)
    return resolved, [e['error'] for e in found]


class SentenceTests(ShortsFixture):
    def offered(self):
        return [(s.number, s.block, s.text.split()[0]) for s in server_inputs(self).sentences]

    def test_split_sentence_across_adjacent_clips_is_offered_once(self):
        self.server.m_edits_apply({'op': dict(kind='split', seg_id='1', at_s=17.0)})
        self.edit('audio_enabled', clip_id='audio:segment:5', enabled=True)
        sentences = server_inputs(self).sentences
        self.assertEqual(len(sentences), 6)
        self.assertEqual(sentences[1].text, 'Eagle forest garden harbor.')
        self.assertEqual(len(sentences[1].clips), 2)
        words = [CorrectedWord(i, 'x', None, i * 1.0, i * 1.0 + 0.5, f'w{i}', -1, -1, sentence_key='x:0') for i in range(4)]
        words += [CorrectedWord(4, 'x', None, 4.0, 4.5, 'next', -1, -1, sentence_key='x:4')]
        segments = [EditSegment('x', None, 0, 2.2, 0, 0, 1, seg_id='a'), EditSegment('x', None, 2.2, 5, 0, 0, 1, seg_id='b')]
        found = narration_sentences(None, segments, {'x': words}, set())
        self.assertEqual([(s.text, s.clips) for s in found], [('w0 w1 w2 w3', (0, 1)), ('next', (1,))])

    def test_muted_track_and_disabled_clip_are_not_offered(self):
        self.server.m_edits_apply({'op': dict(kind='split', seg_id='0', at_s=6.0)})
        self.edit('audio_enabled', clip_id='audio:segment:2', enabled=False)
        self.edit('unlink', clip_id='segment:4')
        layout = self.server._last.layout
        start = next(c['start_frame'] for c in layout['clips'] if c['id'] == 'audio:segment:4')
        self.edit('move', clip_id='audio:segment:4', track_id='a2', start_frame=start)
        self.edit('track_settings', track_id='a2', muted=True)
        self.assertEqual(self.offered(), [(1, 0, 'Apple'), (2, 0, 'Eagle'), (3, 1, 'Mirror'), (4, 2, 'Umbrella')])
        self.edit('audio_enabled', clip_id='audio:segment:0:1', enabled=False)
        self.assertEqual(self.offered(), [(1, 0, 'Eagle'), (2, 1, 'Mirror'), (3, 2, 'Umbrella')])

    def test_narration_clips_playing_at_the_same_time_refuse(self):
        self.edit('unlink', clip_id='segment:1')
        self.edit('move', clip_id='audio:segment:1', track_id='a2', start_frame=30)
        with self.assertRaisesRegex(RpcError, 'Two narration clips speak at the same time'):
            server_inputs(self)
        self.edit('track_settings', track_id='a2', muted=True)
        self.assertEqual([s.text.split()[0] for s in server_inputs(self).sentences], ['Apple', 'Island', 'Mirror', 'Quarry', 'Umbrella'])
        self.assertEqual(server_inputs(self).sentences[0].text, 'Apple bread candle dragon.')

    def test_intro_sound_is_skipped_and_other_external_narration_refuses(self):
        intro = self.root / 'intro.mp4'
        intro.write_bytes(b'intro')
        shutil.rmtree(self.root / 'project')
        self.open([{'path': str(intro), 'role': 'intro'}])
        last = self.server._last
        self.assertIn('intro', [s.asset_id for s in last.segments])
        self.assertIsNone(refuse_narration(None, last.segments, last.assets, {'intro'}))
        self.assertEqual(len(server_inputs(self).sentences), 6)
        clip = self.root / 'voice.mp4'
        clip.write_bytes(b'voice')
        self.server.m_edits_apply({'kind': 'insert', 'after_seg_id': '0', 'path': str(clip)})
        last = self.server._last
        self.assertEqual(refuse_narration(last.layout, last.segments, last.assets, {'intro'}),
                         'Part of the narration comes from voice.mp4, not from a take. Find shorts reads only talking-head takes.')
        externals = [s for s in last.segments if s.asset_id in ('intro', 'voice')]
        self.assertEqual(refuse_narration(None, externals, last.assets, {'intro', 'voice'}),
                         'This sequence has no talking-head pieces.')

    def test_validator_rejects_a_hand_cut_in_speech_and_a_noisy_gap(self):
        self.continuous = (2,)
        self.loud_gaps = (4,)
        self.open()
        self.server.m_edits_apply({'op': dict(kind='split', seg_id='2', at_s=sentence_word(2, 2))})
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': '2'})
        snap = server_inputs(self)
        self.assertEqual(snap.sentences[2].text, 'kettle lemon.')
        _, found = errors([idea((3, 3))], snap.sentences, snap.narration)
        self.assertEqual(found, ['Sentence 3 cannot start a piece: there is no quiet frame before “kettle lemon.” in 1.mp4. '
                                 'The nearest sentences that can start one are 2 and 4.'])
        _, found = errors([idea((1, 2), (4, 4))], snap.sentences, snap.narration)
        self.assertEqual(found, ['Sentence 4 cannot end a piece: there is no quiet frame after “needle orange pepper.” in 1.mp4. '
                                 'The nearest sentences that can end one are 3 and 5.'])
        _, found = errors([idea((5, 6))], snap.sentences, snap.narration)
        self.assertEqual(found, ['Sentence 5 cannot start a piece: there is no quiet frame before “Quarry river silver” '
                                 'in 1.mp4. The nearest sentences that can start one are 4 and 6.'])

    def test_piece_cannot_cross_muted_narration(self):
        self.edit('audio_enabled', clip_id='audio:segment:2', enabled=False)
        snap = server_inputs(self)
        _, found = errors([idea((2, 3))], snap.sentences, snap.narration)
        self.assertEqual(found, ['Sentences 2 to 3 cross muted narration. Split the piece at the muted part.'])
        self.assertIn('-- muted narration: a piece cannot cross this line --', shorts.prompt_lines(snap.sentences))

    def test_ranges_come_from_the_narration_not_the_moved_picture(self):
        self.edit('unlink', clip_id='segment:1')
        self.edit('move', clip_id='segment:1', track_id='v2', start_frame=3000)
        start = next(c['start_frame'] for c in self.server._last.layout['clips'] if c['id'] == 'audio:segment:1')
        self.edit('move', clip_id='audio:segment:1', track_id='a2', start_frame=start + 3)
        clip = next(c for c in self.server._last.layout['clips'] if c['id'] == 'audio:segment:1')
        snap = server_inputs(self)
        resolved, found = errors([idea((1, 3))], snap.sentences, snap.narration)
        self.assertEqual(found, [])
        middle = resolved[0]['pieces'][0]['ranges'][1]
        self.assertEqual((middle['asset_id'], middle['source_in_s'], middle['source_out_s'], middle['speed'], middle['seg_id']),
                         (clip['asset_id'], clip['source_in_s'], clip['source_out_s'], clip['speed'], '1'))

    def test_outer_edges_move_into_the_pause_and_interior_cuts_stay(self):
        snap = server_inputs(self)
        resolved, _ = errors([idea((2, 4))], snap.sentences, snap.narration)
        ranges = resolved[0]['pieces'][0]['ranges']
        two, three, four = snap.sentences[1:4]
        self.assertEqual((ranges[0]['source_in_s'], ranges[-1]['source_out_s']), (two.start_edge, four.end_edge))
        self.assertAlmostEqual(two.start_edge, sentence_word(1, 0) - 0.1, places=3)
        self.assertAlmostEqual(four.end_edge, sentence_word(3, 3) + 2.0 + 0.24, delta=1 / 60)
        segments = {s.seg_id: s for s in self.server._last.segments}
        self.assertEqual((ranges[0]['source_out_s'], ranges[1]['source_in_s'], ranges[1]['source_out_s'], ranges[2]['source_in_s']),
                         (segments['1'].source_out_s, segments['2'].source_in_s, segments['2'].source_out_s, segments['3'].source_in_s))

    def test_digest_ignores_fixes_made_later_and_moves_with_the_words(self):
        snap = server_inputs(self)
        resolved, _ = errors([idea((1, 2))], snap.sentences, snap.narration)
        ranges = [r for p in resolved[0]['pieces'] for r in p['ranges']]
        source = self.server._source
        before = word_digest(digest_context(source, None), ranges, [])
        cue = self.server.m_transcript_get({})['cues'][0]
        self.server.m_transcript_correct({'id': cue['id'], 'text': 'Apple bread candles dragon.',
                                          'revision': self.server._session.history.revision})
        fix = self.server._last.corrections[-1]
        self.assertEqual(word_digest(digest_context(self.server._source, None), ranges, []), before)

        def changed(edit):
            moved = deepcopy(source)
            moved.st.corrected = {'1': [edit(w) for w in moved.st.corrected['1']]}
            return digest_context(moved, None)

        self.assertNotEqual(word_digest(changed(lambda w: replace(w, text='Apples') if w.text == 'apple' or w.text == 'Apple' else w),
                                        ranges, []), before)
        self.assertNotEqual(word_digest(changed(lambda w: replace(w, start=w.start + 0.01) if w.idx == 1 else w), ranges, []), before)
        self.assertNotEqual(word_digest(changed(lambda w: replace(w, span_id=w.span_id + 10)), ranges, []), before)
        with_fix = word_digest(digest_context(source, None), ranges, [fix])
        self.assertNotEqual(with_fix, before)
        elsewhere = changed(lambda w: replace(w, text='Zebra') if w.span_id == 5 else w)
        elsewhere.script_sha = 'new'
        self.assertEqual(word_digest(elsewhere, ranges, [fix]), with_fix)
        self.assertNotEqual(word_digest(digest_context(source, None), ranges, [{**fix, 'original': 'gone'}]), with_fix)


def sentence_word(k, j):
    return 1.0 + k * 10.5 + j * 2.5


class FunctionTests(unittest.TestCase):
    def test_edges_need_a_quiet_frame_and_never_fall_back(self):
        env = np.full(1000, -60.0)
        env[0:200] = 0.0
        env[300:500] = 0.0
        spoken = [SpokenToken(0, '1', 0.0, 2.0, 'one', 1), SpokenToken(1, '1', 3.0, 5.0, 'two', 1)]
        self.assertAlmostEqual(start_edge(env, spoken, 3.0), 2.9, places=6)
        self.assertAlmostEqual(end_edge(env, spoken, 2.0, 10.0), 2.233333, places=5)
        noisy = env.copy()
        noisy[200:300] = -20.0
        self.assertIsNone(start_edge(noisy, spoken, 3.0))
        self.assertIsNone(end_edge(noisy, spoken, 2.0, 10.0))
        tight = [SpokenToken(0, '1', 0.0, 2.97, 'one', 1), SpokenToken(1, '1', 3.0, 5.0, 'two', 1)]
        self.assertIsNone(start_edge(env, tight, 3.0))
        self.assertIsNone(start_edge(None, spoken, 3.0))

    def test_validator_rejects_overlap_order_and_bad_numbers(self):
        sentences, narration = hand([5] * 6)
        order = 'Piece 2 starts at sentence {}, before piece 1 ends at sentence {}. Pieces keep the video\'s order and do not overlap.'
        self.assertEqual(errors([idea((3, 4), (2, 5))], sentences, narration), (None, [order.format(2, 4)]))
        self.assertEqual(errors([idea((4, 5), (1, 2))], sentences, narration), (None, [order.format(1, 5)]))
        self.assertEqual(errors([idea((4, 3))], sentences, narration)[1],
                         ['Piece 1 starts at sentence 4, after it ends at sentence 3.'])
        self.assertEqual(len(errors([idea((0, 3), (5, 99))], sentences, narration)[1]), 2)
        self.assertEqual(errors([], sentences, narration)[1], ['Submit 1 to 8 ideas.'])
        self.assertEqual(errors([idea((1, 4))] * 9, sentences, narration)[1], ['Submit 1 to 8 ideas.'])
        resolved, found = resolve_ideas([idea((3, 4), (2, 5)), {'title': '', 'hook': 'h', 'reason': 'r', 'pieces': []},
                                         idea((1, 6))], sentences, narration, ASSET)
        self.assertIsNone(resolved)
        self.assertEqual([(e['idea'], e['piece']) for e in found], [(1, 2), (2, None), (2, None)])

    def test_validator_rejects_length_outside_15_to_180_seconds(self):
        sentences, narration = hand([10])
        self.assertEqual(errors([idea((1, 1))], sentences, narration)[1],
                         ['Idea 1 is 10.00 s long; a short must be 15 to 180 s.'])
        self.assertEqual(errors([idea((1, 1))], *hand([449 / 30]))[1],
                         ['Idea 1 is 14.97 s long; a short must be 15 to 180 s.'])
        resolved, _ = errors([idea((1, 1))], *hand([450 / 30]))
        self.assertEqual(resolved[0]['frames'], 450)
        sentences, narration = hand([539.45 / 30])
        narration[0][0].timeline_speed = 1.2
        self.assertEqual(errors([idea((1, 1))], sentences, narration)[0][0]['frames'], 450)
        resolved, _ = errors([idea((1, 20))], *hand([9] * 20))
        self.assertEqual(resolved[0]['frames'], 5400)
        self.assertEqual(errors([idea((1, 21))], *hand([9] * 21))[1],
                         ['Idea 1 is 189.00 s long; a short must be 15 to 180 s.'])

    def test_run_cost_reads_both_providers(self):
        self.assertEqual(run_cost({'total_cost_usd': 0.12}), {'usd': 0.12})
        self.assertEqual(run_cost({'usage': {'inputTokens': 5, 'outputTokens': 2}}), {'input_tokens': 5, 'output_tokens': 2})
        self.assertEqual(run_cost({'usage': {'input_tokens': 5, 'cache_read_input_tokens': 3,
                                             'cache_creation_input_tokens': 1, 'output_tokens': 2}}),
                         {'input_tokens': 9, 'output_tokens': 2})
        self.assertEqual(run_cost({}), {})

    def test_ideas_file_keeps_built_ideas_and_refuses_a_broken_file(self):
        with tempfile.TemporaryDirectory() as project:
            def saved(title, built=None):
                return {'id': shorts.new_id('i'), 'run': 'r1', 'title': title, 'hook': 'h', 'reason': 'r', 'frames': 600,
                        'pieces': [{'first': 1, 'last': 2, 'text': 't', 'ranges': [{}]}],
                        'source': {'sequence': 'main', 'revision': 1}, 'digest': 'd', 'built': built}

            add_run(project, {'id': 'r1', 'cost': {}}, [saved('kept', {'sequence': 'abcdefabcdef', 'at': '2026-11-20T16:02:11Z', 'fill': None}), saved('dropped')], set())
            data = add_run(project, {'id': 'r2', 'cost': {'usd': 1.0}}, [saved('new')], {'abcdefabcdef'})
            self.assertEqual([i['title'] for i in data['ideas']], ['kept', 'new'])
            self.assertEqual([r['id'] for r in load_ideas(project)['runs']], ['r1', 'r2'])
            path = Path(project) / 'shorts' / 'ideas.json'
            path.write_text(json.dumps({**data, 'schema_version': 2}))
            bytes_before = path.read_bytes()
            with self.assertRaisesRegex(ValueError, 'Cannot load shorts/ideas.json; the file was preserved'):
                load_ideas(project)
            self.assertEqual(path.read_bytes(), bytes_before)


if __name__ == '__main__':
    unittest.main()
