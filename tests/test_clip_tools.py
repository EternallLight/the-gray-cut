import copy
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path

import test_tracks
from graycut.broll_timeline import OverlayClip
from graycut.edits import EditContext, load_history, replay_edits, save_history
from graycut.export_tracks import write_tracks
from graycut.ingest import external_asset
from graycut.models import Attempt, EditSegment, SpokenToken
from graycut.reconciler import _greedy_window
from graycut.script_norm import normalize_script
from graycut.server import INVALID_EDIT, RpcError, serialize_timeline
from graycut.tracks import apply_layout, default_layout, resolve_clip_group
from graycut.words import corrected_by_asset


class ToolLayoutTests(unittest.TestCase):
    def setUp(self):
        fixture = test_tracks.TrackTests()
        fixture.setUp()
        self.assets = fixture.assets
        self.segments = fixture.segments
        self.layout = default_layout(self.segments, [], self.assets)

    def edit(self, action, **values):
        return apply_layout(self.layout, dict(id=7, action=action, **values), self.assets)

    def test_slide_clamps_against_fixed_neighbors_without_overwrite(self):
        for kind, lane in [('video', 'v1'), ('audio', 'a1')]:
            original = next(c for c in self.layout['clips'] if c['kind'] == kind)
            original['start_frame'] = 150
            self.layout['clips'].extend([{**original, 'id': kind+':before', 'origin_kind': 'placed', 'link_id': None,
                                          'start_frame': 0, 'duration_frames': 30, 'source_out_s': 1},
                                         {**original, 'id': kind+':after', 'origin_kind': 'placed', 'link_id': None,
                                          'start_frame': 300, 'duration_frames': 30, 'source_out_s': 1}])
        for requested, expected in [(-999, 30), (999, 180)]:
            changed = self.edit('move_clips', clip_ids=['segment:speech'], delta_frames=requested, mode='slide')
            group = [c for c in changed['clips'] if c['origin_kind'] == 'segment']
            self.assertEqual([c['start_frame'] for c in group], [expected, expected])
            self.assertEqual([c for c in changed['clips'] if c['origin_kind'] == 'placed'],
                             [c for c in self.layout['clips'] if c['origin_kind'] == 'placed'])

    def test_rate_stretch_preserves_endpoints_and_sync_and_clamps_all_companions(self):
        original = next(c for c in self.layout['clips'] if c['kind'] == 'audio')
        self.layout['clips'].append({**original, 'id': 'fixed', 'origin_kind': 'placed', 'link_id': None,
                                     'start_frame': 150, 'duration_frames': 30, 'source_out_s': 1})
        stretched = self.edit('rate_stretch', clip_id='segment:speech', duration_frames=77)
        group = [c for c in stretched['clips'] if c['origin_kind'] == 'segment']
        self.assertEqual([(c['start_frame'], c['duration_frames'], c['source_in_s'], c['source_out_s'], c['speed']) for c in group],
                         [(0, 77, 0, 4, 120/77)]*2)
        clamped = self.edit('rate_stretch', clip_id='segment:speech', duration_frames=999)
        self.assertEqual([c['duration_frames'] for c in clamped['clips'] if c['origin_kind'] == 'segment'], [150, 150])
        original['start_frame'] = 1
        with self.assertRaisesRegex(ValueError, 'different timing'):
            self.edit('rate_stretch', clip_id='segment:speech', duration_frames=60)

    def test_split_preserves_motion_effects_provenance_and_outer_fades(self):
        for c in self.layout['clips']:
            c.update(motion=dict(offset_x=12, offset_y=-8, scale=1.5) if c['kind'] == 'video' else None,
                     provenance=dict(kind='speech', origin_id='speech', span_id=1))
            c[c['kind']+'_fade_in_frames'] = 4
            c[c['kind']+'_fade_out_frames'] = 5
        before = copy.deepcopy(self.layout)
        split = self.edit('split_clips', clip_ids=['segment:speech', 'audio:segment:speech'], at_frame=60)
        self.assertEqual(self.layout, before)
        self.assertEqual(len(split['clips']), 4)
        for kind in ['video', 'audio']:
            pieces = sorted([c for c in split['clips'] if c['kind'] == kind], key=lambda c: c['start_frame'])
            self.assertEqual([(c['start_frame'], c['duration_frames'], c['source_in_s'], c['source_out_s']) for c in pieces],
                             [(0, 60, 0, 2), (60, 60, 2, 4)])
            self.assertEqual([c['origin_id'] for c in pieces], ['speech', 'speech:7'])
            self.assertEqual([(c[kind+'_fade_in_frames'], c[kind+'_fade_out_frames']) for c in pieces],
                             [(4, 0), (0, 5)])
            self.assertEqual([c['provenance'] for c in pieces], [dict(kind='speech', origin_id='speech', span_id=1)]*2)
        self.assertEqual([c['motion'] for c in split['clips'] if c['kind'] == 'video'], [dict(offset_x=12, offset_y=-8, scale=1.5)]*2)
        self.assertEqual(self.edit('split_clips', clip_ids=['segment:speech'], at_frame=120), self.layout)

    def test_blade_through_a_linked_talking_head_leaves_no_audio_fade_at_the_cut(self):
        audio = next(c for c in self.layout['clips'] if c['kind'] == 'audio')
        audio.update(audio_fade_in_frames=3, audio_fade_out_frames=3)
        split = self.edit('split_clips', clip_ids=['segment:speech'], at_frame=30)
        self.assertEqual(sorted((c['start_frame'], c['audio_fade_in_frames'], c['audio_fade_out_frames'])
                                for c in split['clips'] if c['kind'] == 'audio'), [(0, 3, 0), (30, 0, 3)])

    def test_tools_reject_locked_partner_atomically(self):
        next(t for t in self.layout['tracks'] if t['id'] == 'a1')['locked'] = True
        for action, values in [('rate_stretch', dict(clip_id='segment:speech', duration_frames=60)),
                               ('split_clips', dict(clip_ids=['segment:speech'], at_frame=60)),
                               ('move_clips', dict(clip_ids=['segment:speech'], delta_frames=20, mode='slide'))]:
            before = copy.deepcopy(self.layout)
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, 'locked'):
                self.edit(action, **values)
            self.assertEqual(self.layout, before)

    def test_razor_partitions_wholly_right_linked_companion(self):
        video = next(c for c in self.layout['clips'] if c['kind'] == 'video')
        video.update(start_frame=30, duration_frames=60, source_out_s=2)
        changed = self.edit('split_clips', clip_ids=['audio:segment:speech'], at_frame=15)
        self.assertEqual({c['id'] for c in resolve_clip_group(changed, ['segment:speech'])},
                         {'segment:speech', 'audio:segment:speech:7'})
        self.assertEqual({c['id'] for c in resolve_clip_group(changed, ['audio:segment:speech'])}, {'audio:segment:speech'})

    def test_generated_overlay_razor_keeps_owner_raw_effects_and_semantic_merge(self):
        effect = dict(id='zoom', kind='zoom', in_s=1, out_s=3, rect=[.2, .2, .5, .5], enabled=True, stays_in=False)
        overlay = OverlayClip('screen', 'take', 0, 4, 0, 120, 1, owner_section_id='section', run_id='run', effects=[effect])
        context = EditContext({}, {}, self.assets)
        baseline = default_layout(self.segments, [overlay], self.assets)
        baseline['baseline'] = copy.deepcopy(baseline)
        from graycut.edits import ReplayState
        start = ReplayState(copy.deepcopy(self.segments), [], self.assets, [], [], {}, [overlay], baseline)
        state = replay_edits(self.segments, [dict(id=7, kind='timeline_edit', action='split_clips',
                                                 clip_ids=['overlay:screen'], at_frame=60)], context, start=start)
        self.assertEqual(state.log[-1]['status'], 'applied')
        self.assertEqual([(c.clip_id, c.owner_section_id, c.run_id, c.effects) for c in state.overlays],
                         [('screen', 'section', 'run', [effect]), ('screen~7:right', 'section', 'run', [effect])])
        merged = replay_edits(self.segments, [dict(id=8, kind='overlay_merge', clip_id='screen', separate_layers=True)], context, start=state.checkpoint)
        self.assertEqual(merged.log[-1]['status'], 'applied', merged.log)
        self.assertEqual([(c.clip_id, c.source_in_s, c.source_out_s, c.duration_frames, c.effects) for c in merged.overlays],
                         [('screen', 0, 4, 120, [effect])])

    def test_multi_segment_razor_keeps_each_child_next_to_its_parent(self):
        base = [self.segments[0], replace(self.segments[0], seg_id='second', source_in_s=4, source_out_s=8)]
        operations = [dict(id=1, kind='timeline_edit', action='move_clips', clip_ids=['segment:second', 'audio:segment:second'],
                           delta_frames=-120, track_targets={'segment:second': 'v2', 'audio:segment:second': 'a2'}),
                      dict(id=2, kind='timeline_edit', action='split_clips', clip_ids=['segment:speech', 'segment:second'], at_frame=60)]
        state = replay_edits(base, operations, EditContext({}, {}, self.assets))
        self.assertEqual([entry['status'] for entry in state.log], ['applied', 'applied'])
        self.assertEqual([s.seg_id for s in state.segments], ['speech', 'speech:2', 'second', 'second:2'])
        merged = replay_edits(base, [*operations, dict(id=3, kind='merge', seg_id='speech')], EditContext({}, {}, self.assets))
        self.assertEqual(merged.log[-1]['status'], 'applied')


