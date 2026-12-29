import copy
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

import test_tracks
from graycut.edits import replay_edits
from graycut.export_tracks import write_tracks
from graycut.ingest import external_asset
from graycut.server import RpcError
from graycut.tracks import apply_layout, default_layout


class ClipMotionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_tracks.NarrationTranscriptTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.server = self.fixture.server
        self.motion = dict(offset_x=-40, offset_y=15, scale=0.75)

    def edit(self, **values):
        return self.server.m_edits_apply(dict(kind='timeline_edit', action='clip_motion', clip_id='segment:story', **values))

    def test_motion_submit_reset_undo_reopen_and_audio_identity(self):
        original = self.server._edit_result()['timeline']['track_layout']
        result = self.edit(motion=self.motion)['timeline']['track_layout']
        self.assertEqual(result['clips'][0]['motion'], self.motion)
        self.assertEqual([c for c in result['clips'] if c['kind'] == 'audio'],
                         [c for c in original['clips'] if c['kind'] == 'audio'])
        reopened = self.fixture.open()
        self.assertEqual(reopened._edit_result()['timeline']['track_layout'], result)
        self.assertEqual(reopened._move_history(-1)['timeline']['track_layout'], original)
        self.assertEqual(reopened._move_history(1)['timeline']['track_layout'], result)
        self.server = reopened
        reset = self.edit(motion=None)['timeline']['track_layout']
        self.assertIsNone(reset['clips'][0]['motion'])
        self.assertEqual(self.server._move_history(-1)['timeline']['track_layout'], result)

    def test_invalid_motion_and_locked_video_do_not_save(self):
        revision = self.server._session.history.revision
        saved = Path(self.fixture.project.name, 'edits.json')
        before = saved.read_bytes() if saved.exists() else None
        invalid = [True, 2, [], {}, dict(offset_x=0, offset_y=0), dict(self.motion, extra=0)]
        invalid += [dict(self.motion, **{key: value}) for key in self.motion for value in [True, None, float('nan'), float('inf')]]
        invalid += [dict(self.motion, scale=value) for value in [0, -1, 1e308]]
        invalid += [dict(self.motion, **{key: value}) for key in ['offset_x', 'offset_y'] for value in [-1e308, 1_000_001]]
        for motion in invalid:
            with self.subTest(motion=motion), self.assertRaises(RpcError):
                self.edit(motion=motion)
            self.assertEqual(self.server._session.history.revision, revision)
            self.assertEqual(saved.read_bytes() if saved.exists() else None, before)
        with self.assertRaises(RpcError):
            self.edit()
        with self.assertRaises(RpcError):
            self.server.m_edits_apply(dict(kind='timeline_edit', action='clip_motion', clip_id='audio:segment:story', motion=self.motion))
        self.server.m_edits_apply(dict(kind='timeline_edit', action='track_settings', track_id='v1', locked=True))
        revision = self.server._session.history.revision
        with self.assertRaisesRegex(RpcError, 'locked'):
            self.edit(motion=self.motion)
        self.assertEqual(self.server._session.history.revision, revision)

    def test_legacy_split_trim_move_and_merge_preserve_motion(self):
        ops = [dict(id=1, kind='timeline_edit', action='clip_motion', clip_id='segment:story', motion=self.motion),
               dict(id=2, kind='split', seg_id='story', at_s=2)]
        split = replay_edits(self.fixture.base, ops, self.fixture.ctx)
        video = [c for c in split.layout['clips'] if c['kind'] == 'video']
        self.assertEqual([c['motion'] for c in video], [self.motion, self.motion])
        self.assertTrue(all(c.get('motion') is None for c in split.layout['clips'] if c['kind'] == 'audio'))
        merged = replay_edits(self.fixture.base, ops+[dict(id=3, kind='merge', seg_id='story')], self.fixture.ctx)
        self.assertEqual(merged.log[-1]['status'], 'applied')
        self.assertEqual(merged.layout['clips'][0]['motion'], self.motion)
        changed = ops+[dict(id=3, kind='timeline_edit', action='clip_motion', clip_id=video[1]['id'], motion=None),
                       dict(id=4, kind='merge', seg_id='story')]
        rejected = replay_edits(self.fixture.base, changed, self.fixture.ctx)
        self.assertEqual(rejected.log[-1]['status'], 'rejected')
        self.assertIn('different motion', rejected.log[-1]['note'])
        layout = apply_layout(split.layout, dict(id=5, action='move', clip_id=video[0]['id'], start_frame=150), self.fixture.ctx.assets)
        layout = apply_layout(layout, dict(id=6, action='trim', clip_id=video[0]['id'], source_in_s=0.5, source_out_s=1.5), self.fixture.ctx.assets)
        self.assertEqual(next(c for c in layout['clips'] if c['id'] == video[0]['id'])['motion'], self.motion)

    def test_placed_and_overlay_split_preserve_motion(self):
        fixture = test_tracks.TrackTests(methodName='runTest')
        fixture.setUp()
        layout = apply_layout(fixture.base, dict(id=1, action='clip_motion', clip_id='overlay:screen', motion=self.motion), fixture.assets)
        self.assertEqual(layout['clips'][1]['motion'], self.motion)
        placed = copy.deepcopy(layout)
        target = next(c for c in placed['clips'] if c['id'] == 'overlay:screen')
        target['origin_kind'] = 'placed'
        for c in placed['clips']:
            if c.get('link_id') == target.get('link_id'):
                c['origin_kind'] = 'placed'
        split = apply_layout(placed, dict(id=2, action='split', clip_id=target['id'], at_frame=210), fixture.assets)
        self.assertEqual([c['motion'] for c in split['clips'] if c['kind'] == 'video' and c['origin_id'] == 'screen'],
                         [self.motion, self.motion])
        import test_broll_server
        overlay_fixture = test_broll_server.BrollServerTests(methodName='runTest')
        overlay_fixture.setUp()
        self.addCleanup(overlay_fixture.doCleanups)
        overlay_fixture.open()
        overlay_fixture.server._align()
        overlay_fixture.add()
        overlay_fixture.place()
        server = overlay_fixture.server
        server.m_edits_apply(dict(kind='timeline_edit', action='clip_motion', clip_id='overlay:overlay', motion=self.motion))
        split = server.m_edits_apply(dict(kind='overlay_split', clip_id='overlay', at_frame=60))
        videos = [c for c in split['timeline']['track_layout']['clips'] if c['kind'] == 'video' and c['origin_kind'] == 'overlay']
        self.assertEqual([c['motion'] for c in videos], [self.motion, self.motion])

    def test_overwrite_fragments_keep_motion_and_zoom_limits_reject_atomically(self):
        assets = self.fixture.ctx.assets
        layout = default_layout(self.fixture.base, [], assets)
        layout = apply_layout(layout, dict(id=1, action='clip_motion', clip_id='segment:story', motion=self.motion), assets)
        layout = apply_layout(layout, dict(id=2, action='place', asset_id='take', track_id='v2', start_frame=0), assets)
        layout = apply_layout(layout, dict(id=3, action='trim', clip_id='placed:2', source_in_s=0, source_out_s=1), assets)
        moved = apply_layout(layout, dict(id=4, action='move', clip_id='placed:2', track_id='v1', start_frame=30), assets)
        pieces = [c for c in moved['clips'] if c['kind'] == 'video' and c['origin_id'].startswith('story')]
        self.assertEqual([(c['start_frame'], c['duration_frames'], c['motion']) for c in pieces],
                         [(0, 30, self.motion), (60, 60, self.motion)])
        zoomed = copy.deepcopy(layout)
        zoomed['clips'][0]['effects'] = [dict(id='zoom', kind='zoom', enabled=True, in_s=0, out_s=4, rect=[0.1, 0.1, 0.1, 0.1])]
        before = copy.deepcopy(zoomed)
        with self.assertRaisesRegex(ValueError, 'including zooms'):
            apply_layout(zoomed, dict(id=5, action='clip_motion', clip_id='segment:story', motion=dict(self.motion, scale=2)), assets)
        self.assertEqual(zoomed, before)


