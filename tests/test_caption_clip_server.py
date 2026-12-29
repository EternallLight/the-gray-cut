import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

from test_caption_clip_xml import prores_clip
from test_sequence_server import Fixture

from graycut.sequences import MAIN
from graycut.server import INVALID_PARAMS, RpcError

NO_CLIP = 'This XML has no caption clip. Export it from the app to add the captions.'


class CaptionClipServerTests(Fixture):
    def setUp(self):
        super().setUp()
        verify = patch('graycut.export_tracks._verify_sources')
        verify.start()
        self.addCleanup(verify.stop)

    def captions(self, on=True, sequence=MAIN):
        self.server.m_sequences_update({'id': sequence, 'captions': {'on': on, 'style': 'default'}})

    def fitting_clip(self, name='captions.mov'):
        reply = self.timeline()
        size = reply['sequence_format']
        frames = max(c['start_frame'] + c['duration_frames'] for c in reply['track_layout']['clips'])
        return prores_clip(self.root, size['width'], size['height'], frames, name)

    def export(self, **params):
        return self.server.m_export({'out_xml': str(self.root / 'out.xml'), 'track_export': True, **params})

    def lanes(self, name='out.xml'):
        return [lane.findtext('name') for lane in ET.parse(self.root / name).findall('./sequence/media/video/track')]

    def refused(self, message, **params):
        with self.assertRaises(RpcError) as caught:
            self.server.m_export(params)
        self.assertEqual(caught.exception.code, INVALID_PARAMS)
        self.assertIn(message, caught.exception.message)

    def test_export_with_captions_on_adds_the_lane(self):
        self.ready()
        self.captions()
        res = self.export(captions_clip=self.fitting_clip())
        self.assertEqual(self.lanes()[-1], 'Captions')
        self.assertNotIn(NO_CLIP, res['warnings'])

    def test_captions_on_without_a_clip_warns(self):
        self.ready()
        self.captions()
        res = self.export()
        self.assertNotIn('Captions', self.lanes())
        self.assertIn(NO_CLIP, res['warnings'])

    def test_a_clip_with_captions_off_is_refused(self):
        self.ready()
        clip = self.fitting_clip()
        self.refused('Captions are off in this sequence.', out_xml=str(self.root / 'out.xml'), captions_clip=clip)
        self.assertFalse((self.root / 'out.xml').exists())
        self.captions()
        self.refused('A caption clip goes with an XML export.', out_srt=str(self.root / 'out.srt'), captions_clip=clip)
        self.assertFalse((self.root / 'out.srt').exists())

    def test_a_stale_clip_is_refused(self):
        self.ready()
        self.captions()
        clip = self.fitting_clip()
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': self.server._last.segments[0].seg_id})
        self.refused('does not match the sequence', out_xml=str(self.root / 'out.xml'), track_export=True, captions_clip=clip)
        self.assertFalse((self.root / 'out.xml').exists())

    def test_subtitles_are_written_as_today(self):
        self.ready()
        written = []
        for on in (False, True):
            self.captions(on)
            srt, transcript = self.root / f'{on}.srt', self.root / f'{on}-transcript.srt'
            self.server.m_export({'out_srt': str(srt), 'out_transcript_srt': str(transcript)})
            written.append((srt.read_bytes(), transcript.read_bytes()))
        self.assertEqual(written[0], written[1])

    def test_tall_sequence_with_captions(self):
        self.screen = self.root / 'screen.mp4'
        self.screen.write_bytes(b'screen')
        self.ready(media=[{'path': str(self.screen), 'role': 'screencast'}])
        short = self.short('Tall', 3)
        self.switch(short)
        self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'place', 'asset_id': 'screen', 'track_id': 'v2', 'start_frame': 30})
        clip = self.fitting_clip('tall captions.mov')
        self.export(captions_clip=clip)
        root = ET.parse(self.root / 'out.xml').getroot()
        self.assertEqual([root.findtext(f'./sequence/media/video/format/samplecharacteristics/{k}') for k in ('width', 'height')],
                         ['1080', '1920'])
        lanes = self.lanes()
        self.assertEqual(lanes[-1], 'Captions')
        self.assertEqual(lanes[0], 'Backdrop')
        self.assertIn('Screencasts', lanes[:lanes.index('Talking head')])


if __name__ == '__main__':
    unittest.main()
