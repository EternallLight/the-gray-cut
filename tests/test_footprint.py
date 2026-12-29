import tempfile
import unittest
from copy import deepcopy
from dataclasses import asdict, replace

from graycut.edits import EditHistory, HistoryError, _validate_history, load_history, replay_edits, save_history, stamp_take
from graycut.tracks import default_layout, validate_layout
from test_edits import _fixture


def batch(identity, **step):
    return dict(id=identity, kind='timeline_edit', action='batch', steps=[step])


def group(identity=9, **op):
    return dict(id=identity, kind='group', footprint=True, ops=[op])


class FootprintCase(unittest.TestCase):
    def setUp(self):
        self.base, self.ctx, _, _ = _fixture()
        layout = default_layout(self.base, [], self.ctx.assets)
        end = layout['clips'][0]['duration_frames']
        self.ops = [dict(id=1, kind='timeline_edit', action='batch', steps=[
            dict(action='place', asset_id='2', track_id='v2', start_frame=end-20, source_in_s=0, source_out_s=3),
            dict(action='place', asset_id='2', track_id='v3', start_frame=240, source_in_s=10, source_out_s=12)])]
        self.crossing, self.later = 'placed:1.0', 'placed:1.1'

    def replay(self, ops=None):
        return replay_edits(self.base, self.ops if ops is None else ops, deepcopy(self.ctx))

    def clip(self, state, identity):
        return next(c for c in state.layout['clips'] if c['id'] == identity)

    def pos(self, state, identity):
        c = self.clip(state, identity)
        return c['start_frame'], c['duration_frames']

    def cut(self, segment='0'):
        return batch(2, action='ripple_delete', clip_id='segment:'+segment, asset_id='1',
                     source_in_s=1.4 if segment == '0' else 5.4, source_out_s=1.7 if segment == '0' else 5.7)

    def applied(self, state):
        self.assertEqual(state.log[-1]['status'], 'applied', state.log)
        validate_layout(state.layout, state.assets)

    def unchanged(self, before, after, reason):
        self.assertEqual(after.log[-1]['status'], 'orphaned', after.log)
        self.assertIn(reason, after.log[-1]['note'])
        self.assertEqual(after.layout, before.layout)
        self.assertEqual(after.segments, before.segments)

    def test_first_pause_merge_and_read_move_screencasts_but_old_ops_do_not(self):
        from graycut.broll_timeline import OverlayClip

        overlay = dict(id=1, kind='overlay_place', clip=asdict(OverlayClip('screen', '2', 10, 11, 90, 30, 1)))
        for op in [dict(kind='restore_pause', seg_id='0', edge='out', ms=240),
                   dict(kind='merge', seg_id='0'), self.alternate()['ops'][0]]:
            with self.subTest(kind=op['kind']):
                if op['kind'] == 'merge':
                    self.base[1] = replace(self.base[1], span_id=0)
                else:
                    self.base, self.ctx, _, _ = _fixture()
                if op['kind'] == 'alternate':
                    self.ctx.spoken_by_asset['2'][2] = replace(self.ctx.spoken_by_asset['2'][2], start=4, end=4.5)
                before = self.replay([overlay])
                self.assertIsNone(before.layout)
                after = self.replay([overlay, group(**op)])
                self.applied(after)
                delta = (round(sum(s.source_out_s-s.source_in_s for s in after.segments)*30)
                         - round(sum(s.source_out_s-s.source_in_s for s in before.segments)*30))
                self.assertNotEqual(delta, 0)
                self.assertEqual(after.overlays[0].start_frame, 90+delta)
                legacy = self.replay([overlay, dict(id=9, **op)])
                self.assertEqual(legacy.overlays[0].start_frame, 90)

    def test_longer_out_moves_every_track_once_after_a_cut(self):
        self.ops.append(self.cut('1'))
        before = self.replay()
        old = self.clip(before, 'segment:0')
        after = self.replay(self.ops+[group(kind='adjust', seg_id='0', edge='out', delta_ms=300)])
        self.applied(after)
        delta = self.clip(after, 'segment:0')['duration_frames']-old['duration_frames']
        self.assertEqual(delta, 9)
        point = old['start_frame']+old['duration_frames']
        for c in before.layout['clips']:
            with self.subTest(clip=c['id']):
                now = self.clip(after, c['id'])
                self.assertEqual(now['start_frame'], c['start_frame']+(delta if c['start_frame'] >= point else 0))
        for identity in (self.crossing, 'audio:'+self.crossing):
            self.assertEqual(self.pos(after, identity)[1], self.pos(before, identity)[1]+delta)
            self.assertAlmostEqual(self.clip(after, identity)['source_out_s'], self.clip(before, identity)['source_out_s']+.3)

    def test_pause_extends_touching_screencasts_only_with_room_to_grow(self):
        point = default_layout(self.base, [], self.ctx.assets)['clips'][0]['duration_frames']
        for available, locked in ((12, False), (3, False), (0, False), (12, True)):
            with self.subTest(available=available, locked=locked):
                left_out = self.ctx.assets['2'].duration_s-available/30
                ops = [dict(id=1, kind='timeline_edit', action='batch', steps=[
                    dict(action='place', asset_id='2', track_id='v2', start_frame=point-30,
                         source_in_s=left_out-1, source_out_s=left_out, policy='screencast'),
                    dict(action='place', asset_id='1', track_id='v2', start_frame=point,
                         source_in_s=10, source_out_s=11, policy='screencast')])]
                if locked:
                    ops += [dict(id=2, kind='timeline_edit', action='move', clip_id='audio:placed:1.0',
                                 track_id='a3', start_frame=point-30),
                            dict(id=3, kind='timeline_edit', action='track_settings', track_id='a3', locked=True)]
                after = self.replay(ops+[group(kind='restore_pause', seg_id='0', edge='out', ms=240)])
                self.assertTrue(all(entry['status'] == 'applied' for entry in after.log), after.log)
                self.applied(after)
                growth = 0 if locked else min(7, available)
                for prefix in ('', 'audio:'):
                    self.assertEqual(self.pos(after, prefix+'placed:1.0'), (point-30, 30+growth))
                    self.assertEqual(self.pos(after, prefix+'placed:1.1'), (point+7, 30))

    def test_pause_does_not_extend_a_screencast_over_independent_audio(self):
        point = default_layout(self.base, [], self.ctx.assets)['clips'][0]['duration_frames']
        ops = [dict(id=1, kind='timeline_edit', action='batch', steps=[
            dict(action='place', asset_id='2', track_id='v2', start_frame=point-30,
                 source_in_s=0, source_out_s=1, policy='screencast'),
            dict(action='place', asset_id='1', track_id='v2', start_frame=point,
                 source_in_s=10, source_out_s=11, policy='screencast')])]
        ops += [batch(2, action='unlink', clip_id='placed:1.0'),
                batch(3, action='move_clips', clip_ids=['audio:placed:1.0'], delta_frames=70),
                dict(id=4, kind='timeline_edit', action='link', clip_id='placed:1.0')]
        before = self.replay(ops)
        audio = self.clip(before, 'audio:placed:1.0')
        self.assertEqual(audio['link_id'], 'placed:1.0')
        ops.append(batch(5, action='place', asset_id='1', track_id=audio['track_id'], start_frame=point+73,
                         source_in_s=10, source_out_s=11))
        after = self.replay(ops+[group(kind='restore_pause', seg_id='0', edge='out', ms=240)])
        self.applied(after)
        self.assertEqual(self.pos(after, 'placed:1.0'), (point-30, 33))
        self.assertEqual(self.pos(after, audio['id']), (point+47, 33))
        self.assertEqual(self.pos(after, 'placed:5.0'), (point+80, 30))

    def test_longer_in_moves_clips_inside_the_sentence(self):
        self.ops.append(batch(2, action='place', asset_id='2', track_id='v3', start_frame=65, source_in_s=15, source_out_s=16))
        before = self.replay()
        after = self.replay(self.ops+[group(kind='adjust', seg_id='1', edge='in', delta_ms=-300)])
        self.applied(after)
        self.assertEqual(self.pos(after, 'segment:1'), (self.pos(before, 'segment:1')[0], self.pos(before, 'segment:1')[1]+9))
        self.assertEqual(self.pos(after, 'placed:2.0')[0], self.pos(before, 'placed:2.0')[0]+9)
        self.assertEqual(self.pos(after, 'segment:0'), self.pos(before, 'segment:0'))

    def test_pause_and_adjust_stop_at_the_next_take_clip(self):
        for kind, values in [('restore_pause', dict(ms=5000)), ('adjust', dict(delta_ms=5000))]:
            with self.subTest(kind=kind):
                after = self.replay(self.ops+[group(kind=kind, seg_id='0', edge='out', **values)])
                self.applied(after)
                self.assertAlmostEqual(after.segments[0].source_out_s, after.segments[1].source_in_s)

    def test_growth_stops_at_same_take_footage_across_other_takes(self):
        self.base.insert(1, replace(self.base[0], asset_id='2', span_id=99, seg_id='between'))
        for edge, target in [('out', '0'), ('in', '1')]:
            for kind in ('adjust', 'restore_pause'):
                with self.subTest(edge=edge, kind=kind):
                    values = dict(ms=3000) if kind == 'restore_pause' else dict(delta_ms=3000 if edge == 'out' else -3000)
                    after = self.replay(self.ops+[group(kind=kind, seg_id=target, edge=edge, **values)])
                    self.applied(after)
                    self.assertAlmostEqual(after.segments[0].source_out_s, after.segments[2].source_in_s)
        bare = self.replay([dict(id=9, kind='adjust', seg_id='0', edge='out', delta_ms=3000)])
        self.assertGreater(bare.segments[0].source_out_s, bare.segments[2].source_in_s)

    def test_stretched_clip_grows_on_its_timeline_frame_grid(self):
        self.ops.append(dict(id=2, kind='timeline_edit', action='rate_stretch', clip_id='segment:1', duration_frames=30))
        before = self.replay()
        old = self.clip(before, 'segment:1')
        for edge in ('in', 'out'):
            for kind in ('adjust', 'restore_pause'):
                with self.subTest(edge=edge, kind=kind):
                    values = dict(ms=240) if kind == 'restore_pause' else dict(delta_ms=300 if edge == 'out' else -300)
                    after = self.replay(self.ops+[group(kind=kind, seg_id='1', edge=edge, **values)])
                    self.applied(after)
                    video = self.clip(after, 'segment:1')
                    delta = round((.24 if kind == 'restore_pause' else .3)*30/old['speed'])
                    self.assertEqual(video['duration_frames'], old['duration_frames']+delta)
                    self.assertEqual(video['speed'], old['speed'])
                    audio = self.clip(after, 'audio:segment:1')
                    for key in ('source_in_s', 'source_out_s', 'duration_frames', 'speed'):
                        self.assertEqual(video[key], audio[key])
                    self.assertEqual(self.pos(after, self.later)[0], self.pos(before, self.later)[0]+delta)

    def test_growth_cannot_add_more_footage_from_an_overlapping_read(self):
        self.base[1] = replace(self.base[1], source_in_s=2.5, source_out_s=4.5)
        before = self.replay()
        for edge, target in [('out', '0'), ('in', '1')]:
            for kind in ('adjust', 'restore_pause'):
                with self.subTest(edge=edge, kind=kind):
                    values = dict(ms=1000) if kind == 'restore_pause' else dict(delta_ms=1000 if edge == 'out' else -1000)
                    after = self.replay(self.ops+[group(kind=kind, seg_id=target, edge=edge, **values)])
                    self.applied(after)
                    self.assertEqual([(s.source_in_s, s.source_out_s) for s in after.segments],
                                     [(s.source_in_s, s.source_out_s) for s in before.segments])
                    self.assertEqual(self.pos(after, self.later), self.pos(before, self.later))

    def test_half_frame_slips_keep_every_clip_position_and_length(self):
        self.ctx.assets['1'] = replace(self.ctx.assets['1'], duration_s=29.99)
        for first, last in [(10, 31), (11, 32), (10, 30), (11, 31)]:
            self.base[0] = replace(self.base[0], source_in_s=first/30, source_out_s=last/30)
            before = self.replay()
            for delta in (50, 150, 250, -50, -150, 100000, -100000):
                with self.subTest(first=first, last=last, delta=delta):
                    after = self.replay(self.ops+[group(kind='adjust', seg_id='0', edge='slip', delta_ms=delta)])
                    self.applied(after)
                    self.assertEqual({c['id']: (c['start_frame'], c['duration_frames']) for c in after.layout['clips']},
                                     {c['id']: (c['start_frame'], c['duration_frames']) for c in before.layout['clips']})
                    video, audio = (self.clip(after, identity) for identity in ('segment:0', 'audio:segment:0'))
                    self.assertEqual(video['source_in_s'], audio['source_in_s'])
                    self.assertEqual(video['source_out_s'], audio['source_out_s'])
                    self.assertGreaterEqual(video['source_in_s'], 0)
                    self.assertLessEqual(video['source_out_s'], 29.99)

    def test_stretched_merge_keeps_all_source_footage(self):
        self.ops.append(dict(id=2, kind='timeline_edit', action='rate_stretch', clip_id='segment:1', duration_frames=30))
        for gap in (False, True):
            step = (dict(action='ripple_delete', clip_id='segment:1', asset_id='1', source_in_s=5.0, source_out_s=5.2)
                    if gap else dict(action='split_clips', clip_ids=['segment:1'], at_frame=75))
            ops = self.ops+[batch(3, **step)]
            before = self.replay(ops)
            videos = [c for c in before.layout['clips'] if c['kind'] == 'video' and c.get('span_id') == 1]
            after = self.replay(ops+[group(kind='merge', seg_id='1')])
            self.applied(after)
            merged = self.clip(after, 'segment:1')
            self.assertAlmostEqual(merged['source_in_s'], min(c['source_in_s'] for c in videos))
            self.assertAlmostEqual(merged['source_out_s'], max(c['source_out_s'] for c in videos))
            delta = merged['duration_frames']-sum(c['duration_frames'] for c in videos)
            self.assertEqual(delta > 0, gap)
            self.assertEqual(self.pos(after, self.later)[0], self.pos(before, self.later)[0]+delta)

    def test_merge_without_source_gap_moves_nothing_else(self):
        self.ops.append(batch(2, action='split_clips', clip_ids=['segment:0'], at_frame=20))
        before = self.replay()
        after = self.replay(self.ops+[group(kind='merge', seg_id='0')])
        self.applied(after)
        for c in before.layout['clips']:
            if c['origin_kind'] != 'segment' or c['span_id'] != 0:
                self.assertEqual(self.pos(after, c['id']), self.pos(before, c['id']))

    def test_merge_refuses_different_visibility_sound_or_effects(self):
        split = batch(2, action='split_clips', clip_ids=['segment:0'], at_frame=20)
        right = 'segment:0:2.0'
        zoom = dict(id='zoom', kind='zoom', in_s=.8, out_s=1.5, rect=[.25, .25, .5, .5], enabled=True, stays_in=False)
        for step, reason in [(dict(action='clip_props', clip_id=right, visible=False), 'different visibility'),
                             (dict(action='audio_enabled', clip_id='audio:'+right, enabled=False), 'different sound'),
                             (dict(action='clip_effect_set', clip_id=right, effect=zoom), 'different effects')]:
            for unlinked in (False, True):
                with self.subTest(step=step, unlinked=unlinked):
                    ops = self.ops+[split, batch(3, **step)]
                    if unlinked:
                        ops += [batch(4, action='unlink', clip_id='segment:0'), batch(5, action='unlink', clip_id=right)]
                    before = self.replay(ops)
                    self.applied(before)
                    self.unchanged(before, self.replay(ops+[group(kind='merge', seg_id='0')]), reason)

    def test_chained_merge_rechecks_speed_for_each_new_pair(self):
        self.ops.extend([batch(2, action='split_clips', clip_ids=['segment:0'], at_frame=20),
                         batch(3, action='split_clips', clip_ids=['segment:0:2.0'], at_frame=40),
                         dict(id=4, kind='timeline_edit', action='rate_stretch',
                              clip_id='segment:0:2.0:3.0', duration_frames=20)])
        before = self.replay()
        self.assertTrue(all(entry['status'] == 'applied' for entry in before.log))
        self.assertNotEqual(self.clip(before, 'segment:0')['speed'], self.clip(before, 'segment:0:2.0:3.0')['speed'])
        op = dict(id=9, kind='group', footprint=True, ops=[dict(kind='merge', seg_id='0'), dict(kind='merge', seg_id='0')])
        after = self.replay(self.ops+[op])
        self.unchanged(before, after, 'different speed')

    def test_merge_restores_a_chat_cut_at_the_join(self):
        self.ops[0]['steps'][0]['start_frame'] = 5
        original = self.replay()
        self.ops.append(self.cut())
        before = self.replay()
        after = self.replay(self.ops+[group(kind='merge', seg_id='0')])
        self.applied(after)
        self.assertEqual(self.pos(after, 'segment:0'), self.pos(original, 'segment:0'))
        left, right = self.clip(after, self.crossing), self.clip(after, self.crossing+'~2.0:right')
        self.assertEqual(left['start_frame']+left['duration_frames'], right['start_frame'])
        self.assertAlmostEqual(left['source_out_s'], right['source_in_s'])
        self.assertEqual(self.pos(after, self.later)[0], self.pos(before, self.later)[0]+9)
        self.assertEqual(left['start_frame'], self.clip(before, self.crossing)['start_frame'])

    def alternate(self):
        return group(kind='alternate', span_id=0, asset_id='2', spoken_lo=1, spoken_hi=3)

    def test_read_parts_touch_and_move_later_clips_once(self):
        self.ctx.spoken_by_asset['2'][2] = replace(self.ctx.spoken_by_asset['2'][2], start=4, end=4.5)
        self.ops.append(self.cut())
        before = self.replay()
        after = self.replay(self.ops+[self.alternate()])
        self.applied(after)
        parts = [c for c in after.layout['clips'] if c['kind'] == 'video' and c.get('span_id') == 0]
        self.assertGreaterEqual(len(parts), 2)
        parts.sort(key=lambda c: c['start_frame'])
        self.assertEqual(parts[0]['start_frame'], 0)
        for a, b in zip(parts, parts[1:]):
            self.assertEqual(a['start_frame']+a['duration_frames'], b['start_frame'])
        old_end = self.clip(before, 'segment:1')['start_frame']
        delta = sum(c['duration_frames'] for c in parts)-old_end
        self.assertEqual(self.pos(after, self.later)[0], self.pos(before, self.later)[0]+delta)

    def test_shorter_read_closes_time_once(self):
        self.ctx.spoken_by_asset['2'][2] = replace(self.ctx.spoken_by_asset['2'][2], start=1.7, end=2.0)
        before = self.replay()
        after = self.replay(self.ops+[self.alternate()])
        self.applied(after)
        delta = self.clip(after, 'segment:1')['start_frame']-self.clip(before, 'segment:1')['start_frame']
        self.assertLess(delta, 0)
        self.assertEqual(sum(c['duration_frames'] for c in after.layout['clips'] if c['id'] == self.crossing or c['id'].startswith(self.crossing+'~')),
                         self.pos(before, self.crossing)[1]+delta)
        self.assertEqual(self.pos(after, self.later)[0], self.pos(before, self.later)[0]+delta)
        self.assertEqual(max(c['start_frame']+c['duration_frames'] for c in after.layout['clips']),
                         max(c['start_frame']+c['duration_frames'] for c in before.layout['clips'])+delta)

    def test_shorter_read_keeps_a_screencast_and_its_sound_at_the_new_end(self):
        self.base[0] = replace(self.base[0], source_out_s=4.3)
        self.ctx.spoken_by_asset['2'][2] = replace(self.ctx.spoken_by_asset['2'][2], start=1.7, end=2.0)
        clip_id = 'placed:1.0'
        ops = [batch(1, action='place', asset_id='2', track_id='v2', start_frame=82, source_in_s=4,
                     source_out_s=4.6, policy='screencast'),
               batch(2, action='clip_keyframes', clip_id=clip_id, setting='opacity', keys=[[4.1, .5]])]
        before = self.replay(ops)
        after = self.replay(ops+[self.alternate()])
        self.applied(after)
        end = self.pos(after, 'segment:1')[0]
        self.assertLess(end, self.pos(before, clip_id)[0])
        for identity in (clip_id, 'audio:'+clip_id):
            old = self.clip(before, identity)
            self.assertEqual(self.clip(after, identity), {**old, 'start_frame': end-old['duration_frames']})

        collision = ops+[batch(3, action='place', asset_id='1', track_id='v2', start_frame=0, source_in_s=0, source_out_s=2)]
        blocked = self.replay(collision+[self.alternate()])
        self.unchanged(self.replay(collision), blocked, '2.mp4')

    def test_read_refuses_different_framing_opacity_or_inner_fades(self):
        self.ops.append(self.cut())
        for settings in [dict(action='clip_motion', motion=dict(offset_x=0, offset_y=0, scale=1.2)),
                         dict(action='clip_opacity', opacity=.5), dict(action='clip_opacity', video_fade_in_frames=2)]:
            ops = self.ops+[batch(3, clip_id='segment:0~2.0:right', **settings)]
            before = self.replay(ops)
            after = self.replay(ops+[self.alternate()])
            self.unchanged(before, after, 'different framing, opacity or fades')

    def test_read_refuses_to_reset_speed_or_drop_a_zoom(self):
        zoom = dict(id='zoom', kind='zoom', in_s=.8, out_s=1.5, rect=[.25, .25, .5, .5], enabled=True, stays_in=False)
        for step, reason in [(dict(action='rate_stretch', duration_frames=45), 'speed'),
                             (dict(action='clip_effect_set', effect=zoom), 'effects')]:
            with self.subTest(step=step):
                ops = self.ops+[dict(id=2, kind='timeline_edit', clip_id='segment:0', **step)]
                before = self.replay(ops)
                self.applied(before)
                self.unchanged(before, self.replay(ops+[self.alternate()]), reason)

    def test_read_preserves_hidden_unlinked_pieces_and_suppressed_sound(self):
        for split in (False, True):
            with self.subTest(split=split):
                ops = self.ops+([
                    batch(2, action='split_clips', clip_ids=['segment:0'], at_frame=20)
                ] if split else [])
                before = self.replay(ops)
                videos = [c for c in before.layout['clips'] if c['kind'] == 'video' and c.get('span_id') == 0]
                for i, video in enumerate(videos):
                    ops += [batch(20+i*3, action='clip_props', clip_id=video['id'], visible=False),
                            batch(21+i*3, action='audio_enabled', clip_id='audio:'+video['id'], enabled=False),
                            batch(22+i*3, action='unlink', clip_id=video['id'])]
                after = self.replay(ops+[self.alternate()])
                self.applied(after)
                parts = [c for c in after.layout['clips'] if c.get('span_id') == 0]
                self.assertTrue(parts)
                for part in parts:
                    self.assertIsNone(part['link_id'])
                    if part['kind'] == 'video':
                        self.assertFalse(part['visible'])
                    else:
                        self.assertTrue(part['suppressed'])

    def test_read_refuses_conflicting_visibility_sound_or_links(self):
        split = batch(2, action='split_clips', clip_ids=['segment:0'], at_frame=20)
        right = 'segment:0:2.0'
        for step in [dict(action='clip_props', clip_id=right, visible=False),
                     dict(action='unlink', clip_id=right),
                     dict(action='audio_enabled', clip_id='audio:'+right, enabled=False)]:
            with self.subTest(step=step):
                ops = self.ops+[split, batch(3, **step)]
                before = self.replay(ops)
                self.assertTrue(all(entry['status'] == 'applied' for entry in before.log), before.log)
                after = self.replay(ops+[self.alternate()])
                self.unchanged(before, after, 'different visibility, sound or link settings')

    def test_sentence_hole_is_refused(self):
        self.ops.extend([self.cut(), batch(3, action='move_clips', clip_ids=['segment:0~2.0:right'], delta_frames=150)])
        before = self.replay()
        after = self.replay(self.ops+[self.alternate()])
        self.unchanged(before, after, 'not one unbroken run')

    def test_sound_moved_away_is_refused(self):
        self.ops.extend([batch(2, action='unlink', clip_id='segment:0'),
                         batch(3, action='move_clips', clip_ids=['audio:segment:0'], delta_frames=150)])
        before = self.replay()
        after = self.replay(self.ops+[group(kind='restore_pause', seg_id='0', edge='out', ms=240)])
        self.unchanged(before, after, 'not one unbroken run')

    def test_independently_slipped_sound_is_preserved_by_refusing_the_edit(self):
        self.ops.extend([batch(2, action='unlink', clip_id='segment:1'),
                         dict(id=3, kind='timeline_edit', action='trim', clip_id='audio:segment:1',
                              source_in_s=4.9, source_out_s=6.933333333333334),
                         dict(id=4, kind='timeline_edit', action='move', clip_id='audio:segment:1', start_frame=61)])
        before = self.replay()
        self.assertTrue(all(entry['status'] == 'applied' for entry in before.log))
        self.assertNotEqual(self.clip(before, 'audio:segment:1')['source_in_s'], self.clip(before, 'segment:1')['source_in_s'])
        after = self.replay(self.ops+[group(kind='restore_pause', seg_id='1', edge='out', ms=240)])
        self.unchanged(before, after, 'matching sound')

    def test_locked_track_rolls_back_the_group(self):
        self.ops.append(dict(id=2, kind='timeline_edit', action='track_settings', track_id='v3', locked=True))
        before = self.replay()
        after = self.replay(self.ops+[group(kind='restore_pause', seg_id='0', edge='out', ms=240)])
        self.unchanged(before, after, 'is locked')

    def test_rendered_graphic_keeps_its_length(self):
        self.ops[0]['steps'][0]['policy'] = 'motion_graphics'
        before = self.replay()
        after = self.replay(self.ops+[group(kind='adjust', seg_id='0', edge='out', delta_ms=300)])
        self.applied(after)
        self.assertEqual(self.pos(after, self.crossing), self.pos(before, self.crossing))
        self.assertEqual(self.pos(after, self.later)[0], self.pos(before, self.later)[0]+9)

    def test_bare_ops_keep_their_old_result(self):
        for op, expected in [
            (dict(kind='restore_pause', seg_id='0', edge='out', ms=240), [('1', '0', .7, 2.98), ('1', '1', 4.7, 6.74)]),
            (dict(kind='merge', seg_id='0'), [('1', '0', .7, 2.74), ('1', '1', 4.7, 6.74)]),
            (dict(kind='alternate', span_id=0, asset_id='2', spoken_lo=1, spoken_hi=3), [('2', '0', .7, 2.74), ('1', '1', 4.7, 6.74)])]:
            state = self.replay([dict(id=9, **op)])
            self.assertEqual([(s.asset_id, s.seg_id, round(s.source_in_s, 2), round(s.source_out_s, 2)) for s in state.segments], expected)
            self.assertEqual(state.log, [dict(id=9, kind=op['kind'], status='rejected' if op['kind'] == 'merge' else 'applied',
                                              note='cannot merge clips from different script sentences' if op['kind'] == 'merge' else '')])
        self.ops.append(self.cut('1'))
        state = replay_edits(self.base, self.ops+[dict(id=9, kind='restore_pause', seg_id='0', edge='out', ms=240)],
                             deepcopy(self.ctx), accepting_op_id=9)
        self.assertEqual(state.log[-1]['status'], 'rejected')
        self.assertIn('This track is occupied', state.log[-1]['note'])

    def test_dropping_group_restores_state_and_replay_is_deterministic(self):
        before = self.replay()
        ops = self.ops+[group(kind='adjust', seg_id='0', edge='out', delta_ms=300)]
        after = self.replay(ops)
        self.applied(after)
        self.assertNotEqual(before.layout, after.layout)
        self.assertEqual(self.replay(ops), after)
        self.assertEqual(self.replay(ops[:-1]), before)

    def test_validation_and_round_trip(self):
        valid = group(kind='restore_pause', seg_id='0', edge='out', ms=240)
        invalid = [{**valid, 'footprint': False}, {k: v for k, v in valid.items() if k != 'footprint'},
                   {**valid, 'ops': [dict(kind='restore_pause', seg_id='0')]},
                   {**valid, 'ops': [{**valid['ops'][0], 'footprint': True}]},
                   dict(id=1, kind='adjust', seg_id='0', edge='out', delta_ms=100, footprint=True)]
        for value in (0, -1, 10001, True, '240', float('inf')):
            invalid.append({**valid, 'ops': [{**valid['ops'][0], 'ms': value}]})
        for inner in (dict(kind='adjust', edge='bad', delta_ms=1), dict(kind='adjust', edge='out', delta_ms=True)):
            invalid.append({**valid, 'ops': [inner]})
        for op in invalid:
            with self.subTest(op=op), self.assertRaises(HistoryError):
                _validate_history(dict(ops=[op]))
        history = EditHistory().append({k: v for k, v in valid.items() if k != 'id'})
        with tempfile.TemporaryDirectory() as folder:
            save_history(folder, history, 0)
            self.assertEqual(load_history(folder), history)
        stamped = stamp_take(valid, self.base, self.ctx.assets)
        self.assertEqual(stamped['ops'][0]['source_sha256'], 'x')
        self.assertNotIn('source_sha256', valid['ops'][0])

    def test_first_footprint_creates_layout_but_bare_ops_keep_the_old_path(self):
        op = dict(kind='restore_pause', seg_id='0', edge='out', ms=240)
        bare = self.replay([dict(id=9, **op)])
        marked = self.replay([group(**op)])
        self.assertIsNone(bare.layout)
        self.assertAlmostEqual(bare.segments[0].source_out_s, self.base[0].source_out_s+.24)
        self.applied(marked)
        original = default_layout(self.base, [], self.ctx.assets)
        first = next(c for c in original['clips'] if c['id'] == 'segment:0')
        self.assertEqual(self.pos(marked, 'segment:0'), (0, first['duration_frames']+7))
        self.assertEqual(self.pos(marked, 'segment:1')[0], first['duration_frames']+7)

    def test_first_footprint_moves_legacy_overlays_and_their_sound(self):
        legacy = dict(id=1, kind='overlay_place', clip=dict(clip_id='legacy', asset_id='2', source_in_s=10,
                      source_out_s=12, start_frame=80, duration_frames=60, speed=1))
        before = self.replay([legacy])
        self.assertIsNone(before.layout)
        after = self.replay([legacy, group(kind='adjust', seg_id='0', edge='out', delta_ms=300)])
        self.applied(after)
        self.assertEqual(self.pos(after, 'overlay:legacy'), (89, 60))
        self.assertEqual(self.pos(after, 'audio:overlay:legacy'), (89, 60))
        bare = self.replay([legacy, dict(id=9, kind='adjust', seg_id='0', edge='out', delta_ms=300)])
        self.assertIsNone(bare.layout)
        self.assertEqual(bare.overlays[0].start_frame, 80)

    def test_plain_nudges_and_pacing_drop_after_pause_ripple_narration_only(self):
        self.base.append(replace(self.base[1], seg_id='last', span_id=2, source_in_s=9, source_out_s=11))
        ops = self.ops+[group(2, kind='restore_pause', seg_id='0', edge='out', ms=240)]
        before = self.replay(ops)
        for op, target, delta in [
            (dict(kind='adjust', seg_id='0', edge='out', delta_ms=-100), '1', -3),
            (dict(kind='adjust', seg_id='0', edge='out', delta_ms=100), '1', 3),
            (dict(kind='adjust', seg_id='0', edge='in', delta_ms=33), '1', -1),
            (dict(kind='drop_span', span_id=1), 'last', -self.pos(before, 'segment:1')[1]),
        ]:
            with self.subTest(op=op):
                edit = dict(id=3, **op)
                after = replay_edits(self.base, ops+[edit], self.ctx, accepting_op_id=3)
                self.applied(after)
                for prefix in ('segment:', 'audio:segment:'):
                    self.assertEqual(self.pos(after, prefix+target),
                                     (self.pos(before, prefix+target)[0]+delta, self.pos(before, prefix+target)[1]))
                self.assertEqual(self.pos(after, self.later), self.pos(before, self.later))
                self.assertEqual(self.replay(ops+[edit]), after)
                self.assertEqual(replay_edits(self.base, [edit], self.ctx, start=before.checkpoint), after)

    def test_plain_nudge_respects_a_gap_before_fixed_footage(self):
        ops = self.ops+[group(2, kind='restore_pause', seg_id='0', edge='out', ms=240)]
        start, duration = self.pos(self.replay(ops), 'segment:1')
        ops += [dict(id=3, kind='timeline_edit', action='move', clip_id='segment:1', track_id='v1', start_frame=start+30),
                dict(id=4, kind='timeline_edit', action='place', asset_id='2', track_id='v1',
                     start_frame=start+30+duration, source_in_s=0, source_out_s=1)]
        before = self.replay(ops)
        self.assertTrue(all(entry['status'] == 'applied' for entry in before.log), before.log)
        after = self.replay(ops+[dict(id=5, kind='adjust', seg_id='0', edge='out', delta_ms=100)])
        self.applied(after)
        self.assertEqual(self.pos(after, 'segment:0'), (0, start+3))
        for identity in ('segment:1', 'audio:segment:1', 'placed:4'):
            self.assertEqual(self.pos(after, identity), self.pos(before, identity))

    def test_plain_nudge_does_not_move_locked_or_offset_linked_sound(self):
        audio = 'audio:segment:1'
        ops = self.ops+[group(2, kind='restore_pause', seg_id='0', edge='out', ms=240)]
        start = self.pos(self.replay(ops), audio)[0]
        for extra in ([dict(id=3, kind='timeline_edit', action='move', clip_id=audio, track_id='a3', start_frame=start),
                       dict(id=4, kind='timeline_edit', action='track_settings', track_id='a3', locked=True)],
                      [dict(id=3, kind='timeline_edit', action='unlink', clip_id=audio),
                       dict(id=4, kind='timeline_edit', action='move', clip_id=audio, track_id='a3', start_frame=2),
                       dict(id=5, kind='timeline_edit', action='link', clip_id=audio)]):
            with self.subTest(extra=extra):
                before = self.replay(ops+extra)
                self.assertTrue(all(entry['status'] == 'applied' for entry in before.log), before.log)
                after = self.replay(ops+extra+[dict(id=6, kind='adjust', seg_id='0', edge='out', delta_ms=-100)])
                self.applied(after)
                self.assertEqual(self.pos(after, 'segment:0'), (0, start-3))
                for identity in ('segment:1', audio):
                    self.assertEqual(self.pos(after, identity), self.pos(before, identity))

    def test_ai_snapshot_replacing_a_read_keeps_it_on_the_narration_tracks(self):
        self.ctx.source_generation = 'generation'
        ops = self.ops+[group(2, kind='restore_pause', seg_id='0', edge='out', ms=240)]
        before = self.replay(ops)
        first, second = before.segments
        replacement = replace(first, seg_id='ai:new:0', source_in_s=first.source_in_s+.1,
                              source_out_s=first.source_out_s+.1)
        snapshot = dict(id=3, kind='snapshot', source_generation='generation', corrections=[], constraints=[],
                        segments=[asdict(replacement), asdict(second)])
        after = self.replay(ops+[snapshot])
        self.applied(after)
        for prefix, track in [('segment:', 'v1'), ('audio:segment:', 'a1')]:
            for old, new in [('0', 'ai:new:0'), ('1', '1')]:
                self.assertEqual(self.clip(after, prefix+new)['track_id'], track)
                self.assertEqual(self.pos(after, prefix+new), self.pos(before, prefix+old))

    def test_ai_snapshot_resizes_a_paused_cut(self):
        self.base.append(replace(self.base[1], seg_id='last', source_in_s=9, source_out_s=11))
        self.ctx.source_generation = 'generation'
        ops = self.ops+[group(2, kind='restore_pause', seg_id='0', edge='out', ms=240)]
        before = self.replay(ops)
        for delta in (-12, 9):
            with self.subTest(delta=delta):
                segments = [asdict(s) for s in before.segments]
                segments[1]['source_out_s'] += delta/30
                snapshot = dict(id=3, kind='snapshot', source_generation='generation', segments=segments,
                                corrections=[], constraints=[])
                after = self.replay(ops+[snapshot])
                self.applied(after)
                for prefix in ('segment:', 'audio:segment:'):
                    self.assertEqual(self.pos(after, prefix+'last'), (self.pos(before, prefix+'last')[0]+delta, 60))
                self.assertEqual(self.pos(after, self.later), self.pos(before, self.later))
                self.assertEqual(replay_edits(self.base, [snapshot], self.ctx, start=before.checkpoint), after)

    def test_ai_snapshot_keeps_the_clips_touching_after_a_gap(self):
        for identity, start in [('x', 9), ('y', 13), ('z', 17)]:
            self.base.append(replace(self.base[1], seg_id=identity, source_in_s=start, source_out_s=start+2))
        self.ctx.source_generation = 'generation'
        ops = [dict(id=1, kind='timeline_edit', action='move', clip_id='segment:0', track_id='v1', start_frame=0),
               dict(id=2, kind='timeline_edit', action='delete', clip_id='segment:1')]
        before = self.replay(ops)
        for drop in (False, True):
            with self.subTest(drop=drop):
                segments = [asdict(s) for s in before.segments]
                segments[0]['source_out_s'] -= 10/30
                if drop:
                    del segments[1]
                else:
                    segments[1]['source_out_s'] += 6/30
                snapshot = dict(id=3, kind='snapshot', source_generation='generation', segments=segments,
                                corrections=[], constraints=[])
                after = self.replay(ops+[snapshot])
                self.applied(after)
                for prefix in ('segment:', 'audio:segment:'):
                    start, length = self.pos(before, prefix+'x')
                    end = start-10
                    if not drop:
                        self.assertEqual(self.pos(after, prefix+'x'), (end, length+6))
                        end += length+6
                    self.assertEqual(self.pos(after, prefix+'y'), (end, 60))
                    self.assertEqual(self.pos(after, prefix+'z'), (end+60, 60))
                    self.assertFalse(self.clip(after, prefix+'y').get('manual'))
                self.assertEqual(replay_edits(self.base, [snapshot], self.ctx, start=before.checkpoint), after)


if __name__ == '__main__':
    unittest.main()
