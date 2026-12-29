import hashlib
import io
import re
import struct
import tempfile
import zlib
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import opentimelineio as otio

from graycut import pipeline
from graycut.broll_inset import InsetAppearance
from graycut.broll_timeline import OverlayClip
from graycut.export_otio import write_otio
from graycut.export_xmeml import write_xmeml
from graycut.models import Asset, EditSegment
from graycut.server import Server


def zoom(effect_id, in_s, out_s, rect=(0, 0, .5, .5), enabled=True, stays_in=False):
    return {'id': effect_id, 'kind': 'zoom', 'in_s': in_s, 'out_s': out_s, 'rect': list(rect),
            'enabled': enabled, 'stays_in': stays_in}


def highlight(effect_id, in_s, out_s, rect=(.1, .1, .2, .1), enabled=True):
    return {'id': effect_id, 'kind': 'highlight', 'in_s': in_s, 'out_s': out_s, 'rect': list(rect), 'enabled': enabled}


def decode(png):
    width, height = struct.unpack('>II', png[16:24])
    data, at = b'', 8
    while at < len(png):
        length = struct.unpack('>I', png[at:at + 4])[0]
        if png[at + 4:at + 8] == b'IDAT':
            data += png[at + 8:at + 8 + length]
        at += length + 12
    raw, row = zlib.decompress(data), 1 + width * 4
    return [raw[y * row + 1:(y + 1) * row] for y in range(height)]


def pixel(rows, x, y):
    return tuple(rows[y][x * 4:x * 4 + 4])


def opaque_box(rows):
    lit = [(y, [x for x, alpha in enumerate(row[3::4]) if alpha]) for y, row in enumerate(rows) if any(row[3::4])]
    xs = [x for _, found in lit for x in found]
    return min(xs), lit[0][0], max(xs) + 1, lit[-1][0] + 1


def retime_speed(item):
    return float(item.findtext("filter/effect[effectid='timeremap']/parameter[parameterid='speed']/value")) / 100


def motion_keys(item):
    motion = item.find("filter/effect[effectid='basic']")
    speed = retime_speed(item)
    scale = motion.findall("parameter[parameterid='scale']/keyframe")
    center = motion.findall("parameter[parameterid='center']/keyframe")
    assert all(abs(int(c.findtext('when')) - int(s.findtext('when')) * speed) < 1 for s, c in zip(scale, center))
    return [(int(s.findtext('when')), float(s.findtext('value')),
             float(c.findtext('value/horiz')), float(c.findtext('value/vert'))) for s, c in zip(scale, center)]


def interpolate(keys, at):
    before = [key for key in keys if key[0] <= at] or keys[:1]
    after = [key for key in keys if key[0] >= at] or keys[-1:]
    (t0, v0), (t1, v1) = before[-1], after[0]
    share = (at - t0) / (t1 - t0) if t1 > t0 else 0
    return tuple(a + (b - a) * share for a, b in zip(v0, v1))


def premiere_motion(item, offset):
    speed = retime_speed(item)
    motion = item.find("filter/effect[effectid='basic']")
    scale = [(int(k.findtext('when')) * speed, (float(k.findtext('value')),))
             for k in motion.findall("parameter[parameterid='scale']/keyframe")]
    center = [(int(k.findtext('when')), (float(k.findtext('value/horiz')), float(k.findtext('value/vert'))))
              for k in motion.findall("parameter[parameterid='center']/keyframe")]
    media = (int(item.findtext('in')) + offset) * speed
    return interpolate(scale, media)[0] / 100, interpolate(center, media)


class BrollExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.take = Asset('take', '/media/take.mp4', 'take.mp4', 90, '30/1', '30/1',
                          30, 1920, 1080, 48000, 1, 'a')
        self.screen = replace(self.take, id='screen', path='/media/média screen.mp4',
                              filename='média screen.mp4', width=720, height=1280,
                              rotation=90, is_external=True)
        self.assets = {'take': self.take, 'screen': self.screen}
        self.segments = [EditSegment('take', 1, 1, 5, 0, 0, 1, markers=['uncertain'])]
        self.overlays = [OverlayClip('fast', 'screen', 10, 14, 30, 60, 2),
                         OverlayClip('slow', 'screen', 20, 22, 120, 120, .5),
                         OverlayClip('fractional', 'screen', 30, 37, 270, 60, 3.5)]

    def xml(self, overlays=None, assets=None, segments=None):
        path = self.root / 'edit.xml'
        write_xmeml(self.segments if segments is None else segments,
                    self.assets if assets is None else assets, {}, str(path),
                    overlays=self.overlays if overlays is None else overlays)
        return ET.parse(path).getroot()

    def test_xml_v2_positions_silent_overlays_shared_files_and_unique_ids(self):
        root = self.xml(overlays=list(reversed(self.overlays)))
        tracks = root.findall('./sequence/media/video/track')
        self.assertEqual(len(tracks), 2)
        self.assertEqual([(c.findtext('start'), c.findtext('end')) for c in tracks[1]],
                         [('30', '90'), ('120', '240'), ('270', '330')])
        self.assertEqual(root.findtext('./sequence/duration'), '330')
        audio = root.findall('./sequence/media/audio/track/clipitem')
        self.assertEqual(len(audio), 1)
        self.assertEqual(audio[0].find('file').get('id'), 'file-take')
        clips = root.findall('.//clipitem')
        self.assertEqual(len(clips), len({c.get('id') for c in clips}))
        files = tracks[1].findall('./clipitem/file')
        self.assertEqual([f.get('id') for f in files], ['file-screen'] * 3)
        self.assertEqual(sum(f.find('pathurl') is not None for f in files), 1)
        self.assertEqual(files[0].findtext('pathurl'), 'file:///media/m%C3%A9dia%20screen.mp4')
        self.assertTrue(all(c.find('link') is None for c in tracks[1]))
        self.assertEqual({lk.findtext('linkclipref') for lk in tracks[0][0].findall('link')},
                         {'clipitem-1', 'clipitem-2'})

    def assert_premiere_plays(self, item, overlay):
        effect = item.find("filter/effect[effectid='timeremap']")
        self.assertAlmostEqual(float(effect.findtext("parameter[parameterid='speed']/value")), overlay.speed*100)
        keys = {next(t.tag for t in k if t.tag.startswith('speedkf')): (int(k.findtext('when')), float(k.findtext('value')))
                for k in effect.findall("parameter[parameterid='graphdict']/keyframe")}
        (when_in, value_in), (when_out, value_out) = keys['speedkfin'], keys['speedkfout']
        self.assertAlmostEqual(value_out / when_out, overlay.speed)
        self.assertLessEqual(abs(value_in - overlay.source_in_s*30), overlay.speed/2)
        self.assertEqual(when_out - when_in, overlay.duration_frames)
        self.assertEqual([int(item.findtext(tag)) for tag in ('in', 'out', 'duration')],
                         [when_in, when_out, keys['speedkfend'][0]])
        self.assertEqual(keys['speedkfstart'], (0, 0))

    def test_xml_retimed_overlays_play_at_their_speed_from_their_source_in_premiere(self):
        clips = self.xml().findall('./sequence/media/video/track')[1].findall('clipitem')
        for clip, overlay in zip(clips, self.overlays):
            with self.subTest(speed=overlay.speed):
                self.assert_premiere_plays(clip, overlay)

    def test_hidden_and_translucent_overlays_reach_premiere_and_otio(self):
        overlays = [replace(self.overlays[0], visible=False), replace(self.overlays[1], opacity=.35), self.overlays[2]]
        clips = self.xml(overlays=overlays).findall('./sequence/media/video/track')[1].findall('clipitem')
        self.assertEqual([c.findtext('enabled') for c in clips], ['FALSE', 'TRUE', 'TRUE'])
        self.assertEqual([c.findtext("filter/effect[effectid='opacity']/parameter[parameterid='opacity']/value")
                          for c in clips], [None, '35', None])
        path = self.root / 'v2.otio'
        write_otio(self.segments, self.assets, str(path), overlays=overlays)
        items = list(otio.adapters.read_from_file(str(path)).tracks[1].find_clips())
        self.assertEqual([item.enabled for item in items], [False, True, True])

    def test_one_frame_fractional_retime_keeps_its_speed_and_source_in_premiere(self):
        clip = OverlayClip('one', 'screen', 10.125, 10.175, 29, 1, 1.5)
        root = self.xml(overlays=[clip])
        item = root.findall('./sequence/media/video/track')[1][0]
        self.assertEqual((item.findtext('start'), item.findtext('end')), ('29', '30'))
        self.assert_premiere_plays(item, clip)
        path = self.root / 'one.otio'
        write_otio(self.segments, self.assets, str(path), overlays=[clip])
        overlay = list(otio.adapters.read_from_file(str(path)).tracks[1])[1]
        self.assertAlmostEqual(overlay.source_range.start_time.value, 303.75)
        self.assertEqual(overlay.source_range.duration.value, 1)
        self.assertAlmostEqual(overlay.effects[0].time_scalar, 1.5)

    def test_xml_geometry_uses_v1_assets_even_when_overlay_precedes_take_in_registry(self):
        root = self.xml(assets={'screen': self.screen, 'take': self.take})
        self.assertEqual(root.findtext('./sequence/media/video/format/samplecharacteristics/width'), '1920')
        self.assertEqual(root.findtext('./sequence/media/video/format/samplecharacteristics/height'), '1080')
        clips = root.findall('./sequence/media/video/track')[1].findall('clipitem')
        self.assertTrue(all(c.findtext("filter/effect[effectid='basic']/parameter/value") == '150'
                            for c in clips))

    def test_otio_v2_gaps_presentation_duration_speed_and_source_metadata(self):
        path = self.root / 'edit.otio'
        write_otio(self.segments, self.assets, str(path), overlays=list(reversed(self.overlays)))
        timeline = otio.adapters.read_from_file(str(path))
        self.assertEqual([track.name for track in timeline.tracks], ['V1', 'V2'])
        self.assertEqual(len(list(timeline.audio_tracks())), 0)
        track = timeline.tracks[1]
        self.assertEqual([child.duration().value for child in track], [30, 60, 30, 120, 30, 60])
        self.assertEqual(track.duration().value, 330)
        self.assertEqual(timeline.duration().value, 330)
        clips = list(track.find_clips())
        for clip, original in zip(clips, self.overlays):
            self.assertEqual(clip.range_in_parent().start_time.value, original.start_frame)
            self.assertEqual(clip.duration().value, original.duration_frames)
            self.assertEqual(clip.source_range.start_time.value, original.source_in_s*30)
            self.assertEqual(clip.effects[0].time_scalar, original.speed)
            self.assertIsInstance(clip.effects[0], otio.schema.LinearTimeWarp)
            self.assertEqual(clip.metadata['graycut']['source_in_s'], original.source_in_s)
            self.assertEqual(clip.metadata['graycut']['source_out_s'], original.source_out_s)
            self.assertEqual(clip.media_reference.target_url, 'file:///media/m%C3%A9dia%20screen.mp4')

    def test_baseline_no_overlay_exports_are_byte_identical(self):
        assets = {'take': self.take}
        expected = {'xml': '30a02e060cfaad8ea30020e043bc579f043460c8cf07835aad35b0fcb012c458',
                    'otio': '183f277ac4ea78fac6b3254d1c6c74c25faea2e3317990b5fdae0717cba8b766'}
        for ext in expected:
            for explicit_empty in (False, True):
                path = self.root / f'baseline.{ext}'
                kwargs = {'overlays': ()} if explicit_empty else {}
                if ext == 'xml':
                    write_xmeml(self.segments, assets, {}, str(path), **kwargs)
                else:
                    write_otio(self.segments, assets, str(path), **kwargs)
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), expected[ext])
        self.assertEqual(len(self.xml(overlays=[], assets={}, segments=[]).findall('./sequence/media/video/track')), 1)

    def test_applied_zooms_write_scale_keys_in_retimed_frames_and_center_keys_in_media_frames(self):
        hd = replace(self.take, id='hd', is_external=True)
        overlays = [OverlayClip('normal', 'hd', 10, 20, 30, 300, 1, effects=[zoom('z', 12, 16)]),
                    OverlayClip('retimed', 'hd', 10, 30, 400, 300, 2, effects=[zoom('z', 14, 22)]),
                    OverlayClip('offsize', 'screen', 10, 20, 800, 300, 1, effects=[zoom('z', 12, 16)])]
        items = self.xml(overlays=overlays, assets={**self.assets, 'hd': hd}).findall('./sequence/media/video/track')[1]
        soft = [4 * (i / 30) ** 3 if i < 15 else 1 - (2 - i / 15) ** 3 / 2 for i in range(31)]
        self.assertEqual([round(share, 4) for share in soft[:4] + soft[14:17] + soft[-2:]],
                         [0, .0001, .0012, .004, .4065, .5, .5935, .9999, 1])
        for item, first, last, low, target in ((items[0], 360, 450, 100, .5), (items[1], 210, 300, 100, .5),
                                               (items[2], 360, 450, 150, .75)):
            moves = [(first + i, share) for i, share in enumerate(soft)] + [(last + i, share) for i, share in enumerate(soft[::-1])]
            keys = motion_keys(item)
            self.assertEqual([key[0] for key in keys], [when for when, _ in moves])
            for (_, scale, horiz, vert), (_, share) in zip(keys, moves):
                self.assertAlmostEqual(scale, low * (1 + share))
                self.assertAlmostEqual(horiz, target * share)
                self.assertAlmostEqual(vert, target * share)
        self.assertEqual([int(k.findtext('when')) for k in items[1].findall(".//parameter[parameterid='center']/keyframe")],
                         [*range(420, 481, 2), *range(600, 661, 2)])
        for item in items:
            self.assertEqual([f.findtext('effect/effectid') for f in item.findall('filter')], ['basic', 'timeremap'])
            self.assertIsNone(item.find('.//interpolation'))
        self.assert_premiere_plays(items[1], overlays[1])

    def test_skipped_and_disabled_zooms_write_nothing_and_hidden_clips_keep_theirs(self):
        overlays = [OverlayClip('a', 'screen', 10, 30, 30, 600, 1,
                                effects=[zoom('first', 12, 18), zoom('late', 14, 20), zoom('off', 22, 28, enabled=False)]),
                    OverlayClip('b', 'screen', 10, 20, 700, 300, 1, effects=[zoom('off', 12, 18, enabled=False)]),
                    OverlayClip('c', 'screen', 10, 20, 1000, 300, 1, visible=False, effects=[zoom('z', 8, 20, stays_in=True)])]
        items = self.xml(overlays=overlays).findall('./sequence/media/video/track')[1]
        self.assertEqual([k[0] for k in motion_keys(items[0])], [*range(360, 391), *range(510, 541)])
        self.assertEqual(motion_keys(items[1]), [])
        self.assertEqual(items[1].findtext("filter/effect[effectid='basic']/parameter/value"), '150')
        self.assertEqual(items[2].findtext('enabled'), 'FALSE')
        self.assertEqual(motion_keys(items[2]), [(300, 300, .75, .75), (600, 300, .75, .75)])

    def test_a_zoom_within_a_move_of_both_cuts_writes_no_move_at_either_cut(self):
        overlays = [OverlayClip('a', 'screen', 10, 20, 30, 300, 1, effects=[zoom('z', 10.2, 19.8)])]
        items = self.xml(overlays=overlays).findall('./sequence/media/video/track')[1]
        self.assertEqual(motion_keys(items[0]), [(300, 300, .75, .75), (600, 300, .75, .75)])

    def test_premiere_keeps_retimed_zooms_on_target_without_showing_the_track_below(self):
        hd = replace(self.take, id='hd', is_external=True)
        assets = {**self.assets, 'hd': hd}
        held = [OverlayClip('in', 'hd', 100, 107.8, 30, 120, 1.95, effects=[zoom('z', 102, 120)]),
                OverlayClip('out', 'hd', 200, 206.32, 300, 240, .79, effects=[zoom('z', 190, 202, (.5, 0, .5, .5))]),
                OverlayClip('both', 'hd', 300, 319.1, 600, 300, 1.91, effects=[zoom('z', 302, 308, (0, .5, .5, .5))]),
                OverlayClip('fit', 'screen', 400, 413.9, 900, 300, 1.39, effects=[zoom('z', 401.5, 406, (.5, .5, .5, .5))])]
        blips = [OverlayClip('cut short', 'hd', 33.5, 35.533, 1200, 20, 3.05, effects=[zoom('z', 35.09, 36.58, (.22, .57, .66, .37))]),
                 OverlayClip('sub-frame hold', 'hd', 14.58, 19.354, 1500, 327, .438,
                             effects=[zoom('z', 17.4, 17.4695, (.617, .496, .244, .137))]),
                 OverlayClip('seam', 'hd', 100, 108.22, 1900, 180, 1.37,
                             effects=[zoom('a', 101, 104, (0, 0, .5, .5)), zoom('b', 104, 107, (.5, .5, .5, .5))]),
                 OverlayClip('sub-frame seam', 'hd', 8.831, 15.4637, 2200, 233, .854,
                             effects=[zoom('a', 9.3482, 9.3977, (.594, .539, .274, .446)),
                                      zoom('b', 9.3977, 9.4179, (.242, .053, .447, .438))]),
                 OverlayClip('sub-frame zoom-in', 'hd', 11.107, 14.4987, 2500, 92, 1.106,
                             effects=[zoom('a', 11.1722, 11.6215, (.301, .136, .495, .417)),
                                      zoom('b', 12.4924, 12.5769, (.554, .203, .489, .299))])]
        items = self.xml(overlays=held + blips, assets=assets).findall('./sequence/media/video/track')[1]
        for item, overlay in zip(items, held + blips):
            with self.subTest(clip=overlay.clip_id):
                display = (1280, 720) if overlay.asset_id == 'screen' else (1920, 1080)
                views = [premiere_motion(item, offset) for offset in range(overlay.duration_frames)]
                gaps = [max(abs(h) * display[0] - (scale * display[0] - 1920) / 2,
                            abs(v) * display[1] - (scale * display[1] - 1080) / 2)
                        for scale, (h, v) in views]
                self.assertLess(max(gaps), .01, f'track below shows {max(gaps):.1f} px at frame {gaps.index(max(gaps))}')
                if overlay in blips:
                    continue
                self.assertGreater(min(gaps), -8, f'picture trails its zoom by {-min(gaps):.1f} px at frame {gaps.index(min(gaps))}')
                top = max(scale for scale, _ in views)
                hold = [center for scale, center in views if abs(scale - top) < 1e-9]
                target = max((tuple(float(k.findtext(f'value/{axis}')) for axis in ('horiz', 'vert'))
                              for k in item.findall(".//parameter[parameterid='center']/keyframe")),
                             key=lambda center: abs(center[0]) + abs(center[1]))
                self.assertEqual(tuple(round(value, 9) for value in hold[len(hold) // 2]), tuple(round(value, 9) for value in target))

    def highlighted(self, rect=(.1, .1, .2, .1)):
        return [OverlayClip('a', 'screen', 10, 20, 30, 300, 1,
                            effects=[zoom('z', 11, 19), highlight('h', 12, 14, rect), highlight('off', 15, 17, enabled=False)]),
                OverlayClip('hidden', 'screen', 10, 20, 400, 300, 1, visible=False, effects=[highlight('h', 12, 14)])]

    def stills(self):
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in (self.root / 'edit highlights').iterdir()}

    def test_highlight_png_has_a_still_thin_gold_border(self):
        from graycut.export_xmeml import _highlight_png
        png = _highlight_png('glow', [400, 300, 600, 200], 1920, 1080)
        image = decode(png)
        self.assertEqual(pixel(image, 700, 290), (234, 175, 72, 255))
        self.assertEqual(pixel(image, 700, 300)[3], 0)
        self.assertEqual(png, _highlight_png('glow', [400, 300, 600, 200], 1920, 1080))

    def test_highlight_png_keeps_the_box_bright_and_dims_only_the_outside(self):
        from graycut.export_xmeml import _highlight_png
        fill = decode(_highlight_png('fill', [400, 300, 600, 200], 1920, 1080))
        self.assertEqual(pixel(fill, 700, 400), (255, 255, 255, 255))
        self.assertEqual(pixel(fill, 100, 100), (128, 128, 128, 255))

    def test_highlight_png_draws_the_saved_padding_at_4k(self):
        from graycut.export_xmeml import _highlight_png
        for pad, edges in (((14.5, 6.5), (585.5, 1514.5, 893.5, 958.5)), ((40, 20), (560, 1540, 880, 972))):
            image = decode(_highlight_png('glow', [600, 900, 900, 52], 3840, 2160, pad))
            across = [x + .5 for x in range(500, 1600) if pixel(image, x, 926)[3] == 255]
            down = [y + .5 for y in range(850, 1000) if pixel(image, 1050, y)[3] == 255]
            found = [sum(side) / len(side) for side in ([x for x in across if x < 1050], [x for x in across if x > 1050],
                                                        [y for y in down if y < 926], [y for y in down if y > 926])]
            for value, edge in zip(found, edges):
                self.assertAlmostEqual(value, edge, delta=.5)

    def test_a_saved_highlight_without_padding_exports_the_old_box(self):
        from graycut.export_xmeml import _highlight_png
        clip = OverlayClip('a', 'screen', 10, 20, 30, 300, 1, effects=[highlight('h', 12, 14)])
        for pad in (None, [14.5, 6]):
            if pad:
                clip = replace(clip, effects=[{**clip.effects[0], 'pad': pad}])
            tracks = self.xml(overlays=[clip]).findall('./sequence/media/video/track')
            png = (self.root / 'edit highlights' / tracks[2].findtext('clipitem/name')).read_bytes()
            self.assertEqual(png, _highlight_png('fill', [192, 108, 384, 108], 1920, 1080, pad or (40, 20)))

    def test_shown_highlights_keep_the_still_border_steady_between_fades(self):
        tracks = self.xml(overlays=self.highlighted()).findall('./sequence/media/video/track')
        self.assertEqual([len(t.findall('clipitem')) for t in tracks], [1, 2, 1, 1])
        stills = {}
        for track, kind, mode, levels in (
                (tracks[2], 'fill', 'multiply', [('0', '0'), ('6', '100'), ('54', '100'), ('60', '0')]),
                (tracks[3], 'glow', 'normal', [('0', '0'), ('6', '100'), ('54', '100'), ('60', '0')])):
            [item] = track.findall('clipitem')
            name = item.findtext('name')
            self.assertRegex(name, rf'^highlight-{kind}-[0-9a-f]{{12}}\.png$')
            png = (self.root / 'edit highlights' / name).read_bytes()
            self.assertTrue(hashlib.sha256(png).hexdigest().startswith(name[len(f'highlight-{kind}-'):-4]))
            self.assertEqual(item.findtext('file/pathurl'), (self.root / 'edit highlights' / name).resolve().as_uri())
            self.assertEqual([item.findtext(t) for t in ('start', 'end', 'in', 'out', 'alphatype', 'compositemode')],
                             ['90', '150', '0', '60', 'straight', mode])
            keys = item.findall("filter/effect[effectid='opacity']/parameter[parameterid='opacity']/keyframe")
            self.assertEqual([(k.findtext('when'), k.findtext('value')) for k in keys], levels)
            stills[kind] = decode(png)
        fill, glow = stills['fill'], stills['glow']
        target, padding, beyond, far = (768, 324), (374, 324), (360, 324), (346, 324)
        self.assertEqual([pixel(fill, *at) for at in (target, padding)], [(255, 255, 255, 255)] * 2)
        self.assertEqual(pixel(fill, *beyond), (128, 128, 128, 255))
        self.assertEqual([pixel(glow, *at)[3] for at in (target, padding, far)], [0, 0, 0])
        self.assertEqual(pixel(glow, *beyond)[:3], (234, 175, 72))
        self.assertTrue(0 < pixel(glow, *beyond)[3] <= 140)
        self.assertEqual(len(self.stills()), 2)

    def test_a_highlight_pushed_off_frame_by_a_zoom_exports_blank_stills(self):
        hd = replace(self.take, id='hd', is_external=True)
        trimmed = OverlayClip('trimmed', 'hd', 10.6, 20, 48, 282, 1,
                              effects=[zoom('z', 11, 16, (.5, .25, .5, .5)), highlight('h', 10, 11, (.05, .4, .1, .05))])
        tracks = self.xml(overlays=[trimmed], assets={**self.assets, 'hd': hd}).findall('./sequence/media/video/track')
        for track in tracks[2:4]:
            png = (self.root / 'edit highlights' / track.find('clipitem').findtext('name')).read_bytes()
            self.assertFalse(any(any(row[3::4]) for row in decode(png)))

    def test_highlight_tracks_sit_between_v2_and_the_inset_tracks_only_when_shown(self):
        crops = {'take': {'x': .3, 'y': 0, 'width': .4, 'height': .9}}
        for overlays, expected in ((self.highlighted(), ['clipitem-1', 'clipitem-3', 'highlight-fill-1', 'highlight-glow-1', 'inset-spare', 'inset-1']),
                                   (self.overlays, ['clipitem-1', 'clipitem-3', 'inset-spare', 'inset-1'])):
            path = self.root / 'inset.xml'
            write_xmeml(self.segments, self.assets, {}, str(path), overlays=overlays,
                        insets=[InsetAppearance('a1', 60, 120)], inset_crops=crops)
            tracks = ET.parse(path).findall("./project/children/sequence[@id='sequence-main']/media/video/track")
            self.assertEqual([t.find('clipitem').get('id') for t in tracks], expected)

    def test_reexport_never_rewrites_existing_stills(self):
        self.xml(overlays=self.highlighted())
        first = self.stills()
        self.xml(overlays=self.highlighted())
        self.assertEqual(self.stills(), first)
        self.xml(overlays=self.highlighted(rect=(.2, .2, .2, .1)))
        after = self.stills()
        self.assertEqual(len(after), 4)
        self.assertEqual({name: after[name] for name in first}, first)

    def test_server_export_includes_active_overlays(self):
        server = Server(io.StringIO())
        server._last = SimpleNamespace(segments=self.segments, assets=self.assets, span_by_id={}, overlays=self.overlays)
        xml_path, otio_path = self.root / 'server.xml', self.root / 'server.otio'
        server.m_export({'out_xml': str(xml_path), 'out_otio': str(otio_path)})
        self.assertEqual(len(ET.parse(xml_path).findall('./sequence/media/video/track')), 2)
        self.assertEqual(otio.adapters.read_from_file(str(otio_path)).tracks[1].duration().value, 330)

    def test_otio_and_mp4_keep_their_output_and_warn_that_effects_are_omitted(self):
        omitted = {'OTIO export omits zooms and highlights.', 'MP4 export omits zooms and highlights.'}
        server = Server(io.StringIO())
        server._session = SimpleNamespace(project=str(self.root))
        server._last = SimpleNamespace(segments=self.segments, assets=self.assets, span_by_id={}, overlays=self.overlays)
        disabled = [replace(self.overlays[0], effects=[zoom('off', 10, 12, enabled=False)])]
        for overlays, expected in ((self.overlays, set()), (self.highlighted(), omitted), (disabled, set())):
            server._last.overlays = overlays
            otio_warnings = server.m_export({'out_otio': str(self.root / 'with.otio')})['warnings']
            with patch('graycut.render.render', return_value={}) as render:
                mp4_warnings = server._render({'out': str(self.root / 'out.mp4')}).get('warnings', [])
            self.assertEqual(omitted & {*otio_warnings, *mp4_warnings}, expected)
            self.assertEqual(render.call_args.args[:3], (self.segments, self.assets, str(self.root / 'out.mp4')))
            write_otio(self.segments, self.assets, str(self.root / 'without.otio'),
                       overlays=[replace(clip, effects=[]) for clip in overlays])
            self.assertEqual((self.root / 'with.otio').read_bytes(), (self.root / 'without.otio').read_bytes())

    def test_cli_otio_and_mp4_warn_that_effects_are_omitted(self):
        st = SimpleNamespace(spans=[], attempts=[], spoken_by_asset={}, assets=list(self.assets.values()))
        with patch.object(pipeline, 'build_segments', return_value=(st, self.segments, {}, {}, {})), \
             patch.object(pipeline, 'apply_project_edits', return_value=(self.segments, [], self.assets, self.highlighted())), \
             patch.object(pipeline, 'write_diagnostics'), \
             patch('graycut.render.render', return_value={'rendered_frames': 0, 'expected_frames': 0,
                                                         'frame_delta': 0, 'av_sync_seconds': 0}):
            aligned = pipeline.align(None, [], str(self.root / 'cli.xml'), str(self.root / 'cli.otio'),
                                     str(self.root / 'diagnostics'), str(self.root), log=lambda _: None)
            rendered = pipeline.render_cut(None, [], str(self.root / 'cli.mp4'), str(self.root), log=lambda _: None)
        self.assertIn('OTIO export omits zooms and highlights.', aligned['warnings'])
        self.assertIn('MP4 export omits zooms and highlights.', rendered['warnings'])


if __name__ == '__main__':
    unittest.main()
