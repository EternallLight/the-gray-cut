import hashlib
import json
import tempfile
import unittest
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from graycut.broll_run import result_path
from graycut.broll_timeline import OverlayClip
from graycut.models import Asset
from graycut.screencast_update import (apply_update, estimate_basis, plan_moves, run_plan_sha,
                                      screencast_clips, script_estimates, stale_clips, time_map,
                                      validate_update, write_first_cut)
from graycut.tracks import default_layout


def update(**fields):
    return {**dict(kind='screencast_update', run_id='new', moves=[], removals=[], effects=[], results=[],
                   failed=[], report=dict(moved=[], removed=[], out_of_footage=[], left=[]), elapsed_s=0), **fields}


class ScreencastUpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        self.asset = Asset('screen', '/screen.mp4', 'screen.mp4', 100, '30/1', '30/1', 30,
                           1920, 1080, 48000, 1, 'a' * 64)
        self.assets = {'screen': self.asset}
        self.media = [SimpleNamespace(role='screencast', asset=self.asset)]
        self.basis = dict(sha='b' * 64, estimates={0: (0, 30), 1: (30, 60), 2: (60, 90)},
                          snapshot=False, refusal=None)
        self.spoken = {0: (60, 120), 1: (120, 180), 2: (180, 240)}

    def clip(self, identity='one', start=0, length=30, **fields):
        return replace(OverlayClip(identity, 'screen', 10, 10+length/30, start, length, 1,
                                   'section:1', 'plan'), **fields)

    def views(self, clips, layout=None):
        return screencast_clips(layout, clips, self.media)

    def stale(self, views):
        return [{**v, 'plan_sha256': self.basis['sha']} for v in views]

    def moves(self, views, layout=None, stale=None, locked=()):
        return plan_moves(views, self.stale(views) if stale is None else stale, self.basis,
                          self.spoken, layout, self.assets, locked)

    def run_folder(self, identity='plan', mode='plan', sha=None, clips=()):
        path = result_path(self.project, identity)
        path.parent.mkdir(parents=True, exist_ok=True)
        (path.parent/'capture.json').write_text(json.dumps(dict(mode=mode, script_sha256=sha or self.basis['sha'])))
        path.write_text(json.dumps({'clips': [asdict(c) for c in clips]}))
        return path.parent

    def test_map_anchors_linear_inverse_and_extrapolation(self):
        mapping = time_map(self.basis['estimates'], self.spoken)
        self.assertEqual(mapping.anchored, {0, 1, 2})
        for estimate, real in [(0, 60), (30, 120), (60, 180), (90, 240), (15, 90), (-20, 40), (110, 260)]:
            self.assertEqual(mapping.to_real(estimate), real)
        for frame in range(-31, 170, 10):
            self.assertAlmostEqual(mapping.to_estimate(mapping.to_real(frame)), frame, delta=1e-9)

    def test_reordered_map_uses_longest_increasing_subsequence(self):
        mapping = time_map(self.basis['estimates'], {0: (0, 20), 1: (70, 90), 2: (30, 50)})
        self.assertEqual(len(mapping.anchored), 2)
        self.assertIn(0, mapping.anchored)
        self.assertFalse({1, 2} <= mapping.anchored)
        self.assertIsNone(time_map({0: (0, 30)}, {1: (0, 30)}))

    def test_clip_forms_move_and_hand_origins_stay(self):
        for form in ('overlay', 'layout', 'manual', 'split', 'audio', 'placed', 'copy', 'hand_overlay'):
            with self.subTest(form=form):
                clip = self.clip('one~3:right' if form == 'split' else 'one',
                                 run_id=None if form == 'hand_overlay' else 'plan',
                                 owner_section_id=None if form == 'hand_overlay' else 'section:1')
                layout = None if form in ('overlay', 'hand_overlay') else default_layout([], [clip], self.assets)
                if layout:
                    if form != 'audio':
                        layout['clips'] = [c for c in layout['clips'] if c['kind'] == 'video']
                    for component in layout['clips']:
                        component['manual'] = form == 'manual'
                        if form in ('placed', 'copy'):
                            component.update(id=form+':7', origin_kind='placed')
                views = self.views([clip], layout)
                moves, removals, report = self.moves(views, layout)
                if form in ('placed', 'copy', 'hand_overlay'):
                    self.assertEqual(moves, [])
                    self.assertEqual(report['left'][0]['reason'], 'placed_by_hand')
                else:
                    self.assertEqual(len(moves), 2 if form == 'audio' else 1)
                    self.assertTrue(all(m['start_frame'] == 60 and m['duration_frames'] == 60
                                        and m['source_in_s'] == 10 and m['source_out_s'] == 12 for m in moves))
                self.assertEqual(removals, [])

    def test_role_not_id_prefix_selects_screencasts(self):
        self.assertEqual(screencast_clips(None, [self.clip()], []), [])

    def test_split_continuation_and_footage_limit(self):
        views = self.views([self.clip(), self.clip('one~2:right', 30, source_in_s=11, source_out_s=12)])
        moves, _, _ = self.moves(views)
        self.assertEqual(moves[1]['source_in_s'], moves[0]['source_out_s'])
        self.assertEqual(moves[1]['source_out_s'], 14)
        self.asset.duration_s = 11.5
        moves, _, report = self.moves(views[:1])
        self.assertEqual(moves[0]['duration_frames'], 45)
        self.assertEqual(moves[0]['source_out_s'], 11.5)
        self.assertEqual(report['out_of_footage'], ['overlay:one'])

    def test_blocking_cascades_and_linked_audio_and_locks(self):
        views = self.views([self.clip(start=60), self.clip('two', 0), self.clip('obstacle', 180)])
        moves, _, report = self.moves(views, stale=self.stale(views[:2]))
        self.assertEqual(moves, [])
        self.assertEqual({r['reason'] for r in report['left']}, {'blocked'})
        layout = default_layout([], [self.clip()], self.assets)
        obstacle = {**layout['clips'][1], 'id': 'obstacle', 'start_frame': 60, 'link_id': None}
        layout['clips'].append(obstacle)
        views = self.views([self.clip()], layout)
        self.assertEqual(self.moves(views, layout)[2]['left'][0]['reason'], 'blocked')
        layout['clips'].pop()
        self.assertEqual(self.moves(views, layout, locked={'a3'})[2]['left'][0]['reason'], 'locked')

    def test_removal_and_locked_removal(self):
        self.spoken.pop(0)
        layout = default_layout([], [self.clip()], self.assets)
        views = self.views([self.clip()], layout)
        moves, removed, report = self.moves(views, layout)
        self.assertEqual(moves, [])
        self.assertEqual(set(removed), {'overlay:one', 'audio:overlay:one'})
        self.assertEqual(report['removed'], ['overlay:one'])
        self.assertEqual(self.moves(views, layout, locked={'a3'})[2]['left'][0]['reason'], 'locked')

    def test_unlinked_audio_stays_when_its_picture_moves_or_is_removed(self):
        for remove in (False, True):
            with self.subTest(remove=remove):
                layout = default_layout([], [self.clip()], self.assets)
                for component in layout['clips']:
                    component['link_id'] = None
                audio = next(c for c in layout['clips'] if c['kind'] == 'audio')
                audio.update(start_frame=300, source_in_s=20, source_out_s=21)
                before = deepcopy(audio)
                if remove:
                    self.spoken.pop(0)
                moves, removals, _ = self.moves(self.views([self.clip()], layout), layout)
                result, _ = apply_update(layout, [self.clip()], update(moves=moves, removals=removals),
                                         self.assets, 30, self.media)
                self.assertEqual(next((c for c in result['clips'] if c['id'] == audio['id']), None), before)

    def test_mixed_scripts_refusals_and_no_sentences(self):
        views = self.views([self.clip(), self.clip('two', 30)])
        stale = self.stale(views)
        stale[0]['plan_sha256'] = 'a' * 64
        moves, _, report = self.moves(views, stale=stale)
        self.assertEqual([m['clip_id'] for m in moves], ['overlay:two'])
        self.assertEqual(report['left'][0]['reason'], 'other_script')
        for reason in ('script_changed', 'section_script'):
            self.basis['refusal'] = reason
            self.assertEqual([r['reason'] for r in self.moves(views)[2]['left']], [reason, reason])
        self.basis['refusal'] = None
        self.spoken = {}
        self.assertEqual(self.moves(views)[2]['left'][0]['reason'], 'no_sentences')

    def test_reordered_clip_stays_and_gap_clip_moves(self):
        self.spoken = {0: (0, 20), 1: (70, 90), 2: (30, 50)}
        mapping = time_map(self.basis['estimates'], self.spoken)
        missing = ({0, 1, 2}-mapping.anchored).pop()
        views = self.views([self.clip(start=missing*30)])
        self.assertEqual(self.moves(views)[2]['left'][0]['reason'], 'reordered')
        views = self.views([self.clip(start=100)])
        self.assertEqual(self.moves(views)[0][0]['start_frame'], round(mapping.to_real(100)))

    def test_old_project_stale_requires_unchanged_plan_clip(self):
        clips = [self.clip(), self.clip('two', 30, run_id='other')]
        self.run_folder(clips=clips[:1])
        self.run_folder('other', sha='a'*64, clips=clips[1:])
        views = self.views(clips)
        stale = stale_clips(self.project, views, self.basis)
        self.assertEqual(len(stale), 2)
        self.assertEqual(self.moves(views, stale=stale)[2]['left'][0]['reason'], 'other_script')
        views[0]['start_frame'] += 1
        self.assertEqual(len(stale_clips(self.project, views, self.basis)), 1)
        self.run_folder(mode='fill', clips=clips[:1])
        self.assertEqual(stale_clips(self.project, self.views(clips[:1]), self.basis), [])
        self.assertEqual(stale_clips(self.project, self.views([self.clip('one~2:right')]), self.basis), [])

    def test_run_sha_new_old_missing_and_invalid(self):
        folder = self.run_folder()
        self.assertEqual(run_plan_sha(self.project, 'plan'), self.basis['sha'])
        (folder/'capture.json').write_text(json.dumps({'coverage_plan': {'reason': 'This run makes the plan'}}))
        (folder/'events.jsonl').write_text(json.dumps({'type': 'run', 'instructions': 'Prompt\n\nScript:\nHello.'})+'\n')
        self.assertEqual(run_plan_sha(self.project, 'plan'), hashlib.sha256(b'Hello.').hexdigest())
        (folder/'capture.json').write_text('{}')
        self.assertIsNone(run_plan_sha(self.project, 'plan'))
        self.assertIsNone(run_plan_sha(self.project, '../bad'))
        self.assertIsNone(run_plan_sha(self.project, 'missing'))

    def test_a_plan_made_on_the_cut_is_never_moved_as_script_estimates(self):
        clips = [self.clip()]
        folder = self.run_folder(clips=clips)
        (folder/'capture.json').write_text(json.dumps(dict(mode='plan', script_sha256=self.basis['sha'], planned_on='cut')))
        self.assertIsNone(run_plan_sha(self.project, 'plan'))
        self.assertEqual(stale_clips(self.project, self.views(clips), self.basis), [])

    def test_snapshot_and_basis_are_write_once(self):
        script = b'# Demo\nOpen settings. Save changes.'
        self.run_folder()
        write_first_cut(self.project, script, None, [self.clip()], self.media)
        path = self.project/'broll/first-cut.json'
        saved = path.read_bytes()
        write_first_cut(self.project, b'changed', None, [], self.media)
        self.assertEqual(path.read_bytes(), saved)
        basis = estimate_basis(self.project, script, None)
        self.assertTrue(basis['snapshot'])
        self.assertEqual(basis['estimates'], script_estimates(script.decode()))
        self.assertEqual(len(stale_clips(self.project, self.views([self.clip()]), basis)), 1)
        self.assertEqual(estimate_basis(self.project, b'changed', None)['refusal'], 'script_changed')
        self.assertEqual(estimate_basis(self.project, script, {})['refusal'], 'section_script')

    def test_validate_payload_rejects_invalid_fields(self):
        validate_update(update())
        move = dict(clip_id='overlay:one', start_frame=60, duration_frames=60, source_in_s=10, source_out_s=12)
        for changes in (dict(unknown=[]), dict(run_id='../bad'), dict(moves=[move], removals=['overlay:one']),
                        dict(moves=[move, move]), dict(effects=[dict(clip_id='one', effects=[{}], talking_head=True)]),
                        dict(effects=[dict(clip_id='one', effects=[], talking_head=True)], removals=['one']),
                        dict(moves=[{**move, 'start_frame': -1}]), dict(report={'left': []})):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_update(update(**changes))

    def test_exhausted_footage_remains_reported_after_a_blocking_pass(self):
        self.asset.duration_s = 10
        views = self.views([self.clip(), self.clip('blocked', 30, source_in_s=0, source_out_s=1),
                            self.clip('obstacle', 120, source_in_s=0, source_out_s=1)])
        moves, removals, report = self.moves(views, stale=self.stale(views[:2]))
        self.assertEqual(moves, [])
        self.assertIn('overlay:one', removals)
        self.assertEqual(report['out_of_footage'], ['overlay:one'])

    def test_mapping_before_frame_zero_stays_inside_the_timeline(self):
        self.basis['estimates'] = {0: (100, 130)}
        self.spoken = {0: (0, 30)}
        views = self.views([self.clip(start=90)])
        move = self.moves(views)[0][0]
        self.assertEqual((move['start_frame'], move['duration_frames'], move['source_in_s']), (0, 20, 10))

    def test_invalid_report_reason_raises_value_error(self):
        op = update(report=dict(moved=[], removed=[], out_of_footage=[], left=[
            dict(clip_id='one', filename='screen.mp4', start_frame=0, reason=[])]))
        with self.assertRaises(ValueError):
            validate_update(op)

    def test_apply_layout_and_overlay_is_pure_and_checks_conflicts(self):
        clips = [self.clip(), self.clip('two', 200)]
        effect = dict(id='effect', kind='highlight', in_s=10, out_s=11, rect=[.1, .1, .2, .2], enabled=True)
        for with_layout in (False, True):
            with self.subTest(layout=with_layout):
                layout = default_layout([], clips, self.assets) if with_layout else None
                views = self.views(clips, layout)
                moves, _, _ = self.moves(views, layout, stale=self.stale(views[:1]))
                removals = ['overlay:two']+(['audio:overlay:two'] if layout else [])
                op = update(moves=moves, removals=removals,
                            effects=[dict(clip_id='overlay:one', effects=[effect], talking_head=False)])
                before = deepcopy((layout, clips))
                with patch('graycut.broll_run.region_change', side_effect=AssertionError('No video decoding')):
                    result, overlays = apply_update(layout, clips, op, self.assets, 30, self.media)
                self.assertEqual((layout, clips), before)
                actual = result['clips'][0] if result else asdict(overlays[0])
                self.assertEqual((actual['start_frame'], actual['duration_frames'], actual['effects']), (60, 60, [effect]))
                self.assertFalse(actual['talking_head'])
                with self.assertRaises(ValueError):
                    apply_update(layout, clips, update(removals=['missing']), self.assets, 30, self.media)
                with self.assertRaises(ValueError):
                    apply_update(layout, clips, update(moves=[dict(clip_id='overlay:one', start_frame=200,
                        duration_frames=30, source_in_s=10, source_out_s=11)]), self.assets, 30, self.media)
                if layout:
                    layout['tracks'][1]['locked'] = True
                    with self.assertRaisesRegex(ValueError, 'locked'):
                        apply_update(layout, clips, op, self.assets, 30, self.media)


if __name__ == '__main__':
    unittest.main()
