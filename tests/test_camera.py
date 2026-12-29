import json
import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from graycut import shorts
from graycut.camera import (CAMERA_INSTRUCTIONS, CameraSession, camera_context, camera_op, clip_keys, shot_crop,
                            shot_values, shot_view, zoom_range)
from graycut.cancel import CancelToken
from graycut.tall import SHORTS_LAYOUTS, screencast_placement, with_motion

SIZE = (1080, 1920)
DISPLAY = (3840, 2160)
CLIP = {'id': 'overlay:a~1', 'asset_id': 's', 'start_frame': 300, 'duration_frames': 270, 'speed': 1.5,
        'source_in_s': 20.0, 'source_out_s': 33.5}
RECTS = [[0.1, 0.4, 0.6, 0.1], [0.05, 0.10, 0.25, 0.15], [0.70, 0.80, 0.08, 0.05]]
TABLE = [(0.9, False, 1536, 1022.5, 90, 307.2, 91), (0.972656, False, 672, 412.6265, 97.2656, 1079, 625.6328),
         (1.125, True, 2841.6, 1666, 112.5, -921.6, -529.75)]
SCALE = [[20.0, 90], [23.75, 90], [24.5, 97.2656], [28.25, 97.2656], [29.0, 112.5]]
POSITION = [[20.0, 307.2, 91], [23.75, 307.2, 91], [24.5, 1079, 625.6328], [28.25, 1079, 625.6328],
            [29.0, -921.6, -529.75]]
ATTENTION = (485, 1010)
CARD_ZONE, CAPTION_BAND = (660, 350, 400, 490), (125, 1180, 830, 240)


def source(at):
    return 20.0 + (at - 10.0) * 1.5


def drawn(rect, display=DISPLAY, layout=SHORTS_LAYOUTS['face_card']):
    view = shot_view(rect, display, SIZE, layout)
    k, ox, oy = shot_values(view, display, SIZE, layout)
    motion = dict(scale=k / 100, offset_x=ox, offset_y=oy)
    scale, cx, cy = with_motion(screencast_placement(display, SIZE, layout), layout.screencast_pivot, motion)
    left, top, (x, y, w, h) = cx - scale * display[0] / 2, cy - scale * display[1] / 2, rect
    screen = (left, top, left + scale * display[0], top + scale * display[1])
    return scale, screen, (left + scale * x * display[0], top + scale * y * display[1],
                           scale * w * display[0], scale * h * display[1])


def backdrop(screen):
    left, top, right, bottom = screen
    return max(0, top) + max(0, 1920 - bottom) + max(0, left) + max(0, 1080 - right)


def clear(target):
    return not any(target[0] < zx + zw - 1e-6 and zx < target[0] + target[2] - 1e-6
                   and target[1] < zy + zh - 1e-6 and zy < target[1] + target[3] - 1e-6
                   for zx, zy, zw, zh in (CARD_ZONE, CAPTION_BAND))


def frames(asset, start, end, directory, cancel=None, fps=1, crop=None, boxes=(), cache=None):
    return {'content': [{'type': 'image', 'data': [start, crop]}], 'next_start': None,
            'inspected': [{'asset_id': asset.id, 'time': start, 'crop': crop, 'image_id': f'{start}'}]}


