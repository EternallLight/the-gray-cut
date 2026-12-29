import copy
import pickle
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from graycut import edits, render
from graycut.broll_run import result_path
from graycut.cancel import Cancelled
from graycut.edits import HistoryError, load_history, replay_edits, save_history, snapshot_path
from graycut.sequences import MAIN
from graycut.server import RpcError
from graycut.source import save_generation
from graycut.store import atomic_write
from graycut.words import CorrectedWord
import test_tracks


class HistoryReplayCacheTests(unittest.TestCase):
    setUp = test_tracks.NarrationTranscriptTests.setUp
    open = test_tracks.NarrationTranscriptTests.open
    edit = test_tracks.NarrationTranscriptTests.edit

    def motion(self, x):
        return self.edit('clip_motion', clip_id='segment:story', motion=dict(offset_x=x, offset_y=0, scale=1))

    @property
    def points(self):
        return self.server._points[MAIN][2] if self.server._points else {}

    def warm(self):
        self.motion(10)
        self.motion(20)

    def test_a_long_replay_returns_evenly_spaced_states_to_resume_from(self):
        for x in range(20):
            self.motion(x)
        ops = self.server._session.history.active
        full = replay_edits(self.base, ops, self.ctx, mark_every=8)
        self.assertEqual([left for left, _ in full.marks], [12, 4])
        for left, saved in full.marks:
            self.assertEqual(pickle.loads(saved), replay_edits(self.base, ops[:20-left], self.ctx).checkpoint)
            resumed = replay_edits(self.base, ops[20-left:], self.ctx, start=pickle.loads(saved))
            self.assertEqual((resumed, resumed.checkpoint), (full, full.checkpoint))
        self.assertEqual(replay_edits(self.base, ops[:8], self.ctx, mark_every=8).marks, [])
        self.assertEqual(replay_edits(self.base, ops, self.ctx).marks, [])

    def test_recent_history_matches_full_replay_and_is_detached(self):
        self.warm()
        for delta in [-1, 1, -1, 1]:
            with patch('graycut.server.replay_edits', wraps=replay_edits) as replay:
                result = self.server._move_history(delta)
                self.assertEqual(replay.call_args.args[1], [])
                self.assertIsNotNone(replay.call_args.kwargs.get('start'))
            self.assertEqual(result, self.open()._edit_result())
        saved = copy.deepcopy(self.points)
        state = self.server._replay_history(self.server._session.history)
        state.layout['clips'][0]['motion']['offset_x'] = 999
        state.segments[0].markers.append('changed')
        state.assets['take'].duration_s = 1
        state.corrections.append({'changed': True})
        self.assertEqual(self.points, saved)
        again = self.server._replay_history(self.server._session.history)
        self.assertEqual(again, replay_edits(self.base, self.server._session.history.active, self.ctx))

    def test_bound_branch_and_reopen_do_not_reuse_old_content(self):
        for x in range(40):
            self.motion(x)
        self.assertEqual(len(self.points), 32)
        self.server._move_history(-1)
        self.server._move_history(-1)
        old_id = self.server._session.history.next_id
        branched = self.motion(100)
        self.assertEqual(branched['log'][-1]['id'], old_id)
        history = self.server._session.history
        self.assertFalse(branched['can_redo'])
        self.assertEqual((self.server._points[MAIN][1], max(self.points)), (history.ops, 39))
        for count, saved in self.points.items():
            self.assertEqual(pickle.loads(saved), replay_edits(self.base, history.ops[:count], self.ctx).checkpoint)
        reopened = self.open()
        self.assertEqual(reopened._edit_result(), self.server._edit_result())
        self.assertEqual(sorted(reopened._points[MAIN][2]), [8, 16, 24, 32, 39])
        self.assertIsNot(reopened._points, self.server._points)

    def test_nested_history_payload_mutation_cannot_change_a_saved_key(self):
        self.warm()
        self.server._session.history.ops[0]['motion']['offset_x'] = 77
        history = self.server._session.history.move(-1)
        with patch('graycut.server.replay_edits', wraps=replay_edits) as replay:
            state = self.server._replay_history(history)
            start = replay.call_args.kwargs.get('start')
            self.assertEqual((replay.call_args.args[1], start.log if start else []), (history.active, []))
        video = next(c for c in state.layout['clips'] if c['kind'] == 'video')
        self.assertEqual(video['motion']['offset_x'], 77)
        self.assertEqual(state, replay_edits(self.base, history.active, self.ctx))

    def test_in_place_base_context_generation_and_tuning_changes_miss(self):
        mutations = [lambda: setattr(self.base[0], 'source_out_s', 3.5),
                     lambda: self.ctx.corrected['take'].__setitem__(0, replace(self.ctx.corrected['take'][0], text='Changed')),
                     lambda: setattr(self.ctx, 'timebase', 60),
                     lambda: setattr(self.ctx, 'source_generation', 'b'*64)]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                self.setUp()
                self.warm()
                mutate()
                history = self.server._session.history.move(-1)
                with patch('graycut.server.replay_edits', wraps=replay_edits) as replay:
                    actual = self.server._replay_history(history)
                    self.assertIsNone(replay.call_args.kwargs.get('start'))
                self.assertEqual(actual, replay_edits(self.base, history.active, self.ctx))
        self.setUp()
        self.warm()
        with patch.object(render, 'MICROFADE_FRAMES', render.MICROFADE_FRAMES+1):
            with patch('graycut.server.replay_edits', wraps=replay_edits) as replay:
                self.server._move_history(-1)
                self.assertIsNone(replay.call_args.kwargs.get('start'))

    def test_excluded_prefixes_always_replay_their_dependencies(self):
        self.warm()
        cases = [dict(kind='insert', path='/missing-history-source.mov', after_seg_id='start', insert_seg_id='ext:99'),
                 dict(kind='alternate', span_id=999, asset_id='take', spoken_lo=0, spoken_hi=1),
                 dict(kind='restore_pause', seg_id='story', edge='out'), dict(kind='future')]
        for op in cases:
            history = self.server._session.history.append(op)
            with patch('graycut.server.replay_edits', wraps=replay_edits) as replay:
                actual = self.server._replay_history(history)
                self.assertIsNone(replay.call_args.kwargs.get('start'))
            self.assertEqual(actual, replay_edits(self.base, history.active, self.ctx))

    def test_failed_history_writes_keep_live_state_and_committed_cache(self):
        self.warm()
        history = self.server._session.history
        checkpoint = copy.deepcopy(self.points)
        before = self.server._edit_result()
        path = Path(self.project.name)/'edits.json'
        saved = path.read_bytes()
        for stage in range(1, 4):
            calls = 0
            def fail_write(path, data):
                nonlocal calls
                calls += 1
                if calls == stage:
                    raise OSError('disk full')
                return atomic_write(path, data)
            with patch('graycut.edits.atomic_write', side_effect=fail_write):
                with self.assertRaisesRegex(OSError, 'disk full'):
                    self.server._move_history(-1)
            self.assertIs(self.server._session.history, history)
            self.assertEqual(self.points, checkpoint)
            self.assertEqual(self.server._edit_result(), before)
            self.assertEqual(path.read_bytes(), saved)
            self.assertEqual(load_history(self.project.name), history)
        self.server._move_history(-1)
        self.server._move_history(1)
        self.assertEqual(self.server._edit_result()['timeline'], before['timeline'])

    def test_dense_transcript_is_revalidated_on_a_warm_hit_before_save(self):
        self.warm()
        history = self.server._session.history
        saved = (Path(self.project.name)/'edits.json').read_bytes()
        checkpoints = copy.deepcopy(self.points)
        dense = {'take': [CorrectedWord(i, 'take', 0, .1, .101, 'word', 0, 4) for i in range(4001)]}
        with patch('graycut.server.corrected_stream', return_value=dense), \
             patch('graycut.server.replay_edits', wraps=replay_edits) as replay:
            with self.assertRaisesRegex(RpcError, 'too short for its spoken words'):
                self.server._move_history(-1)
            self.assertIsNotNone(replay.call_args.kwargs.get('start'))
        self.assertIs(self.server._session.history, history)
        self.assertEqual((Path(self.project.name)/'edits.json').read_bytes(), saved)
        self.assertEqual(self.points, checkpoints)

    def test_failed_and_cancelled_align_clear_old_checkpoints(self):
        self.warm()
        self.server._session.model = 'fixture'
        with patch('graycut.settings.load', side_effect=RuntimeError('bad tuning')):
            with self.assertRaisesRegex(RuntimeError, 'bad tuning'):
                self.server._align()
        self.assertEqual(self.points, {})
        self.server._reapply()
        self.assertTrue(self.points)
        self.server._cancel.cancel()
        with self.assertRaises(Cancelled):
            self.server._align()
        self.assertEqual(self.points, {})

    def test_warm_history_still_checks_source_snapshot_and_undone_broll_artifacts(self):
        project = Path(self.project.name)
        generation = save_generation(project, list(self.ctx.assets.values()), self.ctx.spoken_by_asset,
                                     {'take': []}, 'local', None, [])
        history = replace(self.server._session.history, source_generation=generation, revision=1)
        save_history(project, history, 0)
        self.server._session.history = history
        self.ctx.source_generation = generation
        self.base[0] = replace(self.base[0], kind='source', span_id=None)
        self.server._reapply()
        snapshot = dict(kind='snapshot', run_id='cache-snapshot', source_generation=generation,
                        segments=[asdict(self.base[0])], corrections=[], constraints=[])
        atomic_write(snapshot_path(project, snapshot['run_id']), snapshot)
        appended = self.server._session.history.append(snapshot)
        save_history(project, appended, self.server._session.history.revision)
        self.server._session.history = appended
        self.server._reapply()
        broll = dict(kind='broll_replace', run_id='cache-broll', section_ids=['section'], clips=[],
                     results=[dict(section_id='section')])
        atomic_write(result_path(project, broll['run_id']), broll)
        appended = self.server._session.history.append(broll)
        save_history(project, appended, self.server._session.history.revision)
        self.server._session.history = appended
        self.server._reapply()
        self.warm()
        self.server._move_history(-1)
        self.server._move_history(-1)
        self.server._move_history(-1)
        for path in [project/'sources'/f'{generation}.json', snapshot_path(project, snapshot['run_id']),
                     result_path(project, broll['run_id'])]:
            saved = path.read_bytes()
            before = self.server._session.history
            checkpoints = copy.deepcopy(self.points)
            path.write_text('{}')
            with self.assertRaises((HistoryError, ValueError, KeyError)):
                self.server._move_history(1)
            self.assertIs(self.server._session.history, before)
            self.assertEqual(self.points, checkpoints)
            path.write_bytes(saved)
        self.server._move_history(1)


if __name__ == '__main__':
    unittest.main()
