import json
import math
import subprocess
import tempfile
import unittest
import warnings
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import numpy as np
from broll_fixtures import tiny_media
from test_finishing import GOLDEN, golden_fixture
from test_sequence_server import Fixture

from graycut.broll_inset import InsetAppearance
from graycut.broll_timeline import OverlayClip
from graycut.export_resolve import to_resolve
from graycut.export_tracks import write_tracks
from graycut.finishing import Finishing, Kit
from graycut.ingest import external_asset
from graycut.models import EditSegment
from graycut.server import RpcError
from graycut.tall import tall_facts
from graycut.tracks import default_layout

WIDE = (1920, 1080)
TALL = (1080, 1920)
CROP = dict(x=.2, y=.1, width=.6, height=.8)
CLOCKS = {
    'fps60': ('60', '10:00:00:12', '10:00:00:06'),
    'fps60_half': ('60', '10:00:00:45', '10:00:00:22'),
    'fps60_last': ('60', '10:00:00:59', '10:00:00:29'),
    'fps5994_drop': ('60000/1001', '10:00:00;45', '10:00:00;22'),
    'fps120': ('120', '10:00:00:100', '10:00:00:25'),
    'fps50': ('50', '10:00:00:41', '10:00:00:25'),
    'fps25': ('25', '10:00:00:12', '10:00:00:14'),
    'fps23976': ('24000/1001', '10:00:00:21', '10:00:00:26'),
}
SLOWER_CLOCKS = {
    'fps60_clock30': ('60', '30', '10:00:00:12'),
    'fps5994_clock2997': ('60000/1001', '30000/1001', '10:00:00:12'),
    'fps50_clock25': ('50', '25', '10:00:00:14'),
}


def ffmpeg(*arguments):
    subprocess.run(['ffmpeg', '-v', 'error', '-y', *map(str, arguments)], check=True)


def lanes(root, kind='video'):
    return {track.findtext('name'): track.findall('clipitem') for track in root.findall(f'sequence/media/{kind}/track')}


def times(clip):
    return tuple(int(clip.findtext(tag)) for tag in ('start', 'end', 'in', 'out'))


def linked(root):
    spots = {clip.get('id'): (name, int(clip.findtext('start'))) for kind in ('video', 'audio')
             for name, clips in lanes(root, kind).items() for clip in clips}
    return {spots[clip.get('id')]: {spots[link.findtext('linkclipref')] for link in clip.findall('link')} for clip in root.iter('clipitem')}


def setting(clip, effect, name):
    return clip.find(f"filter/effect[effectid='{effect}']/parameter[parameterid='{name}']")


def value(clip, effect, name, frame, still):
    parameter = setting(clip, effect, name)
    if parameter is None:
        return still
    clock = frame - int(clip.findtext('start')) + int(clip.findtext('in'))
    read = lambda owner: [float(v.text) for v in owner.findall('value/*') or owner.findall('value')]
    keys = [(int(key.findtext('when')), read(key)) for key in parameter.findall('keyframe')]
    if not keys:
        return read(parameter)
    for (a, first), (b, last) in zip(keys, keys[1:]):
        if a <= clock <= b:
            return [x + (y - x) * (clock - a) / (b - a) for x, y in zip(first, last)]
    return keys[0][1] if clock < keys[0][0] else keys[-1][1]


def seen(clip, frame, size, canvas):
    fit = min(canvas[0] / size[0], canvas[1] / size[1])
    zoom = value(clip, 'basic', 'scale', frame, [100])[0] / 100 * fit
    center = value(clip, 'basic', 'center', frame, [0, 0])
    edges = []
    for axis, sides in enumerate((('left', 'right'), ('top', 'bottom'))):
        middle, half = canvas[axis] / 2 + center[axis] * size[axis] * fit, size[axis] * zoom / 2
        cut = [value(clip, 'crop', side, frame, [0])[0] / 100 * 2 * half for side in sides]
        edges.append((middle - half + cut[0], middle + half - cut[1]))
    return edges[0][0], edges[1][0], edges[0][1], edges[1][1]


class ResolveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.media = Path(temp.name)

        def film(name, size, rate='30', *options):
            ffmpeg('-f', 'lavfi', '-i', f'color=c=blue:s={size}:r={rate}:d=1', '-f', 'lavfi', '-i', 'sine=sample_rate=48000:duration=1',
                   '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-ac', '2', *options, cls.media / name)

        film('take.mp4', '1920x1080')
        film('small.mp4', '1280x720')
        film('mono.mp4', '1920x1080', '30', '-ac', '1')
        film('camera.mov', '1920x1080', '30000/1001', '-timecode', '14:23:10;05')
        film('clock.mov', '1920x1080', '30', '-timecode', '01:00:00:12')
        for name, (fps, start, _) in CLOCKS.items():
            film(f'{name}.mov', '320x180', fps, '-timecode', start)
        for name, (fps, clock, _) in SLOWER_CLOCKS.items():
            film('picture.mov', '320x180', fps)
            film('start.mov', '320x180', clock, '-timecode', '10:00:00:12')
            ffmpeg('-i', cls.media / 'picture.mov', '-i', cls.media / 'start.mov', '-map', '0', '-map', '1:d', '-c', 'copy',
                   cls.media / f'{name}.mov')
        film('no_clock.mov', '320x180', '60', '-write_tmcd', '0', '-movflags', 'use_metadata_tags',
             '-metadata', 'timecode=10:00:00:12')
        ffmpeg('-display_rotation', '90', '-i', cls.media / 'take.mp4', '-c', 'copy', cls.media / 'turned.mp4')
        ffmpeg('-f', 'lavfi', '-i', 'sine=sample_rate=48000:duration=1', '-ac', '2', '-write_bext', '1',
               '-metadata', f'time_reference={(3661 * 30 + 7) * 1600 + 3}', cls.media / 'recorder.wav')
        cls.assets = {path.stem: replace(external_asset(str(path), allow_audio=True), id=path.stem, duration_s=200.0)
                      for path in cls.media.iterdir()}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def layout(self, segments=(), overlays=()):
        self.segments = list(segments)
        return default_layout(self.segments, overlays, self.assets)

    def write(self, layout, name='resolve.xml', resolve=True, size=WIDE, **options):
        path = self.folder / name
        write_tracks(layout, self.segments, self.assets, path, size=size, resolve=resolve, **options)
        root = ET.parse(path).getroot()
        if resolve:
            self.assert_flat(root)
        return root

    def assert_flat(self, root):
        self.assertEqual([child.tag for child in root], ['sequence'])
        self.assertEqual(len(list(root.iter('sequence'))), 1)
        self.assertIsNone(root.find(".//parameter[parameterid='graphdict']"))
        defined = set()
        for file in root.iter('file'):
            self.assertEqual(len(file) > 0, file.get('id') not in defined)
            defined.add(file.get('id'))
            if len(file):
                self.assertIsNotNone(file.find('timecode/string'))
        where = {}
        for kind in ('video', 'audio'):
            for t, track in enumerate(root.findall(f'sequence/media/{kind}/track'), 1):
                busy = 0
                for c, clip in enumerate(track.findall('clipitem'), 1):
                    start, end, lo, hi = times(clip)
                    self.assertTrue(busy <= start < end and end - start == hi - lo)
                    busy = end
                    self.assertNotIn(clip.get('id'), where)
                    where[clip.get('id')] = (kind, str(t), str(c))
                    self.assertIsNone(clip.find('sourcetrack'))
        for link in root.iter('link'):
            self.assertEqual(where[link.findtext('linkclipref')], tuple(link.findtext(tag) for tag in ('mediatype', 'trackindex', 'clipindex')))

    def assert_seen(self, clip, frame, size, canvas, want):
        for got, wanted in zip(seen(clip, frame, size, canvas), want, strict=True):
            self.assertAlmostEqual(got, wanted, delta=.01)

    def speech(self, count=4, asset='take'):
        return [EditSegment(asset, i, 2 * i, 2 * i + 1, 0, 0, 1, seg_id=f's{i}', kind='speech') for i in range(count)]

    def test_script_sections_open_flat_with_their_sound(self):
        layout = self.layout(self.speech())
        root = self.write(layout, nests=[range(0, 2), range(2, 4)])
        want = [(0, 30, 0, 30), (30, 60, 60, 90), (60, 90, 120, 150), (90, 120, 180, 210)]
        picture, sound = lanes(root)['Talking head'], lanes(root, 'audio')['Narration']
        self.assertEqual([times(clip) for clip in picture], want)
        self.assertEqual([times(clip) for clip in sound], want)
        for clip, heard in zip(picture, sound):
            self.assertIsNone(clip.find('filter'))
            self.assertIsNotNone(setting(heard, 'audiolevels', 'level').find('keyframe'))
            for one in (clip, heard):
                self.assertEqual({link.findtext('linkclipref') for link in one.findall('link')}, {clip.get('id'), heard.get('id')})

    def test_sound_outside_its_section_stays_linked_to_its_picture(self):
        early_cut = {'s1': dict(duration_frames=25, source_out_s=85 / 30),
                     's2': dict(start_frame=55, duration_frames=35, source_in_s=115 / 30)}
        for changes, sounds in ((early_cut, [('Narration', 0), ('Narration', 30), ('Narration', 55), ('Narration', 90)]),
                                ({'s1': dict(track_id='a3')}, [('Narration', 0), ('Source audio', 30), ('Narration', 60), ('Narration', 90)])):
            layout = self.layout(self.speech())
            for clip in layout['clips']:
                if clip['kind'] == 'audio':
                    clip.update(changes.get(clip['origin_id'], {}))
            pairs = [{('Talking head', 30 * i), sound} for i, sound in enumerate(sounds)]
            with self.subTest(sounds=sounds):
                self.assertEqual(linked(self.write(layout, nests=[range(0, 2), range(2, 4)])), {spot: pair for pair in pairs for spot in pair})

    def test_the_premiere_golden_opens_flat_with_all_its_files(self):
        golden_fixture(self.folder)
        root = ET.fromstring(GOLDEN.read_text(encoding='utf-8').replace('file:///MEDIA', self.folder.resolve().as_uri()).encode())
        files = {file.get('id') for file in root.iter('file')}
        flat = to_resolve(root, {})
        self.assert_flat(flat)
        self.assertEqual({file.get('id') for file in flat.iter('file')}, files)

    def test_an_opening_zoom_on_a_section_reaches_its_clips(self):
        kit = Kit(opening_zoom_from=300, opening_zoom_frames=40, end_hold_s=0)
        for segments in (self.speech(2), self.speech(2)[::-1]):
            with self.subTest(first=segments[0].seg_id):
                root = self.write(self.layout(segments), nests=[range(0, 2)], finishing=Finishing(kit=kit))
                first, second = lanes(root)['Talking head']
                for clip, frame, zoom in ((first, 0, 3), (first, 20, 2), (second, 30, 1.5), (second, 40, 1), (second, 59, 1)):
                    half = [side * zoom / 2 for side in WIDE]
                    self.assert_seen(clip, frame, WIDE, WIDE, (960 - half[0], 540 - half[1], 960 + half[0], 540 + half[1]))
                self.assertGreaterEqual(min(int(when.text) for when in root.iter('when')), 0)

    def test_an_opening_zoom_from_nothing_never_crops(self):
        kit = Kit(opening_zoom_from=0, opening_zoom_frames=13, end_hold_s=0)
        for nests in ([], [range(0, 2)]):
            with self.subTest(nests=nests), warnings.catch_warnings():
                warnings.simplefilter('error', RuntimeWarning)
                root = self.write(self.layout(self.speech(2)), nests=nests, finishing=Finishing(kit=kit))
                first = lanes(root)['Talking head'][0]
                self.assertIsNone(setting(first, 'crop', 'left'))
                self.assertEqual([value(first, 'basic', 'scale', frame, None) for frame in (0, 13, 29)], [[0], [100], [100]])

    def test_the_inset_becomes_cropped_clips_without_a_spare(self):
        layout = self.layout(self.speech())
        layout['clips'].append(dict(next(c for c in layout['clips'] if c['id'] == 'segment:s1'), id='upper', track_id='v2', link_id=None,
                                    origin_kind='placed', provenance=dict(kind='segment', origin_id='s1', span_id=1), opacity=.5))
        insets = [InsetAppearance('a', 10, 40), InsetAppearance('b', 50, 25)]
        root = self.write(layout, insets=insets, inset_crops={'take': CROP}, nests=[range(0, 4)], section_starts=[(60, 'Middle')])
        self.assertEqual(root.findtext('sequence/name'), 'resolve')
        self.assertEqual([(m.findtext('in'), m.findtext('name')) for m in root.findall('sequence/marker')], [('60', 'Middle')])
        self.assertEqual(list(lanes(root)), ['Talking head', 'Screencasts', 'Talking head inset', 'Talking head inset 2'])
        inset = lanes(root)['Talking head inset']
        self.assertEqual([times(clip) for clip in inset], [(10, 30, 10, 30), (30, 50, 60, 80), (50, 60, 80, 90), (60, 75, 120, 135)])
        for clip in inset:
            self.assertEqual(clip.findtext('enabled'), 'TRUE')
            self.assertIsNone(clip.find('link'))
            self.assert_seen(clip, int(clip.findtext('start')), WIDE, WIDE, (1564, 680, 1824, 1026))
        upper = lanes(root)['Talking head inset 2']
        self.assertEqual([times(clip) for clip in upper], [(30, 50, 60, 80), (50, 60, 80, 90)])
        self.assertEqual([value(clip, 'opacity', 'opacity', 50, None) for clip in upper], [[50], [50]])

    def tall(self, layout, name='face_card'):
        return dict(size=TALL, tall=tall_facts(layout, self.assets, {}, shorts_layout=name))

    def test_a_face_card_keeps_its_place_border_and_fade(self):
        layout = self.layout([EditSegment('take', 1, 5, 9, 0, 0, 1, seg_id='a', kind='speech')], [OverlayClip('screen', 'take', 0, 2, 30, 60, 1)])
        next(c for c in layout['clips'] if c['id'] == 'segment:a')['video_fade_in_frames'] = 60
        root = self.write(layout, **self.tall(layout))
        names = list(lanes(root))
        self.assertEqual(names[names.index('Talking head'):], ['Talking head', 'Talking head 2'])
        before, card, after = lanes(root)['Talking head']
        border, = lanes(root)['Talking head 2']
        self.assertEqual([times(clip) for clip in (before, card, after, border)],
                         [(0, 30, 150, 180), (30, 90, 180, 240), (90, 120, 240, 270), (30, 90, 0, 60)])
        self.assert_seen(card, 40, WIDE, TALL, (680, 370, 1040, 820))
        self.assert_seen(border, 40, (360, 450), TALL, (680, 370, 1040, 820))
        for clip in (card, border):
            self.assertEqual([round(value(clip, 'opacity', 'opacity', frame, None)[0], 3) for frame in (30, 45, 60, 89)], [50, 75, 100, 100])

    def test_a_tall_panel_stays_linked_to_its_sound(self):
        layout = self.layout(self.speech(3), [OverlayClip('screen', 'take', 0, 2, 0, 60, 1)])
        root = self.write(layout, **self.tall(layout, 'wide_slice'))
        for picture, sound in (('Screencasts', 'Source audio'), ('Talking head', 'Narration')):
            clip, heard = lanes(root)[picture][0], lanes(root, 'audio')[sound][0]
            for one in (clip, heard):
                refs = {link.findtext('linkclipref') for link in one.findall('link')}
                self.assertLessEqual({clip.get('id'), heard.get('id')}, refs)

    def test_a_face_card_and_its_border_stay_linked_to_their_sound(self):
        layout = self.layout(self.speech(3), [OverlayClip('screen', 'take', 0, 2, 0, 60, 1)])
        layout['clips'] = [clip for clip in layout['clips'] if clip['id'] != 'audio:segment:s2']
        links = linked(self.write(layout, **self.tall(layout)))
        for start in (0, 30):
            group = {(name, start) for name in ('Talking head', 'Talking head 2', 'Narration')}
            self.assertEqual([links[spot] for spot in sorted(group)], [group] * 3)
        self.assertEqual(links['Talking head', 60], set())

    def test_a_retimed_keyed_zoom_stays_inside_its_slice_on_every_frame(self):
        layout = self.layout(self.speech(4), [OverlayClip('screen', 'take', 2, 8, 0, 120, 1.5)])
        screen = next(c for c in layout['clips'] if c['id'] == 'overlay:screen')
        screen['keyframes'] = {'scale': [[2, 60], [4.1, 150], [8, 90]], 'position': [[2, 0, 0], [5.03, -200, 260], [8, 100, -300]]}
        clip, = lanes(self.write(layout, **self.tall(layout, 'wide_slice')))['Screencasts']
        self.assertEqual(times(clip), (0, 120, 40, 160))
        remap = clip.find("filter/effect[effectid='timeremap']")
        self.assertEqual({p.findtext('parameterid'): p.findtext('value') for p in remap.findall('parameter')},
                         {'variablespeed': '0', 'speed': '150', 'reverse': 'FALSE', 'frameblending': 'FALSE'})

        def keyed(points, at):
            for (a, *first), (b, *last) in zip(points, points[1:]):
                if at <= b:
                    return [x + (y - x) * (at - a) / (b - a) for x, y in zip(first, last)]

        for frame in (0, *range(1, 120, 7), 119):
            at = 2 + frame * 1.5 / 30
            (zoom,), (dx, dy) = (keyed(screen['keyframes'][name], at) for name in ('scale', 'position'))
            across, down = (side * zoom / 200 for side in WIDE)
            x, y = 540 - 55 * zoom / 100 + dx, 890 + dy
            self.assert_seen(clip, frame, WIDE, TALL, (x - across, max(350, y - down), x + across, min(1430, y + down)))

    def test_fractional_rates_shift_the_source_and_its_keys(self):
        clip = OverlayClip('late', 'camera', 100, 102, 0, 60, 1)
        fast = OverlayClip('fast', 'camera', 100, 104, 60, 60, 2)
        exact = OverlayClip('exact', 'take', 100, 102, 120, 60, 1)
        layout = self.layout(overlays=[clip, fast, exact])
        for one in layout['clips']:
            one['suppressed'] = False
        next(c for c in layout['clips'] if c['id'] == 'overlay:late').update(
            video_fade_in_frames=30, keyframes={'scale': [[100, 100], [101, 200]]})
        root = self.write(layout)
        want = [(0, 60, 2997, 3057), (60, 120, 1499, 1559), (120, 180, 3000, 3060)]
        picture, sound = lanes(root)['Screencasts'], lanes(root, 'audio')['Source audio']
        self.assertEqual([times(clip) for clip in picture], want)
        self.assertEqual([times(clip) for clip in sound], want)
        for frame, opacity, zoom in ((0, 0, 100), (15, 50, 150), (30, 100, 200)):
            self.assertAlmostEqual(value(picture[0], 'opacity', 'opacity', frame, None)[0], opacity)
            self.assertAlmostEqual(value(picture[0], 'basic', 'scale', frame, None)[0], zoom)
        whens = [int(key.findtext('when')) for key in setting(sound[0], 'audiolevels', 'level').findall('keyframe')]
        self.assertEqual((whens[0], whens[-1]), (2997, 3057))

    def test_every_file_states_its_true_start_time(self):
        names = ('camera', 'clock', 'take', 'no_clock', *CLOCKS, *SLOWER_CLOCKS)
        overlays = [OverlayClip(name, name, 0, 1, 30 * i, 30, 1) for i, name in enumerate(names)]
        layout = self.layout(overlays=overlays)
        kit = Kit(outro_music=self.assets['recorder'].path, end_hold_s=1)
        root = self.write(layout, finishing=Finishing(kit=kit))
        found = {(file.findtext('name'), file.findtext('timecode/string'), file.findtext('timecode/displayformat'))
                 for file in root.iter('file') if len(file)}
        self.assertEqual(found, {('camera.mov', '14:23:10;05', 'DF'), ('clock.mov', '01:00:00:12', 'NDF'),
                                 ('take.mp4', '00:00:00:00', 'NDF'), ('recorder.wav', '01:01:01:07', 'NDF'),
                                 ('no_clock.mov', '10:00:00:06', 'NDF'),
                                 *((f'{name}.mov', shown, 'DF' if ';' in shown else 'NDF')
                                   for name, (_, _, shown) in (CLOCKS | SLOWER_CLOCKS).items())})
        music, = lanes(root, 'audio')['Outro music']
        self.assertEqual(music.findtext('in'), '0')

    def test_a_muted_sound_track_is_switched_off_clip_by_clip(self):
        layout = self.layout(self.speech(2), [OverlayClip('graphic', 'take', 0, 1, 0, 30, 1, kind='motion_graphics')])
        for track in layout['tracks']:
            track.update(muted=track['id'] == 'a1', visible=track['id'] != 'v3')
        root = self.write(layout, nests=[range(0, 2)])
        self.assertEqual([clip.findtext('enabled') for clip in lanes(root, 'audio')['Narration']], ['FALSE', 'FALSE'])
        self.assertEqual([clip.findtext('enabled') for clip in lanes(root, 'audio')['Graphics sound']], ['TRUE'])
        graphics = next(track for track in root.findall('sequence/media/video/track') if track.findtext('name') == 'Graphics')
        self.assertEqual((graphics.findtext('enabled'), graphics.findtext('clipitem/enabled')), ('FALSE', 'TRUE'))

    def test_a_track_with_only_mono_files_is_raised(self):
        def levels(root):
            return {name: [[float(level.text) for level in setting(clip, 'audiolevels', 'level').iter('value')] for clip in clips]
                    for name, clips in lanes(root, 'audio').items()}

        plain = np.array([[1, 0, 1, 1, 0]] * 2) * 10 ** (12 / 20)
        for second, boost in (('mono', math.sqrt(2)), ('take', 1)):
            layout = self.layout([*self.speech(1, 'mono'), self.speech(2, second)[1]], [OverlayClip('screen', 'take', 0, 1, 0, 30, 1)])
            next(track for track in layout['tracks'] if track['id'] == 'a1')['gain_db'] = 12
            premiere = levels(self.write(layout, 'premiere.xml', resolve=False))
            resolve = levels(self.write(layout, nests=[range(0, 1), range(1, 2)]))
            with self.subTest(second=second):
                np.testing.assert_allclose(premiere['Narration'], plain)
                np.testing.assert_allclose(resolve['Narration'], plain * boost)
                self.assertEqual(resolve['Source audio'], premiere['Source audio'])

    def test_pictures_of_other_sizes_keep_their_size_and_place(self):
        overlays = [OverlayClip(name, name, 0, 1, 30 * i, 30, 1) for i, name in enumerate(('take', 'small', 'turned'))]
        layout = self.layout(overlays=overlays)
        plain, small, turned = lanes(self.write(layout))['Screencasts']
        for clip in (plain, small, turned):
            self.assertIsNone(clip.find('filter'))
        for clip in layout['clips']:
            clip['motion'] = dict(scale=.5, offset_x=100, offset_y=-50) if clip['kind'] == 'video' else None
        moved = lanes(self.write(layout))['Screencasts']
        for frame, clip, size, half in ((0, moved[0], WIDE, (480, 270)), (30, moved[1], (1280, 720), (480, 270)),
                                        (60, moved[2], TALL, (151.875, 270))):
            self.assert_seen(clip, frame, size, WIDE, (1060 - half[0], 490 - half[1], 1060 + half[0], 490 + half[1]))

    def test_a_picture_without_motion_keeps_its_native_size(self):
        root = self.write(self.layout(overlays=[OverlayClip('small', 'small', 0, 1, 0, 30, 1)]), resolve=False)
        clip = root.find('sequence/media/video/track/clipitem')
        clip.remove(clip.find('filter'))
        small, = lanes(to_resolve(root, {}))['Screencasts']
        self.assert_seen(small, 0, (1280, 720), WIDE, (320, 180, 1600, 900))

    def test_a_missing_file_is_named(self):
        root = self.write(self.layout(overlays=[OverlayClip('small', 'small', 0, 1, 0, 30, 1)]), resolve=False)
        root.find('.//pathurl').text = 'file:///gone/away%20clip.mp4'
        with self.assertRaisesRegex(ValueError, 'away clip.mp4'):
            to_resolve(root, {})

    def test_the_premiere_file_stays_the_same_beside_a_resolve_file(self):
        layout = self.layout(self.speech(), [OverlayClip('screen', 'camera', 2, 5, 15, 60, 1.5)])
        options = dict(insets=[InsetAppearance('a', 10, 40)], inset_crops={'take': CROP}, nests=[range(0, 2)], finishing=Finishing())
        self.write(layout, 'Cut.xml', resolve=False, **options)
        saved = {path.name: path.read_bytes() for path in self.folder.iterdir()}
        self.write(layout, 'Cut Resolve.xml', **options)
        self.write(layout, 'Again.xml', resolve=False, **options)
        self.assertEqual({name: (self.folder / name).read_bytes() for name in saved}, saved)
        self.assertEqual((self.folder / 'Again.xml').read_bytes().replace(b'Again', b'Cut'), saved['Cut.xml'])
        report = json.loads((self.folder / 'Cut Resolve finishing.json').read_text(encoding='utf-8'))
        self.assertEqual([(track['track'], track['name'], track['role']) for track in report['tracks']],
                         [('V1', 'Talking head', 'talking_head'), ('V2', 'Screencasts', 'screencasts'), ('V3', 'Talking head inset', 'inset'),
                          ('A1', 'Narration', 'narration'), ('A2', 'Source audio', 'source_audio')])
        self.assertFalse(any('Premiere' in note for note in report['notes']))