class CameraMathTests(unittest.TestCase):
    def assertClose(self, actual, expected):
        self.assertEqual(len(actual), len(expected))
        for a, e in zip(actual, expected):
            if isinstance(e, (list, tuple)):
                self.assertClose(a, e)
            else:
                self.assertAlmostEqual(a, e, delta=1e-3)

    def test_worked_example(self):
        views = []
        for rect, (k, grown, cx, cy, scale, ox, oy), at in zip(RECTS, TABLE, (10.0, 13.0, 16.0)):
            view = shot_view(rect, DISPLAY, SIZE)
            self.assertClose(view[:3], [k, cx, cy])
            self.assertEqual(view[3], grown)
            self.assertClose(shot_values(view, DISPLAY, SIZE), [scale, ox, oy])
            views.append((at, shot_values(view, DISPLAY, SIZE)))
        with self.assertRaisesRegex(ValueError, 'would cover the face card'):
            shot_view([0, 0, 1, 1], DISPLAY, SIZE)
        keys = clip_keys(CLIP, views)
        self.assertClose(keys['scale'], SCALE)
        self.assertClose(keys['position'], POSITION)

    def test_zoom_range_and_default_view(self):
        self.assertClose(zoom_range(DISPLAY, SIZE), (0.9 * 1920 / 2160, 1920 / 2160, 1))
        self.assertClose(zoom_range((1280, 720), SIZE), (0.9 * 1920 / 720, 1920 / 720, 1920 / 720))
        self.assertClose(zoom_range((1080, 2400), SIZE), (0.72, 0.8, 1))
        widest = shot_view(RECTS[0], DISPLAY, SIZE)
        self.assertAlmostEqual(widest[0] * 1920 / 2160 * 2160, 0.9 * 1920)
        self.assertClose(shot_crop(widest, DISPLAY, SIZE), [(1536 - 485 / 0.8) / 3840, 0, 1350 / 3840, 1])
        with self.assertRaisesRegex(ValueError, 'would cover the face card'):
            shot_view([0, 0.35, 1, 0.3], DISPLAY, SIZE)

    def test_layout_zoom_floors_and_legal_default_shots(self):
        cases = [
            ('face_card', DISPLAY, 0.9 * 1920 / 2160, 1920 / 2160, (485, 960), 340 / 1920),
            ('headless', DISPLAY, 0.9 * 1920 / 2160, 1920 / 2160, (485, 960), 340 / 1920),
            ('wide_slice', DISPLAY, 0.5, 0.5, (485, 890), 580 / 1080),
            ('talking_head_below', (1920, 1080), 1280 / 1080, 1280 / 1080, (540, 640), 0.2),
            ('talking_head_below', (1920, 1200), 1280 / 1200, 1280 / 1200, (540, 640), 0.2),
            ('talking_head_below', (1080, 1920), 1, 1, (540, 640), 0.2),
        ]
        for name, display, low, default, centre, height in cases:
            with self.subTest(layout=name, display=display):
                layout = SHORTS_LAYOUTS[name]
                rect = [0.475, (1 - height) / 2, 0.05, height]
                self.assertClose(zoom_range(display, SIZE, layout), (low, default, max(1, default)))
                self.assertClose(screencast_placement(display, SIZE, layout), (default, *centre))
                self.assertClose(shot_values(shot_view(rect, display, SIZE, layout), display, SIZE, layout), (100, 0, 0))

    def test_oversized_rect_would_leave_the_top_panel(self):
        layout = SHORTS_LAYOUTS['talking_head_below']
        with self.assertRaisesRegex(ValueError, 'would extend outside the screencast area'):
            shot_view([0.10, 0.45, 0.80, 0.10], (1920, 1200), SIZE, layout)

    def test_a_slide_that_would_hit_the_card_slides_partly_and_keeps_the_target_clear(self):
        _, screen, target = drawn([0.3, 0.25, 0.2, 0.05])
        self.assertLess(backdrop(screen), 416)
        self.assertAlmostEqual(target[1], 840)
        self.assertTrue(clear(target))

    def test_a_target_near_the_bottom_of_the_source_never_ends_below_the_caption_top(self):
        for display, rect in ((DISPLAY, [0, 0.9, 0.2, 0.1]), ((1920, 1080), [0, 0.9, 0.2, 0.1]),
                              ((1920, 1080), [0.85, 0.95, 0.1, 0.04])):
            with self.subTest(display=display, rect=rect):
                _, _, target = drawn(rect, display)
                self.assertAlmostEqual(target[1] + target[3], 1180)
                self.assertTrue(clear(target))

    def test_at_the_smallest_zoom_the_picture_stays_inside_the_frame(self):
        for y in (0.4, 0.625):
            with self.subTest(y=y):
                scale, screen, target = drawn([0.34375, y, 0.3125, 100 / 2160])
                self.assertAlmostEqual(scale, 0.8)
                self.assertTrue(screen[1] >= -1e-6 and screen[3] <= 1920 + 1e-6)
                self.assertLessEqual(backdrop(screen), 1920 - 0.8 * 2160 + 1e-6)
                self.assertTrue(clear(target))

    def test_a_target_near_the_top_slides_up_only_to_the_top_of_the_safe_area(self):
        for rect, zoom in (([0.05, 0.02, 0.1, 382.5 / 2160], 1920 / 2160), ([0.05, 0.02, 0.05, 0.05], 1)):
            with self.subTest(zoom=zoom):
                scale, screen, target = drawn(rect)
                self.assertAlmostEqual(scale, zoom)
                self.assertAlmostEqual(screen[0], 0)
                self.assertAlmostEqual(target[1], 350)
                self.assertTrue(clear(target))
                view = shot_view(rect, DISPLAY, SIZE)
                self.assertClose(shot_crop(view, DISPLAY, SIZE),
                                 [0, 0, 1080 / zoom / 3840, (1920 - screen[1]) / zoom / 2160])

    def test_the_smallest_zoom_slides_a_wide_target_sideways_and_up_to_the_card_bottom(self):
        scale, screen, target = drawn([0, 0.3, 0.3, 0.12])
        self.assertAlmostEqual(scale, 0.8)
        self.assertAlmostEqual(screen[0], 0)
        self.assertAlmostEqual(screen[3] - screen[1], 0.9 * 1920)
        self.assertAlmostEqual(target[1], 840)
        self.assertTrue(clear(target))

    def test_a_rect_that_would_cover_the_card_or_the_captions_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'would cover the face card; the widest rect that fits is 1038x425'):
            shot_view([0, 0.1, 1, 0.7], DISPLAY, SIZE)
        with self.assertRaisesRegex(ValueError, 'would cover the face card'):
            shot_view([0.3, 0.4, 0.27, 0.2], DISPLAY, SIZE)
        with self.assertRaisesRegex(ValueError, 'would cover the captions'):
            shot_view([0.4, 0, 0.1, 1], DISPLAY, SIZE)
        shot_view([0.3, 0.4, 0.27, 0.196], DISPLAY, SIZE)

    def test_zoom_bounds(self):
        rng = random.Random(5)
        for display in (DISPLAY, (1280, 720)):
            low, default, high = zoom_range(display, SIZE)
            accepted = 0
            for _ in range(40):
                w, h = rng.uniform(0.01, 0.4), rng.uniform(0.01, 0.4)
                rect = [rng.uniform(0, 1 - w), rng.uniform(0, 1 - h), w, h]
                try:
                    zoom, screen, target = drawn(rect, display)
                except ValueError:
                    continue
                accepted += 1
                self.assertTrue(low - 1e-9 <= zoom <= high + 1e-9)
                self.assertGreaterEqual(zoom, 0.9 * 1920 / display[1] - 1e-9)
                self.assertTrue(clear(target))
                self.assertTrue(350 - 1e-6 <= target[1] and target[1] + target[3] <= 1180 + 1e-6)
                left, top = 485 - zoom * (rect[0] + w / 2) * display[0], 1010 - zoom * (rect[1] + h / 2) * display[1]
                unslid = (left, top, left + zoom * display[0], top + zoom * display[1])
                self.assertLessEqual(backdrop(screen), backdrop(unslid) + 1e-6)
            self.assertGreater(accepted, 0)

    def test_instructions_use_the_layout_context(self):
        for words in ('keep_clear', 'screencast_area', 'attention_point', 'readable on a phone', 'zoom_range'):
            self.assertIn(words, CAMERA_INSTRUCTIONS)
        self.assertNotIn('face card', CAMERA_INSTRUCTIONS)


class CameraDraftTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('graycut.camera.inspect_frames', side_effect=frames))
        asset = SimpleNamespace(id='s', width=3840, height=2160, rotation=0, duration_s=60)
        self.session = CameraSession({CLIP['id']: CLIP}, {'s': asset}, SIZE, Path('.'), Path('.'), CancelToken())

    def view(self, time, crop=None):
        self.session.viewed.append({'asset_id': 's', 'time': time, 'crop': crop, 'image_id': 'x'})

    def draft(self, *shots, clip=CLIP['id']):
        return self.session.call_tool('camera_draft', {'clips': [{'clip_id': clip, 'shots': [
            {'at': at, 'rect': rect} for at, rect in shots]}]})

    def refused(self, reply, text):
        self.assertEqual(reply, {'valid': False, 'errors': [text]})

    def test_draft_rules(self):
        c = CLIP['id']
        for at in (10.0, 13.0, 16.0):
            self.view(source(at))
        self.refused(self.session.call_tool('camera_draft', {'clips': [{'clip_id': c}]}),
                     'Draft needs a clips array of {clip_id, shots}.')
        self.refused(self.draft((10.0, RECTS[0]), clip='overlay:other'),
                     'clip overlay:other: use each listed clip_id at most once.')
        self.refused(self.session.call_tool('camera_draft', {'clips': [{'clip_id': c, 'shots': [{'at': 10.0, 'rect': RECTS[0]}]}] * 2}),
                     f'clip {c}: use each listed clip_id at most once.')
        self.refused(self.draft(), f'clip {c}: give at least one shot, or leave the clip out.')
        self.refused(self.draft(*[(10.0 + 2 * i, RECTS[0]) for i in range(51)]), f'clip {c}: at most 50 shots on one clip.')
        self.refused(self.draft((10.0, RECTS[0]), (19.0, RECTS[0])),
                     f'clip {c} shot 2: at must be a timeline second inside the clip, 10.00-19.00.')
        self.refused(self.draft((10.2, RECTS[0])), f'clip {c}: the first shot must be at the clip\'s start, 10.00.')
        self.refused(self.draft((10.0, RECTS[0]), (11.9, RECTS[1])),
                     f'clip {c} shot 2: shots must be at least 2 timeline seconds apart; this one is 1.90 s after the last.')
        self.refused(self.draft((10.0, [0.9, 0, 0.2, 0.1])), f'clip {c} shot 1: rect must be [x, y, w, h] inside the frame.')
        self.refused(self.draft((10.0, [0, 0, 1, 1])),
                     f'clip {c} shot 1: even at the widest zoom this rect would cover the face card; the widest rect '
                     'that fits is 1038x425 source pixels, so pick a smaller area.')
        self.refused(self.draft((10.0, [0.1, 0.05, 0.8, 0.7])),
                     f'clip {c} shot 1: even at the widest zoom this rect would cover the face card; the widest rect '
                     'that fits is 1038x425 source pixels, so pick a smaller area.')
        far = (f'clip {c} shot 2: view a frame of this source within 1 timeline second of the shot (source '
               '26.00-29.00 s), whole or cropped so it contains the rect, before you submit.')
        self.session.viewed = [v for v in self.session.viewed if v['time'] != source(16.0)]
        self.view(source(15.0) + 1.6)
        self.refused(self.draft((10.0, RECTS[0]), (15.0, RECTS[2])), far)
        self.view(source(15.0), crop=[0, 0, 0.5, 0.5])
        self.refused(self.draft((10.0, RECTS[0]), (15.0, RECTS[2])), far)
        self.view(source(15.0) + 1.4)
        self.assertTrue(self.draft((10.0, RECTS[0]), (15.0, RECTS[2]))['valid'])
        self.session.viewed = [v for v in self.session.viewed if v['time'] != source(15.0) + 1.4]
        self.view(source(15.0), crop=[0.6, 0.7, 0.3, 0.3])
        reply = self.draft((10.0, RECTS[0]), (13.0, RECTS[1]), (16.0, RECTS[2]))
        self.assertTrue(reply['valid'], reply)
        self.assertEqual([(s['at'], s['grown']) for s in reply['shots']], [(10.0, False), (13.0, False), (16.0, True)])
        self.assertEqual([c['text'] for c in reply['content'] if c['type'] == 'text'],
                         [f'Preview of clip {c} shot {i}' for i in (1, 2, 3)])
        op = camera_op(self.session)
        self.assertEqual([(s['clip_id'], s['setting'], len(s['keys'])) for s in op['steps']],
                         [(c, 'scale', 5), (c, 'position', 5)])
        empty = self.session.call_tool('camera_draft', {'clips': []})
        self.assertTrue(empty['valid'])
        self.assertEqual(camera_op(self.session)['steps'], [])

    def context_shot(self, start_frame, rect=None):
        clip = {**CLIP, 'start_frame': start_frame}
        asset = SimpleNamespace(id='s', filename='s.mp4', width=3840, height=2160, rotation=0, duration_s=60)
        session = CameraSession({clip['id']: clip}, {'s': asset}, SIZE, Path('.'), Path('.'), CancelToken())
        item = camera_context([clip], {'s': asset}, SIZE, {'results': []}, [])['clips'][0]
        session.viewed.append({'asset_id': 's', 'time': item['source_in_s'], 'crop': None, 'image_id': 'x'})
        return session.call_tool('camera_draft', {'clips': [{'clip_id': clip['id'], 'shots': [
            {'at': item['start_s'], 'rect': rect or item['widest_rect']}]}]})

    def test_context_start_is_accepted(self):
        reply = self.context_shot(598, RECTS[0])
        self.assertTrue(reply['valid'], reply)

    def test_context_widest_rect_is_accepted(self):
        reply = self.context_shot(300)
        self.assertTrue(reply['valid'], reply)
        self.assertEqual(reply['shots'][0]['grown'], False)

    def test_context_names_the_frame_and_the_zones(self):
        asset = SimpleNamespace(id='s', filename='s.mp4', width=3840, height=2160, rotation=0, duration_s=60)
        context = camera_context([CLIP], {'s': asset}, SIZE, {'results': []}, [])
        self.assertEqual({k: v for k, v in context.items() if k not in ('narration', 'clips')},
                         {'frame': [1080, 1920], 'screencast_area': [0, 0, 1080, 1920], 'attention_point': [485, 1010],
                          'keep_clear': {'face_card': [660, 350, 400, 490], 'captions': [125, 1180, 830, 240]},
                          'fit_boxes': [[830, 340], [350, 340]]})
        item = context['clips'][0]
        self.assertEqual((item['default_zoom'], item['zoom_range'], item['widest_rect']),
                         (0.889, [0.8, 1.0], [0.365, 0.402, 0.27, 0.196]))

    def test_headless_keeps_captions_clear_and_can_frame_the_card_zone(self):
        asset = SimpleNamespace(id='s', filename='s.mp4', width=3840, height=2160, rotation=0, duration_s=60)
        self.session.layout = SHORTS_LAYOUTS['headless']
        context = camera_context([CLIP], {'s': asset}, SIZE, {'results': []}, [], self.session.layout)
        self.assertEqual(context['keep_clear'], {'captions': [125, 1180, 830, 240]})
        self.assertEqual(context['fit_boxes'], [[830, 340]])
        rect = [0.55, 0.15, 0.12, 0.05]
        self.view(source(10))
        self.assertTrue(self.draft((10, rect))['valid'])
        self.assertFalse(clear(drawn(rect, layout=self.session.layout)[2]))
        self.assertTrue(clear(drawn(rect)[2]))
        self.assertIn('would cover the captions', self.draft((10, [0.4, 0, 0.1, 1]))['errors'][0])

    def test_split_draft_preview_and_keys_use_the_same_panel(self):
        layout = self.session.layout = SHORTS_LAYOUTS['talking_head_below']
        asset = self.session.assets['s']
        asset.filename, asset.width, asset.height = 's.mp4', 1920, 1200
        display = (1920, 1200)
        context = camera_context([CLIP], {'s': asset}, SIZE, {'results': []}, [], layout)
        self.assertEqual(context['keep_clear'], {'captions': [125, 1160, 830, 240]})
        self.assertEqual(context['clips'][0]['zoom_range'], [1.067, 1.067])
        self.view(source(10))
        reply = self.draft((10, [0.78, 0.65, 0.12, 0.14]))
        self.assertTrue(reply['valid'], reply)
        [preview] = [item['data'][1] for item in reply['content'] if item['type'] == 'image']
        steps = {step['setting']: step['keys'][0][1:] for step in camera_op(self.session)['steps']}
        motion = dict(zip(('offset_x', 'offset_y'), steps['position']), scale=steps['scale'][0] / 100)
        scale, cx, cy = with_motion(screencast_placement(display, SIZE, layout), (540, 640), motion)
        left, top, width, height = preview
        self.assertAlmostEqual(scale, 1280 / 1200)
        self.assertAlmostEqual(cx + scale * (left - 0.5) * display[0], 0)
        self.assertAlmostEqual(cy + scale * (top - 0.5) * display[1], 0)
        self.assertAlmostEqual(width * scale * display[0], 1080)
        self.assertAlmostEqual(height * scale * display[1], 1280)
        self.assertGreater(left, 0.4)
        self.assertLessEqual(left, 0.78)
        self.assertGreaterEqual(left + width + 1e-9, 0.90)
        self.assertLess(cy + scale * (0.65 + 0.14 - 0.5) * display[1], 1160)


