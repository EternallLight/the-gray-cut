import copy
import io
import json
import random
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from test_adding_takes import ProjectSteps, SIZES
from graycut import tracks
from graycut.broll_timeline import OverlayClip
from graycut.edits import EditContext, replay_edits
from graycut.models import Asset, EditSegment
from graycut.server import RpcError, Server
from graycut.tracks import apply_layout, default_layout, public_layout, track


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.asset = Asset('take', '/take.mov', 'take.mov', 20, '30/1', '30/1', 30,
                           160, 90, 48000, 2, 'a' * 64)
        self.assets = {'take': self.asset, 'silent': replace(self.asset, id='silent', has_audio=False)}
        self.segments = [EditSegment('take', 1, 0, 4, 0, 0, 1, seg_id='speech')]
        screen = OverlayClip('screen', 'take', 0, 4, 150, 120, 1)
        graphic = replace(screen, clip_id='graphic', kind='motion_graphics', talking_head=False)
        self.base = default_layout(self.segments, [screen, graphic], self.assets)

    def edit(self, action, **values):
        return apply_layout(self.base, dict(id=20, action=action, **values), self.assets)

    def steps(self):
        return [dict(action='delete_clips', clip_ids=['overlay:graphic']),
                dict(action='place', asset_id='take', track_id='v3', start_frame=300,
                     source_in_s=2.0, source_out_s=3.0),
                dict(action='trim', clip_id='segment:speech', source_in_s=.5, source_out_s=4)]

    def test_batch_changes_three_tracks_in_order(self):
        result = self.edit('batch', steps=self.steps())
        clips = {c['id']: c for c in result['clips']}
        self.assertNotIn('overlay:graphic', clips)
        self.assertNotIn('audio:overlay:graphic', clips)
        placed = clips['placed:20.1']
        self.assertEqual((placed['track_id'], placed['start_frame'], placed['duration_frames'],
                          placed['source_in_s'], placed['source_out_s']), ('v3', 300, 30, 2, 3))
        self.assertIn('audio:placed:20.1', clips)
        self.assertEqual(clips['segment:speech']['duration_frames'], 105)

    def test_failing_batch_keeps_its_input(self):
        before = copy.deepcopy(self.base)
        steps = self.steps()[:2] + [dict(action='delete_clips', clip_ids=['nope'])]
        with self.assertRaisesRegex(ValueError, '^Step 3: Clip no longer exists$'):
            self.edit('batch', steps=steps)
        self.assertEqual(self.base, before)

    def test_batch_restricts_actions_shape_and_size(self):
        actions = ['paste_clips', 'clone_clips', 'default_fades', 'batch']
        sound = dict(action='audio_enabled', clip_id='audio:segment:speech', enabled=False)
        invalid = [dict(steps=[dict(action=action)]) for action in actions]
        invalid += [{}, dict(steps=None), dict(steps={}), dict(steps=[]), dict(steps=[sound] * 257),
                    dict(steps=['place']), dict(steps=[{}]), dict(steps=[dict(action=[])])]
        for values in invalid:
            with self.subTest(values=values), self.assertRaisesRegex(ValueError, '^A batch holds 1 to 256 clip edits$'):
                self.edit('batch', **values)
        result = self.edit('batch', steps=[sound] * 256)
        self.assertTrue(next(c for c in result['clips'] if c['id'] == sound['clip_id'])['suppressed'])

    def test_batch_names_a_track_added_by_an_earlier_step(self):
        result = self.edit('batch', steps=[dict(action='add_track', track_kind='video'),
                                           dict(action='track_settings', track_id='track:20.0', name='Callouts')])
        self.assertEqual(next(t for t in result['tracks'] if t['id'] == 'track:20.0')['name'], 'Callouts')

    def test_batch_honours_a_track_locked_at_the_start(self):
        self.base = self.edit('track_settings', track_id='v3', locked=True)
        before = copy.deepcopy(self.base)
        with self.assertRaisesRegex(ValueError, '^Step 2: V3 Graphics is locked. Unlock it to edit its clips.$'):
            self.edit('batch', steps=[dict(action='audio_enabled', clip_id='audio:segment:speech', enabled=False),
                                      dict(action='delete_clips', clip_ids=['overlay:graphic'])])
        self.assertEqual(self.base, before)

    def test_two_places_get_distinct_ids_from_their_order(self):
        result = self.edit('batch', steps=[dict(id=99, action='place', asset_id='take', track_id='v2', start_frame=at,
                                               source_in_s=2, source_out_s=3) for at in (300, 900)])
        ids = [c['id'] for c in result['clips']]
        self.assertTrue({'placed:20.0', 'placed:20.1', 'audio:placed:20.0', 'audio:placed:20.1'} <= set(ids))
        self.assertEqual(len(ids), len(set(ids)))

    def test_place_without_a_range_keeps_the_whole_file(self):
        result = self.edit('place', asset_id='take', track_id='v2', start_frame=300)
        self.assertEqual(next(c for c in result['clips'] if c['id'] == 'placed:20'),
                         dict(id='placed:20', origin_id='placed:20', origin_kind='placed', kind='video', track_id='v2',
                              asset_id='take', start_frame=300, duration_frames=600, source_in_s=0.0, source_out_s=20.0,
                              speed=1.0, visible=True, opacity=1.0, policy='source', effects=[], talking_head=False,
                              link_id='placed:20', suppressed=False, manual=True))

    def test_place_rounds_and_clamps_its_source_range(self):
        cases = [(dict(source_in_s=2, source_out_s=3), (2, 3, 30)),
                 (dict(source_in_s=2, source_out_s=2.99), (2, 3, 30)),
                 (dict(source_in_s=2.01, source_out_s=2.99), (2, 89 / 30, 29)),
                 (dict(source_in_s=2, source_out_s=2.001), (2, 61 / 30, 1)),
                 (dict(source_in_s=19.5, source_out_s=25), (19.5, 20, 15)),
                 (dict(source_in_s=10), (10, 20, 300)),
                 (dict(source_out_s=1), (0, 1, 30))]
        for values, expected in cases:
            with self.subTest(values=values):
                result = self.edit('place', asset_id='take', track_id='v2', start_frame=300, **values)
                placed = next(c for c in result['clips'] if c['id'] == 'placed:20')
                self.assertEqual((placed['source_in_s'], placed['source_out_s'], placed['duration_frames']), expected)
        for values in [dict(source_in_s=-1), dict(source_in_s=3, source_out_s=3), dict(source_in_s='a'),
                       dict(source_out_s=float('nan')), dict(source_in_s=20)]:
            with self.subTest(values=values), self.assertRaisesRegex(ValueError, '^Choose a source range inside the file$'):
                self.edit('place', asset_id='take', track_id='v2', start_frame=300, **values)

    def test_batch_replay_rejects_all_steps_if_a_clip_is_gone(self):
        op = dict(id=20, kind='timeline_edit', action='batch', steps=self.steps()[1:])
        ctx = EditContext({}, {}, self.assets)
        result = replay_edits(self.segments, [op], ctx)
        self.assertEqual(result.log[-1]['status'], 'applied')
        self.assertIn('placed:20.0', {c['id'] for c in result.layout['clips']})
        result = replay_edits([replace(self.segments[0], seg_id='other')], [op], ctx)
        self.assertEqual((result.log[-1]['status'], result.log[-1]['note']), ('rejected', 'Step 2: Clip no longer exists'))
        self.assertFalse(any(c['id'].startswith('placed:') for c in (result.layout or {}).get('clips', [])))


