import tempfile
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote, urlparse

from test_broll_effects import highlight, zoom
from test_tall_layout import assets, decode, framing, layout_with_panels

from graycut.export_tracks import write_tracks
from graycut.models import EditSegment
from graycut.tall import backdrop_path, tall_facts

T1, CARD, INNER = (177.7778, 0.415799, 0), (100, 0.888889, -0.811111), (41.6667, 0.104167, 0)
P1, M1, P3 = (177.7778, -0.028646, 0), (213.3333, -0.013021, -0.009259), (100, 0, 0)


def motion(item):
    effect = next(f.find('effect') for f in item.findall('filter') if f.findtext('effect/effectid') == 'basic')
    scale = next(p for p in effect.findall('parameter') if p.findtext('parameterid') == 'scale')
    center = next(p for p in effect.findall('parameter') if p.findtext('parameterid') == 'center')
    values = (float(scale.findtext('value')), float(center.findtext('value/horiz')), float(center.findtext('value/vert')))
    return values, effect.findall('.//keyframe')


def lanes(root, kind):
    return root.findall(f'./sequence/media/{kind}/track')


def lane(root, name, index=0):
    return [t for t in lanes(root, 'video') if t.findtext('name') == name][index]


def assert_links_resolve(test, root):
    where = {c.get('id'): (kind, t, n) for kind in ('video', 'audio')
             for t, track in enumerate(lanes(root, kind), 1) for n, c in enumerate(track.findall('clipitem'), 1)}
    links = root.findall('./sequence/media/*/track/clipitem/link')
    test.assertTrue(links)
    for link in links:
        test.assertEqual(where[link.findtext('linkclipref')],
                         (link.findtext('mediatype'), int(link.findtext('trackindex')), int(link.findtext('clipindex'))))


def items(lane):
    return [(int(c.findtext('start')), int(c.findtext('end'))) for c in lane.findall('clipitem')]


class TallExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        verify = patch('graycut.export_tracks._verify_sources')
        verify.start()
        self.addCleanup(verify.stop)
        self.assets = assets()
        self.segments = [EditSegment('1', 1, 0, 10, 0, 0, 1, seg_id='a'), EditSegment('1', 2, 10, 30, 0, 0, 1, seg_id='b')]
        self.layout = layout_with_panels()
        next(c for c in self.layout['clips'] if c['id'] == 'overlay:muted')['suppressed'] = False
        self.layout['clips'] = [c for c in self.layout['clips'] if 'muted' not in c['id']]

    def write(self, name='tall.xml', layout=None, **kwargs):
        layout = layout or self.layout
        kwargs.setdefault('tall', tall_facts(layout, self.assets, framing()))
        path = self.root / name
        self.cards = write_tracks(layout, self.segments, self.assets, path, size=(1080, 1920), **kwargs)
        return ET.parse(path).getroot()

    def assert_values(self, got, want):
        for a, b in zip(got, want):
            self.assertAlmostEqual(a, b, delta=1e-4)

    def cropped_nest(self, clip, name, width, height, x, y):
        self.assertEqual(clip.findtext('name'), name)
        sequence = clip.find('sequence')
        self.assertIsNotNone(sequence)
        self.assertEqual(sequence.findtext('name'), name)
        format_ = sequence.find('media/video/format/samplecharacteristics')
        self.assertEqual((int(format_.findtext('width')), int(format_.findtext('height'))), (width, height))
        length = int(clip.findtext('end')) - int(clip.findtext('start'))
        self.assertEqual((clip.findtext('in'), clip.findtext('out')), ('0', str(length)))
        values, keys = motion(clip)
        self.assert_values(values, (100, (x + width / 2 - 540) / width, (y + height / 2 - 960) / height))
        self.assertFalse(keys)
        inner = sequence.find('media/video/track/clipitem')
        self.assertEqual(items_of(inner), (0, length))
        self.assertFalse(sequence.findall('media/audio/track/clipitem'))
        return inner

    def test_wide_slice_crops_keyed_and_retimed_screencasts(self):
        screen = next(c for c in self.layout['clips'] if c['id'] == 'overlay:s1')
        audio = next(c for c in self.layout['clips'] if c['id'] == 'audio:overlay:s1')
        for clip in (screen, audio):
            clip.update(source_in_s=2, source_out_s=17, speed=1.5)
        screen['keyframes'] = {'scale': [[2, 100], [5, 150], [17, 125]],
                               'position': [[2, 0, 0], [5, -200, 100], [17, -100, -50]]}
        root = self.write(tall=tall_facts(self.layout, self.assets, framing(), shorts_layout='wide_slice'))
        self.assertEqual(lanes(root, 'video')[0].findtext('name'), 'Backdrop')
        self.assertIn('Face Card', [q.findtext('name') for q in root.iter('sequence')])
        self.assertEqual(len(self.cards), 1)
        screencasts = {items_of(c): c for c in lane(root, 'Screencasts').findall('clipitem')}
        self.assertIsNone(screencasts[(100, 130)].find('sequence'))
        cast = screencasts[(300, 600)]
        inner = self.cropped_nest(cast, 'Screencast', 1080, 1080, 0, 350)
        self.assertEqual((inner.findtext('in'), inner.findtext('out')), ('40', '340'))
        speed = inner.find("filter/effect[effectid='timeremap']/parameter[parameterid='speed']/value")
        self.assertEqual(speed.text, '150')
        values, keys = motion(inner)
        self.assert_values(values, (100, -55 / 1920, 0))
        self.assertEqual([int(k.findtext('when')) for k in keys], [40, 100, 340, 60, 150, 510])
        self.assertAlmostEqual(float(keys[1].findtext('value')), 150)
        self.assert_values((float(keys[4].findtext('value/horiz')), float(keys[4].findtext('value/vert'))),
                           ((-55 * 1.5 - 200) / 1920, 100 / 1080))
        source_audio = next(c for c in lanes(root, 'audio')[-1].findall('clipitem') if items_of(c) == (300, 600))
        self.assertEqual((source_audio.findtext('in'), source_audio.findtext('out'),
                          source_audio.findtext('enabled')), ('40', '340', 'FALSE'))
        pair = {cast.get('id'), source_audio.get('id')}
        for clip in (cast, source_audio):
            self.assertEqual({link.findtext('linkclipref') for link in clip.findall('link')}, pair)
        self.assertEqual([link.findtext('linkclipref') for link in inner.findall('link')], [inner.get('id')])
        assert_links_resolve(self, root)

    def test_talking_head_below_crops_both_panels_and_keeps_the_gaps(self):
        head = next(c for c in self.layout['clips'] if c['id'] == 'segment:b')
        voice = next(c for c in self.layout['clips'] if c['id'] == 'audio:segment:b')
        for clip in (head, voice):
            clip.update(source_out_s=40, speed=1.5)
        head['motion'] = dict(scale=1.25, offset_x=40, offset_y=-10)
        root = self.write(tall=tall_facts(self.layout, self.assets, framing(), shorts_layout='talking_head_below'))
        self.assertEqual(self.cards, [])
        self.assertFalse((self.root / 'tall card border.png').exists())
        self.assertNotIn('Face Card', [q.findtext('name') for q in root.iter('sequence')])
        cast = next(c for c in lane(root, 'Screencasts').findall('clipitem') if items_of(c) == (300, 600))
        screen = self.cropped_nest(cast, 'Screencast', 1080, 1280, 0, 0)
        self.assert_values(motion(screen)[0], (1280 / 1080 * 100, 0, 0))
        face = lane(root, 'Talking head')
        self.assertEqual(items(face), [(0, 300), (300, 700), (700, 900)])
        first, nested, last = face.findall('clipitem')
        inner = self.cropped_nest(nested, 'Face', 1080, 640, 0, 1280)
        self.assert_values(motion(inner)[0], (640 / 1080 * 125, ((1920 * 640 / 1080 - 1080) / 2 * 1.25 + 40) / 1920, -10 / 1080))
        self.assertEqual((inner.findtext('in'), inner.findtext('out'), last.findtext('in'), last.findtext('out')),
                         ('200', '600', '600', '800'))
        self.assert_values(motion(first)[0], T1)
        self.assertAlmostEqual(motion(last)[0][0], T1[0] * 1.25, delta=1e-3)
        self.assertIsNone(last.find('sequence'))
        backing = lane(root, 'Face backing')
        self.assertLess(lanes(root, 'video').index(backing), lanes(root, 'video').index(face))
        self.assertEqual(items(backing), [(300, 700)])
        still = Path(unquote(urlparse(backing.findtext('clipitem/file/pathurl')).path))
        width, height, pixel = decode(still.read_bytes())
        self.assertEqual((width, height, pixel(0, 1279), pixel(0, 1280)), (1080, 1920, (0, 0, 0, 0), (0, 0, 0, 255)))
        narration = lanes(root, 'audio')[0]
        self.assertEqual(items(narration), [(0, 300), (300, 900)])
        self.assertIsNone(narration.findall('clipitem')[1].find('link'))
        assert_links_resolve(self, root)

    def test_cropped_screencast_can_be_nested_without_audio_tracks(self):
        self.layout['tracks'] = [t for t in self.layout['tracks'] if t['kind'] == 'video']
        self.layout['clips'] = [c for c in self.layout['clips'] if c['kind'] == 'video' and c['asset_id'] == 'screen']
        root = self.write(tall=tall_facts(self.layout, self.assets, framing(), shorts_layout='wide_slice'))
        cast = next(c for c in lane(root, 'Screencasts').findall('clipitem') if items_of(c) == (300, 600))
        self.cropped_nest(cast, 'Screencast', 1080, 1080, 0, 350)
        self.assertEqual(lanes(root, 'audio'), [])

    def test_headless_omits_the_speaker_on_every_track_but_keeps_audio(self):
        head = next(c for c in self.layout['clips'] if c['id'] == 'segment:b')
        self.layout['clips'].append(dict(head, id='segment:copy', track_id='v3', origin_kind='placed', link_id=None,
                                         provenance={'kind': 'segment', 'origin_id': 'b', 'span_id': 2},
                                         start_frame=700, duration_frames=60, source_out_s=12))
        next(t for t in self.layout['tracks'] if t['id'] == 'a1')['gain_db'] = -6
        plain = self.write('plain.xml')
        root = self.write(tall=tall_facts(self.layout, self.assets, framing(), shorts_layout='headless'))
        self.assertNotIn('Talking head', [t.findtext('name') for t in lanes(root, 'video')])
        self.assertIsNone(root.find('.//clipitem/file[@id="file-source-1"]'))
        self.assertEqual([q.findtext('name') for q in root.iter('sequence')], ['tall'])
        self.assertEqual(lanes(root, 'video')[0].findtext('name'), 'Backdrop')
        self.assertFalse((self.root / 'tall card border.png').exists())
        self.assertEqual([items(t) for t in lanes(root, 'audio')], [items(t) for t in lanes(plain, 'audio')])
        self.assertFalse(lanes(root, 'audio')[0].findall('clipitem/link'))
        assert_links_resolve(self, root)
        for before, after in zip(lanes(plain, 'audio'), lanes(root, 'audio')):
            for clip in (*before.findall('clipitem'), *after.findall('clipitem')):
                for link in clip.findall('link'):
                    clip.remove(link)
            ET.indent(before)
            ET.indent(after)
            self.assertEqual(ET.tostring(after), ET.tostring(before))

    def test_tall_xml_cuts_picture_not_sound(self):
        root = self.write()
        head = lane(root, 'Talking head')
        self.assertEqual(items(head), [(0, 300), (300, 700), (700, 900)])
        clips = head.findall('clipitem')
        self.assertEqual(clips[1].findtext('sequence/media/video/track/clipitem/out'), clips[2].findtext('in'))
        wide = self.write('wide.xml', tall=None)
        self.assertEqual(items(lanes(root, 'audio')[0]), items(lanes(wide, 'audio')[0]))
        self.assertEqual(items(lanes(root, 'audio')[0]), [(0, 300), (300, 900)])
        self.assertIsNotNone(clips[0].find('link'))
        self.assertIsNone(clips[1].find('link'))
        self.assertIsNone(clips[2].find('link'))
        self.assertIsNone(lanes(root, 'audio')[0].findall('clipitem')[1].find('link'))
        for clip, want in zip(clips, (T1, CARD, T1)):
            values, keys = motion(clip)
            self.assert_values(values, want)
            self.assertEqual(keys, [])
        self.assert_values(motion(clips[1].find('sequence/media/video/track/clipitem'))[0], INNER)

    def test_tall_xml_puts_the_face_above_the_screencasts(self):
        root = self.write()
        self.assertEqual([t.findtext('name') for t in lanes(root, 'video')],
                         ['Backdrop', 'Screencasts', 'Graphics', 'Off', 'Talking head'])
        assert_links_resolve(self, root)
        self.assertTrue(any(link.findtext('trackindex') == '5' for link in root.findall('.//clipitem/link')))

    def test_tall_xml_backdrop_card_and_camera(self):
        screen = next(c for c in self.layout['clips'] if c['id'] == 'overlay:s1')
        screen['keyframes'] = {'scale': [[0, 100], [5, 150]], 'position': [[0, 0, 0], [5, -200, 100]]}
        root = self.write()
        backdrop = lanes(root, 'video')[0]
        self.assertEqual(backdrop.findtext('name'), 'Backdrop')
        self.assertEqual(items(backdrop), [(0, int(root.findtext('./sequence/duration')))])
        item = backdrop.find('clipitem')
        still = Path(unquote(urlparse(item.findtext('file/pathurl')).path))
        self.assertEqual(still, (self.root / 'tall backdrop.png').resolve())
        self.assertEqual(still.read_bytes(), backdrop_path().read_bytes())
        self.assertEqual([item.findtext(f'file/media/video/samplecharacteristics/{k}') for k in ('width', 'height')],
                         ['3840', '2160'])
        self.assert_values(motion(item)[0], (88.8889, 0, 0))

        card = next(c for c in lane(root, 'Talking head').findall('clipitem') if c.get('id').startswith('nest-video'))
        inner = card.find('sequence')
        self.assertEqual((card.findtext('name'), inner.findtext('name')), ('Face Card', 'Face Card'))
        self.assertEqual(items_of(card), (300, 700))
        self.assertEqual([inner.findtext(f'media/video/format/samplecharacteristics/{k}') for k in ('width', 'height')],
                         ['360', '450'])
        values, keys = motion(card)
        self.assert_values(values, CARD)
        self.assert_values((540 + values[1] * 360 - 180, 960 + values[2] * 450 - 225), (680, 370))
        face, frame = inner.findall('media/video/track')
        self.assertEqual(face.find('clipitem/file').get('id'), 'file-source-1')
        self.assertEqual((frame.findtext('name'), items(frame)), ('Card border', [(0, 400)]))
        border = frame.find('clipitem')
        self.assertEqual(border.findtext('alphatype'), 'straight')
        picture = Path(unquote(urlparse(border.findtext('file/pathurl')).path))
        self.assertEqual(picture, (self.root / 'tall card border.png').resolve())
        width, height, pixel = decode(picture.read_bytes())
        self.assertEqual((width, height, pixel(180, 2)[3], pixel(180, 225)[3]), (360, 450, 115, 0))

        cast = next(c for c in lane(root, 'Screencasts').findall('clipitem') if items_of(c) == (300, 600))
        values, keys = motion(cast)
        self.assert_values(values, P1)
        self.assertTrue(keys)
        params = {p.findtext('parameterid'): p for p in cast.findall('filter/effect/parameter')}
        scales = [float(k.findtext('value')) for k in params['scale'].findall('keyframe')]
        self.assertAlmostEqual(max(scales), 177.7778 * 1.5, delta=1e-2)
        centres = [(float(k.findtext('value/horiz')), float(k.findtext('value/vert'))) for k in params['center'].findall('keyframe')]
        self.assertAlmostEqual(centres[-1][0], (485 - 200 - 540) / 1920, delta=1e-4)
        self.assertAlmostEqual(centres[-1][1], (1010 + 1.5 * (960 - 1010) + 100 - 960) / 1080, delta=1e-4)
        assert_links_resolve(self, root)

    def test_tall_xml_names_every_card_nest(self):
        tall = tall_facts(self.layout, self.assets, framing())
        tall['stacked'] = [[300, 400], [500, 700]]
        root = self.write(tall=tall)
        cards = [c for c in lane(root, 'Talking head').findall('clipitem') if c.get('id').startswith('nest-video')]
        self.assertEqual([(c.findtext('name'), items_of(c)) for c in cards], [('Face Card', (300, 400)), ('Face Card 2', (500, 700))])
        self.assertEqual(len(root.findall('.//clipitem/file[@id="file-tall card border"]')), 2)
        assert_links_resolve(self, root)

    def test_tall_xml_without_screencasts_has_a_backdrop_and_no_card(self):
        tall = {**tall_facts(self.layout, self.assets, framing()), 'stacked': [], 'panel_clips': []}
        root = self.write(tall=tall)
        self.assertEqual(lanes(root, 'video')[0].findtext('name'), 'Backdrop')
        self.assertNotIn('nest-video', ET.tostring(root, encoding='unicode'))
        self.assertFalse((self.root / 'tall card border.png').exists())
        self.assertEqual(self.cards, [])

    def test_tall_xml_leaves_a_hidden_face_part_out_of_the_card(self):
        next(c for c in self.layout['clips'] if c['id'] == 'segment:b')['visible'] = False
        self.assertNotIn('nest-video', ET.tostring(self.write(), encoding='unicode'))
        self.assertEqual(self.cards, [])

    def test_tall_xml_defines_the_card_border_before_any_reference(self):
        self.layout['clips'] = [c for c in self.layout['clips'] if c['id'] != 'overlay:g']
        head = next(c for c in self.layout['clips'] if c['id'] == 'segment:b')
        head['track_id'] = 'v3'
        self.layout['clips'].append(dict(head, id='segment:copy', track_id='v1', origin_kind='placed', link_id=None,
                                         start_frame=500, duration_frames=100, source_out_s=head['source_in_s'] + 100 / 30,
                                         provenance={'kind': 'segment', 'origin_id': 'b', 'span_id': 2}))
        files = self.write().findall(".//file[@id='file-tall card border']")
        self.assertEqual([f.find('pathurl') is not None for f in files], [True, False, False])

    def test_tall_xml_refuses_a_missing_backdrop(self):
        tall = {**tall_facts(self.layout, self.assets, framing()), 'backdrop': str(self.root / 'missing.png')}
        with self.assertRaisesRegex(ValueError, 'backdrop picture is missing'):
            self.write(tall=tall)
        self.assertFalse((self.root / 'tall.xml').exists())

    def test_tall_xml_panel_values(self):
        screens = {items_of(c): c for c in lane(self.write('plain.xml'), 'Screencasts').findall('clipitem')}
        self.assert_values(motion(screens[(300, 600)])[0], P1)
        screen = next(c for c in self.layout['clips'] if c['id'] == 'overlay:s1')
        screen['motion'] = dict(scale=1.2, offset_x=30, offset_y=0)
        screen['effects'] = [zoom('z', 1, 3), highlight('h', 5, 7)]
        self.assets['portrait'] = replace(self.assets['screen'], id='portrait', width=1080, height=1920)
        next(c for c in self.layout['clips'] if c['id'] == 'overlay:s2')['asset_id'] = 'portrait'
        root = self.write(effect_media=[], inset_crops={'1': {'x': .1, 'y': .1, 'width': .3, 'height': .4}},
                          nests=[range(0, 2)])
        self.assertEqual((root.findtext('./sequence/media/video/format/samplecharacteristics/width'),
                          root.findtext('./sequence/media/video/format/samplecharacteristics/height')), ('1080', '1920'))
        screens = {items_of(c): c for c in lane(root, 'Screencasts').findall('clipitem')}
        values, keys = motion(screens[(300, 600)])
        self.assert_values(values, M1)
        self.assertEqual(keys, [])
        self.assert_values(motion(screens[(650, 700)])[0], P3)
        self.assertEqual([q.findtext('name') for q in root.findall('.//sequence')], ['tall', 'Face Card'])
        self.assertNotIn('Highlight', ET.tostring(root, encoding='unicode'))
        self.assertEqual(len(lanes(root, 'video')), 5)

    def test_tall_xml_scale_range_covers_the_largest_screencast_zoom(self):
        screen = next(c for c in self.layout['clips'] if c['id'] == 'overlay:s1')
        for width, height, limit, expected_peak, error in (
            (1920, 1080, 1777, 1777 * 1920 / 1080, 'fitted scale within 1,000%'),
            (7680, 848, 4416, 4416 * 1920 / 848, 'scale exceeds Premiere Pro’s 10,000% limit'),
        ):
            self.assets['screen'] = replace(self.assets['screen'], width=width, height=height)
            for keyed in (False, True):
                with self.subTest(width=width, height=height, keyed=keyed):
                    def zoom_to(percent):
                        if keyed:
                            screen['keyframes'] = {'scale': [[0, 100], [5, percent], [10, 100]]}
                        else:
                            screen['motion'] = dict(scale=percent / 100, offset_x=0, offset_y=0)

                    screen.pop('motion', None)
                    screen.pop('keyframes', None)
                    zoom_to(limit)
                    clips = lane(self.write(), 'Screencasts').findall('clipitem')
                    clip = next(c for c in clips if items_of(c) == (300, 600))
                    scale = next(p for p in clip.findall('filter/effect/parameter') if p.findtext('parameterid') == 'scale')
                    values = [float(v.text) for v in scale.findall('value') + scale.findall('keyframe/value')]
                    self.assertAlmostEqual(max(values), expected_peak)
                    self.assertEqual(scale.findtext('valuemax'), '10000')
                    zoom_to(limit + 1)
                    with self.assertRaisesRegex(ValueError, error):
                        self.write()

    def test_tall_face_part_with_motion_keeps_its_keys_inside_the_card(self):
        head = next(c for c in self.layout['clips'] if c['id'] == 'segment:b')
        head.update(origin_kind='placed', provenance={'kind': 'segment', 'origin_id': 'b', 'span_id': 2},
                    keyframes={'scale': [[10, 100], [30, 200]]})
        root = self.write()
        face = lane(root, 'Talking head')
        self.assertEqual(items(face), [(0, 300), (300, 700), (700, 900)])
        nest = face.findall('clipitem')[1]
        self.assertEqual(nest.get('id'), 'nest-video-1')
        inner = nest.find('sequence')
        self.assertEqual([items(t) for t in inner.findall('media/video/track')], [[(0, 400)], [(0, 400)]])
        values, keys = motion(nest)
        self.assert_values(values, CARD)
        self.assertEqual(keys, [])
        values, keys = motion(inner.find('media/video/track/clipitem'))
        scale_keys = [float(k.findtext('value')) for k in keys if k.find('value/horiz') is None]
        self.assert_values(values, INNER)
        self.assertAlmostEqual(scale_keys[0], 41.6667, delta=1e-3)
        self.assertAlmostEqual(scale_keys[-1], 41.6667 * (1 + 400 / 30 / 20), delta=1e-2)
        outside = face.findall('clipitem')[2]
        self.assertNotIn('nest', outside.get('id'))
        self.assertAlmostEqual(motion(outside)[0][0], 177.7778 * (1 + 400 / 30 / 20), delta=1e-2)
        assert_links_resolve(self, root)

    def test_only_face_parts_under_a_screencast_are_nested(self):
        head = next(c for c in self.layout['clips'] if c['id'] == 'segment:b')
        copy = dict(head, id='segment:copy', track_id='v3', origin_kind='placed', link_id=None,
                    provenance={'kind': 'segment', 'origin_id': 'b', 'span_id': 2}, motion=dict(scale=1, offset_x=0, offset_y=-50))
        self.layout['clips'].append(dict(copy, start_frame=300, duration_frames=100, source_out_s=head['source_in_s'] + 100 / 30))
        nested = [c for c in lane(self.write('inside.xml'), 'Graphics', -1).findall('clipitem') if items_of(c) == (300, 400)]
        self.assertEqual([(c.get('id')[:10], c.findtext('name')) for c in nested], [('nest-video', 'Face Card 2')])
        self.layout['clips'][-1] = dict(copy, start_frame=0, duration_frames=290, source_out_s=head['source_in_s'] + 290 / 30)
        root = self.write('outside.xml')
        copies = [c for c in lane(root, 'Graphics', -1).findall('clipitem') if items_of(c) == (0, 290)]
        self.assertEqual([(c.get('id').startswith('nest'), c.findtext('enabled')) for c in copies], [(False, 'TRUE')])
        values = motion(copies[0])[0]
        self.assert_values(values, (T1[0], T1[1], -50 / 1080))

    def test_tall_xml_keeps_panel_clips_on_a_face_track_below_the_faces(self):
        head = next(c for c in self.layout['clips'] if c['id'] == 'segment:b')
        self.layout['clips'].append(dict(head, id='segment:copy', track_id='v2', origin_kind='placed', link_id=None,
                                         start_frame=950, duration_frames=20, source_out_s=head['source_in_s'] + 20 / 30,
                                         provenance={'kind': 'segment', 'origin_id': 'b', 'span_id': 2}))
        next(c for c in self.layout['clips'] if c['id'] == 'overlay:s1')['motion'] = dict(scale=1.5, offset_x=0, offset_y=0)
        root = self.write()
        names = [t.findtext('name') for t in lanes(root, 'video')]
        self.assertEqual(names, ['Backdrop', 'Screencasts', 'Graphics', 'Off', 'Talking head', 'Screencasts'])
        self.assertEqual([items(t) for t in lanes(root, 'video')][-1], [(950, 970)])
        self.assertIn((300, 600), items(lanes(root, 'video')[1]))
        assert_links_resolve(self, root)

    def test_tall_xml_without_faces_keeps_the_backdrop_lowest(self):
        screen = next(c for c in self.layout['clips'] if c['id'] == 'overlay:s1')
        self.layout['clips'] = [c for c in self.layout['clips'] if c['track_id'] != 'v1' or c['kind'] != 'video']
        self.layout['clips'].append(dict(screen, id='overlay:low', track_id='v1', start_frame=0, duration_frames=30, source_out_s=1))
        screen['motion'] = dict(scale=1.5, offset_x=0, offset_y=0)
        root = self.write()
        names = [t.findtext('name') for t in lanes(root, 'video')]
        self.assertEqual(names, ['Backdrop', 'Talking head', 'Screencasts', 'Graphics', 'Off', 'Talking head'])
        self.assertEqual(items(lanes(root, 'video')[1]), [(0, 30)])
        self.assertEqual(items(lanes(root, 'video')[-1]), [])

    def test_nested_face_part_links_to_itself_like_its_sound(self):
        head = next(c for c in self.layout['clips'] if c['id'] == 'segment:b')
        head.update(duration_frames=300, source_out_s=head['source_in_s'] + 10, motion=dict(scale=1, offset_x=0, offset_y=-50))
        root = self.write()
        refs = {c.get('id'): [link.findtext('linkclipref') for link in c.findall('link')]
                for c in root.findall('./sequence/media/*/track/clipitem') if c.find('link') is not None}
        self.assertIn('nest-video-1', refs)
        for identity, group in refs.items():
            self.assertIn(identity, group)
            for other in group:
                self.assertEqual(sorted(refs[other]), sorted(group))
        assert_links_resolve(self, root)

    def test_tall_part_keeps_the_whole_clip_fade(self):
        head = next(c for c in self.layout['clips'] if c['id'] == 'segment:b')
        head['video_fade_out_frames'] = 300
        nest, outside = lane(self.write(), 'Talking head').findall('clipitem')[1:]
        self.assertEqual(nest.findall("sequence/media/video/track/clipitem/filter/effect[effectid='opacity']"), [])
        for clip, frames, want in ((nest, (300, 600, 700), (100, 100, 200 / 3)), (outside, (700, 900), (200 / 3, 0))):
            source = int(clip.findtext('in')) - int(clip.findtext('start'))
            keys = {int(k.findtext('when')) - source: float(k.findtext('value')) for k in opacity(clip)}
            for frame, level in zip(frames, want):
                self.assertAlmostEqual(keys[frame], level, delta=1e-6)

    def test_tall_xml_disables_other_video_off_the_panels(self):
        self.layout['clips'].append(dict(next(c for c in self.layout['clips'] if c['id'] == 'overlay:s1'),
                                         id='overlay:on-head', track_id='v1', start_frame=900, duration_frames=30, source_out_s=1))
        clip = next(c for c in lane(self.write(), 'Talking head').findall('clipitem') if items_of(c) == (900, 930))
        self.assertEqual(clip.findtext('enabled'), 'FALSE')

    def test_tall_xml_shows_a_talking_head_on_any_track(self):
        self.layout['clips'] = [c for c in self.layout['clips'] if c['id'] != 'overlay:g']
        kept = lane(self.write('kept.xml'), 'Talking head').findall('clipitem')[1:]
        next(c for c in self.layout['clips'] if c['id'] == 'segment:b')['track_id'] = 'v3'
        root = self.write()
        moved = lane(root, 'Graphics').findall('clipitem')
        self.assertEqual([items_of(c) for c in moved], [items_of(c) for c in kept])
        for a, b in zip(moved, kept):
            self.assertEqual(a.findtext('enabled'), 'TRUE')
            self.assert_values(motion(a)[0], motion(b)[0])

    def test_tall_xml_shows_an_overlapping_talking_head_above(self):
        head = next(c for c in self.layout['clips'] if c['id'] == 'segment:b')
        self.layout['clips'].append(dict(head, id='segment:copy', track_id='v3', origin_kind='placed', link_id=None,
                                         start_frame=0, duration_frames=290, source_out_s=head['source_in_s'] + 290 / 30,
                                         provenance={'kind': 'segment', 'origin_id': 'b', 'span_id': 2},
                                         motion=dict(scale=0.5, offset_x=0, offset_y=-600)))
        copies = [c for c in lane(self.write(), 'Graphics', -1).findall('clipitem') if items_of(c) == (0, 290)]
        self.assertEqual([c.findtext('enabled') for c in copies], ['TRUE'])

    def test_tall_stills_refuse_a_source_path(self):
        (self.root / 'tall backdrop.png').symlink_to('/screen.mov')
        with self.assertRaises(ValueError):
            self.write()
        self.assertFalse((self.root / 'tall.xml').exists())
        (self.root / 'other card border.png').symlink_to(self.root / 'missing.png')
        with self.assertRaisesRegex(ValueError, 'is a link'):
            self.write('other.xml')
        self.assertFalse((self.root / 'other.xml').exists())

    def test_wide_xml_is_unchanged(self):
        layout = layout_with_panels()
        layout['clips'] = [c for c in layout['clips'] if 'muted' not in c['id']]
        plain, keyed = self.root / 'plain.xml', self.root / 'keyed.xml'
        write_tracks(layout, self.segments, self.assets, plain)
        write_tracks(layout, self.segments, self.assets, keyed, tall=None)
        self.assertEqual(plain.read_text().replace('plain', 'keyed'), keyed.read_text())
        self.assertFalse(list(self.root.glob('*backdrop*')) + list(self.root.glob('*card border*')))


def opacity(clip):
    effect = next(f.find('effect') for f in clip.findall('filter') if f.findtext('effect/effectid') == 'opacity')
    return effect.findall('.//keyframe')


def items_of(clip):
    return int(clip.findtext('start')), int(clip.findtext('end'))


if __name__ == '__main__':
    unittest.main()
