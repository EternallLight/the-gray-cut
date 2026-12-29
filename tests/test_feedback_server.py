import io
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from graycut.edits import EditContext, load_history, replay_edits
from graycut.feedback import listing
from graycut.models import Asset, Attempt, EditSegment, SpokenToken
from graycut.reconciler import _greedy_window
from graycut.script_norm import normalize_script
from graycut.server import INVALID_EDIT, RpcError, Server
from graycut.words import corrected_by_asset

STALE = 'The timeline changed. Close this note and start it again at the right place.'


class FeedbackServerTests(unittest.TestCase):
    def setUp(self):
        spans, tokens = normalize_script('Hello there.\n\nSecond one.')
        take = Asset('take', '/take.mov', 'take.mov', 600, '30/1', '30/1', 30, 160, 90, 48000, 2, 'a' * 64)
        assets = {'take': take, 'cast': replace(take, id='cast', duration_s=6, has_audio=False)}
        spoken = {'take': [SpokenToken(0, 'take', 11.0, 11.5, 'Hello', 1), SpokenToken(1, 'take', 12.0, 12.5, 'there.', 1),
                           SpokenToken(2, 'take', 31.0, 31.5, 'Second', 1), SpokenToken(3, 'take', 32.0, 32.5, 'one.', 1)]}
        attempts = []
        for index, span in enumerate(spans):
            window = _greedy_window(tokens[span.lo:span.hi], spoken['take'], index * 2)
            attempts.append(Attempt('take', span.span_id, index * 2, index * 2 + 2, 1, 1,
                                    matched_idxs=window.matched_idxs, matched_pairs=window.pairs))
        self.ctx = EditContext(spoken, {span.span_id: span for span in spans}, assets, tokens=tokens, attempts=attempts)
        self.ctx.corrected = corrected_by_asset(attempts, tokens, self.ctx.span_by_id, spoken)
        self.base = [EditSegment('take', spans[0].span_id, 10, 20, 0, 0, 1, seg_id='a'),
                     EditSegment('take', spans[1].span_id, 30, 40, 0, 0, 1, seg_id='b')]
        self.project = self.enterContext(tempfile.TemporaryDirectory())
        self.notes = Path(self.project) / 'ai' / 'feedback.json'
        self.server = self.open()

    def open(self):
        server = Server(io.StringIO())
        server._session = SimpleNamespace(project=self.project, history=load_history(self.project),
                                          initial_media={}, script=None, vocabulary=(), inputs=['/take.mov'])
        st = SimpleNamespace(by_id=self.ctx.assets, assets=list(self.ctx.assets.values()),
                             spans=list(self.ctx.span_by_id.values()), tokens=self.ctx.tokens,
                             spoken_by_asset=self.ctx.spoken_by_asset, corrected=self.ctx.corrected,
                             attempts=self.ctx.attempts)
        server._last = SimpleNamespace(st=st, base=self.base, ctx=self.ctx, segments=self.base, assets=self.ctx.assets,
                                       summary={}, span_by_id=self.ctx.span_by_id, mfa_stats={}, forces={}, media={},
                                       overlays=[], corrections=[], constraints=[], edit_log=[])
        server._reapply()
        return server

    def edit(self, action, **values):
        return self.server.m_edits_apply({'op': dict(kind='timeline_edit', action=action, **values),
                                          'expected_revision': self.server._session.history.revision})

    def save(self, target, text='Note', **values):
        return self.server.m_feedback_save({'text': text, 'target': target,
                                            'expected_revision': self.server._session.history.revision, **values})['notes']

    def listed(self, server=None):
        return [(n['kind'], n['unresolved'], n['timeline_start'], n['timeline_end'], [t['clip_id'] for t in n['targets']])
                for n in (server or self.server).m_feedback_list({})['notes']]

    def test_a_note_stays_on_its_footage_when_the_clip_is_moved(self):
        note = self.save(dict(kind='point', at=12.0))[0]
        self.assertEqual(note['anchors'], [dict(clip_id='segment:b', media='video', asset_id='take', start=32.0, end=32.0)])
        self.edit('move_clips', clip_ids=['segment:b'], delta_frames=300)
        self.assertEqual(self.listed(), [('point', None, 22.0, 22.0, ['segment:b'])])

    def test_a_note_at_the_real_time_is_accepted_and_one_in_a_gap_is_refused(self):
        self.edit('move_clips', clip_ids=['segment:b'], delta_frames=300)
        note = self.save(dict(kind='point', at=22.0))[0]
        self.assertEqual((note['anchors'][0]['clip_id'], note['anchors'][0]['start'], note['timeline_start']),
                         ('segment:b', 32.0, 22.0))
        with self.assertRaisesRegex(ValueError, '^Nothing is on the timeline at this time$'):
            self.save(dict(kind='point', at=15.0))
        self.assertEqual(len(json.loads(self.notes.read_text())['notes']), 1)

    def test_a_note_on_a_sped_up_clip_is_pinned_to_the_second_that_plays_there(self):
        self.edit('speed', clip_id='segment:a', speed=2.0)
        note = self.save(dict(kind='point', at=4.0))[0]
        self.assertEqual((note['anchors'][0]['clip_id'], note['anchors'][0]['start']), ('segment:a', 18.0))
        self.assertEqual(self.listed(), [('point', None, 4.0, 4.0, ['segment:a'])])

    def arrange(self):
        self.edit('place', asset_id='cast', track_id='v2', start_frame=60)
        self.save(dict(kind='point', at=4.0, clip_id='placed:1'), 'On the screencast')
        self.save(dict(kind='point', at=12.0), 'At the playhead')
        self.save(dict(kind='clip', clip_id='segment:a'), 'This clip')
        self.save(dict(kind='cut', clip_id='segment:b', edge='in'), 'This cut')
        self.save(dict(kind='range', clip_ids=['segment:b', 'placed:1']), 'These clips')
        self.edit('move', clip_id='placed:1', start_frame=450)
        self.edit('speed', clip_id='placed:1', speed=2.0)
        self.edit('move_clips', clip_ids=['segment:b'], delta_frames=300)
        return [('point', None, 16.0, 16.0, ['placed:1']), ('point', None, 22.0, 22.0, ['segment:b']),
                ('clip', None, 0.0, 10.0, ['segment:a']),
                ('cut', 'This moment is no longer on the timeline. It was at 0:10.', None, None, []),
                ('range', None, 15.0, 30.0, ['placed:1', 'segment:b'])]

    def test_notes_point_at_the_same_clips_and_moments_after_the_project_is_reopened(self):
        expected = self.arrange()
        self.assertEqual(self.listed(), expected)
        self.assertEqual(self.listed(self.open()), expected)
        history = load_history(self.project)
        state = replay_edits(self.base, history.active, self.ctx)
        self.assertEqual([(n['kind'], n['unresolved'], n['timeline_start'], n['timeline_end'],
                           [t['clip_id'] for t in n['targets']]) for n in listing(self.project, history, state.layout)],
                         expected)

    def test_undo_and_redo_around_a_delete(self):
        self.edit('place', asset_id='cast', track_id='v2', start_frame=60)
        self.save(dict(kind='point', at=4.0, clip_id='placed:1'))
        self.edit('delete', clip_id='placed:1')
        gone = [('point', 'This moment is no longer on the timeline. It was at 0:04.', None, None, [])]
        self.assertEqual(self.listed(), gone)
        self.server._move_history(-1)
        self.assertEqual(self.listed(), [('point', None, 4.0, 4.0, ['placed:1'])])
        self.server._move_history(1)
        self.assertEqual(self.listed(), gone)
        self.assertFalse(self.server.m_feedback_list({})['notes'][0]['ai_edit'])

    def test_each_refused_target_keeps_its_sentence_and_writes_nothing(self):
        self.edit('place', asset_id='cast', track_id='v2', start_frame=60)
        self.edit('move_clips', clip_ids=['segment:b'], delta_frames=300)
        cases = [(dict(kind='clip', clip_id='segment:zz'), 'This clip is no longer on the timeline'),
                 (dict(kind='point', at=15.0), 'Nothing is on the timeline at this time'),
                 (dict(kind='point', at=15.0, clip_id='placed:1'), 'The playhead is not on this clip'),
                 (dict(kind='cut', clip_id='segment:b', edge='in'),
                  'There is no cut here. Nothing touches this edge of the clip.'),
                 (dict(kind='range', clip_ids=[]), 'Select one or more clips first'),
                 (dict(kind='word', at=1.0), 'Feedback target must be a point, clip, cut, or range'),
                 (dict(kind='point', at=900.0), 'Feedback timestamp is outside the timeline')]
        for target, sentence in cases:
            with self.subTest(target=target):
                with self.assertRaises(ValueError) as refused:
                    self.save(target)
                self.assertEqual(str(refused.exception), sentence)
        with self.assertRaisesRegex(ValueError, 'Feedback target must be'):
            self.server.m_feedback_save({'text': 'No place'})
        self.assertFalse(self.notes.exists())

    def test_a_save_with_a_target_needs_the_current_revision(self):
        first = self.save(dict(kind='point', at=1.0))[0]
        before = self.notes.read_bytes()
        revision = self.server._session.history.revision
        self.edit('move_clips', clip_ids=['segment:b'], delta_frames=300)
        for params in ({'expected_revision': revision}, {}, {'expected_revision': str(revision + 1)},
                       {'expected_revision': revision, 'id': first['id']}):
            with self.subTest(params=params):
                with self.assertRaises(RpcError) as refused:
                    self.server.m_feedback_save({'text': 'Late', 'target': dict(kind='point', at=1.0), **params})
                self.assertEqual((refused.exception.code, refused.exception.message), (INVALID_EDIT, STALE))
                self.assertEqual(self.notes.read_bytes(), before)
        edited = self.server.m_feedback_save({'text': 'New words', 'id': first['id']})['notes'][0]
        self.assertEqual((edited['text'], edited['version'], edited['anchors']), ('New words', 2, first['anchors']))
        moved = self.save(dict(kind='point', at=22.0), 'New words', id=first['id'])[0]
        self.assertEqual((moved['version'], moved['anchors'][0]['clip_id'], moved['timeline_start']), (3, 'segment:b', 22.0))

    def test_a_job_that_finishes_during_a_save_is_refused_and_writes_nothing(self):
        from graycut import references
        self.save(dict(kind='point', at=1.0))
        before = self.notes.read_bytes()
        server, revision = self.server, self.server._session.history.revision
        finished = replay_edits(self.base, [dict(id=9, kind='timeline_edit', action='move_clips',
                                                 clip_ids=['segment:a', 'segment:b'], delta_frames=300)], self.ctx)
        capture, layout = references.capture, server._track_layout

        def finish():
            server._session.history = replace(server._session.history, revision=revision + 1)
            server._last.layout = finished.layout

        def after_the_layout_was_read(*args):
            finish()
            return capture(*args)

        def before_the_layout_is_read(last):
            finish()
            return layout(last)

        for hook in (patch('graycut.references.capture', side_effect=after_the_layout_was_read),
                     patch.object(server, '_track_layout', side_effect=before_the_layout_is_read)):
            with self.subTest(hook=hook):
                server._session.history = replace(server._session.history, revision=revision)
                server._last.layout = None
                with hook, self.assertRaises(RpcError) as refused:
                    server.m_feedback_save({'text': 'Typed during the run', 'target': dict(kind='point', at=12.0),
                                            'expected_revision': revision})
                self.assertEqual((refused.exception.code, refused.exception.message), (INVALID_EDIT, STALE))
                self.assertEqual(self.notes.read_bytes(), before)

    def test_a_stale_save_keeps_the_revision_message_when_its_target_is_gone(self):
        self.save(dict(kind='point', at=12.0))
        before = self.notes.read_bytes()
        revision = self.server._session.history.revision
        self.edit('move_clips', clip_ids=['segment:b'], delta_frames=300)
        self.edit('delete', clip_id='segment:b')
        for target in (dict(kind='point', at=12.0), dict(kind='clip', clip_id='segment:b')):
            with self.subTest(target=target):
                with self.assertRaises(RpcError) as refused:
                    self.server.m_feedback_save({'text': 'Typed before the edit', 'target': target,
                                                'expected_revision': revision})
                self.assertEqual((refused.exception.code, refused.exception.message), (INVALID_EDIT, STALE))
                self.assertEqual(self.notes.read_bytes(), before)

    def test_a_target_removed_during_capture_keeps_the_revision_message(self):
        self.save(dict(kind='point', at=12.0))
        before = self.notes.read_bytes()
        revision = self.server._session.history.revision
        finished = replay_edits(self.base, [dict(id=9, kind='timeline_edit', action='delete',
                                                 clip_id='segment:b')], self.ctx)

        def finish(last):
            self.server._session.history = replace(self.server._session.history, revision=revision + 1)
            last.layout = finished.layout
            return finished.layout

        with patch.object(self.server, '_track_layout', side_effect=finish), self.assertRaises(RpcError) as refused:
            self.server.m_feedback_save({'text': 'Typed during the edit', 'target': dict(kind='clip', clip_id='segment:b'),
                                        'expected_revision': revision})
        self.assertEqual((refused.exception.code, refused.exception.message), (INVALID_EDIT, STALE))
        self.assertEqual(self.notes.read_bytes(), before)

    def test_a_feedback_run_cannot_reach_the_provider_without_eligible_notes(self):
        self.server._session.history = replace(self.server._session.history, source_generation='a' * 64)
        with patch.object(self.server, 'm_ai_check'), patch('graycut.ai_edit.EditRun') as build:
            run = build.return_value
            run.feedback = []
            run.execute.side_effect = RuntimeError('Provider reached')
            with self.assertRaisesRegex(RpcError, 'No pending notes are part of the AI edit'):
                self.server._run_ai({'prompt': 'Apply feedback', 'feedback_only': True})
            run.execute.assert_not_called()
            for notes, feedback_only in (([], False), ([{'id': 'eligible'}], True)):
                run.feedback = notes
                with self.subTest(notes=notes), self.assertRaisesRegex(RuntimeError, 'Provider reached'):
                    self.server._run_ai({'prompt': 'Edit', 'feedback_only': feedback_only})


if __name__ == '__main__':
    unittest.main()
