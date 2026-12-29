import copy
import math
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

import test_broll_server
import test_tracks
from broll_fixtures import tiny_media
from graycut import tracks
from graycut.export_tracks import _plan, write_tracks
from graycut.export_xmeml import _interpolate
from graycut.ingest import external_asset
from graycut.models import EditSegment


KEYS = dict(scale=[[1, 120], [3, 150]], position=[[1, 40, -20], [3, 80, 10]], opacity=[[1, .8], [3, .3]])


class KeyframeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_tracks.TrackTests(methodName='runTest')
        self.fixture.setUp()
        self.edit = self.fixture.edit
        placed = self.edit(self.fixture.base, 'place', asset_id='take', track_id='v2', start_frame=300,
                           source_in_s=0, source_out_s=4)
        self.targets = [(self.fixture.base, 'overlay:screen'), (placed, 'placed:20')]

    def clip(self, layout, identity):
        return next(c for c in layout['clips'] if c['id'] == identity)

    def keyed_layout(self, layout, identity):
        for setting, keys in KEYS.items():
            layout = self.edit(layout, 'clip_keyframes', clip_id=identity, setting=setting, keys=keys)
        return layout

    def test_set_replaces_one_setting_without_mutating_the_input(self):
        for layout, identity in self.targets:
            for setting, keys in KEYS.items():
                with self.subTest(clip=identity, setting=setting):
                    before = copy.deepcopy(layout)
                    result = self.edit(layout, 'clip_keyframes', clip_id=identity, setting=setting, keys=keys)
                    self.assertEqual(layout, before)
                    expected = dict(self.clip(layout, identity), keyframes={setting: keys}, hand_edited=True)
                    self.assertEqual(self.clip(result, identity), expected)
                    result = self.keyed_layout(result, identity)
                    before = copy.deepcopy(result)
                    changed = self.edit(result, 'clip_keyframes', clip_id=identity, setting=setting, keys=[keys[0]])
                    self.assertEqual(result, before)
                    self.assertEqual(self.clip(changed, identity)['keyframes'], {**KEYS, setting: [keys[0]]})
                    self.assertIsNot(self.clip(changed, identity)['keyframes'][setting], keys)

    def test_invalid_keys_are_refused_without_changing_the_layout(self):
        cases = [('wrong', [[1, 100]]), ('scale', None), ('scale', [[1]]), ('position', [[1, 0]]),
                 ('scale', [[1, True]]), ('scale', [[float('nan'), 100]]), ('scale', [[1, float('nan')]]),
                 ('scale', [[1, 100], [1, 120]]), ('scale', [[2, 100], [1, 120]]),
                 ('scale', [[-.1, 100]]), ('scale', [[20.5, 100]]), ('opacity', [[1, 1.2]]),
                 ('position', [[1, 1_000_001, 0]]), ('scale', [[1, 0]]), ('scale', [[1, 1001]]),
                 ('scale', [[i/10, 100] for i in range(101)])]
        for layout, identity in self.targets:
            for setting, keys in cases:
                with self.subTest(clip=identity, setting=setting, keys=keys):
                    before = copy.deepcopy(layout)
                    with self.assertRaises(ValueError):
                        self.edit(layout, 'clip_keyframes', clip_id=identity, setting=setting, keys=keys)
                    self.assertEqual(layout, before)
            zoomed = copy.deepcopy(layout)
            self.clip(zoomed, identity)['effects'] = [dict(id='z', kind='zoom', enabled=True, in_s=0, out_s=4,
                                                         rect=[.1, .1, .5, .5])]
            before = copy.deepcopy(zoomed)
            with self.assertRaisesRegex(ValueError, 'including zooms'):
                self.edit(zoomed, 'clip_keyframes', clip_id=identity, setting='scale', keys=[[1, 600]])
            self.assertEqual(zoomed, before)
        for identity, message in [('segment:speech', 'Only screencast'), ('audio:segment:speech', 'Unsupported track edit')]:
            before = copy.deepcopy(self.fixture.base)
            with self.assertRaisesRegex(ValueError, message):
                self.edit(self.fixture.base, 'clip_keyframes', clip_id=identity, setting='scale', keys=[[1, 100]])
            self.assertEqual(self.fixture.base, before)
        for value in [{}, [], {'unknown': [[1, 1]]}, {'scale': []}, {'scale': [(1, 100)]}]:
            invalid = copy.deepcopy(self.fixture.base)
            self.clip(invalid, 'overlay:screen')['keyframes'] = value
            with self.assertRaises(ValueError):
                tracks.validate_layout(invalid, self.fixture.assets)

    def test_clear_keeps_the_first_value_and_other_settings(self):
        for layout, identity in self.targets:
            layout = self.keyed_layout(layout, identity)
            layout = self.edit(layout, 'clip_motion', clip_id=identity, motion=dict(offset_x=5, offset_y=6, scale=.8))
            result = self.edit(layout, 'clip_keyframes', clip_id=identity, setting='position', keys=[])
            self.assertEqual(self.clip(result, identity)['motion'], dict(offset_x=40, offset_y=-20, scale=.8))
            self.assertEqual(self.clip(result, identity)['keyframes'], {k: v for k, v in KEYS.items() if k != 'position'})
            self.assertEqual(self.edit(result, 'clip_keyframes', clip_id=identity, setting='position', keys=[]), result)
            result = self.edit(result, 'clip_keyframes', clip_id=identity, setting='scale', keys=[])
            self.assertEqual(self.clip(result, identity)['motion'], dict(offset_x=40, offset_y=-20, scale=1.2))
            result = self.edit(result, 'clip_keyframes', clip_id=identity, setting='opacity', keys=[])
            self.assertEqual(self.clip(result, identity)['opacity'], .8)
            self.assertNotIn('keyframes', self.clip(result, identity))
            layout = self.edit(layout, 'clip_motion', clip_id=identity, motion=None)
            result = self.edit(layout, 'clip_keyframes', clip_id=identity, setting='scale', keys=[])
            self.assertEqual(self.clip(result, identity)['motion'], dict(offset_x=0, offset_y=0, scale=1.2))

    def test_keys_follow_move_trim_speed_and_split(self):
        for layout, identity in self.targets:
            layout = self.keyed_layout(layout, identity)
            for action, values in [('move', dict(start_frame=600)),
                                   ('trim', dict(source_in_s=.5, source_out_s=3.5)), ('speed', dict(speed=2))]:
                layout = self.edit(layout, action, clip_id=identity, **values)
                self.assertEqual(self.clip(layout, identity)['keyframes'], KEYS)
            if identity.startswith('placed:'):
                clip = self.clip(layout, identity)
                result = self.edit(layout, 'split', clip_id=identity, at_frame=clip['start_frame']+15)
                self.assertEqual([c['keyframes'] for c in result['clips'] if c['kind'] == 'video' and c['id'].startswith(identity)], [KEYS, KEYS])
        fixture = self.overlay_server()
        self.server_keys(fixture.server, 'overlay:overlay')
        result = fixture.server.m_edits_apply(dict(kind='overlay_split', clip_id='overlay', at_frame=60))
        self.assertEqual([c['keyframes'] for c in result['timeline']['track_layout']['clips']
                          if c['kind'] == 'video' and c['origin_kind'] == 'overlay'], [KEYS, KEYS])

    def test_merge_refuses_pieces_with_different_keys(self):
        fixture = self.overlay_server()
        server = fixture.server
        self.server_keys(server, 'overlay:overlay')
        server.m_edits_apply(dict(kind='overlay_split', clip_id='overlay', at_frame=60))
        left, right = sorted(c['id'] for c in server._last.layout['clips'] if c['kind'] == 'video' and c['origin_kind'] == 'overlay')
        server.m_edits_apply(dict(kind='timeline_edit', action='clip_keyframes', clip_id=right, setting='scale', keys=[[1, 120], [3, 300]]))
        before = server.m_timeline_get({})['track_layout']
        with self.assertRaisesRegex(Exception, 'different keyframes'):
            server.m_edits_apply(dict(kind='overlay_merge', clip_id=left.split(':', 1)[1]))
        self.assertEqual(server.m_timeline_get({})['track_layout'], before)

    def test_plain_edits_preserve_all_keys(self):
        for layout, identity in self.targets:
            layout = self.keyed_layout(layout, identity)
            self.clip(layout, identity)['effects'] = [dict(id='z', kind='zoom', enabled=True, in_s=0, out_s=4, stays_in=False, rect=[0, 0, 1, 1])]
            for action, values in [('clip_motion', dict(motion=dict(offset_x=5, offset_y=6, scale=.8))),
                                   ('clip_opacity', dict(opacity=.5, video_fade_in_frames=15, video_fade_out_frames=15)),
                                   ('clip_props', dict(opacity=.6, visible=False)),
                                   ('clip_effect', dict(effect_id='z', enabled=False))]:
                layout = self.edit(layout, action, clip_id=identity, **values)
                self.assertEqual(self.clip(layout, identity)['keyframes'], KEYS)

    def test_plan_converts_source_seconds_and_percent(self):
        clip = dict(start_frame=150, source_in_s=1, speed=2, keyframes={'scale': [[2, 150], [5, 200]]})
        self.assertEqual(tracks.keyframe_plan(clip), {'scale': [[5.5, 1.5], [7, 2]]})
        self.assertEqual(tracks.keyed([[1, 10, 20], [3, 30, 40]], 0), [10, 20])
        self.assertEqual(tracks.keyed([[1, 10, 20], [3, 30, 40]], 2), [20, 30])
        self.assertEqual(tracks.keyed([[1, 10, 20], [3, 30, 40]], 4), [30, 40])

    def overlay_server(self):
        fixture = test_broll_server.BrollServerTests(methodName='runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.open()
        fixture.server._align()
        fixture.add()
        fixture.place()
        return fixture

    def server_keys(self, server, identity):
        return server.m_edits_apply(dict(kind='timeline_edit', action='batch', steps=[
            dict(action='clip_keyframes', clip_id=identity, setting=setting, keys=keys) for setting, keys in KEYS.items()]))

    def test_history_batch_undo_redo_and_reopen(self):
        fixture = self.overlay_server()
        server = fixture.server
        server.m_edits_apply(dict(kind='timeline_edit', action='place', asset_id='screen', track_id='v3', start_frame=120,
                                 source_in_s=0, source_out_s=4))
        placed = next(c['id'] for c in server._last.layout['clips'] if c['origin_kind'] == 'placed' and c['kind'] == 'video')
        for identity in ['overlay:overlay', placed]:
            before = server.m_timeline_get({})['track_layout']
            count = len(server._session.history.active)
            result = server.m_edits_apply(dict(kind='timeline_edit', action='batch', steps=[
                dict(action='clip_keyframes', clip_id=identity, setting=s, keys=KEYS[s]) for s in ('scale', 'position')]))
            self.assertEqual(len(server._session.history.active), count+1)
            layout = result['timeline']['track_layout']
            self.assertEqual(self.clip(layout, identity)['keyframe_plan']['scale'][0][1], 1.2)
            self.assertTrue(all('keyframe_plan' not in c for c in layout['clips'] if c['id'] != identity))
            self.assertEqual(server._move_history(-1)['timeline']['track_layout'], before)
            self.assertEqual(server._move_history(1)['timeline']['track_layout'], layout)
            fixture.open()
            server._align()
            self.assertEqual(server.m_timeline_get({})['track_layout'], layout)
            server._move_history(-1)

    def test_reset_batch_is_one_undo_and_preserves_opacity_keys(self):
        fixture = self.overlay_server()
        server = fixture.server
        server.m_edits_apply(dict(kind='timeline_edit', action='place', asset_id='screen', track_id='v3', start_frame=120,
                                 source_in_s=0, source_out_s=4))
        placed = next(c['id'] for c in server._last.layout['clips'] if c['origin_kind'] == 'placed' and c['kind'] == 'video')
        for identity in ['overlay:overlay', placed]:
            before = self.server_keys(server, identity)['timeline']['track_layout']
            count = len(server._session.history.active)
            result = server.m_edits_apply(dict(kind='timeline_edit', action='batch', steps=[
                dict(action='clip_keyframes', clip_id=identity, setting=s, keys=[]) for s in ('scale', 'position')
            ]+[dict(action='clip_motion', clip_id=identity, motion=None)]))
            clip = self.clip(result['timeline']['track_layout'], identity)
            self.assertIsNone(clip['motion'])
            self.assertEqual(clip['keyframes'], {'opacity': KEYS['opacity']})
            self.assertEqual(len(server._session.history.active), count+1)
            self.assertEqual(server._move_history(-1)['timeline']['track_layout'], before)


class KeyframeXMLTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.asset = external_asset(tiny_media(Path(self.folder.name)))
        self.assets = {self.asset.id: self.asset}
        self.segment = EditSegment(self.asset.id, 1, .4, 2.4, 0, 0, 1, seg_id='test')
        self.layout = tracks.default_layout([self.segment], [], self.assets)
        for clip in self.layout['clips']:
            clip.update(origin_kind='placed', start_frame=150)
        self.clip = self.layout['clips'][0]
        self.clip['keyframes'] = dict(scale=[[.8, 100], [1.6, 150]], position=[[.8, 0, 0], [1.6, 40, -20]])

    def export(self):
        path = Path(self.folder.name, 'keys.xml')
        write_tracks(self.layout, [self.segment], self.assets, path)
        return ET.parse(path).find('.//media/video/track/clipitem')

    def keys(self, video, setting):
        points = video.findall(f"filter/effect/parameter[parameterid='{setting}']/keyframe")
        return [(int(p.findtext('when')), *([float(p.findtext('value/horiz')), float(p.findtext('value/vert'))]
                 if setting == 'center' else [float(p.findtext('value'))])) for p in points]

    def test_copied_narration_inset_uses_opacity_keys_and_its_own_framing(self):
        from graycut.broll_inset import InsetAppearance

        crop = dict(x=.2, y=.1, width=.6, height=.8)
        for speed in (1, 2):
            for values, fade in [([[.4, 0], [2.4, 0]], 0), ([[.4, 1], [2.4, .2]], 6)]:
                with self.subTest(speed=speed, fade=fade):
                    layout = tracks.default_layout([self.segment], [], self.assets)
                    layout = tracks.apply_layout(layout, dict(id=40, action='clone_clips', clip_ids=['segment:test'], delta_frames=90), self.assets)
                    copied = next(c for c in layout['clips'] if c['kind'] == 'video' and c['origin_kind'] == 'placed')
                    for action, settings in [
                        ('speed', dict(speed=speed)),
                        ('clip_motion', dict(motion=dict(offset_x=100, offset_y=50, scale=2))),
                        ('clip_keyframes', dict(setting='opacity', keys=values)),
                        ('clip_opacity', dict(video_fade_in_frames=fade, video_fade_out_frames=fade))
                    ]:
                        layout = tracks.apply_layout(layout, dict(id=41, action=action, clip_id=copied['id'], **settings), self.assets)
                    path = Path(self.folder.name, 'inset.xml')
                    write_tracks(layout, [self.segment], self.assets, path,
                                 insets=[InsetAppearance('test', 90, 150)], inset_crops={self.asset.id: crop})
                    root = ET.parse(path)
                    main = root.find(".//sequence[@id='sequence-main']/media/video/track/clipitem[start='90']")
                    inset = root.find(".//sequence[@id='sequence-edit']/media/video/track/clipitem[start='90']")
                    self.assertTrue(self.keys(main, 'opacity'))
                    self.assertEqual(self.keys(inset, 'opacity'), self.keys(main, 'opacity'))
                    if fade == 0:
                        self.assertTrue(all(value == 0 for _, value in self.keys(inset, 'opacity')))
                    scale = float(inset.findtext("filter/effect/parameter[parameterid='scale']/value"))
                    center = inset.find("filter/effect/parameter[parameterid='center']/value")
                    self.assertAlmostEqual(scale, max(4/(.6*32), 5/(.8*32))*100)
                    self.assertAlmostEqual(float(center.findtext('horiz')), 0)
                    self.assertAlmostEqual(float(center.findtext('vert')), 0)
                    self.assertFalse(self.keys(inset, 'scale'))
                    self.assertFalse(self.keys(inset, 'center'))

    def test_points_only(self):
        video = self.export()
        self.assertEqual(self.keys(video, 'scale'), [(12, 100), (24, 100), (48, 150), (72, 150)])
        self.assertEqual(self.keys(video, 'center'), [(12, 0, 0), (24, 0, 0), (48, 1.25, -.625), (72, 1.25, -.625)])

    def test_speed_uses_each_parameters_clock(self):
        for clip in self.layout['clips']:
            clip.update(speed=2, duration_frames=30)
        video = self.export()
        self.assertEqual(self.keys(video, 'scale'), [(6, 100), (12, 100), (24, 150), (36, 150)])
        self.assertEqual(self.keys(video, 'center'), [(12, 0, 0), (24, 0, 0), (48, 1.25, -.625), (72, 1.25, -.625)])

    def zoom_progress(self, zoom, time):
        if time < zoom.start_s or time >= zoom.end_s:
            return 0
        if time < zoom.in_end_s:
            share = (time-zoom.start_s)/(zoom.in_end_s-zoom.start_s)
        elif time < zoom.out_start_s:
            return 1
        else:
            share = (zoom.end_s-time)/(zoom.end_s-zoom.out_start_s)
        return 4*share**3 if share < .5 else 1-(2-2*share)**3/2

    def test_a_zoom_move_is_sampled_on_every_frame(self):
        self.clip['effects'] = [dict(id='z', kind='zoom', enabled=True, in_s=1.5, out_s=2.2, rect=[.1, .1, .5, .5])]
        for speed in (1, 2):
            with self.subTest(speed=speed):
                for clip in self.layout['clips']:
                    clip.update(speed=speed, duration_frames=60//speed)
                plan = _plan(self.clip, self.asset, (32, 32))
                zoom = plan.zooms[0]
                lo = round(12/speed)
                points = {0, 12/speed, 36/speed, 60/speed,
                          *(round(t*30-150, 6) for t in (zoom.start_s, zoom.in_end_s, zoom.out_start_s, zoom.end_s))}
                ramp = (zoom.start_s*30-150, zoom.in_end_s*30-150)
                expected = {lo+edge(f) for f in points for edge in (math.floor, math.ceil)}
                expected |= set(range(math.floor(lo+ramp[0])+1, math.ceil(lo+ramp[1])))
                video = self.export()
                scales = self.keys(video, 'scale')
                self.assertEqual({k[0] for k in scales}, expected)
                centers = self.keys(video, 'center')
                expected_centers = {edge(round((lo+f)*speed, 6)) for f in points for edge in (math.floor, math.ceil)}
                expected_centers |= set(range(math.floor((lo+ramp[0])*speed)+1, math.ceil((lo+ramp[1])*speed)))
                self.assertEqual({k[0] for k in centers}, expected_centers)
                for when, scale in scales:
                    f = when-lo
                    time = (150+f)/30
                    if f == 60/speed:
                        time = math.nextafter(time, -math.inf)
                    progress = self.zoom_progress(zoom, time)
                    zoom_scale = 1+(zoom.hold.scale-1)*progress
                    source = .4+f*speed/30
                    key_scale = 1+.5*max(0, min(1, (source-.8)/.8))
                    self.assertAlmostEqual(scale, zoom_scale*key_scale*100)
                for when, x, y in centers:
                    f = min(60/speed, max(0, when/speed-lo))
                    time = (150+f)/30
                    if f == 60/speed:
                        time = math.nextafter(time, -math.inf)
                    p = self.zoom_progress(zoom, time)
                    k = max(0, min(1, (.4+f*speed/30-.8)/.8))
                    self.assertAlmostEqual(x, p*(zoom.hold.center_x-16)/32*(1+.5*k)+40*k/32)
                    self.assertAlmostEqual(y, p*(zoom.hold.center_y-16)/32*(1+.5*k)-20*k/32)

    def test_a_zoom_held_through_the_cut_keeps_its_endpoint(self):
        self.clip['effects'] = [dict(id='z', kind='zoom', enabled=True, in_s=1.5, out_s=2.2, rect=[.1, .1, .5, .5])]
        for start in range(100, 160):
            with self.subTest(start=start):
                for clip in self.layout['clips']:
                    clip.update(speed=2, duration_frames=30, start_frame=start)
                video = self.export()
                self.assertEqual(self.keys(video, 'scale')[-1], (36, 300))
                last = self.keys(video, 'center')[-1]
                self.assertEqual(last[0], 72)
                self.assertAlmostEqual(last[1], 1.7)
                self.assertAlmostEqual(last[2], -.175)

    def test_a_key_between_frames_keeps_its_corner(self):
        for clip in self.layout['clips']:
            clip.update(speed=2, duration_frames=30)
        self.clip['keyframes'] = {'opacity': [[1.0, 1], [1.1, 0]]}
        keys = self.keys(self.export(), 'opacity')
        for f in range(31):
            line = _interpolate(6+f, [k[0] for k in keys], [k[1] for k in keys])
            self.assertAlmostEqual(line, 100*max(0, min(1, (1.1-(.4+f/15))/.1)))
        for clip in self.layout['clips']:
            clip.update(speed=1, duration_frames=60)
        self.clip['keyframes'] = dict(position=[[.8, 0, 0], [1.6, 40, -20]])
        self.clip['effects'] = [dict(id='z', kind='zoom', enabled=True, in_s=.913, out_s=2.4, rect=[.1, .1, .5, .5])]
        zoom = _plan(self.clip, self.asset, (32, 32)).zooms[0]
        keys = self.keys(self.export(), 'scale')
        for f in range(60):
            line = _interpolate(12+f, [k[0] for k in keys], [k[1] for k in keys])
            self.assertAlmostEqual(line, 100*(1+(zoom.hold.scale-1)*self.zoom_progress(zoom, (150+f)/30)))

    def test_overlapping_fade_samples_only_the_curved_stretch(self):
        self.clip['keyframes'] = {'opacity': [[.8, 1], [1.6, .4]]}
        self.clip['video_fade_in_frames'] = 30
        keys = self.keys(self.export(), 'opacity')
        self.assertEqual([p[0] for p in keys], [12, 24, *range(25, 42), 42, 48, 72])
        for when, value in keys:
            f = when-12
            opacity = 1-.6*max(0, min(1, (f-12)/24))
            self.assertAlmostEqual(value, opacity*min(1, f/30)*100)

    def test_each_setting_leaves_the_other_export_path_unchanged(self):
        self.clip.update(motion=dict(offset_x=-8, offset_y=4, scale=.75), video_fade_in_frames=15,
                         effects=[dict(id='z', kind='zoom', enabled=True, in_s=1, out_s=2.2, rect=[.1, .1, .5, .5])])
        self.clip.pop('keyframes')
        plain = self.export()
        self.clip['keyframes'] = {'opacity': [[.8, 1], [1.6, .4]]}
        opacity = self.export()
        self.clip['keyframes'] = {'scale': [[.8, 100], [1.6, 150]]}
        scale = self.export()
        for setting, changed in [('basic', opacity), ('opacity', scale)]:
            query = f"filter/effect[effectid='{setting}']"
            self.assertEqual(ET.tostring(plain.find(query)), ET.tostring(changed.find(query)))


if __name__ == '__main__':
    unittest.main()