class ToolHistoryTests(unittest.TestCase):
    setUp = test_tracks.NarrationTranscriptTests.setUp
    open = test_tracks.NarrationTranscriptTests.open
    edit = test_tracks.NarrationTranscriptTests.edit
    words = test_tracks.NarrationTranscriptTests.words
    captions = test_tracks.NarrationTranscriptTests.captions

    def test_dense_speech_retime_refusal_keeps_saved_and_live_state(self):
        spans, tokens = normalize_script(' '.join(['word'] * 40) + '.')
        span = spans[0]
        spoken = {'take': [SpokenToken(index, 'take', .1 + index * .45, .3 + index * .45,
                                      'word.' if index == 39 else 'word', 1) for index in range(40)]}
        window = _greedy_window(tokens[span.lo:span.hi], spoken['take'], 0)
        attempt = Attempt('take', span.span_id, 0, 40, 1, 1,
                          matched_idxs=window.matched_idxs, matched_pairs=window.pairs)
        self.ctx = EditContext(spoken, {span.span_id: span}, self.ctx.assets, tokens=tokens, attempts=[attempt])
        self.ctx.corrected = corrected_by_asset([attempt], tokens, self.ctx.span_by_id, spoken)
        self.base = [EditSegment('take', span.span_id, 0, 20, 0, 0, 1, seg_id='story')]
        save_history(self.project.name, self.server._session.history, 0)
        self.server = self.open()
        before = copy.deepcopy(self.server._edit_result())
        history = self.server._session.history
        root = Path(self.project.name)
        saved = {path.relative_to(root): path.read_bytes() for path in root.rglob('*') if path.is_file()}
        self.assertEqual(len(before['words']), 40)
        with self.assertRaisesRegex(RpcError, 'too short for its spoken words.*longer duration') as caught:
            self.server.m_edits_apply({'expected_revision': history.revision,
                                      'op': dict(kind='timeline_edit', action='rate_stretch',
                                                 clip_id='segment:story', duration_frames=1)})
        self.assertEqual(caught.exception.code, INVALID_EDIT)
        self.assertIn('too many words for millisecond cues in clip story', str(caught.exception.__cause__))
        self.assertEqual({path.relative_to(root): path.read_bytes() for path in root.rglob('*') if path.is_file()}, saved)
        self.assertIs(self.server._session.history, history)
        self.assertEqual(load_history(self.project.name), history)
        self.assertEqual(self.server._edit_result(), before)
        self.assertEqual(self.open()._edit_result(), before)
        accepted = self.edit('rate_stretch', clip_id='segment:story', duration_frames=2)
        self.assertEqual((self.server._session.history.cursor, accepted['revision']),
                         (history.cursor + 1, history.revision + 1))
        self.assertEqual(len(accepted['words']), 40)
        self.assertTrue(all(0 <= word['start_ms'] < word['end_ms'] <= 67 for word in accepted['words']))
        self.assertEqual({clip['duration_frames'] for clip in accepted['timeline']['track_layout']['clips']}, {2})
        self.assertEqual(self.open()._edit_result(), accepted)
        undone = self.server._move_history(-1)
        self.assertEqual((undone['words'], undone['cues'], undone['timeline']),
                         (before['words'], before['cues'], before['timeline']))
        self.assertEqual(self.open()._edit_result(), undone)
        redone = self.server._move_history(1)
        self.assertEqual((redone['words'], redone['cues'], redone['timeline']),
                         (accepted['words'], accepted['cues'], accepted['timeline']))
        self.assertEqual(self.open()._edit_result(), redone)

    def test_retime_literal_words_cues_captions_endpoint_and_history(self):
        result = self.edit('rate_stretch', clip_id='segment:story', duration_frames=60)
        expected = [('Hello', 500, 750), ('there.', 1000, 1250)]
        self.assertEqual(self.words(), expected)
        self.assertEqual([(c['start_ms'], c['end_ms']) for c in result['cues']], [(500, 1250)])
        self.assertEqual(result['timeline']['segments'][0]['duration'], dict(num=60, den=30))
        self.assertEqual(max(c['start_frame']+c['duration_frames'] for c in result['timeline']['track_layout']['clips']), 60)
        words, cues = self.captions()
        self.assertIn('00:00:00,500 --> 00:00:00,750\nHello', words)
        self.assertIn('00:00:00,500 --> 00:00:01,500\nHello there.', cues)
        self.server._move_history(-1)
        self.assertEqual(self.words(), [('Hello', 1000, 1500), ('there.', 2000, 2500)])
        self.server._move_history(1)
        self.assertEqual(self.words(), expected)
        self.assertEqual(self.words(self.open()), expected)
        self.edit('move_clips', clip_ids=['segment:story'], delta_frames=90, mode='slide')
        self.assertEqual(self.words(), [('Hello', 3500, 3750), ('there.', 4000, 4250)])

    def test_retime_existing_speed_action_updates_speech_projection(self):
        self.edit('speed', clip_id='segment:story', speed=2)
        self.assertEqual(self.words(), [('Hello', 500, 750), ('there.', 1000, 1250)])
        self.assertEqual(self.server._edit_result()['timeline']['segments'][0]['duration'], dict(num=60, den=30))

    def test_caption_padding_stops_at_the_retimed_endpoint(self):
        self.edit('trim', clip_id='segment:story', source_in_s=0, source_out_s=2.5)
        self.edit('rate_stretch', clip_id='segment:story', duration_frames=30)
        self.assertEqual(self.words(), [('Hello', 400, 600), ('there.', 800, 1000)])
        self.assertIn('00:00:00,400 --> 00:00:01,000\nHello there.', self.captions()[1])

    def test_half_frame_source_cut_keeps_right_cue_membership(self):
        self.edit('rate_stretch', clip_id='segment:story', duration_frames=240)
        result = self.edit('split_clips', clip_ids=['segment:story'], at_frame=135)
        self.assertEqual([(c['text'], c['start_ms'], c['end_ms']) for c in result['cues']], [('Hello', 2000, 3000), ('there.', 4500, 5000)])

    def test_razor_after_retime_retains_words_and_semantic_merge(self):
        self.edit('rate_stretch', clip_id='segment:story', duration_frames=60)
        split = self.edit('split_clips', clip_ids=['segment:story'], at_frame=30)
        self.assertEqual([s['seg_id'] for s in split['timeline']['segments']], ['story', 'story:2'])
        self.assertEqual([s['duration']['num'] for s in split['timeline']['segments']], [30, 30])
        self.assertEqual(self.words(), [('Hello', 500, 750), ('there.', 1000, 1250)])
        merged = self.server.m_edits_apply(dict(kind='merge', seg_id='story'))
        self.assertEqual(len(merged['timeline']['segments']), 1)
        self.assertEqual(self.words(), [('Hello', 500, 750), ('there.', 1000, 1250)])

    def test_new_different_speed_merge_rejects_without_changing_saved_history(self):
        self.edit('rate_stretch', clip_id='segment:story', duration_frames=60)
        self.edit('split_clips', clip_ids=['segment:story'], at_frame=30)
        self.edit('rate_stretch', clip_id='segment:story:2', duration_frames=45)
        before = self.server._session.history
        with self.assertRaisesRegex(RpcError, 'different speed'):
            self.server.m_edits_apply(dict(kind='merge', seg_id='story'))
        self.assertEqual(self.server._session.history, before)
        legacy = replay_edits(self.base, [*before.active, dict(id=4, kind='merge', seg_id='story')], self.ctx)
        self.assertEqual(legacy.log[-1]['status'], 'applied')

    def test_shift_razor_is_one_history_entry_and_boundary_noop(self):
        self.edit('place', asset_id='take', track_id='v2', start_frame=0)
        layout = self.server._track_layout(self.server._last)
        before = self.server._session.history
        self.edit('split_clips', clip_ids=[c['id'] for c in layout['clips']], at_frame=60)
        self.assertEqual(self.server._session.history.cursor, before.cursor+1)
        self.assertEqual(len(self.server._track_layout(self.server._last)['clips']), 8)
        undone = self.server._move_history(-1)
        self.assertEqual(undone['timeline']['track_layout']['clips'], self.open()._edit_result()['timeline']['track_layout']['clips'])
        self.server._move_history(1)
        before = self.server._session.history
        self.edit('split_clips', clip_ids=['segment:story'], at_frame=0)
        self.assertEqual(self.server._session.history, before)

    def test_offset_link_split_does_not_create_a_nonintersecting_audio_child(self):
        self.edit('unlink', clip_id='segment:story')
        self.edit('move', clip_id='audio:segment:story', start_frame=150)
        self.edit('link', clip_id='segment:story')
        split = self.edit('split_clips', clip_ids=['segment:story'], at_frame=60)
        sound = [c for c in split['timeline']['track_layout']['clips'] if c['kind'] == 'audio']
        self.assertEqual([(c['id'], c['start_frame'], c['duration_frames']) for c in sound], [('audio:segment:story', 150, 120)])
        self.assertEqual(self.open()._edit_result()['timeline']['track_layout'], split['timeline']['track_layout'])

    def test_offset_intersecting_link_uses_absolute_frame_for_each_source(self):
        self.edit('unlink', clip_id='segment:story')
        self.edit('move', clip_id='audio:segment:story', start_frame=30)
        self.edit('link', clip_id='segment:story')
        split = self.edit('split_clips', clip_ids=['segment:story'], at_frame=60)
        clips = split['timeline']['track_layout']['clips']
        self.assertEqual([(c['start_frame'], c['duration_frames'], c['source_in'], c['source_out']) for c in clips if c['kind'] == 'audio'],
                         [(30, 30, dict(num=0, den=1), dict(num=1, den=1)), (60, 90, dict(num=1, den=1), dict(num=4, den=1))])
        self.assertEqual(self.open()._edit_result()['timeline']['track_layout'], split['timeline']['track_layout'])

    def test_placed_origin_split_stays_placed_with_fresh_piece_identity(self):
        self.edit('place', asset_id='take', track_id='v2', start_frame=0)
        split = self.edit('split_clips', clip_ids=['placed:1'], at_frame=60)
        placed = [c for c in split['timeline']['track_layout']['clips'] if c['origin_kind'] == 'placed']
        self.assertEqual([(c['id'], c['origin_id']) for c in placed],
                         [('placed:1', 'placed:1'), ('audio:placed:1', 'placed:1'),
                          ('placed:1~2:right', 'placed:1~2:right'), ('audio:placed:1~2:right', 'placed:1~2:right')])
        self.assertEqual(self.open()._edit_result()['timeline']['track_layout'], split['timeline']['track_layout'])


