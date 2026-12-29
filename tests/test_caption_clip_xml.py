import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from broll_fixtures import tiny_media
from test_tall_layout import assets as tall_assets, framing, layout_with_panels

from graycut.broll_inset import InsetAppearance
from graycut.broll_timeline import OverlayClip
from graycut.export_tracks import write_tracks
from graycut.ingest import external_asset
from graycut.models import EditSegment
from graycut.tall import tall_facts
from graycut.tracks import default_layout


def prores_clip(directory, width, height, frames, name=None):
    path = Path(directory) / (name or f'captions {width}x{height} {frames}.mov')
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'color=c=black@0.0:s={width}x{height}:r=30',
                    '-frames:v', str(frames), '-vf', 'format=yuva444p10le', '-c:v', 'prores_ks', '-profile:v', '4444',
                    str(path)], check=True, stdout=subprocess.DEVNULL)
    return str(path)


def bare(lanes):
    for lane in lanes:
        lane.tail = None
    return [ET.tostring(lane) for lane in lanes]


def video_lanes(root):
    return root.findall('./sequence/media/video/track')


class CaptionClipXmlTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        take = external_asset(tiny_media(self.root, 'take.mp4', channels=2))
        self.screen = external_asset(tiny_media(self.root, 'screen.mp4', audio=False))
        self.assets = {a.id: a for a in (take, self.screen)}
        self.segments = [EditSegment(take.id, None, 0, 3, 0, 0, 1, seg_id='take', kind='speech')]
        self.layout = default_layout(self.segments, [OverlayClip('screen', self.screen.id, 0, 3, 0, 90, 1)], self.assets)

    def write(self, name, **kwargs):
        path = self.root / name
        write_tracks(self.layout, self.segments, self.assets, path, name='Edit', **kwargs)
        return path

    def test_captions_lane_is_the_top_video_track(self):
        clip = prores_clip(self.root, 32, 32, 90)
        root = ET.parse(self.write('captions.xml', captions=clip)).getroot()
        plain = ET.parse(self.write('plain.xml', captions=None)).getroot()
        lanes = video_lanes(root)
        self.assertEqual(lanes[-1].findtext('name'), 'Captions')
        items = lanes[-1].findall('clipitem')
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual([item.findtext(k) for k in ('start', 'end', 'in', 'out', 'alphatype', 'compositemode')],
                         ['0', '90', '0', '90', 'straight', 'normal'])
        self.assertIsNone(item.find('filter'))
        self.assertEqual(item.findtext('file/pathurl'), Path(clip).resolve().as_uri())
        self.assertEqual(bare(lanes[:-1]), bare(video_lanes(plain)))
        self.assertEqual(bare(root.findall('./sequence/media/audio/track')), bare(plain.findall('./sequence/media/audio/track')))
        self.assertEqual(len(root.findall('.//link')), len(plain.findall('.//link')))

    def test_no_captions_writes_the_same_bytes(self):
        self.assertEqual(self.write('none.xml', captions=None).read_bytes(), self.write('bare.xml').read_bytes())

    def test_a_clip_that_does_not_fit_is_refused(self):
        sound = self.root / 'tone.wav'
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=3', str(sound)],
                       check=True, stdout=subprocess.DEVNULL)
        misfits = [prores_clip(self.root, 32, 32, 89), prores_clip(self.root, 32, 32, 91), prores_clip(self.root, 64, 32, 90)]
        for clip in [*misfits, str(self.root / 'missing.mov'), str(sound)]:
            with self.subTest(clip=clip):
                with self.assertRaises(ValueError) as refused:
                    self.write('refused.xml', captions=clip)
                if clip in misfits:
                    self.assertIn('does not match the sequence', str(refused.exception))
                self.assertFalse((self.root / 'refused.xml').exists())

    def test_captions_sit_above_highlight_lanes(self):
        clip = prores_clip(self.root, 32, 32, 90)
        effects = [dict(start_frame=0, end_frame=90, multiply=self.screen.path, glow=self.screen.path)]
        lanes = video_lanes(ET.parse(self.write('effects.xml', effect_media=effects, captions=clip)).getroot())
        self.assertEqual([lane.find('clipitem').get('id') for lane in lanes[-3:]], ['focus-multiply-0', 'focus-glow-0', 'captions-1'])
        self.assertEqual(lanes[-1].findtext('name'), 'Captions')

    def test_captions_sit_above_the_inset(self):
        take = next(a for a in self.assets.values() if a is not self.screen)
        clip = prores_clip(self.root, take.width, take.height, 90)
        root = ET.parse(self.write('inset.xml', captions=clip, insets=[InsetAppearance('a1', 0, 90)],
                                   inset_crops={take.id: dict(x=0.25, y=0.1, width=0.5, height=0.8)})).getroot()
        main = next(s for s in root.iter('sequence') if s.get('id') == 'sequence-main')
        ids = [[c.get('id') for c in lane.findall('clipitem')] for lane in main.findall('./media/video/track')]
        self.assertEqual(ids[-3:], [['inset-spare'], ['inset-1'], ['captions-1']])
        self.assertEqual(main.findall('./media/video/track')[-1].findtext('name'), 'Captions')


class TallCaptionClipXmlTests(unittest.TestCase):
    def test_tall_captions_sit_above_the_face_card(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root_dir = Path(temp.name)
        with patch('graycut.export_tracks._verify_sources'):
            assets = tall_assets()
            layout = layout_with_panels()
            layout['clips'] = [c for c in layout['clips'] if 'muted' not in c['id']]
            segments = [EditSegment('1', 1, 0, 10, 0, 0, 1, seg_id='a'), EditSegment('1', 2, 10, 30, 0, 0, 1, seg_id='b')]
            frames = max(c['start_frame'] + c['duration_frames'] for c in layout['clips'])
            path = root_dir / 'tall.xml'
            write_tracks(layout, segments, assets, path, size=(1080, 1920), tall=tall_facts(layout, assets, framing()),
                         captions=prores_clip(root_dir, 1080, 1920, frames))
        root = ET.parse(path).getroot()
        self.assertEqual([lane.findtext('name') for lane in video_lanes(root)],
                         ['Backdrop', 'Screencasts', 'Graphics', 'Off', 'Talking head', 'Captions'])
        self.assertEqual(root.findtext('./sequence/media/video/format/samplecharacteristics/width'), '1080')
        self.assertEqual(root.findtext('./sequence/media/video/format/samplecharacteristics/height'), '1920')
        where = {c.get('id'): (kind, t, n) for kind in ('video', 'audio')
                 for t, lane in enumerate(root.findall(f'./sequence/media/{kind}/track'), 1)
                 for n, c in enumerate(lane.findall('clipitem'), 1)}
        links = root.findall('.//clipitem/link')
        self.assertTrue(links)
        for link in links:
            self.assertEqual(where[link.findtext('linkclipref')],
                             (link.findtext('mediatype'), int(link.findtext('trackindex')), int(link.findtext('clipindex'))))


if __name__ == '__main__':
    unittest.main()
