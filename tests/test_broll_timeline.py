import json
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from graycut import broll_timeline as timeline
from graycut.broll_media import MediaEntry, load_initial_media, seed_media
from graycut.broll_run import result_path
from graycut.broll_timeline import OverlayClip
from graycut.edits import EditContext, EditHistory, HistoryError, load_history, replay_edits, save_history
from graycut.models import Asset, EditSegment


class BrollTimelineTests(unittest.TestCase):
    def setUp(self):
        self.asset = Asset('screen', '/missing/screen.mp4', 'screen.mp4', 30, '30/1', '30/1',
                           30, 32, 32, 48000, 1, 'a' * 64, is_external=True)
        self.assets = {'screen': self.asset}
        self.clip = OverlayClip('original', 'screen', 10, 18, 60, 120, 2, 'section', 'run')

    def effects(self):
        return [{'id': 'z1', 'kind': 'zoom', 'in_s': 11, 'out_s': 15, 'rect': [.25, .25, .5, .5],
                 'enabled': True, 'stays_in': False},
                {'id': 'h1', 'kind': 'highlight', 'in_s': 12, 'out_s': 14, 'rect': [.1, .1, .2, .1], 'enabled': True}]

    def replace_op(self, clips):
        return {'kind': 'broll_replace', 'run_id': 'run', 'section_ids': ['section'],
                'clips': [asdict(clip) for clip in clips], 'results': [{'section_id': 'section'}]}

    def save_project(self, project, ops):
        history = EditHistory()
        for op in ops:
            if op['kind'] == 'broll_replace':
                path = result_path(project, op['run_id'])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(op))
            before, history = history, history.append(op)
            save_history(project, history, before.revision)
        return history

    def operation(self, clips, kind, **payload):
        return timeline.apply_overlay_operation(clips, {'id': 7, 'kind': kind, **payload}, self.assets, 30)

    def test_set_overlay_effect_adds_and_replaces_and_checks_shape_only(self):
        zoom, highlight = self.effects()
        zoom = {**zoom, 'out_s': zoom['in_s'] + 30}
        clips = self.operation([self.clip], 'overlay_effect_set', clip_id='original', effect=zoom)
        self.assertEqual(clips[0].effects, [zoom])
        clips = self.operation(clips, 'overlay_effect_set', clip_id='original', effect=highlight)
        changed = {**zoom, 'enabled': False}
        clips = self.operation(clips, 'overlay_effect_set', clip_id='original', effect=changed)
        self.assertEqual(clips[0].effects, [changed, highlight])
        with self.assertRaisesRegex(ValueError, 'needs one whole zoom or highlight'):
            timeline.validate_overlay_operation(dict(id=7, kind='overlay_effect_set', clip_id='original',
                                                    effect={**zoom, 'rect': [0, 0, 0, 1]}))

    def test_graphics_and_screencasts_overlap_without_trimming_each_other(self):
        graphic = replace(self.clip, clip_id='graphic', talking_head=False, kind='motion_graphics')
        clips = self.operation([self.clip], 'overlay_place', clip=asdict(graphic))
        self.assertEqual(len(clips), 2)
        clips = self.operation(clips, 'overlay_move', clip_id='graphic', start_frame=90)
        self.assertIn(self.clip, clips)
        changed = replace(self.clip, clip_id='replacement', start_frame=100)
        clips = self.operation(clips, 'overlay_place', clip=asdict(changed))
        self.assertEqual(next(c for c in clips if c.clip_id == 'graphic').start_frame, 90)
        self.assertEqual(next(c for c in clips if c.clip_id == 'graphic').duration_frames, 120)
        clips = self.operation(clips, 'overlay_delete', clip_id='graphic')
        self.assertIn(changed, clips)

    def test_merge_ignores_clips_on_the_other_layer(self):
        first = replace(self.clip, duration_frames=60, source_out_s=14)
        second = replace(first, clip_id='second', start_frame=120, source_in_s=14, source_out_s=18)
        graphic = replace(first, clip_id='graphic', start_frame=120, talking_head=False, kind='motion_graphics')
        clips = self.operation([first, graphic, second], 'overlay_merge', clip_id=first.clip_id)
        self.assertEqual(len(clips), 2)
        self.assertIn(graphic, clips)
        self.assertEqual(next(c for c in clips if c.clip_id == first.clip_id).duration_frames, 120)

    def test_middle_overwrite_maps_source_and_preserves_origin_with_stable_ids(self):
        replacement = OverlayClip('replacement', 'screen', 0, 1, 90, 30, 1)
        result = timeline.overwrite_clip([self.clip], replacement, 7, 30)
        survivors = [c for c in result if c.clip_id != 'replacement']
        self.assertEqual([(c.start_frame, c.end_frame) for c in survivors], [(60, 90), (120, 180)])
        self.assertEqual([(c.source_in_s, c.source_out_s) for c in survivors], [(10, 12), (14, 18)])
        self.assertTrue(all((c.speed, c.owner_section_id, c.run_id) == (2, 'section', 'run') for c in survivors))
        self.assertEqual(len({c.clip_id for c in result}), 3)
        self.assertEqual(result, timeline.overwrite_clip([self.clip], replacement, 7, 30))
        self.assertEqual(self.clip, OverlayClip('original', 'screen', 10, 18, 60, 120, 2, 'section', 'run'))

    def test_overwrite_full_edges_multiple_and_exact_adjacency(self):
        cases = [(60, 180, []), (30, 90, [(90, 180, 12, 18)]),
                 (150, 210, [(60, 150, 10, 16)]), (180, 210, [(60, 180, 10, 18)])]
        for start, end, expected in cases:
            with self.subTest(start=start):
                new = OverlayClip('new', 'screen', 0, (end-start)/30, start, end-start, 1)
                result = timeline.overwrite_clip([self.clip], new, 7, 30)
                self.assertEqual([(c.start_frame, c.end_frame, c.source_in_s, c.source_out_s)
                                  for c in result if c.clip_id != 'new'], expected)
        second = replace(self.clip, clip_id='second', start_frame=180)
        new = OverlayClip('new', 'screen', 0, 4, 150, 120, 1)
        survivors = [c for c in timeline.overwrite_clip([self.clip, second], new, 7, 30) if c.clip_id != 'new']
        self.assertEqual([(c.start_frame, c.end_frame, c.source_in_s, c.source_out_s) for c in survivors],
                         [(60, 150, 10, 16), (270, 300, 16, 18)])

    def test_move_does_not_overwrite_own_old_interval(self):
        moved = self.operation([self.clip], 'overlay_move', clip_id='original', start_frame=90)
        self.assertEqual(moved, [replace(self.clip, start_frame=90)])

    def test_split_merge_preserve_origin_and_reject_incompatible_clips(self):
        split = self.operation([self.clip], 'overlay_split', clip_id='original', at_frame=90)
        self.assertEqual([(c.source_in_s, c.source_out_s, c.start_frame, c.duration_frames) for c in split],
                         [(10, 12, 60, 30), (12, 18, 90, 90)])
        self.assertTrue(all((c.owner_section_id, c.run_id) == ('section', 'run') for c in split))
        merged = self.operation(split, 'overlay_merge', clip_id=split[0].clip_id)
        self.assertEqual([(c.source_in_s, c.source_out_s, c.start_frame, c.duration_frames, c.speed) for c in merged],
                         [(10, 18, 60, 120, 2)])
        for change in [{'run_id': 'other'}, {'source_in_s': 11}, {'speed': 1}, {'start_frame': 91}, {'opacity': .5}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.operation([split[0], replace(split[1], **change)], 'overlay_merge', clip_id=split[0].clip_id)

    def test_trim_and_speed_persist_complete_values_and_overwrite_expansion(self):
        neighbor = OverlayClip('neighbor', 'screen', 0, 2, 180, 60, 1)
        expanded = replace(self.clip, duration_frames=240, speed=1)
        result = self.operation([self.clip, neighbor], 'overlay_speed', clip_id='original', clip=asdict(expanded))
        self.assertEqual(result, [expanded])
        trimmed = replace(self.clip, source_in_s=12, start_frame=90, duration_frames=90)
        self.assertEqual(self.operation([self.clip], 'overlay_trim', clip_id='original', clip=asdict(trimmed)), [trimmed])
        self.assertEqual(self.operation([self.clip], 'overlay_delete', clip_id='original'), [])

    def test_settings_change_alone_and_survive_move_trim_speed_and_split(self):
        changed = self.operation([self.clip], 'overlay_props', clip_id='original', talking_head=False, opacity=.4)
        self.assertEqual(changed, [replace(self.clip, talking_head=False, opacity=.4)])
        trimmed = replace(self.clip, source_in_s=12, start_frame=90, duration_frames=90)
        for kind, payload in [('overlay_move', {'start_frame': 90}), ('overlay_trim', {'clip': asdict(trimmed)}),
                              ('overlay_speed', {'clip': asdict(replace(self.clip, duration_frames=240, speed=1))}),
                              ('overlay_split', {'at_frame': 90})]:
            with self.subTest(kind=kind):
                result = self.operation(changed, kind, clip_id='original', **payload)
                self.assertEqual([timeline.props(c) for c in result],
                                 [{'talking_head': False, 'visible': True, 'opacity': .4}] * len(result))
        hidden = self.operation(changed, 'overlay_props', clip_id='original', visible=False)
        self.assertEqual(hidden, [replace(self.clip, talking_head=False, visible=False, opacity=.4)])

    def test_invalid_settings_are_rejected(self):
        for payload in [{}, {'talking_head': 1}, {'visible': 'no'}, {'opacity': 1.5}, {'opacity': -.1},
                        {'opacity': True}, {'opacity': float('nan')}]:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.operation([self.clip], 'overlay_props', clip_id='original', **payload)
        with self.assertRaises(timeline.OverlayTargetMissing):
            self.operation([self.clip], 'overlay_props', clip_id='missing', visible=False)

    def test_overwrite_is_one_undo_and_v1_changes_leave_absolute_v2(self):
        ctx = EditContext({}, {}, self.assets)
        base = [EditSegment('screen', None, 0, 20, 0, 0, 1, seg_id='v1')]
        history = EditHistory().append({'kind': 'overlay_place', 'clip': asdict(self.clip)})
        new = OverlayClip('new', 'screen', 0, 1, 90, 30, 1)
        history = history.append({'kind': 'overlay_place', 'clip': asdict(new)})
        restored = replay_edits(base, history.move(-1).active, ctx)
        self.assertEqual(restored.overlays, [self.clip])
        self.assertEqual(replay_edits(base, history.active, ctx).log[-1]['status'], 'applied')
        history = history.append({'kind': 'delete', 'seg_id': 'v1'})
        state = replay_edits(base, history.active, ctx)
        self.assertEqual(state.segments, [])
        self.assertEqual(state.overlays, replay_edits([], history.ops[:2], ctx).overlays)
        self.assertEqual(replay_edits([], history.ops[:1], ctx).overlays, [self.clip])

    def test_media_removal_round_trip_restores_all_clips_even_when_original_missing(self):
        with tempfile.TemporaryDirectory() as project:
            path = Path(project) / 'screen.mp4'
            path.write_bytes(b'fixture')
            entry = MediaEntry('entry', 'screencast', replace(self.asset, path=str(path)))
            seed_media(project, [entry])
            ctx = EditContext({}, {}, {}, initial_media=load_initial_media(project))
            clips = [self.clip, OverlayClip('manual', 'screen', 1, 2, 200, 60, .5)]
            history = EditHistory()
            for clip in clips:
                before = history
                history = history.append({'kind': 'overlay_place', 'clip': asdict(clip)})
                save_history(project, history, before.revision)
            before = history
            history = history.append({'kind': 'media_remove', 'media_id': 'entry'})
            save_history(project, history, before.revision)
            state = replay_edits([], load_history(project).active, ctx)
            self.assertEqual((state.media, state.overlays), ({}, []))
            path.unlink()
            undone = load_history(project).move(-1)
            save_history(project, undone, history.revision)
            with patch('graycut.ingest.external_asset', side_effect=AssertionError('unexpected source probe')):
                state = replay_edits([], load_history(project).active, ctx)
            self.assertEqual(state.media, {'entry': entry})
            self.assertEqual(state.overlays, clips)
            import io
            from graycut.server import Server
            source = Path(project) / 'take.mp4'
            source.write_bytes(b'fixture source')
            with patch('graycut.ingest._probe', return_value={'duration': 3, 'v': {'duration': '3', 'r_frame_rate': '30/1', 'avg_frame_rate': '30/1', 'width': 32, 'height': 32}, 'a': {}}):
                result = Server(io.StringIO()).m_project_open({'project': project, 'inputs': [str(source)]})
            self.assertTrue(any(str(path) in warning for warning in result['warnings']))
            redone = undone.move(1)
            save_history(project, redone, undone.revision)
            state = replay_edits([], load_history(project).active, ctx)
            self.assertEqual((state.media, state.overlays), ({}, []))

    def test_validation_rejects_collisions_source_bounds_speed_and_origin(self):
        bad = [{'speed': 0}, {'speed': float('nan')}, {'speed': float('inf')}, {'speed': 10**1000},
               {'source_in_s': -1}, {'source_out_s': 31}, {'source_out_s': 10**1000},
               {'start_frame': -1}, {'duration_frames': 0}, {'duration_frames': True},
               {'start_frame': 10**1000}, {'duration_frames': 10**1000}, {'speed': 1}, {'run_id': None}, {'clip_id': ''}]
        for changes in bad:
            with self.subTest(changes=str(changes)[:80]), self.assertRaises(ValueError):
                timeline.validate_overlays([replace(self.clip, **changes)], self.assets, 30)
        for clips in [[self.clip, self.clip], [self.clip, replace(self.clip, clip_id='other', start_frame=70)]]:
            with self.assertRaises(ValueError):
                timeline.validate_overlays(clips, self.assets, 30)
        timeline.validate_overlays([self.clip, replace(self.clip, clip_id='other', start_frame=180)], self.assets, 30)

    def test_slow_fast_and_one_frame_survivors(self):
        for speed, duration, start, end, expected in [(.5, 480, 180, 300, [(10, 12), (14, 18)]),
                                                     (3.5, 120, 90, 120, [(10, 13.5), (17, 24)])]:
            clip = replace(self.clip, source_out_s=18 if speed == .5 else 24, duration_frames=duration, speed=speed)
            new = OverlayClip('new', 'screen', 0, (end-start)/30, start, end-start, 1)
            result = timeline.overwrite_clip([clip], new, 7, 30)
            self.assertEqual([(c.source_in_s, c.source_out_s) for c in result if c.clip_id != 'new'], expected)
            timeline.validate_overlays(result, self.assets, 30)
        new = OverlayClip('new', 'screen', 0, 118/30, 61, 118, 1)
        survivors = [c for c in timeline.overwrite_clip([self.clip], new, 7, 30) if c.clip_id != 'new']
        self.assertEqual([(c.start_frame, c.duration_frames) for c in survivors], [(60, 1), (179, 1)])
        timeline.validate_overlays(survivors, self.assets, 30)

    def test_tiny_retiming_must_still_equal_positive_derived_speed(self):
        for clip in [OverlayClip('tiny', 'screen', 0, 5e-324, 0, 60, 5e-324),
                     OverlayClip('tiny', 'screen', 0, 1e-20, 0, 30, 1e-13)]:
            with self.subTest(clip=clip), self.assertRaises(ValueError):
                timeline.validate_overlays([clip], self.assets, 30)

    def test_complete_edit_payloads_cannot_change_origin_or_asset(self):
        other = replace(self.asset, id='other')
        self.assets['other'] = other
        for kind in ['overlay_move', 'overlay_trim', 'overlay_speed']:
            for changes in [{'owner_section_id': 'other'}, {'run_id': 'other'},
                            {'owner_section_id': None, 'run_id': None}, {'asset_id': 'other'}]:
                with self.subTest(kind=kind, changes=changes), self.assertRaises(ValueError):
                    self.operation([self.clip], kind, clip_id='original', clip=asdict(replace(self.clip, **changes)))
        for kind, changes in [('overlay_move', {'source_in_s': 11, 'speed': 1.75}),
                              ('overlay_speed', {'start_frame': 61}),
                              ('overlay_trim', {'speed': 1, 'duration_frames': 240})]:
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                self.operation([self.clip], kind, clip_id='original', clip=asdict(replace(self.clip, **changes)))

    def test_missing_target_orphans_and_invalid_split_leaves_lane_unchanged(self):
        place = {'id': 1, 'kind': 'overlay_place', 'clip': asdict(self.clip)}
        bad = [{'id': 2, 'kind': 'overlay_move', 'clip_id': 'missing', 'start_frame': 0},
               {'id': 3, 'kind': 'overlay_split', 'clip_id': 'original', 'at_frame': 60}]
        state = replay_edits([], [place, *bad], EditContext({}, {}, self.assets))
        self.assertEqual(state.overlays, [self.clip])
        self.assertEqual([row['status'] for row in state.log], ['applied', 'orphaned', 'rejected'])

    def test_effects_follow_their_footage_through_move_speed_trim_split_merge_and_delete(self):
        clip = replace(self.clip, effects=self.effects())
        neighbor = OverlayClip('neighbor', 'screen', 0, 2, 180, 60, 1)
        trimmed = replace(self.clip, source_in_s=16, start_frame=150, duration_frames=30)
        for kind, payload in [('overlay_move', {'start_frame': 300}),
                              ('overlay_move', {'clip': asdict(replace(self.clip, start_frame=300))}),
                              ('overlay_speed', {'clip': asdict(replace(self.clip, duration_frames=240, speed=1))}),
                              ('overlay_trim', {'clip': asdict(trimmed)}),
                              ('overlay_trim', {'clip': {**asdict(trimmed), 'effects': []}}),
                              ('overlay_split', {'at_frame': 90})]:
            with self.subTest(kind=kind, payload=payload):
                result = self.operation([clip, neighbor], kind, clip_id='original', **payload)
                self.assertEqual([c.effects for c in result if c.clip_id != 'neighbor'],
                                 [self.effects()] * (2 if kind == 'overlay_split' else 1))
        restored = self.operation(self.operation([clip], 'overlay_trim', clip_id='original', clip=asdict(trimmed)),
                                  'overlay_trim', clip_id='original', clip=asdict(self.clip))
        self.assertEqual(restored, [clip])
        survivors = timeline.overwrite_clip([clip], OverlayClip('new', 'screen', 0, 1, 90, 30, 1), 7, 30)
        self.assertEqual([c.effects for c in survivors if c.clip_id != 'new'], [self.effects()] * 2)
        self.assertEqual(self.operation([clip, neighbor], 'overlay_delete', clip_id='original'), [neighbor])
        placed = self.operation([], 'overlay_place', clip=asdict(clip))
        self.assertEqual(placed, [self.clip])

    def test_effect_toggle_touches_one_piece_and_merge_keeps_the_target_copy(self):
        left, right = self.operation([replace(self.clip, effects=self.effects())], 'overlay_split',
                                     clip_id='original', at_frame=90)
        toggled = self.operation([left, right], 'overlay_effect', clip_id=right.clip_id, effect_id='z1', enabled=False)
        self.assertEqual(toggled, [left, replace(right, effects=[{**self.effects()[0], 'enabled': False},
                                                                 self.effects()[1]])])
        self.assertEqual(left.effects, self.effects())
        extra = {**self.effects()[1], 'id': 'h2', 'in_s': 16, 'out_s': 17}
        extended = replace(toggled[1], effects=[*toggled[1].effects, extra])
        merged = self.operation([left, extended], 'overlay_merge', clip_id=left.clip_id)
        self.assertEqual([c.effects for c in merged], [[*self.effects(), extra]])
        merged = self.operation([extended, replace(left, clip_id='second', start_frame=180, source_in_s=18,
                                                   source_out_s=20, duration_frames=30)],
                                'overlay_merge', clip_id=right.clip_id)
        self.assertEqual([c.effects for c in merged], [extended.effects])
        removed = self.operation([left], 'overlay_effect', clip_id=left.clip_id, effect_id='h1', remove=True)
        self.assertEqual([c.effects for c in removed], [self.effects()[:1]])
        with self.assertRaises(timeline.OverlayTargetMissing):
            self.operation(removed, 'overlay_effect', clip_id=left.clip_id, effect_id='h1', enabled=True)
        for payload in [{}, {'enabled': 1}, {'remove': False}, {'remove': True, 'enabled': True}, {'effect_id': ''}]:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.operation([left], 'overlay_effect', clip_id=left.clip_id, **{'effect_id': 'z1', **payload})

    def test_effects_survive_undo_redo_save_and_reopen(self):
        with tempfile.TemporaryDirectory() as project:
            ctx = EditContext({}, {}, self.assets)
            history = self.save_project(project, [
                self.replace_op([replace(self.clip, effects=self.effects())]),
                {'kind': 'overlay_effect', 'clip_id': 'original', 'effect_id': 'z1', 'enabled': False}])
            toggled = [{**self.effects()[0], 'enabled': False}, self.effects()[1]]
            reopened = load_history(project)
            self.assertEqual(replay_edits([], reopened.active, ctx).overlays[0].effects, toggled)
            self.assertEqual(replay_edits([], reopened.move(-1).active, ctx).overlays[0].effects, self.effects())
            self.assertEqual(replay_edits([], reopened.move(-1).move(1).active, ctx).overlays[0].effects, toggled)
            self.assertEqual(history, reopened)

    def test_highlight_padding_survives_save_split_and_switching_off(self):
        padded = {**self.effects()[1], 'pad': [14.5, 6]}
        with tempfile.TemporaryDirectory() as project:
            self.save_project(project, [self.replace_op([replace(self.clip, effects=[padded])])])
            self.assertEqual(load_history(project).ops[0]['clips'][0]['effects'], [padded])
        pieces = self.operation([replace(self.clip, effects=[])], 'overlay_effect_set', clip_id=self.clip.clip_id, effect=padded)
        self.assertEqual(pieces[0].effects, [padded])
        pieces = self.operation(pieces, 'overlay_effect', clip_id=self.clip.clip_id, effect_id='h1', enabled=False)
        self.assertEqual(pieces[0].effects, [{**padded, 'enabled': False}])

    def test_legacy_clips_load_without_effects_and_malformed_effects_reject_at_load(self):
        legacy = {k: v for k, v in asdict(self.clip).items() if k != 'effects'}
        self.assertEqual(timeline._decode_clip(legacy).effects, [])
        zoom, highlight = self.effects()
        malformed = [{**zoom, 'id': ''}, {**zoom, 'stays_in': 'yes'}, {**zoom, 'in_s': float('nan')},
                     {**zoom, 'out_s': float('inf')}, {**zoom, 'out_s': 11}, {**zoom, 'rect': [.1, .1, 0, .2]},
                     {**zoom, 'rect': [.6, .1, .5, .2]}, {**zoom, 'rect': [.1, .1, .2]}, {**zoom, 'enabled': 1},
                     {**zoom, 'kind': 'spotlight'}, {**zoom, 'note': 'x'}, {k: v for k, v in zoom.items() if k != 'stays_in'},
                     {**highlight, 'stays_in': False}, {**highlight, 'in_s': True}, {**zoom, 'pad': [40, 20]},
                     *({**highlight, 'pad': pad} for pad in (None, 20, [20], [20, 10, 5], ['20', 10], [7, 10], [20, 21], [float('nan'), 10]))]
        cases = [[effect] for effect in malformed] + [[zoom, {**highlight, 'id': 'z1'}], 'zoom', [['zoom']]]
        with tempfile.TemporaryDirectory() as project:
            path = Path(project) / 'edits.json'
            self.save_project(project, [self.replace_op([replace(self.clip, effects=self.effects())])])
            saved = json.loads(path.read_text())
            self.assertEqual(load_history(project).ops[0]['clips'][0]['effects'], self.effects())
            saved['ops'][0]['clips'][0]['effects'] = self.effects()[:1]
            path.write_text(json.dumps(saved))
            result_path(project, 'run').write_text(json.dumps({k: v for k, v in saved['ops'][0].items() if k != 'id'}))
            self.assertEqual(load_history(project).ops[0]['clips'][0]['effects'], self.effects()[:1])
            for effects in cases:
                with self.subTest(effects=effects):
                    saved['ops'][0]['clips'][0]['effects'] = effects
                    path.write_text(json.dumps(saved))
                    result_path(project, 'run').write_text(json.dumps(
                        {k: v for k, v in saved['ops'][0].items() if k != 'id'}))
                    with self.assertRaises(HistoryError):
                        load_history(project)

    def test_invalid_operation_rejects_replay_atomically_and_inactive_history(self):
        invalid = {'kind': 'overlay_place', 'clip': {**asdict(self.clip), 'speed': 0}}
        state = replay_edits([], [{'id': 1, **invalid}], EditContext({}, {}, self.assets))
        self.assertEqual(state.overlays, [])
        self.assertEqual(state.log[-1]['status'], 'rejected')
        with tempfile.TemporaryDirectory() as project, self.assertRaises(HistoryError):
            save_history(project, EditHistory().append(invalid).move(-1), 0)


if __name__ == '__main__':
    unittest.main()