class ToolMediaTests(unittest.TestCase):
    setUp = test_tracks.TrackMediaTests.setUp

    def test_rate_stretch_preview_effects_and_xml_share_canonical_time(self):
        asset = external_asset(test_tracks.tiny_media(self.media))
        effect = dict(id='zoom', kind='zoom', in_s=.5, out_s=1.5, rect=[.2, .2, .5, .5], enabled=True, stays_in=False)
        overlay = OverlayClip('screen', asset.id, 0, 2, 0, 60, 1, effects=[effect])
        assets = {asset.id: asset}
        layout = default_layout([], [overlay], assets)
        layout['clips'][0]['motion'] = dict(offset_x=8, offset_y=-4, scale=1.25)
        layout = apply_layout(layout, dict(id=1, action='rate_stretch', clip_id='overlay:screen', duration_frames=77), assets)
        from graycut.tracks import project_layout
        _, overlays = project_layout(layout, [], [overlay])
        wire = serialize_timeline([], assets, overlays=overlays, layout=layout)
        video = next(c for c in wire['track_layout']['clips'] if c['kind'] == 'video')
        self.assertEqual(video['effect_plan'], wire['overlays'][0]['effect_plan'])
        zoom = video['effect_plan']['zooms'][0]
        self.assertAlmostEqual(zoom['start_s'], .5/(60/77))
        self.assertAlmostEqual(zoom['in_end_s'], (.5+1/3)/(60/77))
        self.assertAlmostEqual(zoom['end_s'], 77/30)
        output = self.media/'retimed.xml'
        write_tracks(layout, [], assets, output)
        root = ET.parse(output).getroot()
        self.assertEqual(root.findtext('sequence/duration'), '77')
        for c in root.findall('.//clipitem'):
            self.assertEqual((c.findtext('start'), c.findtext('end'), c.findtext('in'), c.findtext('out')), ('0', '77', '0', '77'))
            self.assertAlmostEqual(float(c.findtext("filter/effect[effectid='timeremap']/parameter[parameterid='speed']/value")), 6000/77)
        self.assertEqual(layout['clips'][0]['effects'], [effect])
        self.assertEqual(layout['clips'][0]['motion'], dict(offset_x=8, offset_y=-4, scale=1.25))


if __name__ == '__main__':
    unittest.main()
