import copy
import tempfile
import subprocess
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path

import test_tracks
import test_broll_server
from graycut.edits import replay_edits
from graycut.export_tracks import write_tracks
from graycut.ingest import external_asset
from graycut.models import EditSegment
from graycut.server import RpcError, export_refusals
from graycut.tracks import apply_layout, default_layout


class ClipFadeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_tracks.NarrationTranscriptTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.server = self.fixture.server

    def edit(self, action, **values):
        return self.server.m_edits_apply({'op': dict(kind='timeline_edit', action=action, **values)})

    def video(self, result, identity='segment:story'):
        return next(c for c in result['timeline']['track_layout']['clips'] if c['id'] == identity)

    def fades(self, clip):
        return clip.get('video_fade_in_frames', 0), clip.get('video_fade_out_frames', 0)

    def assert_incompatible_merges_preserve_edits(self, server, left, right, merge):
        for identity, values, reason in [(left, dict(opacity=0.2), 'different opacity'),
                                          (right, dict(opacity=0.2), 'different opacity'),
                                          (left, dict(video_fade_out_frames=10), 'fades at the join'),
                                          (right, dict(video_fade_in_frames=10), 'fades at the join')]:
            with self.subTest(identity=identity, values=values):
                before = server.m_edits_apply(dict(kind='timeline_edit', action='clip_opacity', clip_id=identity, **values))
                revision = server._session.history.revision
                path = Path(server._session.project)/'edits.json'
                saved = path.read_bytes()
                with self.assertRaisesRegex(RpcError, reason):
                    server.m_edits_apply(merge)
                self.assertEqual(server._session.history.revision, revision)
                self.assertEqual(path.read_bytes(), saved)
                self.assertEqual(server._edit_result()['timeline']['track_layout'], before['timeline']['track_layout'])
                rejected = replay_edits(server._last.base,
                                        server._session.history.active + [dict(merge, id=server._session.history.next_id)], server._last.ctx)
                self.assertEqual(rejected.log[-1]['status'], 'rejected')
                self.assertIn(reason, rejected.log[-1]['note'])
                self.assertEqual(rejected.layout['clips'], server._last.layout['clips'])
                server._move_history(-1)

    def test_command_defaults_adjacency_and_inactive_neighbors(self):
        asset = self.fixture.ctx.assets['take']
        segments = [EditSegment('take', i, i*2, i*2+2, 0, 0, 1, seg_id=str(i)) for i in range(3)]
        base = default_layout(segments, [], {'take': asset})
        ids = ['segment:0', 'segment:1', 'segment:2']
        for setting in [None, 'visible', 'suppressed', 'opacity']:
            layout = copy.deepcopy(base)
            if setting:
                next(c for c in layout['clips'] if c['id'] == ids[1])[setting] = False if setting == 'visible' else True if setting == 'suppressed' else 0
            changed = apply_layout(layout, dict(id=1, action='default_fades', clip_ids=ids), {'take': asset})
            values = {c['id']: self.fades(c) for c in changed['clips'] if c['kind'] == 'video'}
            self.assertEqual(values[ids[0]], (30, 0) if setting is None else (30, 30))
            self.assertEqual(values[ids[2]], (0, 30) if setting is None else (30, 30))
            self.assertEqual([c for c in changed['clips'] if c['kind'] == 'audio'], [c for c in layout['clips'] if c['kind'] == 'audio'])
        layout = copy.deepcopy(base)
        layout['clips'][0]['video_fade_out_frames'] = 45
        changed = apply_layout(layout, dict(id=1, action='default_fades', clip_ids=[ids[0]]), {'take': asset})
        self.assertEqual(self.fades(changed['clips'][0]), (15, 45))
        for setting in ['locked', 'visible']:
            layout = copy.deepcopy(base)
            layout['tracks'][0][setting] = setting == 'locked'
            self.assertEqual(apply_layout(layout, dict(id=1, action='default_fades', clip_ids=ids), {'take': asset}), layout)
        layout = copy.deepcopy(base)
        next(c for c in layout['clips'] if c['id'] == ids[1])['track_id'] = 'v2'
        changed = apply_layout(layout, dict(id=1, action='default_fades', clip_ids=[ids[1]]), {'take': asset})
        self.assertEqual(self.fades(next(c for c in changed['clips'] if c['id'] == ids[1])), (30, 30))

    def test_short_clip_save_undo_redo_and_rpc_validation(self):
        self.edit('trim', clip_id='segment:story', source_in_s=0, source_out_s=0.3)
        result = self.edit('default_fades', clip_ids=['segment:story'])
        self.assertEqual(self.fades(self.video(result)), (4, 4))
        reopened = self.fixture.open()
        self.assertEqual(self.fades(self.video(reopened._edit_result())), (4, 4))
        self.assertEqual(self.fades(self.video(reopened._move_history(-1))), (0, 0))
        self.assertEqual(self.fades(self.video(reopened._move_history(1))), (4, 4))
        self.server = reopened
        revision = self.server._session.history.revision
        for values in [dict(opacity=v) for v in [-1, 2, True, None, float('nan'), float('inf')]] + [
                dict(video_fade_in_frames=v) for v in [-1, 1.2, True, None, float('nan'), 20]] + [
                dict(video_fade_in_frames=5, video_fade_out_frames=5)]:
            with self.subTest(values=values), self.assertRaises(RpcError):
                self.edit('clip_opacity', clip_id='segment:story', **values)
            self.assertEqual(self.server._session.history.revision, revision)
        for identities in [[], 'segment:story', [True], ['missing'], ['audio:segment:story']]:
            with self.subTest(identities=identities), self.assertRaises(RpcError):
                self.edit('default_fades', clip_ids=identities)
            self.assertEqual(self.server._session.history.revision, revision)
        self.edit('track_settings', track_id='v1', locked=True)
        with self.assertRaisesRegex(RpcError, 'locked'):
            self.edit('clip_opacity', clip_id='segment:story', opacity=0.4)
        self.assertIn('mp4', export_refusals(self.server._last))
        self.assertIn('otio', export_refusals(self.server._last))

    def test_moves_trims_retime_and_split_keep_only_outer_fades(self):
        result = self.edit('clip_opacity', clip_id='segment:story', opacity=0.6, video_fade_in_frames=30, video_fade_out_frames=30)
        original = self.video(result)
        moved = self.video(self.edit('move', clip_id=original['id'], start_frame=60, track_id='v2'))
        self.assertEqual((self.fades(moved), moved['source_in'], moved['source_out']), ((30, 30), original['source_in'], original['source_out']))
        trimmed = self.video(self.edit('trim', clip_id=original['id'], source_in_s=0, source_out_s=1))
        self.assertEqual((trimmed['opacity'], self.fades(trimmed)), (0.6, (15, 15)))
        self.assertEqual(self.fades(self.video(self.edit('speed', clip_id=original['id'], speed=2))), (8, 7))
        ops = [dict(id=1, kind='timeline_edit', action='clip_opacity', clip_id='segment:story', opacity=0.6,
                    video_fade_in_frames=30, video_fade_out_frames=30), dict(id=2, kind='split', seg_id='story', at_s=2)]
        split = replay_edits(self.fixture.base, ops, self.fixture.ctx)
        video = sorted((c for c in split.layout['clips'] if c['kind'] == 'video'), key=lambda c: c['start_frame'])
        self.assertEqual([(c['opacity'], self.fades(c)) for c in video], [(0.6, (30, 0)), (0.6, (0, 30))])
        ops.append(dict(id=3, kind='timeline_edit', action='clip_opacity', clip_id=video[0]['id'], video_fade_out_frames=10))
        changed = replay_edits(self.fixture.base, ops, self.fixture.ctx)
        self.assertEqual(self.fades(next(c for c in changed.layout['clips'] if c['id'] == video[0]['id'])), (30, 10))

    def test_segment_split_merge_restores_outer_fades_through_replay_and_history(self):
        original = self.edit('clip_opacity', clip_id='segment:story', opacity=0.6, video_fade_in_frames=30, video_fade_out_frames=30)
        split = self.server.m_edits_apply(dict(kind='split', seg_id='story', at_s=2))
        merge = dict(kind='merge', seg_id='story')
        merged = self.server.m_edits_apply(merge)
        self.assertEqual(merged['timeline']['track_layout'], original['timeline']['track_layout'])
        replayed = replay_edits(self.fixture.base, self.server._session.history.active, self.fixture.ctx)
        self.assertEqual([entry['status'] for entry in replayed.log], ['applied']*3)
        self.assertEqual(replayed.layout, self.server._last.layout)
        reopened = self.fixture.open()
        self.assertEqual(reopened._edit_result()['timeline']['track_layout'], merged['timeline']['track_layout'])
        self.assertEqual(reopened._move_history(-1)['timeline']['track_layout'], split['timeline']['track_layout'])
        self.assertEqual(reopened._move_history(1)['timeline']['track_layout'], merged['timeline']['track_layout'])
        reopened._move_history(-1)
        self.assert_incompatible_merges_preserve_edits(reopened, 'segment:story', 'segment:story:2', merge)

    def test_segment_merge_clamps_outer_fades_and_keeps_source_rejections(self):
        for span, expected in [(self.fixture.base[0].span_id, 'applied'), (-1, 'rejected')]:
            with self.subTest(span=span):
                base = [replace(self.fixture.base[0], source_out_s=2),
                        replace(self.fixture.base[0], seg_id='right', span_id=span, source_in_s=1, source_out_s=3)]
                operations = [dict(id=1, kind='timeline_edit', action='clip_opacity', clip_id='segment:story', video_fade_in_frames=60),
                              dict(id=2, kind='timeline_edit', action='clip_opacity', clip_id='segment:right', video_fade_out_frames=60)]
                before = replay_edits(base, operations, self.fixture.ctx)
                merged = replay_edits(base, operations + [dict(id=3, kind='merge', seg_id='story')], self.fixture.ctx)
                self.assertEqual(merged.log[-1]['status'], expected)
                if expected == 'applied':
                    video = next(c for c in merged.layout['clips'] if c['kind'] == 'video')
                    self.assertEqual((video['duration_frames'], self.fades(video)), (90, (45, 45)))
                else:
                    self.assertIn('different script sentences', merged.log[-1]['note'])
                    self.assertEqual(merged.layout, before.layout)
                    self.assertEqual(merged.segments, before.segments)

    def test_overwrite_preserves_only_the_remaining_outer_edges(self):
        self.edit('clip_opacity', clip_id='segment:story', video_fade_in_frames=30, video_fade_out_frames=30)
        self.edit('place', asset_id='take', track_id='v2', start_frame=0)
        placed = next(c for c in self.server._last.layout['clips'] if c['origin_kind'] == 'placed' and c['kind'] == 'video')
        self.edit('trim', clip_id=placed['id'], source_in_s=0, source_out_s=1)
        result = self.edit('move', clip_id=placed['id'], track_id='v1', start_frame=45)
        retained = sorted((c for c in result['timeline']['track_layout']['clips'] if c['origin_id'].startswith('story') and c['kind'] == 'video'), key=lambda c: c['start_frame'])
        self.assertEqual([self.fades(c) for c in retained], [(30, 0), (0, 30)])

    def test_overlay_inspector_and_legacy_split_keep_opacity_and_outer_fades(self):
        fixture = test_broll_server.BrollServerTests(methodName='runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.open()
        fixture.server._align()
        fixture.add()
        fixture.place()
        server = fixture.server
        result = server.m_edits_apply(dict(kind='timeline_edit', action='clip_opacity', clip_id='overlay:overlay',
                                          opacity=0.4, video_fade_in_frames=15, video_fade_out_frames=15))
        self.assertEqual(result['timeline']['overlays'][0]['opacity'], 0.4)
        split = server.m_edits_apply(dict(kind='overlay_split', clip_id='overlay', at_frame=60))
        video = sorted((c for c in split['timeline']['track_layout']['clips'] if c['origin_kind'] == 'overlay' and c['kind'] == 'video'), key=lambda c: c['start_frame'])
        self.assertEqual([(c['opacity'], self.fades(c)) for c in video], [(0.4, (15, 0)), (0.4, (0, 15))])
        merge = dict(kind='overlay_merge', clip_id=video[0]['origin_id'])
        merged = server.m_edits_apply(merge)
        clip = self.video(merged, video[0]['id'])
        self.assertEqual((clip['opacity'], self.fades(clip), clip['duration_frames']), (0.4, (15, 15), 60))
        audio = next(c for c in merged['timeline']['track_layout']['clips'] if c['id'] == 'audio:' + clip['id'])
        self.assertEqual((audio['duration_frames'], audio['link_id'], audio['suppressed']), (60, clip['id'], True))
        replayed = replay_edits(server._last.base, server._session.history.active, server._last.ctx)
        self.assertTrue(all(entry['status'] == 'applied' for entry in replayed.log))
        self.assertEqual(replayed.layout, server._last.layout)
        fixture.open()
        fixture.server._align()
        server = fixture.server
        self.assertEqual(server._edit_result()['timeline']['track_layout'], merged['timeline']['track_layout'])
        self.assertEqual(server._move_history(-1)['timeline']['track_layout'], split['timeline']['track_layout'])
        self.assertEqual(server._move_history(1)['timeline']['track_layout'], merged['timeline']['track_layout'])
        server._move_history(-1)
        revision = server._session.history.revision
        with self.assertRaisesRegex(RpcError, 'next adjacent overlay'):
            server.m_edits_apply(dict(merge, other_clip_id='missing'))
        self.assertEqual(server._session.history.revision, revision)
        self.assertEqual(server._edit_result()['timeline']['track_layout'], split['timeline']['track_layout'])
        self.assert_incompatible_merges_preserve_edits(server, video[0]['id'], video[1]['id'], merge)

    def test_xml_uses_retimed_clip_time_with_nonzero_in_fps_and_section_nests(self):
        with tempfile.TemporaryDirectory() as directory:
            for fps in [24, 30, 60]:
                media = str(Path(directory)/f'source-{fps}.mp4')
                subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', f'color=c=white:s=32x32:r={fps}:d=3',
                                '-c:v', 'libx264', '-pix_fmt', 'yuv420p', media], check=True)
                asset = external_asset(media)
                for speed in [0.5, 1, 2]:
                    with self.subTest(speed=speed, fps=fps):
                        segment = EditSegment(asset.id, 1, 1, 3, 0, 0, 1, seg_id='test')
                        layout = default_layout([segment], [], {asset.id: asset})
                        clip = layout['clips'][0]
                        clip.update(speed=speed, duration_frames=round(60/speed), opacity=0.6,
                                    video_fade_in_frames=10, video_fade_out_frames=10)
                        path = Path(directory)/'fade.xml'
                        write_tracks(layout, [segment], {asset.id: asset}, str(path), nests=[range(1)],
                                     inset_crops={asset.id: dict(x=0, y=0, width=1, height=1)})
                        root = ET.parse(path)
                        clips = [c for c in root.findall('.//clipitem') if c.find("filter/effect[effectid='opacity']") is not None]
                        self.assertEqual(len(clips), 2)
                        expected = {0.5: [(60, 0), (70, 60), (170, 60), (180, 0)],
                                    1: [(30, 0), (40, 60), (80, 60), (90, 0)],
                                    2: [(15, 0), (25, 60), (35, 60), (45, 0)]}[speed]
                        for c in clips:
                            keys = c.findall("filter/effect[effectid='opacity']/parameter/keyframe")
                            self.assertEqual([(float(k.findtext('when')), float(k.findtext('value'))) for k in keys], expected)


if __name__ == '__main__':
    unittest.main()
