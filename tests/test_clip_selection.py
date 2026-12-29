import copy
import unittest
from pathlib import Path

import test_tracks
from graycut.tracks import apply_layout, default_layout, resolve_clip_group
from graycut.edits import replay_edits, save_history
from graycut.models import EditSegment
from graycut.server import RpcError


class ClipGroupTests(unittest.TestCase):
    def setUp(self):
        fixture = test_tracks.TrackTests()
        fixture.setUp()
        self.assets = fixture.assets
        self.layout = default_layout([EditSegment('take', 1, 0, 10, 0, 0, 1, seg_id='fixed')], [], self.assets)
        for clip in self.layout['clips']:
            clip[clip['kind']+'_fade_in_frames'] = 12
            clip[clip['kind']+'_fade_out_frames'] = 18
        for index, start in enumerate([600, 690]):
            for kind, lane in [('video', 'v2'), ('audio', 'a2')]:
                original = next(c for c in self.layout['clips'] if c['kind'] == kind)
                self.layout['clips'].append({**original, 'id': f'{kind}:{index}', 'origin_id': f'placed:{index}',
                                             'origin_kind': 'placed', 'start_frame': start, 'duration_frames': 30,
                                             'source_in_s': 2, 'source_out_s': 3, 'track_id': lane,
                                             'link_id': f'pair:{index}'})
        self.ids = ['video:0', 'video:1', 'audio:0', 'audio:1']
        self.op = dict(id=21, action='move_clips', clip_ids=self.ids, delta_frames=-540,
                       track_targets={identity: 'v1' if identity.startswith('video:') else 'a1' for identity in self.ids},
                       mode='overwrite')

    def test_group_overwrite_subtracts_every_interval_and_keeps_outer_fades(self):
        before = copy.deepcopy(self.layout)
        moved = apply_layout(self.layout, self.op, self.assets)
        self.assertEqual(before, self.layout)
        for kind, lane in [('video', 'v1'), ('audio', 'a1')]:
            pieces = [c for c in moved['clips'] if c['track_id'] == lane and c['origin_id'].startswith('fixed')]
            self.assertEqual([(c['start_frame'], c['duration_frames'], c['source_in_s'], c['source_out_s']) for c in pieces],
                             [(0, 60, 0, 2), (90, 60, 3, 5), (180, 120, 6, 10)])
            self.assertEqual([(c.get(kind+'_fade_in_frames', 0), c.get(kind+'_fade_out_frames', 0)) for c in pieces],
                             [(12, 0), (0, 0), (0, 18)] if kind == 'video' else [(12, 18)]*3)
            self.assertEqual([c['link_id'] for c in pieces], ['segment:fixed', 'segment:fixed~21:right', 'segment:fixed~21:piece2'])
        landed = [c for c in moved['clips'] if c['id'] in self.ids]
        self.assertEqual([(c['id'], c['start_frame']) for c in landed], [('video:0', 60), ('audio:0', 60), ('video:1', 150), ('audio:1', 150)])
        reverse = apply_layout(self.layout, {**self.op, 'clip_ids': self.ids[::-1]}, self.assets)
        self.assertEqual(moved, reverse)

    def test_middle_audio_overwrite_preserves_microfades_on_both_fragments(self):
        layout = default_layout([EditSegment('take', 1, 0, 4, 0, 0, 1, seg_id='speech')], [], self.assets)
        original = next(c for c in layout['clips'] if c['kind'] == 'audio')
        original.update(audio_fade_in_frames=1, audio_fade_out_frames=1)
        layout['clips'].append({**original, 'id': 'inserted', 'origin_id': 'inserted', 'origin_kind': 'placed',
                                'track_id': 'a2', 'start_frame': 300, 'duration_frames': 30,
                                'source_in_s': 0, 'source_out_s': 1, 'link_id': None})
        changed = apply_layout(layout, dict(id=12, action='move_clips', clip_ids=['inserted'], delta_frames=-270,
                                            track_targets={'inserted': 'a1'}, mode='overwrite'), self.assets)
        fragments = [c for c in changed['clips'] if c['id'].startswith('audio:segment:speech')]
        self.assertEqual([(c['start_frame'], c['duration_frames'], c['source_in_s'], c['source_out_s'],
                           c['audio_fade_in_frames'], c['audio_fade_out_frames']) for c in fragments],
                         [(0, 30, 0, 1, 1, 1), (60, 60, 2, 4, 1, 1)])

    def test_link_closure_is_deduplicated_and_unlinked_audio_stays_independent(self):
        self.assertEqual([c['id'] for c in resolve_clip_group(self.layout, ['video:0', 'audio:0'])], ['video:0', 'audio:0'])
        next(c for c in self.layout['clips'] if c['id'] == 'audio:0')['link_id'] = None
        deleted = apply_layout(self.layout, dict(id=22, action='delete_clips', clip_ids=['video:0', 'video:1']), self.assets)
        self.assertEqual({c['id'] for c in deleted['clips']}, {'segment:fixed', 'audio:segment:fixed', 'audio:0'})
        self.assertEqual(deleted['removed'], ['audio:1', 'video:0', 'video:1'])

    def test_locked_sources_destinations_and_implicitly_unlinked_partners_reject_atomically(self):
        for lane in ['v1', 'v2', 'a1', 'a2']:
            with self.subTest(lane=lane):
                layout = copy.deepcopy(self.layout)
                next(t for t in layout['tracks'] if t['id'] == lane)['locked'] = True
                before = copy.deepcopy(layout)
                with self.assertRaisesRegex(ValueError, 'locked'):
                    apply_layout(layout, self.op, self.assets)
                self.assertEqual(layout, before)
        layout = copy.deepcopy(self.layout)
        next(t for t in layout['tracks'] if t['id'] == 'a1')['locked'] = True
        with self.assertRaisesRegex(ValueError, 'locked'):
            apply_layout(layout, {**self.op, 'clip_ids': ['video:0'], 'track_targets': {'video:0': 'v1'}}, self.assets)
        with self.assertRaisesRegex(ValueError, 'locked'):
            apply_layout(layout, dict(id=22, action='delete_clips', clip_ids=['segment:fixed']), self.assets)

    def test_old_default_fade_history_still_skips_locked_clips_and_fades_other_tracks(self):
        next(t for t in self.layout['tracks'] if t['id'] == 'v1')['locked'] = True
        changed = apply_layout(self.layout, dict(id=22, action='default_fades', clip_ids=['segment:fixed', 'video:0']), self.assets)
        fixed = next(c for c in changed['clips'] if c['id'] == 'segment:fixed')
        faded = next(c for c in changed['clips'] if c['id'] == 'video:0')
        self.assertEqual((fixed['video_fade_in_frames'], fixed['video_fade_out_frames']), (12, 18))
        self.assertEqual((faded['video_fade_in_frames'], faded['video_fade_out_frames']), (15, 15))

    def test_invalid_group_values_do_not_change_input(self):
        changes = [dict(clip_ids=value) for value in [[], ['missing'], ['video:0', 'video:0'], [True], 'video:0']]
        changes += [dict(delta_frames=value) for value in [True, 1.5, -1000, 2**54]]
        changes += [dict(track_targets=value) for value in [[], {'missing': 'v1'}, {'video:0': 'a1'}, {'video:0': 'absent'}]]
        changes += [dict(mode='other')]
        before = copy.deepcopy(self.layout)
        for change in changes:
            with self.subTest(change=change), self.assertRaises(ValueError):
                apply_layout(self.layout, {**self.op, **change}, self.assets)
            self.assertEqual(self.layout, before)


class ClipGroupHistoryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_tracks.NarrationTranscriptTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.server = self.fixture.server

    def apply(self, action, revision=None, **values):
        params = {'op': dict(kind='timeline_edit', action=action, **values)}
        if revision is not None:
            params['expected_revision'] = revision
        return self.server.m_edits_apply(params)

    def test_one_group_move_and_delete_each_undo_once_and_reopen_exactly(self):
        placed = self.apply('place', asset_id='take', track_id='v2', start_frame=300)
        placed_id = next(c['id'] for c in placed['timeline']['track_layout']['clips'] if c['origin_kind'] == 'placed' and c['kind'] == 'video')
        before = placed['timeline']['track_layout']
        revision = placed['revision']
        moved = self.apply('move_clips', revision=revision, clip_ids=['segment:story', placed_id], delta_frames=30, track_targets={}, mode='overwrite')
        after = moved['timeline']['track_layout']
        self.assertEqual(moved['revision'], revision+1)
        self.assertEqual(len(self.server._session.history.active), 2)
        self.assertEqual(self.server._move_history(-1)['timeline']['track_layout'], before)
        self.assertEqual(self.server._move_history(1)['timeline']['track_layout'], after)
        reopened = self.fixture.open()
        self.assertEqual(reopened._edit_result()['timeline']['track_layout'], after)
        self.server = reopened
        deleted = self.apply('delete_clips', revision=reopened._session.history.revision, clip_ids=[placed_id, 'segment:story'])
        self.assertEqual(deleted['timeline']['track_layout']['clips'], [])
        self.assertEqual(self.fixture.open()._edit_result()['timeline']['track_layout']['clips'], [])
        self.assertEqual(self.server._move_history(-1)['timeline']['track_layout'], after)
        self.assertEqual(self.server._move_history(1)['timeline']['track_layout']['clips'], [])
        self.assertTrue(all('expected_revision' not in op for op in self.server._session.history.ops))

    def test_multi_interval_overwrite_replays_all_semantic_fragments_and_undo_restores_them(self):
        identities = []
        for start in [300, 345]:
            result = self.apply('place', asset_id='take', track_id='v2', start_frame=start)
            identity = next(c['id'] for c in result['timeline']['track_layout']['clips']
                            if c['kind'] == 'video' and c['track_id'] == 'v2' and c['start_frame'] == start)
            self.apply('trim', clip_id=identity, source_in_s=0, source_out_s=0.5)
            identities.append(identity)
        before = self.server._edit_result()['timeline']['track_layout']
        moved = self.apply('move_clips', clip_ids=identities, delta_frames=-270,
                           track_targets={identity: 'v1' for identity in identities}, mode='overwrite')
        after = moved['timeline']['track_layout']
        fixed = [c for c in after['clips'] if c['kind'] == 'video' and c['origin_kind'] == 'segment']
        self.assertEqual([(c['start_frame'], c['duration_frames']) for c in fixed], [(0, 30), (45, 30), (90, 30)])
        self.assertEqual(self.fixture.open()._edit_result()['timeline']['track_layout'], after)
        self.assertEqual(self.server._move_history(-1)['timeline']['track_layout'], before)
        self.assertEqual(self.server._move_history(1)['timeline']['track_layout'], after)

    def test_stale_and_locked_edits_preserve_history_file_and_revision(self):
        self.apply('track_settings', track_id='a1', locked=True)
        history = self.server._session.history
        path = Path(self.server._session.project)/'edits.json'
        saved = path.read_bytes()
        before = self.server._edit_result()['timeline']['track_layout']
        for action, revision in [('move_clips', history.revision), ('delete_clips', history.revision), ('move_clips', history.revision-1)]:
            with self.subTest(action=action, revision=revision), self.assertRaises(RpcError):
                self.apply(action, revision=revision, clip_ids=['segment:story'], delta_frames=30)
            self.assertEqual(path.read_bytes(), saved)
            self.assertEqual(self.server._session.history.revision, history.revision)
            self.assertEqual(self.server._edit_result()['timeline']['track_layout'], before)

    def test_old_saved_mixed_locked_fades_replay_and_reopen_with_the_same_values(self):
        placed = self.apply('place', asset_id='take', track_id='v2', start_frame=300)
        identity = next(c['id'] for c in placed['timeline']['track_layout']['clips']
                        if c['kind'] == 'video' and c['origin_kind'] == 'placed')
        self.apply('track_settings', track_id='v1', locked=True)
        history = self.server._session.history
        stored = history.append(dict(kind='timeline_edit', action='default_fades', clip_ids=['segment:story', identity]))
        save_history(self.server._session.project, stored, history.revision)
        replayed = replay_edits(self.fixture.base, stored.active, self.fixture.ctx)
        self.assertEqual(replayed.log[-1]['status'], 'applied')
        reopened = self.fixture.open()._edit_result()['timeline']['track_layout']
        for clips in [replayed.layout['clips'], reopened['clips']]:
            fixed = next(c for c in clips if c['id'] == 'segment:story')
            faded = next(c for c in clips if c['id'] == identity)
            self.assertEqual((fixed.get('video_fade_in_frames', 0), fixed.get('video_fade_out_frames', 0)), (0, 0))
            self.assertEqual((faded['video_fade_in_frames'], faded['video_fade_out_frames']), (30, 30))

    def test_new_group_fades_reject_locked_linked_audio_without_saving(self):
        self.apply('track_settings', track_id='a1', locked=True)
        history = self.server._session.history
        path = Path(self.server._session.project)/'edits.json'
        saved = path.read_bytes()
        with self.assertRaisesRegex(RpcError, 'locked'):
            self.apply('default_fades', clip_ids=['segment:story'])
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(self.server._session.history.revision, history.revision)

    def test_revision_envelope_is_not_saved_by_legacy_flat_requests(self):
        revision = self.server._session.history.revision
        self.server.m_edits_apply(dict(kind='timeline_edit', action='move_clips', clip_ids=['segment:story'],
                                       delta_frames=30, expected_revision=revision))
        self.assertNotIn('expected_revision', self.server._session.history.ops[-1])

    def test_zero_move_has_no_history_entry(self):
        before = self.server._edit_result()
        result = self.apply('move_clips', revision=before['revision'], clip_ids=['segment:story'], delta_frames=0)
        self.assertEqual(result['revision'], before['revision'])
        self.assertEqual(self.server._session.history.ops, [])


if __name__ == '__main__':
    unittest.main()
