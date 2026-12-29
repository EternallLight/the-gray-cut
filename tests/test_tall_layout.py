import copy
import struct
import unittest
import zlib

from graycut import tall
from graycut.broll_inset import CropRect, InsetFraming
from graycut.broll_timeline import OverlayClip
from graycut.models import Asset, EditSegment
from graycut.tall import (ATTENTION, CARD_ZONE, backdrop_path, card_border_png, card_centre, card_placement, card_rect,
                          face_placement, face_tracks, parts, premiere_values, scaled_point, scaled_rect,
                          screencast_placement, tall_facts, with_motion)
from graycut.tracks import apply_layout, default_layout

CARD, NEST = (680, 370, 360, 450), (0, 0, 360, 450)
SIZE = (1080, 1920)


def take(width=1920, height=1080):
    return Asset('1', '/takes/1.mov', '1.mov', 60, '30/1', '30/1', 30, width, height, 48000, 2, 'a' * 64)


def assets():
    screen = Asset('screen', '/screen.mov', 'screen.mov', 20, '30/1', '30/1', 30, 1920, 1080, 48000, 2, 'b' * 64,
                   is_external=True)
    return {'1': take(), 'screen': screen}


def layout_with_panels():
    segments = [EditSegment('1', 1, 0, 10, 0, 0, 1, seg_id='a'), EditSegment('1', 2, 10, 30, 0, 0, 1, seg_id='b')]
    overlays = [OverlayClip('s1', 'screen', 0, 10, 300, 300, 1), OverlayClip('s2', 'screen', 0, 50 / 30, 650, 50, 1),
                OverlayClip('g', 'screen', 0, 70 / 30, 590, 70, 1, kind='motion_graphics'),
                OverlayClip('hidden', 'screen', 0, 1, 100, 30, 1, visible=False),
                OverlayClip('muted', 'screen', 0, 1, 150, 30, 1),
                OverlayClip('off', 'screen', 0, 1, 200, 30, 1, track_id='v4')]
    layout = default_layout(segments, overlays, assets())
    layout['tracks'].insert(3, dict(layout['tracks'][2], id='v4', name='Off', visible=False))
    next(c for c in layout['clips'] if c['id'] == 'overlay:muted')['suppressed'] = True
    return layout


def framing(crop=CropRect(0.1, 0.2, 0.3, 0.4), status='ready', size=(1920, 1080)):
    return {'a' * 64: InsetFraming('a' * 64, status, *size, crop)}