TAKE = Asset('take', '/take.mov', 'take.mov', 60, '30/1', '30/1', 30, 160, 90, 48000, 2, 'a' * 64)
ASSETS = {'take': TAKE, 'cast': replace(TAKE, id='cast')}
TRACKS = [track('v1', 'video', 'Talking head', True), track('v2', 'video', 'Screencasts'), track('v3', 'video', 'Graphics'),
          track('a1', 'audio', 'Narration', True), track('a2', 'audio', 'Graphics sound'), track('a3', 'audio', 'Source audio')]


def clip(identity, lane, start, count, source, asset='take', link=None, **more):
    return dict(id=identity, origin_id=identity, origin_kind='placed', kind='video' if lane.startswith('v') else 'audio',
                track_id=lane, asset_id=asset, start_frame=start, duration_frames=count, source_in_s=source,
                source_out_s=source + count / 30, speed=1.0, visible=True, opacity=1.0, policy='source', effects=[],
                talking_head=False, link_id=link, suppressed=False, manual=False, **more)


def pair(identity, lane, sound, start, count, source, asset='take'):
    return [clip(identity, lane, start, count, source, asset, identity),
            clip('audio:' + identity, sound, start, count, source, asset, identity)]


def layout(clips, locked=(), **flags):
    return dict(version=1, tracks=[{**t, 'locked': t['id'] in locked, **flags.get(t['id'], {})} for t in TRACKS], clips=clips)