class ClipMotionXMLTests(unittest.TestCase):
    def test_static_and_animated_motion_values_with_retime_and_inset(self):
        with tempfile.TemporaryDirectory() as folder:
            from broll_fixtures import tiny_media
            asset = external_asset(tiny_media(Path(folder), 'source.mp4'))
            from graycut.models import EditSegment
            segment = EditSegment(asset.id, 1, 0, 2, 0, 0, 1, seg_id='test')
            assets = {asset.id: asset}
            layout = default_layout([segment], [], assets)
            target = layout['clips'][0]
            target.update(motion=dict(offset_x=-8, offset_y=4, scale=0.75), speed=2, duration_frames=30)
            for c in layout['clips'][1:]:
                c.update(speed=2, duration_frames=30)
            path = Path(folder, 'motion.xml')
            write_tracks(layout, [segment], assets, str(path), inset_crops={asset.id: dict(x=0, y=0, width=1, height=1)})
            root = ET.parse(path)
            main = root.find(".//sequence[@id='sequence-main']")
            video = main.find('./media/video/track/clipitem')
            motion = video.find("filter/effect[effectid='basic']")
            self.assertEqual(len(video.findall("filter/effect[effectid='basic']")), 1)
            self.assertEqual(float(motion.findtext("parameter[parameterid='scale']/value")), 75)
            self.assertAlmostEqual(float(motion.findtext("parameter[parameterid='center']/value/horiz")), -0.25)
            self.assertAlmostEqual(float(motion.findtext("parameter[parameterid='center']/value/vert")), 0.125)
            inset = root.find(".//sequence[@id='sequence-edit']/media/video/track/clipitem")
            self.assertEqual(float(inset.findtext("filter/effect[effectid='basic']/parameter[parameterid='center']/value/horiz")), 0)
            target['effects'] = [dict(id='zoom', kind='zoom', enabled=True, in_s=0, out_s=2, rect=[0.1, 0.1, 0.4, 0.4], amount=2)]
            write_tracks(layout, [segment], assets, str(path))
            motion = ET.parse(path).find(".//media/video/track/clipitem/filter/effect[effectid='basic']")
            keys = motion.findall("parameter[parameterid='scale']/keyframe")
            self.assertEqual([(int(k.findtext('when')), float(k.findtext('value'))) for k in keys],
                             [(0, 187.5), (30, 187.5)])
            keys = motion.findall("parameter[parameterid='center']/keyframe")
            self.assertEqual([int(key.findtext('when')) for key in keys], [0, 60])
            for key in keys:
                self.assertAlmostEqual(float(key.findtext('value/horiz')), 0.125)
                self.assertAlmostEqual(float(key.findtext('value/vert')), 0.5)


if __name__ == '__main__':
    unittest.main()
