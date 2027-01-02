import hashlib
import io
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from graycut.broll_inset import (CropRect, InsetError, analyze_source, card_size,
                                 compute_crop, inset_appearances, inset_sources,
                                 load_framings)
from graycut.broll_timeline import OverlayClip
from graycut.edits import EditContext, replay_edits
from graycut.export_xmeml import write_xmeml
from graycut.models import Asset, EditSegment
from graycut.server import RpcError, Server
from graycut.broll_run import load_settings, save_settings
from graycut import pipeline
from graycut.tracks import default_layout


class InsetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name)
        media = self.project / 'take.mp4'
        media.write_bytes(b'video')
        self.take = Asset('take', str(media), 'take.mp4', 20, '30/1', '30/1', 30,
                          1920, 1080, 48000, 1, hashlib.sha256(media.read_bytes()).hexdigest(),
                          mtime=media.stat().st_mtime, size=media.stat().st_size)
        other = self.project / 'other.mp4'
        other.write_bytes(b'other video')
        self.other = replace(self.take, id='other', path=str(other), filename='other.mp4',
                             sha256=hashlib.sha256(other.read_bytes()).hexdigest(),
                             mtime=other.stat().st_mtime, size=other.stat().st_size)
        self.assets = {self.take.id: self.take, self.other.id: self.other}
        self.segments = [
            EditSegment('take', 1, 0, 5, 0, 0, 1, seg_id='one', kind='speech'),
            EditSegment('other', 2, 0, 5, 0, 0, 1, seg_id='two', kind='source'),
        ]
        self.overlays = [OverlayClip('screen', 'other', 0, 5, 30, 120, 1)]

    def face(self, x=.45, y=.2, w=.2, h=.25, confidence=.9):
        return {'time': 1, 'faces': [{'x': x, 'y': y, 'width': w, 'height': h,
                                      'confidence': confidence}]}

    def analyze(self, asset=None, **kwargs):
        return analyze_source(str(self.project), asset or self.take,
                              [self.face(**kwargs)], 1920, 1080)

    def place(self, **changes):
        values = {'clip_id': 'screen', 'asset_id': 'other', 'source_in_s': 0,
                  'source_out_s': 5, 'start_frame': 30, 'duration_frames': 120, 'speed': 1}
        values.update(changes)
        return [OverlayClip(**values)]

    def test_read_path_does_not_create_framing_file(self):
        inset_appearances(str(self.project), self.segments, self.overlays, self.assets, 30)
        self.assertFalse((self.project / 'insets.json').exists())

    def test_valid_analysis_persists_ready_crop_and_no_face_is_cached(self):
        info = self.analyze()
        self.assertEqual(info.status, 'ready')
        crop = load_framings(str(self.project))[self.take.sha256].crop
        self.assertIsNotNone(crop)
        self.assertAlmostEqual(crop.width * 1920 / (crop.height * 1080), .75, places=2)
        no_face = analyze_source(str(self.project), self.other, [{'time': 1, 'faces': []}], 1920, 1080)
        self.assertEqual(no_face.status, 'no_inset')
        saved = load_framings(str(self.project))
        self.assertEqual(saved[self.other.sha256].status, 'no_inset')
        self.assertIsNone(saved[self.other.sha256].crop)

    def test_invalid_geometry_and_dimension_mismatch_are_rejected(self):
        with self.assertRaises(InsetError):
            analyze_source(str(self.project), self.take,
                           [{'time': 1, 'faces': [{'x': .95, 'y': .2, 'width': .2,
                                                    'height': .2, 'confidence': 1}]}], 1920, 1080)
        with self.assertRaises(InsetError):
            analyze_source(str(self.project), self.take, [self.face()], 1080, 1920)
        self.assertFalse((self.project / 'insets.json').exists())

    def test_crop_uses_median_face_and_keeps_headroom_and_three_by_four(self):
        samples = [self.face(x=.4 + i * .001, y=.18, h=.24) for i in range(5)]
        samples.append(self.face(x=.9, y=.8, w=.05, h=.05))
        crop = compute_crop(samples, 1920, 1080)
        self.assertLess(abs(crop.x + crop.width / 2 - .502), .02)
        self.assertLess(crop.y, .18)
        self.assertAlmostEqual(crop.width * 1920 / (crop.height * 1080), .75, places=2)

    def test_portrait_and_ultrawide_crops_stay_inside_and_three_by_four(self):
        for width, height in ((1080, 1920), (3840, 1080), (1080, 1080)):
            with self.subTest(size=(width, height)):
                crop = compute_crop([self.face(x=.2, y=.1, w=.3, h=.3)], width, height)
                self.assertGreaterEqual(crop.x, 0)
                self.assertGreaterEqual(crop.y, 0)
                self.assertLessEqual(crop.x + crop.width, 1.000001)
                self.assertLessEqual(crop.y + crop.height, 1.000001)
                self.assertAlmostEqual(crop.width * width / (crop.height * height), .75, places=2)

    def test_intervals_use_v1_picture_only_and_merge_adjacent_segments(self):
        self.analyze(self.take, x=.4)
        self.analyze(self.other, x=.5)
        overlays = [OverlayClip('screen', 'other', 0, 5, 130, 100, 2)]
        appearances, crops, warnings = inset_appearances(
            str(self.project), self.segments, overlays, self.assets, 30)
        self.assertEqual([(a.start_frame, a.end_frame) for a in appearances], [(130, 230)])
        self.assertEqual(set(crops), {'take', 'other'})
        self.assertEqual(warnings, [])
        self.assertNotIn('inset', json.dumps(inset_sources(
            str(self.project), self.segments, self.assets, 30)))

    def test_track_insets_follow_retimed_picture_and_current_track_visibility(self):
        self.analyze(self.take)
        layout = default_layout(self.segments, self.overlays, self.assets)
        picture = next(c for c in layout['clips'] if c['id'] == 'segment:one')
        picture.update(start_frame=60, duration_frames=30, source_out_s=2, speed=2)
        graphic = {**next(c for c in layout['clips'] if c['id'] == 'overlay:screen'),
                   'id': 'graphic', 'policy': 'motion_graphics', 'track_id': 'v3', 'start_frame': 75, 'duration_frames': 15}
        layout['clips'].append(graphic)
        def intervals():
            appearances, _, _ = inset_appearances(str(self.project), self.segments, self.overlays, self.assets, 30, layout=layout)
            return [(a.start_frame, a.end_frame) for a in appearances]
        self.assertEqual(intervals(), [(60, 75)])
        next(t for t in layout['tracks'] if t['id'] == 'v3')['visible'] = False
        self.assertEqual(intervals(), [(60, 90)])
        next(t for t in layout['tracks'] if t['id'] == 'v2')['visible'] = False
        self.assertEqual(intervals(), [])
        next(t for t in layout['tracks'] if t['id'] == 'v2')['visible'] = True
        picture['visible'] = False
        self.assertEqual(intervals(), [])

    def test_intervals_exclude_gaps_external_v1_and_v2_beyond_v1(self):
        self.analyze()
        external = EditSegment('take', None, 0, 5, 0, 0, 1, seg_id='ext', kind='external')
        segments = [self.segments[0], external]
        clips = [OverlayClip('a', 'other', 0, 5, 0, 300, 3),
                 OverlayClip('b', 'other', 0, 5, 180, 90, 1)]
        appearances, _, _ = inset_appearances(str(self.project), segments, clips, self.assets, 30)
        self.assertEqual([(a.start_frame, a.end_frame) for a in appearances], [(0, 150)])

    def test_intervals_follow_a_moved_talking_head(self):
        self.analyze()
        moved = replace(self.segments[0])
        moved.timeline_start_frame = 300
        appearances, _, _ = inset_appearances(str(self.project), [moved], self.place(start_frame=270), self.assets, 30)
        self.assertEqual([(a.start_frame, a.end_frame) for a in appearances], [(300, 390)])

    def test_intervals_cover_both_pieces_of_a_cut_talking_head(self):
        self.analyze()
        assets = {**self.assets, 'card': replace(self.other, id='card', duration_s=1)}
        drop = dict(id=1, kind='timeline_edit', action='place', asset_id='card', track_id='v1', start_frame=60)
        state = replay_edits(self.segments[:1], [drop], EditContext({}, {}, assets))
        appearances, _, _ = inset_appearances(str(self.project), state.segments, self.place(start_frame=0, duration_frames=150), assets, 30)
        self.assertEqual([(a.start_frame, a.end_frame) for a in appearances], [(0, 60), (90, 150)])

    def test_clips_with_the_talking_head_off_or_hidden_get_no_inset(self):
        self.analyze()
        clips = [OverlayClip('a', 'other', 0, 5, 0, 30, 1), OverlayClip('b', 'other', 0, 5, 30, 30, 1, talking_head=False),
                 OverlayClip('c', 'other', 0, 5, 60, 30, 1, visible=False), OverlayClip('d', 'other', 0, 5, 90, 30, 1, opacity=.5)]
        appearances, _, _ = inset_appearances(str(self.project), [self.segments[0]], clips, self.assets, 30)
        self.assertEqual([(a.start_frame, a.end_frame) for a in appearances], [(0, 30), (90, 120)])

    def test_one_frame_gap_between_overlays_is_not_bridged(self):
        self.analyze()
        clips = [OverlayClip('a', 'other', 0, 5, 30, 30, 1),
                 OverlayClip('b', 'other', 0, 5, 61, 30, 2)]
        appearances, _, _ = inset_appearances(
            str(self.project), [self.segments[0]], clips, self.assets, 30)
        self.assertEqual([(a.start_frame, a.end_frame) for a in appearances],
                         [(30, 60), (61, 91)])

    def test_graphics_hide_the_inset_without_removing_the_screencast_below(self):
        self.analyze()
        screen = OverlayClip('screen', 'other', 0, 5, 0, 150, 1)
        graphic = replace(screen, clip_id='graphic', start_frame=30, duration_frames=60,
                          talking_head=False, kind='motion_graphics')
        appearances, _, _ = inset_appearances(str(self.project), [self.segments[0]], [screen, graphic], self.assets, 30)
        self.assertEqual([(a.start_frame, a.end_frame) for a in appearances], [(0, 30), (90, 150)])
        appearances, _, _ = inset_appearances(str(self.project), [self.segments[0]],
                                              [screen, replace(graphic, visible=False)], self.assets, 30)
        self.assertEqual([(a.start_frame, a.end_frame) for a in appearances], [(0, 150)])

    def test_unprepared_and_stale_framing_are_omitted_and_named(self):
        overlays = [OverlayClip('screen', 'other', 0, 5, 30, 220, 1)]
        appearances, crops, warnings = inset_appearances(
            str(self.project), self.segments, overlays, self.assets, 30)
        self.assertEqual(appearances, [])
        self.assertEqual(crops, {})
        self.assertTrue(any('take.mp4' in warning and 'not prepared' in warning for warning in warnings))
        self.assertTrue(any('other.mp4' in warning and 'not prepared' in warning for warning in warnings))
        self.analyze(self.take)
        mismatch = replace(self.take, width=1280, height=720)
        appearances, _, warnings = inset_appearances(
            str(self.project), [self.segments[0]], self.overlays,
            {'take': mismatch}, 30)
        self.assertEqual(appearances, [])
        self.assertTrue(any('stale' in warning for warning in warnings))

    def test_changed_source_identity_does_not_reuse_saved_framing(self):
        self.analyze()
        changed = replace(self.take, sha256='c' * 64)
        sources = inset_sources(str(self.project), self.segments, {'take': changed}, 30)
        self.assertEqual(sources['sources'][0]['status'], 'unprepared')

    def test_missing_source_is_unprepared_with_error(self):
        Path(self.take.path).unlink()
        sources = inset_sources(str(self.project), self.segments, {'take': self.take}, 30)
        self.assertEqual(sources['sources'][0]['status'], 'unprepared')
        self.assertEqual(sources['sources'][0]['error'], 'Source is missing')

    def test_server_wire_omits_empty_inset_keys_and_adds_ready_data(self):
        server = Server(io.StringIO())
        server._session = SimpleNamespace(project=str(self.project))
        server._last = SimpleNamespace(segments=self.segments, assets=self.assets, ctx=SimpleNamespace(sections=[]),
                                       span_by_id={}, overlays=[], media={},
                                       st=SimpleNamespace(spans=[], tokens=[], spoken_by_asset={}))
        self.assertNotIn('insets', server.m_timeline_get({}))
        self.analyze(self.other)
        server._last.overlays = [OverlayClip('screen', 'other', 0, 5, 100, 150, 1)]
        wire = server.m_timeline_get({})
        self.assertEqual([(i['start_frame'], i['end_frame']) for i in wire['insets']], [(150, 250)])
        self.assertIn('other', wire['inset_crops'])

    def test_inset_analyze_rpc_validates_and_persists(self):
        server = Server(io.StringIO())
        server._session = SimpleNamespace(project=str(self.project))
        server._last = SimpleNamespace(segments=self.segments, assets=self.assets, ctx=SimpleNamespace(sections=[]),
                                       span_by_id={}, overlays=self.overlays, media={},
                                       st=SimpleNamespace(spans=[], tokens=[], spoken_by_asset={}))
        result = server.m_inset_analyze({'asset_id': 'take', 'source_sha256': self.take.sha256, 'display_width': 1920,
                                         'display_height': 1080,
                                         'samples': [self.face()]})
        self.assertEqual(result['source']['status'], 'ready')
        self.assertTrue((self.project / 'insets.json').exists())
        with self.assertRaises(RpcError):
            server.m_inset_analyze({'asset_id': 'nope', 'display_width': 1920,
                                   'display_height': 1080, 'samples': []})
        with self.assertRaises(RpcError):
            server.m_inset_analyze({'asset_id': 'take', 'source_sha256': 'b' * 64,
                                   'display_width': 1920, 'display_height': 1080,
                                   'samples': [self.face()]})
        with self.assertRaises(InsetError):
            analyze_source(str(self.project), self.take, [self.face()], 1920.0, 1080)

    def xml_with_inset(self):
        self.analyze(self.take, x=.8)
        self.analyze(self.other, x=.5)
        over = [OverlayClip('screen', 'other', 0, 5, 30, 120, 1)]
        appearances, crops, _ = inset_appearances(
            str(self.project), self.segments, over, self.assets, 30)
        out = self.project / 'inset.xml'
        write_xmeml(self.segments, self.assets, {}, str(out), overlays=over,
                    insets=appearances, inset_crops=crops)
        return out, appearances, crops

    def test_xml_has_project_nested_sequences_motion_and_generated_assets(self):
        out, appearances, crops = self.xml_with_inset()
        root = ET.parse(out).getroot()
        self.assertEqual(root.tag, 'xmeml')
        names = [item.findtext('name') for item in root.findall('./project/children/sequence')]
        self.assertEqual(names, ['Talking Head Edit', 'Talking Head Inset', 'Talking Head Main'])
        edit = root.find("./project/children/sequence[@id='sequence-edit']")
        edit_clip = edit.find('./media/video/track/clipitem')
        crop = crops['take']
        scale = float(edit_clip.findtext(
            "./filter/effect/parameter[parameterid='scale']/value")) / 100
        center = edit_clip.find("./filter/effect/parameter[parameterid='center']/value")
        face_center_x = (crop['x'] + crop['width'] / 2) * 1920
        face_center_y = (crop['y'] + crop['height'] / 2) * 1080
        card_w, card_h = card_size(1920, 1080)
        displayed_x = card_w / 2 + float(center.findtext('horiz')) * 1920 + (face_center_x - 1920 / 2) * scale
        displayed_y = card_h / 2 + float(center.findtext('vert')) * 1080 + (face_center_y - 1080 / 2) * scale
        self.assertAlmostEqual(displayed_x, card_w / 2, places=6)
        self.assertAlmostEqual(displayed_y, card_h / 2, places=6)
        main = root.find("./project/children/sequence[@id='sequence-main']")
        tracks = main.findall('./media/video/track')
        self.assertEqual([(c.findtext('start'), c.findtext('end')) for c in tracks[-1].findall('clipitem')],
                         [(str(a.start_frame), str(a.end_frame)) for a in appearances])
        centers = tracks[-1].findall(".//filter/effect[effectid='basic']/parameter")
        self.assertTrue(any(p.findtext('parameterid') == 'center' for p in centers))
        inset = root.find("./project/children/sequence[@id='sequence-inset']")
        inset_tracks = inset.findall('./media/video/track')
        self.assertEqual([len(t.findall('clipitem')) for t in inset_tracks], [0, 1])
        self.assertEqual(inset_tracks[1].find('clipitem/sequence').get('id'), 'sequence-edit')
        self.assertIsNone(root.find(".//clipitem[@id='border']"))
        self.assertFalse((self.project / 'inset-inset-assets').exists())

    def test_baseline_xml_remains_a_root_sequence_without_project(self):
        out = self.project / 'plain.xml'
        write_xmeml(self.segments, self.assets, {}, str(out))
        root = ET.parse(out).getroot()
        self.assertIsNotNone(root.find('./sequence'))
        self.assertIsNone(root.find('./project'))

    def test_xml_without_screencasts_has_one_disabled_inset_for_the_whole_timeline(self):
        self.analyze(self.take)
        self.analyze(self.other)
        listed = inset_sources(str(self.project), self.segments, self.assets, 30)['sources']
        self.assertEqual({source['asset_id'] for source in listed}, {'take', 'other'})
        appearances, crops, warnings = inset_appearances(str(self.project), self.segments, [], self.assets, 30)
        self.assertEqual((appearances, warnings), ([], []))
        out = self.project / 'spare.xml'
        write_xmeml(self.segments, self.assets, {}, str(out), insets=appearances, inset_crops=crops)
        root = ET.parse(out).getroot()
        edit = root.findall("./project/children/sequence[@id='sequence-edit']/media/video/track/clipitem")
        self.assertEqual([clip.findtext('start') for clip in edit], ['0', '150'])
        spare = root.findall("./project/children/sequence[@id='sequence-main']//clipitem[@id='inset-spare']")
        self.assertEqual(len(spare), 1)
        self.assertEqual([spare[0].findtext(tag) for tag in ('enabled', 'start', 'end', 'in', 'out')],
                         ['FALSE', '0', '300', '0', '300'])
        self.assertEqual(spare[0].find('sequence').get('id'), 'sequence-inset')
        self.assertIsNotNone(spare[0].find("filter/effect/parameter[parameterid='center']"))

    def test_spare_inset_sits_below_visible_insets_and_covers_takes_without_screencasts(self):
        self.analyze(self.take)
        self.analyze(self.other)
        overlays = self.place(start_frame=0, duration_frames=60)
        appearances, crops, _ = inset_appearances(str(self.project), self.segments, overlays, self.assets, 30)
        self.assertEqual(set(crops), {'take', 'other'})
        out = self.project / 'both.xml'
        write_xmeml(self.segments, self.assets, {}, str(out), overlays=overlays,
                    insets=appearances, inset_crops=crops)
        root = ET.parse(out).getroot()
        tracks = root.findall("./project/children/sequence[@id='sequence-main']/media/video/track")
        self.assertEqual([[clip.get('id') for clip in track.findall('clipitem')] for track in tracks[-2:]],
                         [['inset-spare'], ['inset-1']])
        centers = [track.find("clipitem/filter/effect/parameter[parameterid='center']/value") for track in tracks[-2:]]
        self.assertEqual(len({(center.findtext('horiz'), center.findtext('vert')) for center in centers}), 1)
        edit = root.findall("./project/children/sequence[@id='sequence-edit']/media/video/track/clipitem")
        self.assertEqual(len(edit), 2)

    def test_butted_sentences_share_one_inset_edit_clip(self):
        self.analyze(self.take)
        segments = [replace(self.segments[0], source_out_s=2), replace(self.segments[0], span_id=3, source_in_s=2)]
        appearances, crops, _ = inset_appearances(str(self.project), segments, [], self.assets, 30)
        out = self.project / 'butted.xml'
        write_xmeml(segments, self.assets, {}, str(out), insets=appearances, inset_crops=crops)
        edit = ET.parse(out).getroot().findall(
            "./project/children/sequence[@id='sequence-edit']/media/video/track/clipitem")
        self.assertEqual([[clip.findtext(tag) for tag in ('start', 'end', 'in', 'out')] for clip in edit],
                         [['0', '150', '0', '150']])

    def test_server_xml_warning_covers_inset_retiming(self):
        self.analyze(self.take)
        self.analyze(self.other)
        server = Server(io.StringIO())
        server._session = SimpleNamespace(project=str(self.project))
        server._last = SimpleNamespace(segments=self.segments, assets=self.assets, ctx=SimpleNamespace(sections=[]),
                                       span_by_id={}, overlays=self.overlays, media={},
                                       st=SimpleNamespace(spans=[], tokens=[], spoken_by_asset={}))
        result = server.m_export({'out_xml': str(self.project / 'server.xml')})
        text = '\n'.join(result['warnings'])
        self.assertIn('Later V1 timing edits in Premiere do not update the independent inset', text)
        self.assertIn('Finish V1 timing in the app, then export XML again', text)
        self.assertNotIn('inset-assets', text)
        self.assertNotIn('Track Matte Key', text)
        server._last.overlays = []
        no_inset = server.m_export({'out_xml': str(self.project / 'plain.xml')})
        self.assertNotIn('Later V1 timing edits', '\n'.join(no_inset['warnings']))

    def test_otio_warning_names_omitted_inset(self):
        self.analyze(self.take)
        self.analyze(self.other)
        server = Server(io.StringIO())
        server._session = SimpleNamespace(project=str(self.project))
        server._last = SimpleNamespace(segments=self.segments, assets=self.assets, ctx=SimpleNamespace(sections=[]),
                                       span_by_id={}, overlays=self.overlays, media={},
                                       st=SimpleNamespace(spans=[], tokens=[], spoken_by_asset={}))
        result = server.m_export({'out_otio': str(self.project / 'server.otio')})
        self.assertIn('OTIO export omits the inset picture.', result['warnings'])

    def test_card_size_matches_reference(self):
        self.assertEqual(card_size(1920, 1080), (260, 346))

    def test_checkbox_persists_and_suppresses_insets_without_deleting_framing(self):
        self.analyze()
        server = Server(io.StringIO())
        server._session = SimpleNamespace(project=str(self.project))
        server._last = SimpleNamespace(segments=self.segments, assets=self.assets, ctx=SimpleNamespace(sections=[]),
                                       span_by_id={}, overlays=self.overlays,
                                       st=SimpleNamespace(spans=[], tokens=[], spoken_by_asset={}))
        server._effective_sections = lambda: []
        server.m_broll_settings_save({'notes': '', 'selected_section_ids': [], 'include_talking_head': False})
        self.assertFalse(load_settings(self.project)['include_talking_head'])
        self.assertNotIn('insets', server.m_timeline_get({}))
        self.assertNotIn('inset_warnings', server.m_timeline_get({}))
        server.m_broll_settings_save({'notes': 'Updated', 'selected_section_ids': []})
        self.assertFalse(load_settings(self.project)['include_talking_head'])
        server.m_broll_settings_save({'notes': '', 'selected_section_ids': [], 'include_talking_head': True})
        self.assertEqual(len(server.m_timeline_get({})['insets']), 1)
        self.assertIn(self.take.sha256, load_framings(str(self.project)))
        with self.assertRaises(ValueError):
            save_settings(self.project, {'notes': '', 'selected_section_ids': [], 'include_talking_head': 'false'})

    def test_hide_head_on_zooms_is_off_for_an_older_project_and_persists_once_saved(self):
        server = Server(io.StringIO())
        server._session = SimpleNamespace(project=str(self.project))
        server._effective_sections = lambda: []
        older = {'notes': 'Old', 'selected_section_ids': [], 'include_talking_head': True}
        path = self.project / 'broll.json'
        path.write_text(json.dumps(older))
        self.assertEqual(server.m_broll_settings_get({}), older)
        self.assertEqual(server.m_broll_settings_save(older), older)
        server.m_broll_settings_save({**older, 'hide_head_on_zooms': True})
        server.m_broll_settings_save({'notes': 'Updated', 'selected_section_ids': []})
        self.assertIs(json.loads(path.read_text())['hide_head_on_zooms'], True)
        for bad in ('true', 1, None):
            with self.subTest(bad=bad), self.assertRaises(RpcError):
                server.m_broll_settings_save({**older, 'hide_head_on_zooms': bad})
        self.assertIs(load_settings(self.project)['hide_head_on_zooms'], True)

    def test_source_replaced_in_place_is_omitted_and_cannot_overwrite_saved_framing(self):
        self.analyze()
        before = (self.project / 'insets.json').read_bytes()
        Path(self.take.path).write_bytes(b'replaced footage')
        sources = inset_sources(str(self.project), self.segments, self.assets, 30)
        take = next(s for s in sources['sources'] if s['asset_id'] == 'take')
        self.assertEqual(take['status'], 'unprepared')
        self.assertIn('Source has changed', take['error'])
        appearances, _, warnings = inset_appearances(str(self.project), self.segments, self.overlays, self.assets, 30)
        self.assertEqual(appearances, [])
        self.assertTrue(any('take.mp4' in warning and 'Source has changed' in warning for warning in warnings))
        with self.assertRaises(InsetError):
            self.analyze()
        self.assertEqual((self.project / 'insets.json').read_bytes(), before)

    def test_empty_analysis_is_retryable_and_preserves_existing_crop(self):
        self.analyze()
        before = (self.project / 'insets.json').read_bytes()
        with self.assertRaises(InsetError):
            analyze_source(str(self.project), self.take, [], 1920, 1080)
        self.assertEqual((self.project / 'insets.json').read_bytes(), before)

    def test_mixed_ready_no_face_and_unprepared_sources_have_named_omissions(self):
        third = replace(self.take, id='third', filename='third.mp4', sha256='c' * 64)
        third_path = self.project / 'third.mp4'
        third_path.write_bytes(b'third')
        third = replace(third, path=str(third_path), sha256=hashlib.sha256(b'third').hexdigest(),
                        mtime=third_path.stat().st_mtime, size=third_path.stat().st_size)
        self.analyze()
        analyze_source(str(self.project), self.other, [{'time': 1, 'faces': []}], 1920, 1080)
        segments = self.segments + [replace(self.segments[0], asset_id='third')]
        overlays = self.place(start_frame=0, duration_frames=600)
        appearances, _, warnings = inset_appearances(str(self.project), segments, overlays,
                                                     {**self.assets, 'third': third}, 30)
        self.assertEqual([(a.start_frame, a.end_frame) for a in appearances], [(0, 150)])
        self.assertTrue(any('other.mp4' in w and 'no face' in w for w in warnings))
        self.assertTrue(any('third.mp4' in w and 'not prepared' in w for w in warnings))

    def test_samples_cover_the_whole_edited_source(self):
        sources = inset_sources(str(self.project), self.segments, self.assets, 30)
        times = next(s for s in sources['sources'] if s['asset_id'] == 'take')['sample_times']
        self.assertGreaterEqual(len(times), 3)
        self.assertGreater(times[-1] - times[0], 2)

    def test_inset_export_preserves_main_video_audio_links_markers_and_speed(self):
        self.analyze(self.take)
        self.analyze(self.other)
        silent = replace(self.other, has_audio=False)
        assets = {**self.assets, 'other': silent}
        segments = [self.segments[1], replace(self.segments[0], markers=['uncertain'])]
        overlays = self.place(start_frame=100, duration_frames=150, speed=2)
        appearances, crops, _ = inset_appearances(str(self.project), segments, overlays, assets, 30)
        plain, inset = self.project / 'plain.xml', self.project / 'with.xml'
        write_xmeml(segments, assets, {}, str(plain), overlays=overlays)
        write_xmeml(segments, assets, {}, str(inset), overlays=overlays, insets=appearances, inset_crops=crops)
        original = ET.parse(plain).find('sequence')
        main = ET.parse(inset).find("./project/children/sequence[@id='sequence-main']")
        for sequence in (original, main):
            for node in sequence.iter():
                if node.text is not None and not node.text.strip():
                    node.text = None
                node.tail = None
            for file in sequence.findall('.//file'):
                for child in list(file):
                    file.remove(child)
        for tag in ('media/audio', 'marker'):
            self.assertEqual(ET.tostring(original.find(tag)), ET.tostring(main.find(tag)))
        for before, after in zip(original.findall('./media/video/track'), main.findall('./media/video/track')):
            self.assertEqual(ET.tostring(before), ET.tostring(after))
        for sequence in ET.parse(inset).findall('./project/children/sequence')[:-1]:
            self.assertIsNone(sequence.find('./media/audio'))

    def test_xml_framing_uses_each_recording_display_size(self):
        portrait = replace(self.other, width=720, height=1280, rotation=0)
        assets = {**self.assets, 'other': portrait}
        analyze_source(str(self.project), portrait, [self.face(x=.25)], 720, 1280)
        self.analyze()
        overlays = self.place(start_frame=0, duration_frames=300)
        appearances, crops, _ = inset_appearances(str(self.project), self.segments, overlays, assets, 30)
        out = self.project / 'mixed.xml'
        write_xmeml(self.segments, assets, {}, str(out), overlays=overlays, insets=appearances, inset_crops=crops)
        root = ET.parse(out)
        speaker_clips = root.findall("./project/children/sequence[@id='sequence-edit']/media/video/track/clipitem")
        self.assertEqual(len(speaker_clips), 2)
        self.assertEqual([c.findtext('in') for c in speaker_clips], ['0', '0'])
        self.assertEqual([c.findtext('start') for c in speaker_clips], ['0', '150'])
        self.assertTrue(all(c.find("filter/effect[effectid='basic']") is not None for c in speaker_clips))
        crop = crops['other']
        motion = speaker_clips[1].find("filter/effect[effectid='basic']")
        scale = float(motion.findtext("parameter[parameterid='scale']/value")) / 100
        center = motion.find("parameter[parameterid='center']/value")
        card_w, card_h = card_size(1920, 1080)
        self.assertAlmostEqual(scale * crop['width'] * 720, card_w, delta=1)
        self.assertAlmostEqual(scale * crop['height'] * 1280, card_h, delta=1)
        self.assertAlmostEqual(float(center.findtext('horiz')) * 720
                               + (crop['x'] + crop['width'] / 2 - .5) * 720 * scale, 0, places=6)
        definitions = root.findall('.//file[name]')
        self.assertEqual(len(definitions), len({f.get('id') for f in definitions}))

    def test_cli_align_exports_saved_insets_and_warns_about_finishing_and_otio(self):
        self.analyze()
        st = SimpleNamespace(spans=[], attempts=[], spoken_by_asset={}, assets=list(self.assets.values()))
        out = self.project / 'cli.xml'
        with patch.object(pipeline, 'build_segments', return_value=(st, self.segments, {}, {}, {})), \
             patch.object(pipeline, 'apply_project_edits', return_value=(self.segments, [], self.assets, self.overlays)), \
             patch.object(pipeline, 'write_diagnostics'):
            result = pipeline.align(None, [], str(out), str(self.project / 'cli.otio'),
                                    str(self.project / 'diagnostics'), str(self.project), log=lambda _: None)
        root = ET.parse(out)
        inset = root.find("./project/children/sequence[@id='sequence-main']/media/video/track/clipitem/sequence[@id='sequence-inset']")
        self.assertIsNotNone(inset)
        warnings = '\n'.join(result['warnings'])
        self.assertNotIn('inset-assets', warnings)
        self.assertNotIn('Track Matte Key', warnings)
        self.assertIn('OTIO export omits the inset', warnings)
        self.assertIn('Later V1 timing edits', warnings)

    def test_cli_render_warns_about_inset_omission(self):
        self.analyze()
        st = SimpleNamespace(spans=[], assets=list(self.assets.values()))
        rendered = {'rendered_frames': 300, 'expected_frames': 300, 'frame_delta': 0, 'av_sync_seconds': 0}
        with patch.object(pipeline, 'build_segments', return_value=(st, self.segments, {}, {}, {})), \
             patch.object(pipeline, 'apply_project_edits', return_value=(self.segments, [], self.assets, self.overlays)), \
             patch('graycut.render.render', return_value=rendered):
            result = pipeline.render_cut(None, [], str(self.project / 'out.mp4'), str(self.project), log=lambda _: None)
        self.assertIn('MP4 export omits the inset picture.', result['warnings'])


if __name__ == '__main__':
    unittest.main()
