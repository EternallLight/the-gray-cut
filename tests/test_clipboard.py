import copy
import unittest
import tempfile
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import replace
from unittest.mock import patch
from pathlib import Path

import test_clip_selection
import test_tracks
from graycut.tracks import apply_layout, clipboard_snapshot, sync_layout, default_layout, narration_segments
from graycut.server import RpcError, serialize_timeline
from graycut.models import EditSegment
from graycut.edits import replay_edits, EditContext


class ClipboardLayoutTests(unittest.TestCase):
    def setUp(self):
        fixture = test_clip_selection.ClipGroupTests()
        fixture.setUp()
        self.layout, self.assets = fixture.layout, fixture.assets
        self.ids = fixture.ids

    def test_copy_cut_and_repeated_paste_preserve_complete_detached_snapshots(self):
        video = next(c for c in self.layout['clips'] if c['id'] == 'video:0')
        video.update(motion=dict(offset_x=-23, offset_y=45, scale=1.4),
                     effects=[dict(id='z', kind='zoom', in_s=2, out_s=3, rect=[0.2, 0.2, 0.5, 0.5], enabled=True, stays_in=False)])
        audio = next(c for c in self.layout['clips'] if c['id'] == 'audio:1')
        audio.update(link_id=None, start_frame=705, suppressed=True)
        snapshot = clipboard_snapshot(self.layout, self.ids, self.assets)
        before = copy.deepcopy(snapshot)
        deleted = apply_layout(self.layout, dict(id=22, action='delete_clips', clip_ids=self.ids), self.assets)
        pasted = apply_layout(deleted, dict(id=23, action='paste_clips', snapshot=snapshot, start_frame=60), self.assets)
        copies = [c for c in pasted['clips'] if c['id'].removeprefix('audio:').startswith('copy:23:')]
        originals = sorted(snapshot['clips'], key=lambda c: c['id'])
        for clip, original in zip(copies, originals):
            ignored = {'id', 'origin_id', 'origin_kind', 'manual', 'provenance', 'start_frame', 'link_id'}
            self.assertEqual({k: v for k, v in clip.items() if k not in ignored}, {k: v for k, v in original.items() if k not in ignored})
            self.assertEqual(clip['start_frame'], original['start_frame']-540)
            self.assertEqual(clip['origin_kind'], 'placed')
            self.assertEqual(clip['provenance']['origin_id'], original['origin_id'])
        self.assertIsNone(copies[1]['link_id'])
        again = apply_layout(pasted, dict(id=24, action='paste_clips', snapshot=snapshot, start_frame=360), self.assets)
        self.assertEqual(len({c['id'] for c in again['clips'] if c['origin_kind'] == 'placed'}), 8)
        self.assertEqual(snapshot, before)
        baseline = default_layout([], [], self.assets)
        self.assertEqual(sync_layout(again, baseline, self.assets)['clips'], again['clips'])

    def test_paste_multiple_intervals_subtracts_a_long_fixed_clip_once(self):
        snapshot = clipboard_snapshot(self.layout, self.ids, self.assets)
        for clip in snapshot['clips']:
            clip['track_id'] = 'v1' if clip['kind'] == 'video' else 'a1'
        snapshot['tracks'] = {'v1': 'video', 'a1': 'audio'}
        pasted = apply_layout(self.layout, dict(id=25, action='paste_clips', snapshot=snapshot, start_frame=60), self.assets)
        fixed = [c for c in pasted['clips'] if c['kind'] == 'video' and c['origin_kind'] == 'segment']
        self.assertEqual([(c['start_frame'], c['duration_frames'], c['source_in_s'], c['source_out_s']) for c in fixed],
                         [(0, 60, 0, 2), (90, 60, 3, 5), (180, 120, 6, 10)])

    def test_insert_splits_all_tracks_and_preserves_links_sources_and_outer_fades(self):
        inserted = apply_layout(self.layout, dict(id=26, action='move_clips', clip_ids=self.ids,
                                                 delta_frames=-540, mode='insert'), self.assets)
        for kind in ['video', 'audio']:
            fixed = [c for c in inserted['clips'] if c['kind'] == kind and c['origin_kind'] == 'segment']
            self.assertEqual([(c['start_frame'], c['duration_frames'], c['source_in_s'], c['source_out_s']) for c in fixed],
                             [(0, 60, 0, 2), (180, 240, 2, 10)])
            self.assertEqual([(c.get(kind+'_fade_in_frames'), c.get(kind+'_fade_out_frames')) for c in fixed],
                             [(12, 0), (0, 18)] if kind == 'video' else [(12, 18), (12, 18)])
            self.assertEqual([c['link_id'] for c in fixed], ['segment:fixed', 'segment:fixed~26:insert'])
        self.assertEqual([(c['id'], c['start_frame']) for c in inserted['clips'] if c['id'] in self.ids],
                         [('video:0', 60), ('audio:0', 60), ('video:1', 150), ('audio:1', 150)])

    def test_insert_within_old_group_region_uses_absolute_destination(self):
        result = apply_layout(self.layout, dict(id=27, action='move_clips', clip_ids=['video:0'], delta_frames=15, mode='insert'), self.assets)
        self.assertEqual(next(c for c in result['clips'] if c['id'] == 'video:0')['start_frame'], 615)
        self.assertEqual(next(c for c in result['clips'] if c['id'] == 'video:1')['start_frame'], 720)
        same_destination = apply_layout(self.layout, dict(id=27, action='move_clips', clip_ids=['video:0'], delta_frames=0, mode='insert'), self.assets)
        self.assertEqual(next(c for c in same_destination['clips'] if c['id'] == 'video:0')['start_frame'], 600)
        self.assertEqual(next(c for c in same_destination['clips'] if c['id'] == 'video:1')['start_frame'], 720)

    def test_insert_partitions_offset_links_with_wholly_shifted_members(self):
        from graycut.tracks import resolve_clip_group
        layout = default_layout([EditSegment('take', 1, 0, 4, 0, 0, 1, seg_id='fixed')], [], self.assets)
        video = next(c for c in layout['clips'] if c['kind'] == 'video')
        video.update(start_frame=30, duration_frames=60, source_in_s=1, source_out_s=3)
        snapshot = clipboard_snapshot(self.layout, ['video:0'], self.assets)
        result = apply_layout(layout, dict(id=33, action='paste_clips', snapshot=snapshot, start_frame=15, mode='insert'), self.assets)
        self.assertEqual([(c['id'], c['start_frame'], c['duration_frames']) for c in resolve_clip_group(result, ['segment:fixed'])],
                         [('segment:fixed', 60, 60), ('audio:segment:fixed~33:insert', 45, 105)])
        self.assertEqual([c['id'] for c in resolve_clip_group(result, ['audio:segment:fixed'])], ['audio:segment:fixed'])

    def test_copied_own_audio_can_unlink_and_relink_without_touching_originals(self):
        result = apply_layout(self.layout, dict(id=34, action='clone_clips', clip_ids=['video:0'], delta_frames=60), self.assets)
        unlinked = apply_layout(result, dict(id=35, action='unlink', clip_id='copy:34:1'), self.assets)
        self.assertIsNone(next(c for c in unlinked['clips'] if c['id'] == 'audio:copy:34:1')['link_id'])
        relinked = apply_layout(unlinked, dict(id=36, action='link', clip_id='copy:34:1'), self.assets)
        self.assertEqual([c['link_id'] for c in relinked['clips'] if c['id'] in ['copy:34:1', 'audio:copy:34:1']], ['copy:34:1']*2)
        self.assertEqual([c for c in relinked['clips'] if c['id'] in ['video:0', 'audio:0']],
                         [c for c in self.layout['clips'] if c['id'] in ['video:0', 'audio:0']])

    def test_clone_horizontal_vertical_and_zero_distance(self):
        op = dict(id=28, action='clone_clips', clip_ids=['video:0'], delta_frames=60)
        result = apply_layout(self.layout, op, self.assets)
        self.assertEqual([(c['kind'], c['start_frame'], c['track_id']) for c in result['clips'] if c['id'].removeprefix('audio:').startswith('copy:28:')],
                         [('audio', 660, 'a2'), ('video', 660, 'v2')])
        result = apply_layout(self.layout, {**op, 'track_targets': {'video:0': 'v3'}}, self.assets)
        self.assertEqual([(c['kind'], c['start_frame'], c['track_id']) for c in result['clips'] if c['id'].removeprefix('audio:').startswith('copy:28:')],
                         [('audio', 660, 'a2'), ('video', 660, 'v3')])
        result = apply_layout(self.layout, {**op, 'delta_frames': 0, 'track_targets': {'video:0': 'v3'}}, self.assets)
        self.assertNotIn('audio:0', {c['id'] for c in result['clips']})
        self.assertIn('audio:0', result['removed'])
        self.assertEqual([(c['kind'], c['start_frame'], c['duration_frames'], c['track_id']) for c in result['clips']
                          if c['id'].removeprefix('audio:').startswith('copy:28:')],
                         [('audio', 600, 30, 'a2'), ('video', 600, 30, 'v3')])
        self.assertEqual(apply_layout(self.layout, {**op, 'delta_frames': 0}, self.assets), self.layout)

    def test_vertical_component_clones_detach_partial_links_and_keep_originals(self):
        for identity, target in [('video:0', 'v3'), ('audio:0', 'a3')]:
            with self.subTest(identity=identity):
                before = copy.deepcopy(self.layout)
                result = apply_layout(self.layout, dict(id=40, action='clone_clips', clip_ids=[identity], delta_frames=0,
                                                       track_targets={identity: target}, components_only=True), self.assets)
                copies = [c for c in result['clips'] if c['id'] not in {c['id'] for c in before['clips']}]
                self.assertEqual(len(copies), 1)
                self.assertEqual((copies[0]['track_id'], copies[0]['start_frame'], copies[0]['link_id']), (target, 600, None))
                self.assertEqual([c for c in result['clips'] if c['id'] in {c['id'] for c in before['clips']}], before['clips'])
                self.assertEqual(self.layout, before)
        result = apply_layout(self.layout, dict(id=40, action='clone_clips', clip_ids=['video:0', 'audio:0'], delta_frames=0,
                                               track_targets={'video:0': 'v3'}, components_only=True), self.assets)
        self.assertEqual([(c['id'], c['link_id']) for c in result['clips'] if c['id'] in ['video:0', 'audio:0']], [('video:0', None)])
        self.assertEqual([(c['kind'], c['track_id'], c['link_id']) for c in result['clips']
                          if c['id'].removeprefix('audio:').startswith('copy:40:')],
                         [('audio', 'a2', 'copy:40:link:0'), ('video', 'v3', 'copy:40:link:0')])
        for value in [1, 'yes', None]:
            with self.assertRaises(ValueError):
                apply_layout(self.layout, dict(id=40, action='clone_clips', clip_ids=['video:0'], delta_frames=0,
                                               track_targets={'video:0': 'v3'}, components_only=value), self.assets)

    def test_self_overlap_copies_full_retimed_content_and_trims_only_covered_originals(self):
        for clip in self.layout['clips']:
            if clip['id'] in ['video:0', 'audio:0']:
                clip.update(speed=2, source_out_s=4)
                if clip['kind'] == 'video':
                    clip.update(motion=dict(offset_x=-10, offset_y=20, scale=1.2),
                                effects=[dict(id='z', kind='zoom', in_s=2, out_s=4, rect=[0.2, 0.2, 0.5, 0.5], enabled=True, stays_in=False)])
        before = copy.deepcopy(self.layout)
        originals = sorted((c for c in before['clips'] if c['id'] in ['video:0', 'audio:0']), key=lambda c: c['id'])
        for delta, retained, fades in [(15, (600, 15, 2, 3), (12, 0)), (-15, (615, 15, 3, 4), (0, 15))]:
            with self.subTest(delta=delta):
                result = apply_layout(self.layout, dict(id=41, action='clone_clips', clip_ids=['video:0'], delta_frames=delta), self.assets)
                copies = sorted((c for c in result['clips'] if c['id'].removeprefix('audio:').startswith('copy:41:')), key=lambda c: c['id'])
                self.assertEqual([c['id'] for c in copies], ['audio:copy:41:1', 'copy:41:1'])
                for copied, original in zip(copies, originals):
                    ignored = {'id', 'origin_id', 'origin_kind', 'manual', 'provenance', 'start_frame', 'link_id'}
                    self.assertEqual({k: v for k, v in copied.items() if k not in ignored},
                                     {k: v for k, v in original.items() if k not in ignored})
                    self.assertEqual(copied['start_frame'], 600+delta)
                    self.assertEqual(copied['provenance'], dict(kind='placed', origin_id='placed:0', span_id=1))
                retained_clips = [c for c in result['clips'] if c['id'] in ['video:0', 'audio:0']]
                self.assertEqual([(c['start_frame'], c['duration_frames'], c['source_in_s'], c['source_out_s']) for c in retained_clips], [retained]*2)
                video = next(c for c in retained_clips if c['kind'] == 'video')
                self.assertEqual((video['video_fade_in_frames'], video['video_fade_out_frames']), fades)
                self.assertEqual([c['link_id'] for c in retained_clips], ['pair:0']*2)
                self.assertEqual(self.layout, before)

    def test_multiple_linked_clones_cut_multiple_destinations_and_cover_originals(self):
        result = apply_layout(self.layout, dict(id=42, action='clone_clips', clip_ids=self.ids, delta_frames=90), self.assets)
        self.assertEqual([(c['id'], c['start_frame'], c['duration_frames']) for c in result['clips'] if c['track_id'] == 'v2'],
                         [('video:0', 600, 30), ('copy:42:2', 690, 30), ('copy:42:3', 780, 30)])
        self.assertEqual(set(result['removed']), {'audio:1', 'video:1'})
        reverse = apply_layout(self.layout, dict(id=42, action='clone_clips', clip_ids=self.ids[::-1], delta_frames=90), self.assets)
        self.assertEqual(result, reverse)
        layout = copy.deepcopy(self.layout)
        for clip in layout['clips']:
            if clip['id'] in self.ids:
                clip.update(track_id='v1' if clip['kind'] == 'video' else 'a1',
                            start_frame=315 if clip['id'].endswith('0') else 360)
                if clip['id'].endswith('1'):
                    clip.update(duration_frames=60, source_out_s=4)
        result = apply_layout(layout, dict(id=43, action='clone_clips', clip_ids=['segment:fixed'], delta_frames=90), self.assets)
        for lane in ['v1', 'a1']:
            self.assertEqual(sorted((c['start_frame'], c['duration_frames'], c['source_in_s'], c['source_out_s'])
                                    for c in result['clips'] if c['track_id'] == lane),
                             [(0, 90, 0, 3), (90, 300, 0, 10), (390, 30, 3, 4)])
        self.assertEqual(set(result['removed']), {'audio:0', 'video:0'})

    def test_self_overlap_at_zero_and_invalid_or_locked_clones_are_atomic(self):
        layout = default_layout([EditSegment('take', 1, 0, 4, 0, 0, 1, seg_id='near')], [], self.assets)
        for clip in layout['clips']:
            clip['start_frame'] = 30
        before = copy.deepcopy(layout)
        result = apply_layout(layout, dict(id=44, action='clone_clips', clip_ids=['segment:near'], delta_frames=-30), self.assets)
        for lane in ['v1', 'a1']:
            self.assertEqual([(c['start_frame'], c['duration_frames'], c['source_in_s'], c['source_out_s'])
                              for c in result['clips'] if c['track_id'] == lane], [(120, 30, 3, 4), (0, 120, 0, 4)])
        for changes in [dict(delta_frames=-31), dict(delta_frames=True), dict(track_targets={'segment:near': 'a1'}), dict(mode='insert')]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                apply_layout(layout, dict(id=44, action='clone_clips', clip_ids=['segment:near'], **(dict(delta_frames=-30) | changes)), self.assets)
            self.assertEqual(layout, before)
        for lane in ['v1', 'a1']:
            locked = copy.deepcopy(layout)
            next(t for t in locked['tracks'] if t['id'] == lane)['locked'] = True
            saved = copy.deepcopy(locked)
            with self.assertRaisesRegex(ValueError, 'locked'):
                apply_layout(locked, dict(id=44, action='clone_clips', clip_ids=['segment:near'], delta_frames=-30), self.assets)
            self.assertEqual(locked, saved)
        for assets in [{}, {'take': replace(self.assets['take'], has_audio=False)}, {'take': replace(self.assets['take'], duration_s=3)}]:
            with self.subTest(assets=assets), self.assertRaisesRegex(ValueError, 'source'):
                apply_layout(layout, dict(id=44, action='clone_clips', clip_ids=['segment:near'], delta_frames=-30), assets)
            self.assertEqual(layout, before)

    def test_insert_locked_shifted_partner_and_clone_locked_source_reject_without_mutation(self):
        next(t for t in self.layout['tracks'] if t['id'] == 'a1')['locked'] = True
        before = copy.deepcopy(self.layout)
        for op in [dict(action='move_clips', clip_ids=self.ids, delta_frames=-540, mode='insert'),
                   dict(action='clone_clips', clip_ids=['segment:fixed'], delta_frames=450)]:
            with self.assertRaisesRegex(ValueError, 'locked'):
                apply_layout(self.layout, dict(id=29, **op), self.assets)
            self.assertEqual(self.layout, before)

    def test_copied_effect_plan_survives_without_overlay_instances(self):
        clip = next(c for c in self.layout['clips'] if c['id'] == 'video:0')
        clip.update(effects=[dict(id='z', kind='zoom', in_s=2, out_s=3, rect=[0.2, 0.2, 0.5, 0.5], enabled=True, stays_in=False)])
        cloned = apply_layout(self.layout, dict(id=30, action='clone_clips', clip_ids=['video:0'], delta_frames=60), self.assets)
        wire = serialize_timeline([], self.assets, layout=cloned)
        copy_video = next(c for c in wire['track_layout']['clips'] if c['id'] == 'copy:30:1')
        self.assertEqual(copy_video['effect_plan']['zooms'][0]['effect_id'], 'z')
        self.assertEqual(copy_video['effect_plan']['zooms'][0]['status'], 'applied')
        disabled = apply_layout(cloned, dict(id=31, action='clip_effect', clip_id='copy:30:1', effect_id='z', enabled=False), self.assets)
        self.assertFalse(next(c for c in disabled['clips'] if c['id'] == 'copy:30:1')['effects'][0]['enabled'])

    def test_generated_replacement_keeps_manual_copies_and_exported_effects(self):
        from graycut.broll_timeline import OverlayClip
        from graycut.export_tracks import write_tracks
        source = OverlayClip('generated', 'take', 0, 2, 150, 60, 1, 'section', 'run', effects=[
            dict(id='zoom', kind='zoom', in_s=0, out_s=2, rect=[0.1, 0.1, 0.4, 0.4], enabled=True, stays_in=False)])
        base = [EditSegment('take', 1, 0, 4, 0, 0, 1, seg_id='speech')]
        operations = [dict(id=1, kind='broll_replace', run_id='run', section_ids=['section'], clips=[vars(source)], results=[dict(section_id='section')]),
                      dict(id=2, kind='timeline_edit', action='clone_clips', clip_ids=['overlay:generated'], delta_frames=120),
                      dict(id=3, kind='broll_replace', run_id='next', section_ids=['section'],
                           clips=[vars(replace(source, clip_id='replacement', run_id='next'))], results=[dict(section_id='section')])]
        state = replay_edits(base, operations, EditContext({}, {}, self.assets))
        self.assertEqual([entry['status'] for entry in state.log], ['applied']*3)
        copied = next(c for c in state.layout['clips'] if c['id'] == 'copy:2:1')
        self.assertEqual((copied['start_frame'], copied['origin_kind'], copied['provenance']),
                         (270, 'placed', dict(kind='overlay', origin_id='generated', span_id=None)))
        self.assertNotIn('overlay:generated', [c['id'] for c in state.layout['clips']])
        with tempfile.TemporaryDirectory() as folder, patch('graycut.export_tracks._verify_sources'):
            path = Path(folder)/'copied.xml'
            write_tracks(state.layout, state.segments, state.assets, str(path))
            clips = ET.parse(path).findall('.//media/video/track/clipitem')
            exported = next(c for c in clips if c.findtext('start') == '270')
            keys = exported.findall("filter/effect[effectid='basic']/parameter[parameterid='scale']/keyframe")
            self.assertEqual([(int(k.findtext('when')), float(k.findtext('value'))) for k in keys], [(0, 250.0), (60, 250.0)])


class ClipboardHistoryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_tracks.NarrationTranscriptTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.server = self.fixture.server

    def apply(self, action, **values):
        return self.server.m_edits_apply({'expected_revision': self.server._session.history.revision,
                                         'op': dict(kind='timeline_edit', action=action, **values)})

    def snapshot(self):
        return self.server.m_clipboard_copy(dict(clip_ids=['segment:story'], expected_revision=self.server._session.history.revision))

    def test_copy_cut_paste_one_undo_reopen_and_unique_narration_cues(self):
        snapshot = self.snapshot()
        self.assertEqual(self.server._session.history.ops, [])
        self.apply('delete_clips', clip_ids=['segment:story'])
        pasted = self.apply('paste_clips', snapshot=snapshot, start_frame=300, mode='insert')
        self.assertEqual(len(pasted['created_clip_ids']), 2)
        self.assertEqual([(w['text'], w['start_ms'], w['end_ms']) for w in pasted['words']],
                         [('Hello', 11000, 11500), ('there.', 12000, 12500)])
        first_cues = [c['id'] for c in pasted['cues']]
        after = pasted['timeline']['track_layout']
        self.assertEqual(self.fixture.open()._edit_result()['timeline']['track_layout'], after)
        self.assertEqual(self.server._move_history(-1)['timeline']['track_layout']['clips'], [])
        self.assertEqual(self.server._move_history(1)['timeline']['track_layout'], after)
        again = self.apply('paste_clips', snapshot=snapshot, start_frame=600)
        self.assertTrue(set(pasted['created_clip_ids']).isdisjoint(again['created_clip_ids']))
        self.assertEqual(len(set(c['id'] for c in again['cues'])), 2)
        self.assertNotEqual(first_cues[0], again['cues'][-1]['id'])

    def test_combined_retimed_clipboard_insert_razor_history_and_reopen(self):
        from graycut.ingest import external_asset
        media = Path(self.fixture.project.name)/'speech.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=32x32:r=30:d=4',
                        '-f', 'lavfi', '-i', 'sine=duration=4', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
                        '-c:a', 'aac', '-shortest', str(media)], check=True)
        self.fixture.ctx.assets['take'] = replace(external_asset(str(media)), id='take', is_external=False)
        self.server = self.fixture.open()

        def durable(action, **values):
            before = self.server._edit_result()['timeline']['track_layout']
            revision = self.server._session.history.revision
            result = self.apply(action, **values)
            after = result['timeline']['track_layout']
            self.assertEqual(result['revision'], revision+1)
            self.assertEqual(self.server._move_history(-1)['timeline']['track_layout'], before)
            self.assertEqual(self.server._move_history(1)['timeline']['track_layout'], after)
            self.assertEqual(self.fixture.open()._edit_result()['timeline']['track_layout'], after)
            return result

        durable('clip_motion', clip_id='segment:story', motion=dict(offset_x=-12, offset_y=18, scale=1.25))
        durable('rate_stretch', clip_id='segment:story', duration_frames=60)
        snapshot = self.snapshot()
        first = durable('paste_clips', snapshot=snapshot, start_frame=90)
        durable('delete_clips', clip_ids=['segment:story'])
        durable('paste_clips', snapshot=snapshot, start_frame=210, mode='insert')
        inserted = durable('paste_clips', snapshot=snapshot, start_frame=120, mode='insert')
        pasted_video = inserted['created_clip_ids'][0]
        result = durable('split_clips', clip_ids=[pasted_video], at_frame=150)
        layout = result['timeline']['track_layout']
        videos = sorted((c for c in layout['clips'] if c['kind'] == 'video'), key=lambda c: c['start_frame'])
        self.assertEqual([(c['start_frame'], c['duration_frames'], c['speed'], c['source_in'], c['source_out']) for c in videos],
                         [(90, 30, 2, dict(num=0, den=1), dict(num=2, den=1)),
                          (120, 30, 2, dict(num=0, den=1), dict(num=2, den=1)),
                          (150, 30, 2, dict(num=2, den=1), dict(num=4, den=1)),
                          (180, 30, 2, dict(num=2, den=1), dict(num=4, den=1)),
                          (270, 60, 2, dict(num=0, den=1), dict(num=4, den=1))])
        self.assertTrue(all(c['motion'] == dict(offset_x=-12, offset_y=18, scale=1.25) for c in videos))
        self.assertTrue(all(c['provenance'] == dict(kind='segment', origin_id='story', span_id=0) for c in self.server._last.layout['clips']))
        self.assertEqual([(w['text'], w['start_ms'], w['end_ms']) for w in result['words']],
                         [('Hello', 3500, 3750), ('Hello', 4500, 4750), ('there.', 5000, 5250),
                          ('there.', 6000, 6250), ('Hello', 9500, 9750), ('there.', 10000, 10250)])
        self.assertEqual(len({c['id'] for c in result['cues']}), 5)
        right = next(c for c in self.server._last.layout['clips'] if c['kind'] == 'audio' and c['start_frame'] == 150)
        cue = next(c for c in result['cues'] if c['start_ms'] == 5000)
        self.assertEqual(cue['seg_id'], right['origin_id'])
        self.assertEqual(max(c['start_frame']+c['duration_frames'] for c in layout['clips']), 330)
        self.assertEqual(self.fixture.open()._words(), self.server._words())
        self.assertEqual(len(self.server._session.history.active), 7)
        self.assertEqual(len(first['created_clip_ids']), 2)
        out = Path(self.fixture.project.name)/'combined.xml'
        self.server.m_export({'out_xml': str(out)})
        sequence = ET.parse(out).getroot().find('sequence')
        self.assertEqual(sequence.findtext('duration'), '330')
        self.assertEqual([(int(c.findtext('start')), int(c.findtext('end'))) for c in sequence.findall('./media/video/track/clipitem')],
                         [(90, 120), (120, 150), (150, 180), (180, 210), (270, 330)])

    def test_vertical_component_clone_is_one_saved_step(self):
        for identity, target in [('segment:story', 'v2'), ('audio:segment:story', 'a2')]:
            with self.subTest(identity=identity):
                before = self.server._edit_result()['timeline']['track_layout']
                result = self.apply('clone_clips', clip_ids=[identity], delta_frames=0,
                                    track_targets={identity: target}, components_only=True)
                self.assertEqual(len(result['created_clip_ids']), 1)
                copy_clip = next(c for c in result['timeline']['track_layout']['clips'] if c['id'] in result['created_clip_ids'])
                self.assertEqual((copy_clip['track_id'], copy_clip['start_frame'], copy_clip.get('link_id')), (target, 0, None))
                self.assertEqual([c for c in result['timeline']['track_layout']['clips'] if c['id'] not in result['created_clip_ids']], before['clips'])
                self.assertEqual(len(self.server._session.history.active), 1)
                self.assertEqual(self.fixture.open()._edit_result()['timeline']['track_layout'], result['timeline']['track_layout'])
                self.assertEqual(self.server._move_history(-1)['timeline']['track_layout'], before)

    def test_self_overlap_clone_is_one_exact_undo_redo_and_reopen_with_retimed_words(self):
        self.apply('clip_motion', clip_id='segment:story', motion=dict(offset_x=-12, offset_y=18, scale=1.25))
        self.apply('rate_stretch', clip_id='segment:story', duration_frames=60)
        self.apply('clip_opacity', clip_id='segment:story', opacity=0.6, video_fade_in_frames=12, video_fade_out_frames=18)
        before = self.server._edit_result()
        result = self.apply('clone_clips', clip_ids=['segment:story'], delta_frames=15)
        after = result['timeline']['track_layout']
        self.assertEqual(result['revision'], before['revision']+1)
        self.assertEqual(result['created_clip_ids'], ['copy:4:1', 'audio:copy:4:1'])
        for lane in ['v1', 'a1']:
            self.assertEqual(sorted((c['start_frame'], c['duration_frames'], c['speed'], c['source_in'], c['source_out'])
                                    for c in after['clips'] if c['track_id'] == lane),
                             [(0, 15, 2, dict(num=0, den=1), dict(num=1, den=1)),
                              (15, 60, 2, dict(num=0, den=1), dict(num=4, den=1))])
        copied = next(c for c in after['clips'] if c['id'] == 'copy:4:1')
        self.assertEqual((copied['motion'], copied['opacity'], copied['video_fade_in_frames'], copied['video_fade_out_frames']),
                         (dict(offset_x=-12, offset_y=18, scale=1.25), 0.6, 12, 18))
        self.assertEqual([(w['text'], w['start_ms'], w['end_ms']) for w in result['words']],
                         [('Hello', 1000, 1250), ('there.', 1500, 1750)])
        self.assertEqual(len(self.server._session.history.active), 4)
        undone = self.server._move_history(-1)
        self.assertEqual(undone['timeline']['track_layout'], before['timeline']['track_layout'])
        self.assertEqual(self.server._words(), before['words'])
        self.assertEqual(self.server._move_history(1)['timeline']['track_layout'], after)
        self.assertEqual(self.server._words(), result['words'])
        reopened = self.fixture.open()
        self.assertEqual(reopened._edit_result()['timeline']['track_layout'], after)
        self.assertEqual(reopened._words(), result['words'])
        path = Path(self.server._session.project)/'edits.json'
        saved = path.read_bytes()
        with self.assertRaises(RpcError):
            self.apply('clone_clips', clip_ids=['copy:4:1'], delta_frames=-16)
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(self.server._edit_result()['timeline']['track_layout'], after)

    def test_foreign_stale_malformed_and_locked_payloads_do_not_change_history(self):
        snapshot = self.snapshot()
        self.apply('track_settings', track_id='a1', locked=True)
        history = self.server._session.history
        path = Path(self.server._session.project)/'edits.json'
        saved = path.read_bytes()
        changes = [dict(project='/other'), dict(source_generation='foreign'), dict(version=2), dict(clips=[]),
                   dict(fingerprints={'take': 'changed'}), dict(tracks={'v1': 'audio'}), dict(clips=[{}]),
                   dict(version=True), dict(revision=True), dict(revision=-1)]
        for value in [{}, [], dict(kind='segment', origin_id='story', span_id=True)]:
            clips = copy.deepcopy(snapshot['clips'])
            clips[0]['provenance'] = value
            changes.append(dict(clips=clips))
        for change in changes:
            with self.subTest(change=change), self.assertRaises(RpcError):
                self.apply('paste_clips', snapshot={**snapshot, **change}, start_frame=300)
            self.assertEqual(path.read_bytes(), saved)
            self.assertEqual(self.server._session.history.revision, history.revision)
        with self.assertRaisesRegex(RpcError, 'locked'):
            self.apply('paste_clips', snapshot=snapshot, start_frame=300, mode='insert')
        with self.assertRaises(RpcError):
            self.server.m_clipboard_copy(dict(clip_ids=['segment:story'], expected_revision=history.revision-1))
        with self.assertRaises(RpcError):
            self.server.m_edits_apply(dict(expected_revision=history.revision-1, op=dict(kind='timeline_edit', action='delete_clips', clip_ids=['segment:story'])))
        self.assertEqual(path.read_bytes(), saved)

    def test_manufactured_speech_without_a_stream_rejects_before_history_save(self):
        snapshot = self.snapshot()
        asset = replace(self.server._last.assets['take'], id='visual')
        self.server._last.assets['visual'] = asset
        snapshot['fingerprints'] = {'visual': asset.sha256}
        for clip in snapshot['clips']:
            clip['asset_id'] = 'visual'
        with self.assertRaisesRegex(RpcError, 'no transcript'):
            self.apply('paste_clips', snapshot=snapshot, start_frame=300)
        self.assertEqual(self.server._session.history.ops, [])

    def test_insert_through_existing_linked_clips_is_one_durable_undo(self):
        before = self.server._edit_result()['timeline']['track_layout']
        result = self.apply('paste_clips', snapshot=self.snapshot(), start_frame=15, mode='insert')
        after = result['timeline']['track_layout']
        fixed = [c for c in after['clips'] if c['origin_kind'] == 'segment']
        self.assertEqual([(c['kind'], c['start_frame'], c['duration_frames'], c['link_id']) for c in fixed],
                         [('video', 0, 15, 'segment:story'), ('video', 135, 105, 'segment:story~1:insert'),
                          ('audio', 0, 15, 'segment:story'), ('audio', 135, 105, 'segment:story~1:insert')])
        self.assertEqual(len(self.server._session.history.active), 1)
        self.assertEqual(self.fixture.open()._edit_result()['timeline']['track_layout'], after)
        self.assertEqual(self.server._move_history(-1)['timeline']['track_layout'], before)
        self.assertEqual(self.server._move_history(1)['timeline']['track_layout'], after)

    def test_unchanged_insert_has_no_history_entry(self):
        result = self.apply('move_clips', clip_ids=['segment:story'], delta_frames=0, mode='insert')
        self.assertEqual(result['revision'], 0)
        self.assertEqual(self.server._session.history.ops, [])

    def test_copied_cues_keep_source_corrections_and_independent_identity(self):
        cue = self.server._edit_result()['cues'][0]
        self.server.m_transcript_correct(dict(id=cue['id'], revision=self.server._session.history.revision, text='Hello friend.'))
        snapshot = self.snapshot()
        self.apply('delete_clips', clip_ids=['segment:story'])
        copied = self.apply('paste_clips', snapshot=snapshot, start_frame=300)
        self.assertEqual(copied['cues'][0]['text'], 'Hello friend.')
        self.assertTrue(copied['cues'][0]['seg_id'].startswith('audio:copy:'))
        self.assertEqual((copied['cues'][0]['start_ms'], copied['cues'][0]['end_ms']), (11000, 12500))


if __name__ == '__main__':
    unittest.main()
