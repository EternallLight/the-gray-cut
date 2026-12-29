import hashlib
import io
import json
import tempfile
import unittest
import wave
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from graycut.ai_edit import EditRun
from graycut.edits import EditContext, EditHistory, HistoryError, load_history, replay_edits, save_history, snapshot_path
from graycut.feedback import listing, save_note
from graycut.models import Asset, SpokenToken
from graycut.references import capture
from graycut.server import INVALID_EDIT, Server
from graycut.source import save_generation, source_state
from graycut.store import atomic_write
from graycut.tracks import clipboard_snapshot, default_layout, sync_layout, validate_layout


class AILayoutReplayTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name)
        path = self.project / 'take.wav'
        with wave.open(str(path), 'wb') as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(bytes(16000 * 2 * 8))
        self.asset = Asset('take', str(path), path.name, 8, '30/1', '30/1', 30, 64, 64,
                           16000, 1, hashlib.sha256(path.read_bytes()).hexdigest())
        words = {'take': [SpokenToken(0, 'take', .5, 1, 'Hello.', 1)]}
        generation = save_generation(self.project, [self.asset], words, {'take': [(.5, 1)]}, 'test', 'test', [])
        self.history = EditHistory(revision=1, source_generation=generation)
        save_history(self.project, self.history, 0)
        st, self.base = source_state(self.project, generation)
        self.ctx = EditContext(st.spoken_by_asset, {}, st.by_id, source_generation=generation)

    def save(self, op):
        previous = self.history
        self.history = previous.append(op)
        if op['kind'] == 'snapshot':
            atomic_write(snapshot_path(self.project, op['run_id']), op)
        save_history(self.project, self.history, previous.revision)

    def snapshot(self, end, identity='source:0'):
        return dict(kind='snapshot', run_id='initial', source_generation=self.history.source_generation,
                    segments=[asdict(replace(self.base[0], source_out_s=end, seg_id=identity))],
                    corrections=[], constraints=[], summary='Keep narration', feedback_outcomes=[])

    def arrange(self, feedback=False):
        if feedback:
            self.save(self.snapshot(2))
        else:
            self.save(dict(kind='adjust', seg_id='source:0', edge='out', delta_ms=-6000))
        copied = default_layout([replace(self.base[0], source_in_s=6)], [], self.ctx.assets)
        snapshot = clipboard_snapshot(copied, ['segment:source:0'], self.ctx.assets)
        self.save(dict(kind='timeline_edit', action='paste_clips', snapshot=snapshot, start_frame=150))
        state = replay_edits(self.base, self.history.active, self.ctx)
        validate_layout(state.layout, state.assets)
        if feedback:
            save_note(self.project, self.history, 'Restore narration',
                      reference=capture(state.layout, dict(kind='point', at=0.5)))
        return state

    def provider(self, end):
        def run(name, prompt, tools, call, **kwargs):
            overview = json.loads(call('source_overview', {})['content'][0]['text'])
            call('source_page', {'asset_id': 'take', 'page': 0})
            call('draft', {'intervals': [{'asset_id': 'take', 'start': 0, 'end': end,
                                         'seg_id': 'source:0', 'reason': 'Restore narration'}],
                           'corrections': [], 'keep': [], 'summary': 'Restored narration',
                           'feedback_outcomes': [{'id': n['id'], 'version': n['version'], 'status': 'applied',
                                                  'reason': 'Restored narration'} for n in overview['feedback']]})
            validation = json.loads(call('validate', {})['content'][0]['text'])
            self.assertTrue(validation['valid'])
            return {'model': 'fake', 'total_cost_usd': 0.25, 'usage': {'input_tokens': 100}}
        return run

    def saved_history(self):
        return {str(path.relative_to(self.project)): path.read_bytes()
                for pattern in ('edits.json', 'edits.required', 'history/*', 'timeline.json', 'ai/feedback.json')
                for path in self.project.glob(pattern) if path.is_file()}

    def test_existing_growth_fails_where_a_new_clip_is_relocated(self):
        before = self.arrange()
        self.assertEqual(sorted((c['track_id'], c['start_frame'], c['duration_frames']) for c in before.layout['clips']),
                         [('a1', 0, 60), ('a1', 150, 60), ('v1', 0, 60), ('v1', 150, 60)])
        grown = {**self.snapshot(6), 'id': self.history.next_id}
        replay_edits(self.base, [grown], self.ctx)
        with self.assertRaisesRegex(HistoryError, 'track is occupied'):
            replay_edits(self.base, self.history.active + [grown], self.ctx)
        new = {**self.snapshot(6, 'new'), 'id': self.history.next_id}
        state = replay_edits(self.base, self.history.active + [new], self.ctx)
        validate_layout(state.layout, state.assets)
        self.assertEqual({c['id']: c['track_id'] for c in state.layout['clips']},
                         {'copy:2:1': 'v1', 'audio:copy:2:1': 'a1', 'segment:new': 'v2', 'audio:segment:new': 'a2'})

    def refuses_growth(self, feedback):
        before = self.arrange(feedback)
        saved = self.saved_history()
        run = EditRun(self.project, 'Restore narration')
        with patch('graycut.ai_edit.run_provider', side_effect=self.provider(6)):
            with self.assertRaisesRegex(HistoryError, 'AI result was not saved') as error:
                run.execute('fake')
        self.assertIn('previous timeline is unchanged', str(error.exception))
        self.assertIn('another track', str(error.exception))
        self.assertEqual(self.saved_history(), saved)
        self.assertFalse(snapshot_path(self.project, run.run_id).exists())
        provider = json.loads((run.directory / 'provider.json').read_text())
        self.assertEqual(provider['total_cost_usd'], 0.25)
        self.assertEqual(provider['usage'], {'input_tokens': 100})
        self.assertEqual(replay_edits(self.base, load_history(self.project).active, self.ctx).layout, before.layout)
        retry = EditRun(self.project, 'Try a shorter edit')
        self.assertEqual(retry.current, run.current)
        self.assertEqual(retry.feedback, run.feedback)
        self.assertNotEqual(retry.run_id, run.run_id)
        if feedback:
            self.assertIsNone(listing(self.project, load_history(self.project), retry.layout)[0]['outcome'])

    def test_first_ai_edit_refuses_growth_without_saving(self):
        self.refuses_growth(False)

    def test_feedback_refuses_growth_without_saving(self):
        self.refuses_growth(True)

    def test_last_validated_draft_is_also_refused_before_saving(self):
        self.arrange(True)
        saved = self.saved_history()
        run = EditRun(self.project, 'Restore narration')

        def disconnected(*args, **kwargs):
            self.provider(6)(*args, **kwargs)
            raise RuntimeError('Provider disconnected')

        with patch('graycut.ai_edit.run_provider', side_effect=disconnected):
            with self.assertRaisesRegex(HistoryError, 'AI result was not saved'):
                run.execute('fake')
        self.assertEqual(self.saved_history(), saved)
        self.assertFalse(snapshot_path(self.project, run.run_id).exists())

    def test_replayable_growth_saves_and_survives_undo_redo_and_reopen(self):
        before = self.arrange(True)
        run = EditRun(self.project, 'Restore a little narration')
        with patch('graycut.ai_edit.run_provider', side_effect=self.provider(4)):
            result = run.execute('fake')
        history = load_history(self.project)
        self.assertEqual(result['revision'], history.revision)
        self.assertEqual(result['provider']['total_cost_usd'], 0.25)
        self.assertEqual(json.loads(snapshot_path(self.project, run.run_id).read_text()), run.draft)
        after = replay_edits(self.base, history.active, self.ctx)
        validate_layout(after.layout, after.assets)
        self.assertEqual(after.layout['clips'][0]['duration_frames'], 120)
        self.assertEqual(after.layout['clips'][2:], before.layout['clips'][2:])
        undone = history.move(-1)
        save_history(self.project, undone, history.revision)
        self.assertEqual(replay_edits(self.base, load_history(self.project).active, self.ctx).layout, before.layout)
        redone = undone.move(1)
        save_history(self.project, redone, undone.revision)
        self.assertEqual(replay_edits(self.base, load_history(self.project).active, self.ctx).layout, after.layout)

    def five_clips_then_ai_cuts(self, hand_edit, kept):
        bounds = [0, 2, 4, 6, 7.5, 8]
        self.save(dict(kind='snapshot', run_id='five', source_generation=self.history.source_generation,
                       segments=[asdict(replace(self.base[0], source_in_s=lo, source_out_s=hi, seg_id=f's{n}'))
                                 for n, (lo, hi) in enumerate(zip(bounds, bounds[1:]))],
                       corrections=[], constraints=[], summary='Five clips', feedback_outcomes=[]))
        self.save(dict(kind='timeline_edit', **hand_edit))
        before = replay_edits(self.base, self.history.active, self.ctx)
        self.assertEqual([e['status'] for e in before.log], ['applied', 'applied'])

        def provider(name, prompt, tools, call, **kwargs):
            call('source_overview', {})
            call('source_page', {'asset_id': 'take', 'page': 0})
            call('draft', {'intervals': [{'asset_id': 'take', 'start': lo, 'end': hi, 'reason': 'Tighter pauses'}
                                         for lo, hi in kept],
                           'corrections': [], 'keep': [], 'summary': 'Shortened two pauses', 'feedback_outcomes': []})
            self.assertTrue(json.loads(call('validate', {})['content'][0]['text'])['valid'])
            return {'model': 'fake', 'total_cost_usd': 0.25, 'usage': {'input_tokens': 100}}

        with patch('graycut.ai_edit.run_provider', side_effect=provider):
            EditRun(self.project, 'Shorten the two pauses').execute('fake')
        history = load_history(self.project)
        return before, history, replay_edits(self.base, history.active, self.ctx)

    def assert_one_narration_run(self, state, end):
        validate_layout(state.layout, state.assets)
        lanes = {}
        for clip in state.layout['clips']:
            lanes.setdefault(clip['track_id'], []).append(clip)
        self.assertEqual(set(lanes), {'v1', 'a1'})
        spans = {}
        for lane, clips in lanes.items():
            clips.sort(key=lambda c: c['start_frame'])
            spans[lane] = [(c['start_frame'], c['start_frame']+c['duration_frames']) for c in clips]
            self.assertEqual(spans[lane][0][0], 0)
            self.assertEqual(spans[lane][-1][1], end)
            self.assertTrue(all(a[1] == b[0] for a, b in zip(spans[lane], spans[lane][1:])), spans[lane])
        self.assertEqual(spans['v1'], spans['a1'])

    def assert_undo_redo_reopen(self, before, history, after):
        undone = history.move(-1)
        save_history(self.project, undone, history.revision)
        self.assertEqual(replay_edits(self.base, load_history(self.project).active, self.ctx).layout, before.layout)
        redone = undone.move(1)
        save_history(self.project, redone, undone.revision)
        self.assertEqual(replay_edits(self.base, load_history(self.project).active, self.ctx).layout, after.layout)

    def test_ai_edit_after_a_split_keeps_one_narration_run(self):
        before, history, after = self.five_clips_then_ai_cuts(
            dict(action='split_clips', clip_ids=['segment:s2', 'audio:segment:s2'], at_frame=150),
            [(0, 2), (2, 2.5), (3, 4), (4, 5), (5, 6), (6, 6.5), (7, 7.5), (7.5, 8)])
        self.assert_one_narration_run(after, 210)
        self.assertIn('segment:s2:2', {c['id'] for c in after.layout['clips']})
        self.assert_undo_redo_reopen(before, history, after)

    def test_ai_edit_after_a_ripple_delete_keeps_one_narration_run(self):
        before, history, after = self.five_clips_then_ai_cuts(
            dict(action='ripple_delete', clip_id='segment:s0', asset_id='take', source_in_s=0, source_out_s=.3),
            [(.3, 2), (2, 2.5), (3, 4), (4, 6), (6, 6.5), (7, 7.5), (7.5, 8)])
        self.assert_one_narration_run(after, 201)
        self.assert_undo_redo_reopen(before, history, after)

    def hand_synced(self, starts, replaced, dropped=()):
        cut = [replace(self.base[0], source_in_s=lo, source_out_s=lo+2, seg_id=name)
               for name, lo in (('A', 0), ('B', 2), ('C', 4))]
        layout = default_layout(cut, [], self.ctx.assets)
        for clip in layout['clips']:
            clip.update(start_frame=starts[clip['origin_id']], manual=True)
        layout['baseline'] = default_layout(cut, [], self.ctx.assets)
        pieces = [replace(s, seg_id=s.seg_id.lower()+str(n), source_in_s=s.source_in_s+n, source_out_s=s.source_in_s+n+1)
                  if s.seg_id in replaced else s for s in cut if s.seg_id not in dropped
                  for n in ((0, 1) if s.seg_id in replaced else (0,))]
        baseline = default_layout(pieces, [], self.ctx.assets)
        return (sync_layout(layout, baseline, self.ctx.assets, ripple_narration=True),
                sync_layout(layout, baseline, self.ctx.assets))

    def hand_placed(self, starts, replaced, dropped=()):
        synced = self.hand_synced(starts, replaced, dropped)[0]
        self.assertEqual({c['track_id'] for c in synced['clips']}, {'v1', 'a1'})
        return {c['id']: c['start_frame'] for c in synced['clips']}

    def test_replacing_clips_across_a_hand_gap_does_not_push_later_clips(self):
        starts = self.hand_placed(dict(A=0, B=90, C=150), {'A', 'B'})
        self.assertEqual((starts['segment:C'], starts['audio:segment:C']), (150, 150))

    def test_replacing_a_clip_in_a_hand_reordered_cut_keeps_the_others_in_place(self):
        starts = self.hand_placed(dict(C=0, B=60, A=120), {'B'})
        self.assertEqual({k: v for k, v in starts.items() if k.startswith('segment:')},
                         {'segment:C': 0, 'segment:A': 120, 'segment:b0': 60, 'segment:b1': 90})

    def test_replacing_a_clip_moved_before_a_kept_clip_keeps_the_kept_clip_in_place(self):
        starts = self.hand_placed(dict(A=0, C=120, B=180), {'C'})
        self.assertEqual({k: v for k, v in starts.items() if k.startswith('segment:')},
                         {'segment:A': 0, 'segment:B': 180, 'segment:c0': 120, 'segment:c1': 150})

    def test_a_deletion_elsewhere_does_not_hide_a_hand_reorder(self):
        starts = self.hand_placed(dict(B=60, A=120, C=180), {'B'}, {'C'})
        self.assertEqual({k: v for k, v in starts.items() if k.startswith('segment:')},
                         {'segment:A': 120, 'segment:b0': 60, 'segment:b1': 90})

    def test_ai_pieces_that_would_be_bumped_off_the_talking_head_track_cancel_the_slide(self):
        rippled, plain = self.hand_synced(dict(A=30, B=90, C=150), {'C'}, {'A'})
        self.assertEqual(rippled, plain)

    def test_rpc_refusal_keeps_the_previous_session_and_history(self):
        self.arrange(True)
        output = io.StringIO()
        server = Server(output)
        server.m_project_open({'project': str(self.project), 'inputs': [self.asset.path], 'script': None})
        server._align()
        before, history, saved = server._last, server._session.history, self.saved_history()
        with patch.object(server, 'm_ai_check'), patch('graycut.ai_edit.run_provider', side_effect=self.provider(6)):
            server._run_async(7, lambda: server._run_ai({'provider': 'fake', 'prompt': 'Restore narration'}))
        response = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual(response['error']['code'], INVALID_EDIT)
        self.assertIn('AI result was not saved', response['error']['message'])
        self.assertIs(server._last, before)
        self.assertIs(server._session.history, history)
        self.assertEqual(self.saved_history(), saved)


if __name__ == '__main__':
    unittest.main()