class TallLayoutTests(unittest.TestCase):
    def test_shorts_layout_geometry(self):
        expected = {
            'face_card': ((0, 0, 1080, 1920), (485, 1010), CARD, (0, 0, 1080, 1920),
                          (540, 1300), (540, 1300), ((660, 350, 400, 490), (125, 1180, 830, 240))),
            'talking_head_below': ((0, 0, 1080, 1280), (540, 640), (0, 1280, 1080, 640), (0, 0, 1080, 1920),
                                   (540, 1280), (540, 1300), ((125, 1160, 830, 240),)),
            'wide_slice': ((0, 350, 1080, 1080), (485, 890), CARD, (0, 0, 1080, 1920),
                           (540, 1300), (540, 1300), ((660, 350, 400, 490), (125, 1180, 830, 240))),
            'headless': ((0, 0, 1080, 1920), (485, 1010), None, None,
                         (540, 1300), (540, 1300), ((125, 1180, 830, 240),)),
        }
        actual = {name: (layout.screencast_area, layout.screencast_aim, layout.head_stacked_area, layout.head_gap_area,
                         layout.caption_stacked_centre, layout.caption_gap_centre, layout.keep_clear)
                  for name, layout in tall.SHORTS_LAYOUTS.items()}
        self.assertEqual(actual, expected)

    def test_stacked_intervals_and_panel_clips(self):
        layout = layout_with_panels()
        facts = tall_facts(layout, assets(), {})
        self.assertEqual(facts['stacked'], [[300, 700]])
        self.assertEqual(facts['panel_clips'], ['overlay:s1', 'overlay:g', 'overlay:s2'])
        moved = copy.deepcopy(layout)
        for clip in moved['clips']:
            if clip['track_id'] == 'v1' and clip['kind'] == 'video':
                clip['track_id'] = 'v3'
            elif clip['track_id'] == 'v3':
                clip['track_id'] = 'v1'
        moved = apply_layout(moved, dict(id=9, action='move_track', track_id='v2', direction='up'), assets())
        self.assertEqual([t['id'] for t in moved['tracks'] if t['kind'] == 'video'], ['v1', 'v3', 'v2', 'v4'])
        facts = tall_facts(moved, assets(), {})
        self.assertEqual(facts['panel_clips'], ['overlay:s1', 'overlay:s2'])
        self.assertEqual(facts['stacked'], [[300, 600], [650, 700]])

    def test_face_centre_comes_from_the_saved_framing_or_the_frame_centre(self):
        layout = layout_with_panels()
        self.assertEqual(tall_facts(layout, assets(), framing())['faces'],
                         {'1': {'x': 0.25, 'y': 0.4, 'found': True}})
        self.assertEqual(tall_facts(layout, assets(), {})['backdrop'], str(backdrop_path()))
        self.assertTrue(backdrop_path().is_file())
        centre = {'1': {'x': 0.5, 'y': 0.5, 'found': False}}
        for framings in ({}, framing(None, 'no_inset'), framing(size=(1280, 720))):
            self.assertEqual(tall_facts(layout, assets(), framings)['faces'], centre)
        for clip in layout['clips']:
            clip['talking_head'] = True
        self.assertEqual(tall_facts(layout, assets(), framing())['faces']['1']['x'], 0.25)

    def test_layout_rule(self):
        self.assertEqual(card_rect(SIZE), CARD)
        self.assertEqual(card_centre(SIZE), (860, 595))
        self.assertEqual(CARD_ZONE, (660, 350, 400, 490))
        self.assertEqual(scaled_point(ATTENTION, SIZE), (485, 1010))
        self.assertEqual(scaled_point(ATTENTION, (540, 960)), (242.5, 505))
        self.assertEqual(scaled_rect(CARD, (2160, 3840)), (1360, 740, 720, 900))

    def test_placement_table(self):
        wide, uhd, face = (1920, 1080), (3840, 2160), (0.25, 0.4)
        s1 = screencast_placement(wide, SIZE)
        n1 = card_placement(wide, face, NEST)
        rows = [
            (face_placement(wide, (0.25, 0.5), SIZE), wide, SIZE, (1.777778, 1338.333, 960), (177.7778, 0.415799, 0)),
            (face_placement(wide, (0.5, 0.5), SIZE), wide, SIZE, (1.777778, 485, 960), (177.7778, -0.028646, 0)),
            (face_placement(wide, (0.05, 0.9), SIZE), wide, SIZE, (1.777778, 1706.667, 960), (177.7778, 0.607639, 0)),
            (card_placement(wide, face, CARD), wide, SIZE, (0.416667, 1060, 595), (41.6667, 0.270833, -0.337963)),
            (card_placement((1080, 1920), (0.5, 0.1), CARD), (1080, 1920), SIZE, (0.333333, 860, 690), (33.3333, 0.296296, -0.140625)),
            (s1, wide, SIZE, (1.777778, 485, 960), (177.7778, -0.028646, 0)),
            (screencast_placement(uhd, SIZE), uhd, SIZE, (0.888889, 485, 960), (88.8889, -0.014323, 0)),
            (screencast_placement((1080, 1920), SIZE), (1080, 1920), SIZE, (1.0, 540, 960), (100, 0, 0)),
            (with_motion(s1, ATTENTION, dict(scale=1.2, offset_x=30, offset_y=0)), wide, SIZE,
             (2.133333, 515, 950), (213.3333, -0.013021, -0.009259)),
            (n1, wide, (360, 450), (0.416667, 380, 225), (41.6667, 0.104167, 0)),
            (with_motion(n1, (180, 225), dict(scale=1.5, offset_x=0, offset_y=0)), wide, (360, 450),
             (0.625, 480, 225), (62.5, 0.15625, 0)),
        ]
        for placement, display, frame, expected, premiere in rows:
            with self.subTest(expected=expected):
                for got, want in zip(placement, expected):
                    self.assertAlmostEqual(got, want, delta=1e-3)
                for got, want in zip(premiere_values(placement, display, frame), premiere):
                    self.assertAlmostEqual(got, want, delta=1e-4)
        self.assertEqual(with_motion((1, 2, 3), ATTENTION, None), (1, 2, 3))

    def test_the_default_screencast_view_covers_the_frame_exactly(self):
        for display, expected in (((3840, 2160), (0.888889, 485, 960)), ((1920, 1080), (1.777778, 485, 960)),
                                  ((1080, 1920), (1, 540, 960)), ((1080, 2400), (0.8, 485, 960))):
            with self.subTest(display=display):
                scale, cx, cy = screencast_placement(display, SIZE)
                for got, want in zip((scale, cx, cy), expected):
                    self.assertAlmostEqual(got, want, delta=1e-3)
                self.assertAlmostEqual(cy - scale * display[1] / 2, 0)
                self.assertAlmostEqual(cy + scale * display[1] / 2, 1920)

    def test_face_tracks(self):
        layout = layout_with_panels()
        self.assertEqual(face_tracks(layout, 'v1'), ['v1'])
        next(c for c in layout['clips'] if c['id'] == 'segment:b')['track_id'] = 'v3'
        self.assertEqual(face_tracks(layout, 'v1'), ['v1', 'v3'])
        layout['clips'] = [c for c in layout['clips'] if not c['id'].startswith('segment:')]
        self.assertEqual(face_tracks(layout, 'v2'), ['v2'])

    def test_parts_cut_only_inside_stacked_edges(self):
        clip = dict(id='segment:b', kind='video', start_frame=0, duration_frames=900, source_in_s=5,
                    source_out_s=35, speed=1.0, link_id='segment:b', video_fade_in_frames=10,
                    video_fade_out_frames=12, opacity=1)
        two = parts(clip, [[300, 900]])
        self.assertEqual([(p['start_frame'], p['duration_frames'], inside) for p, inside in two],
                         [(0, 300, False), (300, 600, True)])
        three = parts(clip, [[300, 600]])
        self.assertEqual([(p['start_frame'], p['start_frame'] + p['duration_frames'], inside) for p, inside in three],
                         [(0, 300, False), (300, 600, True), (600, 900, False)])
        for speed in (1.0, 1.25):
            pieces = [p for p, _ in parts({**clip, 'speed': speed, 'source_out_s': 5 + 30 * speed}, [[300, 600]])]
            self.assertEqual(pieces[0]['source_in_s'], 5)
            self.assertEqual(pieces[-1]['source_out_s'], 5 + 30 * speed)
            for left, right in zip(pieces, pieces[1:]):
                self.assertAlmostEqual(left['source_out_s'], right['source_in_s'])
            self.assertAlmostEqual(pieces[1]['source_in_s'], 5 + 10 * speed)
        self.assertEqual({(p['video_fade_in_frames'], p['video_fade_out_frames']) for p, _ in three}, {(0, 0)})
        self.assertEqual([[(round(t * 30) - 150, level) for t, level in p['keyframes']['opacity']] for p, _ in three],
                         [[(0, 0), (10, 1), (300, 1)], [(300, 1), (600, 1)], [(600, 1), (888, 1), (900, 0)]])
        self.assertEqual({p['link_id'] for p, _ in three}, {None})
        self.assertEqual(len({p['id'] for p, _ in three}), 3)
        self.assertEqual(parts(clip, [[900, 1000]]), [(clip, False)])
        self.assertEqual(parts(clip, [[0, 900]]), [(clip, True)])

    def test_card_border_png(self):
        width, height, pixel = decode(card_border_png(360, 450, SIZE))
        self.assertEqual((width, height), (360, 450))
        self.assertEqual(pixel(180, 2), (255, 255, 255, 115))
        self.assertEqual(pixel(2, 225), (255, 255, 255, 115))
        self.assertEqual(pixel(180, 225)[3], 0)
        self.assertEqual(pixel(180, 8)[3], 0)
        self.assertEqual(pixel(0, 0)[3], 0)
        self.assertEqual(pixel(359, 449)[3], 0)


def decode(data):
    assert data[:8] == b'\x89PNG\r\n\x1a\n'
    offset, chunks = 8, {}
    while offset < len(data):
        length, = struct.unpack('>I', data[offset:offset + 4])
        kind = data[offset + 4:offset + 8]
        chunks[kind] = chunks.get(kind, b'') + data[offset + 8:offset + 8 + length]
        offset += 12 + length
    width, height, depth, color = struct.unpack('>IIBB', chunks[b'IHDR'][:10])
    assert (depth, color) == (8, 6)
    raw = zlib.decompress(chunks[b'IDAT'])
    stride = 1 + 4 * width

    def pixel(x, y):
        row = raw[y * stride:(y + 1) * stride]
        assert row[0] == 0
        return tuple(row[1 + 4 * x:5 + 4 * x])
    return width, height, pixel


if __name__ == '__main__':
    unittest.main()