class IdeasCameraTests(unittest.TestCase):
    def test_ideas_camera_record(self):
        with tempfile.TemporaryDirectory() as root:
            idea = {'id': 'i1', 'run': 'r1', 'title': 't', 'hook': 'h', 'frames': 900,
                    'pieces': [{'text': 'x', 'ranges': [[0, 1]]}], 'source': {}, 'digest': 'd'}
            built = {'sequence': 'a' * 12, 'at': 'now', 'fill': None}
            path = Path(root, 'shorts', 'ideas.json')
            path.parent.mkdir()
            path.write_text(json.dumps({'schema_version': 1, 'runs': [], 'ideas': [{**idea, 'built': built}]}))
            self.assertEqual(shorts.load_ideas(root)['ideas'][0]['built'], built)
            camera = {'status': 'framed', 'clips': 2, 'shots': 5, 'cost': {'usd': 0.1}, 'error': None}
            self.assertTrue(shorts.record_camera(root, 'a' * 12, camera))
            stored = shorts.load_ideas(root)['ideas'][0]['built']['camera']
            self.assertEqual({k: v for k, v in stored.items() if k != 'at'}, camera)
            for bad in ({**camera, 'status': 'odd'}, {**camera, 'clips': -1},
                        {k: v for k, v in camera.items() if k != 'cost'}):
                with self.assertRaisesRegex(ValueError, 'a camera needs a status, clip and shot counts, a cost and a time'):
                    shorts._check_built({**built, 'camera': {**bad, 'at': 'now'}})
            shorts.record_fill(root, 'a' * 12, {'status': 'placed', 'clips': 1, 'cost': {}, 'error': None})
            self.assertNotIn('camera', shorts.load_ideas(root)['ideas'][0]['built'])


if __name__ == '__main__':
    unittest.main()