class ResolveServerTests(Fixture):
    def test_the_export_call_always_uses_tracks_and_speaks_about_resolve(self):
        tiny_media(self.take.parent, self.take.name, channels=2)
        self.ready()
        out = self.root / 'out.xml'
        with patch('graycut.export_tracks._verify_sources'), patch('graycut.server.write_xmeml', side_effect=AssertionError('the old path')):
            reply = self.server.m_export({'out_xml': str(out), 'resolve': True})
        self.assertEqual(reply['xml'], str(out))
        root = ET.parse(out).getroot()
        self.assertEqual([child.tag for child in root], ['sequence'])
        self.assertIsNone(root.find('.//sourcetrack'))
        self.assertFalse([warning for warning in reply['warnings'] if 'Premiere' in warning or 'channel 1' in warning])

    def test_a_picked_sequence_size_is_in_the_premiere_and_resolve_files(self):
        tiny_media(self.root, audio=False)
        self.ready(media=[{'path': str(self.root / 'screen.mp4'), 'role': 'screencast'}])
        for size in (WIDE, (3840, 2160), (1280, 720), (640, 360), TALL):
            with self.subTest(size=size):
                made = self.server.m_sequences_create({'name': f'Picked {size[0]}', 'width': size[0], 'height': size[1]})['sequence']
                self.fresh(made['id'])
                self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'place', 'asset_id': 'screen', 'track_id': 'v2',
                                           'start_frame': 0})
                shown = self.timeline()
                self.assertEqual(shown['sequence_format'], {'width': size[0], 'height': size[1], 'fps': 30})
                self.assertEqual('tall' in shown, size == TALL)
                for resolve in (False, True):
                    out = self.root / 'out.xml'
                    with patch('graycut.export_tracks._verify_sources'):
                        self.server.m_export({'out_xml': str(out), 'track_export': True, 'resolve': resolve})
                    main = ET.parse(out).getroot().find('sequence')
                    self.assertEqual(main.findtext('name'), made['name'])
                    self.assertEqual(tuple(int(main.findtext(f'media/video/format/samplecharacteristics/{side}'))
                                           for side in ('width', 'height')), size)


if __name__ == '__main__':
    unittest.main()
