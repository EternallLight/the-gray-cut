import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from graycut.edits import HistoryError, EditContext, EditHistory, load_history, replay_edits, save_history
from graycut.models import Asset, EditSegment, Sentence, SpokenToken
from graycut.script_norm import normalize_script
from graycut.transcript import corrected_stream, cues, script_projection
from graycut.words import CorrectedWord, output_words


class TranscriptEditingTests(unittest.TestCase):
    def test_script_tokens_and_cue_anchors_survive_changed_word_count_and_clamped_edges(self):
        spans, tokens = normalize_script('Cloud Code works. Done now.')
        words = [CorrectedWord(t.idx, 'take', t.sent_idx, t.idx + 1, t.idx + 1.5,
                               spans[t.sent_idx].text[t.char_lo:t.char_hi], t.char_lo, t.char_hi)
                 for t in tokens]
        ctx = EditContext({}, {s.span_id: s for s in spans}, {}, corrected={'take': words}, tokens=tokens)
        first = EditSegment('take', 0, 1.1, 3.4, 0, 0, 1, seg_id='first')
        second = replace(first, span_id=1, source_in_s=4, source_out_s=6, seg_id='second')
        change = {'asset_id': 'take', 'word_lo': 0, 'word_hi': 2, 'scripted': True,
                  'source_start': 1, 'source_end': 2.5, 'original': 'Cloud Code',
                  'text': 'The Claude Code tool', 'reason': 'Manual correction'}
        stream = corrected_stream(ctx, [change])
        projected, _, _ = script_projection(ctx, [change])
        self.assertEqual([s.text for s in projected], ['The Claude Code tool works.', 'Done now.'])
        self.assertEqual((projected[1].lo, projected[1].hi), (5, 7))
        records = output_words([first, second], stream, 30)
        self.assertEqual([(w['text'], w['script_idx'], w['anchor_idx']) for w in records],
                         [('The Claude Code tool', 0, 0), ('works.', 4, 2), ('Done', 5, 3), ('now.', 6, 4)])
        for word in records:
            self.assertEqual(projected[word['span_id']].text[word['char_lo']:word['char_hi']], word['text'])
        self.assertEqual([c['id'] for c in cues([first, second], stream)],
                         [c['id'] for c in cues([first, second], ctx.corrected)])
        partial = cues([replace(first, source_in_s=2.1)], stream)[0]
        self.assertEqual(partial['text'], 'Code works.')
        self.assertEqual(partial['word_lo'], 1)
        fallback = output_words([replace(first, source_in_s=2.1)], stream, 30)[0]
        self.assertFalse(fallback['precise'])
        self.assertEqual(fallback['char_lo'], -1)

    def test_correction_keeps_sentences_that_read_as_markdown_alone(self):
        spans, tokens = normalize_script('Package works. **Monday at nine** suits me. - Dashes too. (Laughs)')
        words = [CorrectedWord(t.idx, 'take', t.sent_idx, t.idx + 1, t.idx + 1.5,
                               spans[t.sent_idx].text[t.char_lo:t.char_hi], t.char_lo, t.char_hi)
                 for t in tokens]
        ctx = EditContext({}, {s.span_id: s for s in spans}, {}, corrected={'take': words}, tokens=tokens)
        changes = [{'asset_id': 'take', 'word_lo': 0, 'word_hi': 1, 'scripted': True,
                    'source_start': 1, 'source_end': 1.5, 'original': 'Package',
                    'text': 'Package dot JSON', 'reason': 'Manual correction'},
                   {'asset_id': 'take', 'word_lo': 5, 'word_hi': 6, 'scripted': True,
                    'source_start': 6, 'source_end': 6.5, 'original': 'suits',
                    'text': 'fits', 'reason': 'Manual correction'}]
        projected, projected_tokens, _ = script_projection(ctx, changes)
        self.assertEqual([s.text for s in projected],
                         ['Package dot JSON works.', '**Monday at nine** fits me.', '- Dashes too.', '(Laughs)'])
        self.assertEqual([t.display for t in projected_tokens],
                         ['Package', 'dot', 'JSON', 'works', 'Monday', 'at', 'nine', 'fits', 'me',
                          'Dashes', 'too', 'Laughs'])

    def test_manual_correction_undo_reopen_export_and_partial_delete(self):
        asset = Asset('take', '/take.mp4', 'take.mp4', 10, '30/1', '30/1', 30, 64, 64, 16000, 1, 'a' * 64)
        spoken = {'take': [SpokenToken(i, 'take', i + 1, i + 1.5, t, 1)
                           for i, t in enumerate(['Cloud', 'Code.', 'Done.'])]}
        original = {'take': [CorrectedWord(i, 'take', 0, w.start, w.end, w.text, i * 6, i * 6 + 5)
                            for i, w in enumerate(spoken['take'])]}
        segment = EditSegment('take', 0, 0, 8, 0, 0, 1, seg_id='first')
        ctx = EditContext(spoken, {0: Sentence(0, 0, 0, 3, text='Cloud Code. Done.')}, {'take': asset},
                          corrected=original)
        change = {'asset_id': 'take', 'word_lo': 0, 'word_hi': 2, 'scripted': True,
                  'source_start': 1, 'source_end': 2.5, 'original': 'Cloud Code.',
                  'text': 'Claude Code.', 'reason': 'Manual correction'}
        op = {'kind': 'correct', 'correction': change, 'source_generation': None}
        with tempfile.TemporaryDirectory() as project:
            history = EditHistory().append(op)
            save_history(project, history, 0)
            loaded = load_history(project)
            state = replay_edits([segment], loaded.active, ctx)
            self.assertEqual(state.segments, [segment])
            stream = corrected_stream(ctx, state.corrections)
            self.assertEqual(cues(state.segments, stream)[0]['text'], 'Claude Code. Done.')
            partial = replace(segment, source_in_s=2)
            self.assertEqual(cues([partial], stream)[0]['text'], 'Code. Done.')
            undone = loaded.move(-1)
            save_history(project, undone, loaded.revision)
            restored = replay_edits([segment], load_history(project).active, ctx)
            self.assertEqual(cues(restored.segments, corrected_stream(ctx, restored.corrections))[0]['text'],
                             'Cloud Code. Done.')
            deleted = loaded.append({'kind': 'delete', 'seg_id': 'first'})
            self.assertEqual(cues(replay_edits([segment], deleted.active, ctx).segments, stream), [])
            source_ctx = replace(ctx, source_generation='b' * 64)
            source_change = {**change, 'scripted': False}
            state = replay_edits([replace(segment, span_id=None, kind='source')],
                                 [{'id': 1, 'kind': 'correct', 'correction': source_change,
                                   'source_generation': source_ctx.source_generation}], source_ctx)
            stream = corrected_stream(source_ctx, state.corrections)
            self.assertEqual(cues(state.segments, stream)[0]['text'], 'Claude Code.')
            self.assertEqual(cues([replace(partial, span_id=None, kind='source')], stream)[0]['text'], 'Code.')
            self.assertEqual(state.log[-1]['status'], 'applied')

    def test_other_historical_correction_orphans_keep_their_existing_behavior(self):
        ctx = EditContext({'take': []}, {}, {}, script_sha='new')
        correction = {'asset_id': 'take', 'word_lo': 0, 'word_hi': 1, 'text': 'Claude',
                      'scripted': True, 'script_sha': 'old'}
        state = replay_edits([], [{'id': 1, 'kind': 'correct', 'correction': correction}], ctx)
        self.assertEqual(state.log[-1]['status'], 'orphaned')
        self.assertIn('script changed', state.log[-1]['note'])

    def test_legacy_scripted_anchor_loss_is_safe_but_source_orphans_stay_unchanged(self):
        word = CorrectedWord(0, 'take', 0, 1, 2.53, 'Cloud', 0, 5)
        ctx = EditContext({'take': [SpokenToken(0, 'take', 1, 2.53, 'Cloud', .9)]}, {}, {},
                          corrected={'take': [word]}, script_sha='current')
        correction = {'asset_id': 'take', 'word_lo': 0, 'word_hi': 1, 'text': 'Claude',
                      'scripted': True, 'source_start': 1, 'source_end': 2.5, 'original': 'Cloud'}
        op = {'id': 1, 'kind': 'correct', 'correction': correction}
        with self.assertRaises(HistoryError):
            replay_edits([], [op], ctx)
        source = replace(ctx, source_generation='source')
        correction = {**correction, 'scripted': False, 'original': 'Different'}
        state = replay_edits([], [{**op, 'source_generation': 'source', 'correction': correction}], source)
        self.assertEqual(state.log[-1]['status'], 'orphaned')

    def test_dictionary_retranscription_refuses_to_drop_an_accepted_scripted_correction(self):
        from test_broll_server import BrollServerTests
        fixture = BrollServerTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.script.write_text('Cloud Code.')
        fixture.open()
        def build(*args, **kwargs):
            state, base, spans, mfa, forces = fixture.build(*args, **kwargs)
            end = 2.53 if kwargs.get('vocab') else 2.5
            state.corrected = {'1': [CorrectedWord(0, '1', 0, 1, 1.5, 'Cloud', 0, 5),
                                     CorrectedWord(1, '1', 0, 2, end, 'Code.', 6, 11)]}
            state.spoken_by_asset = {'1': [SpokenToken(0, '1', 1, 1.5, 'Cloud', .9),
                                           SpokenToken(1, '1', 2, end, 'Code.', .9)]}
            base = [replace(base[0], source_out_s=3)]
            return state, base, spans, mfa, forces
        server = fixture.server
        with patch('graycut.server.build_segments', side_effect=build):
            server._align()
            cue = server.m_transcript_get({})['cues'][0]
            server.m_transcript_correct({'id': cue['id'], 'revision': server._session.history.revision, 'text': 'Cloud Coder.'})
            self.assertEqual(server.m_transcript_get({})['cues'][0]['text'], 'Cloud Coder.')
            history = load_history(server._session.project)
            accepted = server._last
            paths = [Path(server._session.project) / name for name in ('transcript.edited.md', 'script.edited.md', 'timeline.json')]
            originals = [path.read_bytes() for path in paths]
            server._session.vocabulary = ('Claude',)
            with self.assertRaisesRegex(HistoryError, 'Restore the prior dictionary.*start a new project'):
                server._align()
            from graycut.pipeline import apply_project_edits
            changed, base, _, _, _ = build(vocab=('Claude',))
            with self.assertRaisesRegex(HistoryError, 'Restore the prior dictionary'):
                apply_project_edits(base, changed, server._session.project)
            self.assertIs(server._last, accepted)
            self.assertEqual([path.read_bytes() for path in paths], originals)
            self.assertEqual(load_history(server._session.project), history)
            self.assertEqual(server.m_transcript_get({})['cues'][0]['text'], 'Cloud Coder.')
            server._session.vocabulary = ()
            server._align()
            self.assertEqual(server.m_transcript_get({})['cues'][0]['text'], 'Cloud Coder.')



if __name__ == '__main__':
    unittest.main()