class CutTests(unittest.TestCase):
    def setUp(self):
        self.base = layout([*pair('before', 'v1', 'a1', 0, 300, 20), *pair('S', 'v1', 'a1', 300, 60, 5),
                            *pair('after', 'v1', 'a1', 360, 120, 40), *pair('across', 'v2', 'a3', 240, 180, 10, 'cast'),
                            clip('early', 'v3', 100, 100, 0), clip('endsin', 'v3', 250, 70, 0),
                            clip('inside', 'v3', 325, 20, 3), clip('startsin', 'v3', 350, 50, 30),
                            clip('late', 'v3', 500, 30, 0)])
        self.op = dict(id=9, action='ripple_delete', clip_id='S', asset_id='take', source_in_s=5, source_out_s=7)

    def cut(self, base=None, **values):
        return apply_layout(self.base if base is None else base, {**self.op, **values}, ASSETS)

    def clips(self, result):
        return {c['id']: c for c in result['clips']}

    def shape(self, c):
        return c['start_frame'], c['start_frame'] + c['duration_frames'], c['source_in_s'], c['source_out_s']

    def test_cut_removes_trims_splits_and_moves_every_track(self):
        result = self.cut()
        clips, before = self.clips(result), self.clips(self.base)
        self.assertTrue({'S', 'audio:S', 'inside'} <= set(result['removed']))
        self.assertFalse({'S', 'audio:S', 'inside'} & clips.keys())
        for prefix in ('', 'audio:'):
            self.assertEqual(self.shape(clips[prefix + 'across']), (240, 300, 10, 12))
            self.assertEqual(self.shape(clips[prefix + 'across~9:right']), (300, 360, 14, 16))
        self.assertEqual(self.shape(clips['endsin']), (250, 300, 0, 50 / 30))
        self.assertEqual(self.shape(clips['startsin']), (300, 340, 30 + 10 / 30, 30 + 50 / 30))
        self.assertEqual(clips['after']['start_frame'], 300)
        self.assertEqual(clips['late']['start_frame'], 440)
        for identity in ('before', 'audio:before', 'early'):
            self.assertEqual(clips[identity], before[identity])
        for identity, old in before.items():
            if old['start_frame'] >= 360:
                self.assertTrue(clips[identity]['manual'], identity)
        self.assertEqual(max(c['start_frame'] + c['duration_frames'] for c in result['clips']), 470)
        self.assertEqual(max(c['start_frame'] + c['duration_frames'] for c in self.base['clips']), 530)

    def test_batch_cut_only_changes_the_suffix(self):
        result = apply_layout(self.base, dict(id=9, action='batch', steps=[self.op]), ASSETS)
        expected = json.loads(json.dumps(self.cut()).replace('~9:right', '~9.0:right'))
        self.assertEqual(result, expected)

    def test_cut_keeps_speed_zoom_and_highlight(self):
        effects = [dict(id=kind, kind=kind, in_s=11, out_s=20, rect=[.2, .2, .5, .5], enabled=True, stays_in=False)
                   for kind in ('zoom', 'highlight')]
        for c in self.base['clips']:
            if c['id'] in {'across', 'audio:across'}:
                c.update(speed=2.0, source_out_s=22.0, effects=effects, video_fade_in_frames=15, video_fade_out_frames=15)
        clips = self.clips(self.cut())
        for identity, expected in [('across', (240, 300, 10, 14)), ('across~9:right', (300, 360, 18, 22))]:
            self.assertEqual(self.shape(clips[identity]), expected)
            self.assertEqual(clips[identity]['speed'], 2)
            self.assertEqual(clips[identity]['effects'], effects)
        self.assertEqual(clips['across']['video_fade_out_frames'], 0)
        self.assertEqual(clips['across~9:right']['video_fade_in_frames'], 0)

    def test_cut_preserves_the_clips_own_end_fade_exactly(self):
        rng = random.Random(7)
        for case in ('across', 'starts inside'):
            for _ in range(300):
                count, first = rng.randint(170, 400), rng.randint(0, 1300)
                x = {**clip('x', 'v2', 300, count, first / 30), 'source_out_s': (first + count) / 30,
                     'video_fade_in_frames': 15, 'video_fade_out_frames': 15}
                at = 360 if case == 'across' else 270
                result = self.cut(layout([clip('S', 'v1', at, 60, 5), x]))
                pieces = sorted((c for c in result['clips'] if c['track_id'] == 'v2'), key=lambda c: c['start_frame'])
                with self.subTest(case=case, count=count, first=first):
                    self.assertEqual(pieces[-1]['video_fade_out_frames'], 15)
                    self.assertEqual(pieces[-1]['source_out_s'], x['source_out_s'])
                    if case == 'across':
                        self.assertEqual((pieces[0]['video_fade_in_frames'], pieces[0]['video_fade_out_frames'],
                                          pieces[1]['video_fade_in_frames']), (15, 0, 0))

    def test_matching_cuts_keep_links_and_uneven_cuts_unlink(self):
        clips = self.clips(self.cut())
        for suffix in ('', '~9:right'):
            self.assertEqual(clips['across' + suffix]['link_id'], 'across' + suffix)
            self.assertEqual(clips['audio:across' + suffix]['link_id'], 'across' + suffix)
        next(c for c in self.base['clips'] if c['id'] == 'audio:across')['start_frame'] = 255
        clips = self.clips(self.cut())
        self.assertTrue(all(c['link_id'] is None for c in clips.values() if 'across' in c['id']))

    def test_cut_narrows_to_the_named_footage(self):
        cases = [(5.5, 6, [('S', (300, 315, 5, 5.5)), ('S~9:right', (315, 345, 6, 7))]),
                 (5, 5.5, [('S', (300, 345, 5.5, 7))]), (6.5, 7, [('S', (300, 345, 5, 6.5))]),
                 (4, 5.5, [('S', (300, 345, 5.5, 7))])]
        for lo, hi, expected in cases:
            with self.subTest(lo=lo, hi=hi):
                clips = self.clips(self.cut(source_in_s=lo, source_out_s=hi))
                self.assertEqual([(identity, self.shape(c)) for identity, c in clips.items() if identity.startswith('S')], expected)
                self.assertEqual(clips['after']['start_frame'], 345)

    def test_cut_refuses_changed_locked_tracks_and_keeps_earlier_ones(self):
        for lane in ('v2', 'v3', 'a3'):
            base = copy.deepcopy(self.base)
            if lane == 'v3':
                base['clips'] = [c for c in base['clips'] if c['track_id'] != lane or c['id'] == 'late']
            if lane == 'a3':
                next(c for c in base['clips'] if c['id'] == 'audio:across')['suppressed'] = True
            item = next(t for t in base['tracks'] if t['id'] == lane)
            item['locked'] = True
            before = copy.deepcopy(base)
            with self.subTest(lane=lane), self.assertRaisesRegex(ValueError, f'^{tracks.label(base["tracks"], item)} is locked.'):
                self.cut(base)
            self.assertEqual(base, before)
        for early in (clip('early', 'v3', 100, 100, 0), clip('edge', 'v3', 250, 50, 0)):
            base = layout([c for c in self.base['clips'] if c['track_id'] != 'v3'] + [early], locked=('v3',))
            self.assertEqual(self.clips(self.cut(base))[early['id']], early)
        base = layout([clip('S', 'v1', 300, 60, 5), clip('x', 'v2', 0, 400, 0, link='x'),
                       clip('audio:x', 'a3', 0, 90, 0, link='x')], locked=('a3',))
        before = copy.deepcopy(base)
        with self.assertRaisesRegex(ValueError, '^A3 Source audio is locked.'):
            self.cut(base)
        self.assertEqual(base, before)

    def test_hidden_and_muted_tracks_still_get_cut(self):
        next(t for t in self.base['tracks'] if t['id'] == 'v2')['visible'] = False
        next(t for t in self.base['tracks'] if t['id'] == 'a3')['muted'] = True
        clips = self.clips(self.cut())
        for prefix in ('', 'audio:'):
            self.assertEqual(self.shape(clips[prefix + 'across']), (240, 300, 10, 12))
            self.assertEqual(self.shape(clips[prefix + 'across~9:right']), (300, 360, 14, 16))

    def test_two_cuts_of_one_clip_keep_distinct_piece_ids(self):
        steps = [{**self.op, 'source_in_s': lo, 'source_out_s': hi} for lo, hi in ((6.5, 7), (5, 5.5))]
        clips = self.clips(apply_layout(self.base, dict(id=9, action='batch', steps=steps), ASSETS))
        self.assertEqual({identity for identity in clips if identity.startswith('across')},
                         {'across', 'across~9.0:right', 'across~9.1:right'})
        self.assertEqual((clips['S']['start_frame'], clips['S']['duration_frames']), (300, 30))

    def test_cut_refuses_missing_or_changed_footage(self):
        for values in [dict(asset_id=None), dict(asset_id='cast'), dict(source_in_s=50, source_out_s=51),
                       dict(source_in_s=5, source_out_s=5.001), dict(source_in_s='a')]:
            with self.subTest(values=values), self.assertRaisesRegex(ValueError, '^This clip no longer shows that footage$'):
                self.cut(**values)
        with self.assertRaisesRegex(ValueError, '^Clip no longer exists$'):
            self.cut(clip_id='nope')
        self.assertEqual(tracks.ripple_frames(self.clips(self.base)['S'], 4, 5.5), (300, 315))
        with self.assertRaisesRegex(ValueError, '^This clip no longer shows that footage$'):
            tracks.ripple_frames(self.clips(self.base)['S'], 50, 51)

    def test_replay_rejects_a_cut_when_the_sentence_shows_other_footage(self):
        segments = [EditSegment('take', 1, 0, 4, 0, 0, 1, seg_id='speech')]
        op = dict(id=5, kind='timeline_edit', action='batch', steps=[dict(action='ripple_delete', clip_id='segment:speech',
                                                                      asset_id='take', source_in_s=1, source_out_s=2)])
        ctx = EditContext({}, {}, ASSETS)
        self.assertEqual(replay_edits(segments, [op], ctx).log[-1]['status'], 'applied')
        changed = [replace(segments[0], source_in_s=8, source_out_s=12)]
        result = replay_edits(changed, [op], ctx)
        self.assertEqual((result.log[-1]['status'], result.log[-1]['note']),
                         ('rejected', 'Step 1: This clip no longer shows that footage'))
        self.assertEqual(result.layout, replay_edits(changed, [], ctx).layout)

    def test_new_narration_piece_gets_the_default_join_fade(self):
        segments = [EditSegment('take', n, lo, hi, 0, 0, 1, seg_id=f's{n}')
                    for n, lo, hi in [(1, 0, 4), (2, 4, 10), (3, 10, 14)]]
        op = dict(id=5, kind='timeline_edit', action='ripple_delete', clip_id='segment:s2', asset_id='take',
                  source_in_s=6, source_out_s=7)
        result = replay_edits(segments, [op], EditContext({}, {}, ASSETS))
        self.assertEqual(result.log[-1]['status'], 'applied')
        expected = self.clips(default_layout(result.segments, [], ASSETS))
        for c in result.layout['clips']:
            if c['id'].startswith('audio:segment:'):
                for key in ('audio_fade_in_frames', 'audio_fade_out_frames'):
                    self.assertEqual(c[key], expected[c['id']][key], (c['id'], key))

    def test_cut_alone_replays_as_a_timeline_edit(self):
        segments = [EditSegment('take', 1, 0, 4, 0, 0, 1, seg_id='speech')]
        op = dict(id=5, kind='timeline_edit', action='ripple_delete', clip_id='segment:speech', asset_id='take',
                  source_in_s=1, source_out_s=2)
        result = replay_edits(segments, [op], EditContext({}, {}, ASSETS))
        self.assertEqual(result.log[-1]['status'], 'applied')
        self.assertIn('segment:speech~5:right', self.clips(result.layout))


