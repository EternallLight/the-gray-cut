import io
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from graycut import ingest
from graycut.export_screencasts import transcripts_text
from graycut.models import SpokenToken
from graycut.server import RpcError, Server
from broll_fixtures import tiny_media


class ScreencastExportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        ingest._external_cache.clear()
        self.addCleanup(ingest._external_cache.clear)
        self.loud = tiny_media(self.root)
        self.silent = tiny_media(self.root, 'silent.mp4', False)
        self.out = self.root / 'p.thegraycut' / 'exports' / 'screencasts.txt'
        self.failure = None
        transcriber = patch('graycut.asr.transcribe', side_effect=self.transcribe)
        transcriber.start()
        self.addCleanup(transcriber.stop)

    def transcribe(self, asset_id, *args, **kwargs):
        if self.failure:
            raise RuntimeError(self.failure)
        text = 'Ponytail' if 'Ponytail' in kwargs.get('vocab', ()) else 'pointy tail'
        return [SpokenToken(0, asset_id, .1, .3, text, .9)], [[.1, .3]]

    def open(self, vocabulary='Ponytail', media=None, project='p.thegraycut', prepare=True):
        media = (self.loud, self.silent) if media is None else media
        server = Server(io.StringIO())
        server.m_project_open({'project': str(self.root / project), 'inputs': [], 'vocabulary': vocabulary,
                               'media': [{'path': path, 'role': 'screencast'} for path in media]})
        self.summary = server._align()
        if prepare:
            server._prepare_media({'media_ids': [m['id'] for m in server.m_media_list({})['media']]})
        return server

    def export(self, server, out=None):
        return server.m_export({'out_screencasts': str(out or self.out)})

    def test_format_gives_one_block_per_screencast_with_timed_lines(self):
        def status(readiness, words=(), error=None):
            return {'readiness': readiness, 'error': error,
                    'words': [{'text': text, 'start': start, 'end': end} for text, start, end in words]}
        screencasts = [
            (SimpleNamespace(filename='screen.mp4', duration_s=75.5),
             status('ready', [(' Hello', 0.4, 0.9), (' there.', 1.0, 1.5), (' Ponytail', 2.0, 2.4),
                              (' is', 2.5, 2.9), (' here', 4.0, 4.5), (' Done!', 61.2, 61.9)])),
            (SimpleNamespace(filename='long.mov', duration_s=3725), status('ready', [('Late.', 3700.0, 3700.5)])),
            (SimpleNamespace(filename='silent.mp4', duration_s=3), status('no_audio')),
            (SimpleNamespace(filename='broken.mp4', duration_s=20), status('failed', error='quota exceeded')),
            (SimpleNamespace(filename='gone.mp4', duration_s=20), status('missing')),
            (SimpleNamespace(filename='quiet.mp4', duration_s=20), status('ready')),
        ]
        self.assertEqual(transcripts_text(screencasts), (
            'Screencast transcripts from The Gray Cut. Times count from the start of each file.\n'
            '\n'
            '## screen.mp4 (1:15)\n'
            '[0:00] Hello there.\n'
            '[0:02] Ponytail is\n'
            '[0:04] here\n'
            '[1:01] Done!\n'
            '\n'
            '## long.mov (1:02:05)\n'
            '[1:01:40] Late.\n'
            '\n'
            '## silent.mp4 (0:03)\n'
            '(no sound, so no transcript)\n'
            '\n'
            '## broken.mp4 (0:20)\n'
            '(transcription failed: quota exceeded)\n'
            '\n'
            '## gone.mp4 (0:20)\n'
            '(source file is missing, so no transcript)\n'
            '\n'
            '## quiet.mp4 (0:20)\n'
            '(no speech found)\n'))

    def test_format_keeps_a_word_without_a_leading_space_joined_to_the_one_before(self):
        words = [(' RTK', 0.2, 0.5), (' cost', 0.6, 0.9), (' 15', 1.0, 1.3), ('.39.', 1.3, 1.7)]
        screencast = (SimpleNamespace(filename='screen.mp4', duration_s=5),
                      {'readiness': 'ready', 'error': None,
                       'words': [{'text': text, 'start': start, 'end': end} for text, start, end in words]})
        self.assertIn('[0:00] RTK cost 15.39.\n', transcripts_text([screencast]))

    def test_project_with_only_screencasts_and_no_script_opens(self):
        server = self.open(prepare=False)
        self.assertEqual(self.summary['takes'], 0)
        self.assertEqual(self.summary['segments'], 0)
        self.assertEqual(server.m_script_get({})['source'], 'auto')
        self.assertEqual([(m['asset']['filename'], m['readiness']) for m in server.m_media_list({})['media']],
                         [('screen.mp4', 'pending'), ('silent.mp4', 'no_audio')])

    def test_export_waits_for_transcription(self):
        with self.assertRaises(RpcError) as caught:
            self.export(self.open(prepare=False))
        self.assertEqual(caught.exception.message, '1 screencast is still being transcribed. Export again when it is ready.')
        self.assertFalse(self.out.exists())

    def test_export_writes_one_block_per_screencast(self):
        self.assertEqual(self.export(self.open()), {'screencasts': str(self.out)})
        text = self.out.read_text()
        self.assertTrue(text.startswith('Screencast transcripts from The Gray Cut.'))
        self.assertIn('\n\n## screen.mp4 (0:03)\n[0:00] Ponytail\n', text)
        self.assertTrue(text.endswith('\n\n## silent.mp4 (0:03)\n(no sound, so no transcript)\n'))

    def test_dictionary_term_reaches_the_exported_text(self):
        self.export(self.open('Ponytail'))
        self.assertIn('[0:00] Ponytail', self.out.read_text())
        plain = self.root / 'plain.txt'
        self.export(self.open('', project='q.thegraycut'), plain)
        self.assertIn('[0:00] pointy tail', plain.read_text())

    def test_failed_transcription_is_written_as_a_note_and_warned(self):
        self.failure = 'quota exceeded'
        reply = self.export(self.open())
        self.assertEqual(reply['warnings'], ['screen.mp4 has no transcript: quota exceeded'])
        self.assertIn('## screen.mp4 (0:03)\n(transcription failed: quota exceeded)\n', self.out.read_text())

    def test_missing_source_is_written_as_a_note_and_warned(self):
        server = self.open()
        os.remove(self.loud)
        reply = self.export(server)
        self.assertEqual(reply['warnings'], ['screen.mp4 has no transcript: Source is missing'])
        self.assertIn('## screen.mp4 (0:03)\n(source file is missing, so no transcript)\n', self.out.read_text())

    def test_silent_screencasts_alone_export_without_a_warning(self):
        self.assertEqual(self.export(self.open(media=(self.silent,))), {'screencasts': str(self.out)})
        self.assertIn('(no sound, so no transcript)', self.out.read_text())

    def test_hidden_screencast_is_left_out(self):
        server = self.open()
        silent = next(m['id'] for m in server.m_media_list({})['media'] if m['asset']['filename'] == 'silent.mp4')
        server.m_media_hide({'media_id': silent})
        self.assertEqual(self.export(server), {'screencasts': str(self.out)})
        self.assertIn('## screen.mp4', self.out.read_text())
        self.assertNotIn('silent.mp4', self.out.read_text())

    def test_project_without_screencasts_is_refused(self):
        with self.assertRaises(RpcError) as caught:
            self.export(self.open(media=()))
        self.assertEqual(caught.exception.message, 'Add a screencast first')
        self.assertFalse(self.out.exists())


if __name__ == '__main__':
    unittest.main()