class BatchServerTests(ProjectSteps, unittest.TestCase):
    def setUp(self):
        self.start(lambda: Asset('1', str((self.root / '1.mp4').resolve()), '1.mp4', 20, '30/1', '30/1', 30,
                                 1920, 1080, 48000, 1, 'b' * 64))
        for name in SIZES:
            (self.root / name).write_bytes(name.encode())
        probe = patch('graycut.broll_media.ingest.external_asset', side_effect=self.asset)
        probe.start()
        self.addCleanup(probe.stop)

    def asset(self, path, timebase=30, allow_audio=False):
        name = Path(path).name
        return Asset(Path(path).stem, str(Path(path).resolve()), name, 4, '30/1', '30/1', timebase,
                     *SIZES[name], 48000, 1, 'a' * 64, is_external=True)

    def current(self, server=None):
        server = server or self.server
        result = public_layout(server._track_layout(server._last))
        result['clips'].sort(key=lambda c: c['id'])
        return result

    def reopen(self):
        server = Server(io.StringIO())
        server.m_project_open(dict(project=str(self.project), script=str(self.script), inputs=[str(self.root / '1.mp4')],
                                   media=[dict(path=str(self.root / 'screen.mp4'), role='screencast')]))
        server._align()
        return server

    def steps(self):
        return [dict(action='place', asset_id='screen', track_id='v2', start_frame=0,
                     source_in_s=0, source_out_s=3, policy='source'),
                dict(action='audio_enabled', clip_id='audio:segment:0', enabled=False),
                dict(action='place', asset_id='screen', track_id='v3', start_frame=200, source_in_s=1, source_out_s=2)]

    def test_batch_is_one_step_through_undo_redo_and_reopen(self):
        self.open(takes=True, media=[('screen.mp4', 'screencast')])
        before, revision = self.current(), self.server._session.history.revision
        self.edit(action='batch', steps=self.steps(), chat=dict(question='q', summary='Mixed edit'))
        result = self.current()
        history = self.server._session.history
        self.assertEqual(history.revision, revision + 1)
        self.assertEqual(history.active[-1]['action'], 'batch')
        self.assertEqual(history.active[-1]['chat'], dict(question='q', summary='Mixed edit'))
        changed = {t['id'] for t in result['tracks'] if [c for c in before['clips'] if c['track_id'] == t['id']] !=
                   [c for c in result['clips'] if c['track_id'] == t['id']]}
        self.assertGreaterEqual(len(changed), 3)
        self.server._move_history(-1)
        self.assertEqual(self.current(), before)
        self.server._move_history(1)
        self.assertEqual(self.current(), result)
        fresh = self.reopen()
        self.assertEqual(self.current(fresh), result)
        fresh._move_history(-1)
        self.assertEqual(self.current(fresh), before)

    def test_failed_batch_keeps_saved_history_and_revision(self):
        self.open(takes=True, media=[('screen.mp4', 'screencast')])
        saved, revision = (self.project / 'edits.json').read_bytes(), self.server._session.history.revision
        before = self.current()
        batch_refusal = 'A batch holds 1 to 256 clip edits'
        cases = [(17, batch_refusal),
                 (self.steps()[:2] + [dict(action='delete_clips', clip_ids=['nope'])], 'Step 3: Clip no longer exists'),
                 (self.steps()[:2] + [dict(action='move_clips', clip_ids=['placed:1.0'], delta_frames='bad')],
                  'Step 3: Choose a valid whole-frame move'),
                 *[(self.steps()[:2] + [dict(action=action)], batch_refusal) for action in ([], {})],
                 (self.steps()[:2] + [dict(action='batch', steps=[dict(action=[])])], batch_refusal)]
        for steps, message in cases:
            with self.subTest(steps=steps), self.assertRaisesRegex(RpcError, '^' + message + '$'):
                self.edit(action='batch', steps=steps)
            self.assertEqual((self.project / 'edits.json').read_bytes(), saved)
            self.assertEqual(self.server._session.history.revision, revision)
            self.assertEqual(self.current(), before)

    def test_batch_policy_uses_the_bin_and_keeps_the_callers_steps(self):
        self.open(takes=True, media=[('screen.mp4', 'screencast')])
        steps = self.steps()
        before = copy.deepcopy(steps)
        self.edit(action='batch', steps=steps)
        clips = {c['id']: c for c in self.server._last.layout['clips']}
        self.assertEqual(clips['placed:1.0']['policy'], 'screencast')
        self.assertTrue(clips['audio:placed:1.0']['suppressed'])
        self.assertEqual(steps, before)

    def test_batch_cannot_place_on_reserved_tracks_without_takes(self):
        self.open(media=[('screen.mp4', 'screencast')])
        saved = (self.project / 'edits.json').read_bytes()
        for lane in ('v1', 'a1'):
            with self.subTest(lane=lane), self.assertRaisesRegex(RpcError, 'V1 and A1'):
                self.edit(action='batch', steps=[{**self.steps()[0], 'track_id': lane}])
            self.assertEqual((self.project / 'edits.json').read_bytes(), saved)

    def test_build_cut_sees_a_saved_batch_on_reserved_tracks(self):
        self.open(media=[('screen.mp4', 'screencast')])
        self.edit(action='batch', steps=[self.steps()[0]])
        edits = self.project / 'edits.json'
        data = json.loads(edits.read_text())
        data['ops'][-1]['steps'][0]['track_id'] = 'v1'
        edits.write_text(json.dumps(data))
        with self.assertRaisesRegex(RpcError, '^Undo the edits that put these clips on V1 or A1 before building '
                                              r'the cut: screen\.mp4$'):
            self.open(takes=True)

    def test_batch_cut_survives_undo_redo_and_reopen(self):
        self.open(takes=True, media=[('screen.mp4', 'screencast')])
        before, revision = self.current(), self.server._session.history.revision
        self.edit(action='batch', steps=[self.steps()[0], dict(action='ripple_delete', clip_id='segment:0', asset_id='1',
                                                             source_in_s=.5, source_out_s=1)])
        result = self.current()
        self.assertEqual(self.server._session.history.revision, revision + 1)
        clips = {c['id']: c for c in self.server._last.layout['clips']}
        for prefix in ('', 'audio:'):
            for identity, start, end in [('segment:0', 0, 15), ('segment:0~1.1:right', 15, 45),
                                         ('placed:1.0', 0, 15), ('placed:1.0~1.1:right', 15, 75)]:
                c = clips[prefix + identity]
                self.assertEqual((c['start_frame'], c['start_frame'] + c['duration_frames']), (start, end))
        self.server._move_history(-1)
        self.assertEqual(self.current(), before)
        self.server._move_history(1)
        self.assertEqual(self.current(self.reopen()), result)


if __name__ == '__main__':
    unittest.main()
