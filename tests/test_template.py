import io
import json
import shutil
import subprocess
import tempfile
import unittest
import wave
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from broll_fixtures import tiny_media
from graycut import chat, template
from graycut.broll_media import register_media
from graycut.export_xmeml import sequence_size
from graycut.server import HistoryError, RpcError, Server
from graycut.tracks import default_layout


class TutorialTests(unittest.TestCase):
    def test_projects_without_a_template_file_keep_their_six_starting_tracks(self):
        tracks = default_layout([], [], {})['tracks']
        self.assertEqual([(t['id'], t['kind'], t['name'], t['required'], t['gain_db']) for t in tracks], [
            ('v1', 'video', 'Talking head', True, 0.0), ('v2', 'video', 'Screencasts', False, 0.0),
            ('v3', 'video', 'Graphics', False, 0.0), ('a1', 'audio', 'Narration', True, 0.0),
            ('a2', 'audio', 'Graphics sound', False, -10.0), ('a3', 'audio', 'Source audio', False, 0.0)])
        self.assertTrue(all(type(t['gain_db']) is float for t in tracks))


class BlankTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.project = self.root / 'project'
        self.project.mkdir()
        (self.project / 'project.json').write_text('{}')
        shutil.copy(template.FOLDER / 'blank.json', self.project / template.FILE)
        self.server = self.opened()

    def opened(self, sequence='main'):
        server = Server(io.StringIO())
        server.m_project_open({'project': str(self.project), 'inputs': [], 'sequence': sequence})
        server._align()
        return server

    def add(self, *names):
        self.server.m_media_add({'paths': [tiny_media(self.root, name) for name in names]})
        return {entry.asset.filename: entry for entry in self.server._last.media.values()}

    def edit(self, **op):
        self.server.m_edits_apply({'kind': 'timeline_edit', **op})

    def clips(self, server=None):
        return [(c['track_id'], c['start_frame'], c['duration_frames'], c['suppressed'])
                for c in (server or self.server)._last.layout['clips']]

    def export(self, **options):
        out = self.root / 'out.xml'
        self.server.m_export({'out_xml': str(out), 'track_export': True, **options})
        return ET.parse(out).getroot(), json.loads(out.with_name('out finishing.json').read_text())

    def test_clips_go_from_the_media_list_to_an_export_without_a_script_or_takes(self):
        self.assertEqual([t['id'] for t in self.server.m_timeline_get({})['track_layout']['tracks']], ['v1', 'v2', 'a1', 'a2'])
        with self.assertRaisesRegex(RpcError, 'Add a clip first'):
            self.export()
        with wave.open(str(self.root / 'music.wav'), 'wb') as sound:
            sound.setparams((1, 2, 16000, 0, 'NONE', ''))
            sound.writeframes(bytes(64000))
        self.server.m_media_add({'paths': [str(self.root / 'music.wav')]})
        media = self.add('holiday.mp4', 'my-intro.mp4')
        self.assertEqual({name: entry.role for name, entry in media.items()},
                         {'music.wav': 'audio', 'holiday.mp4': 'video', 'my-intro.mp4': 'video'})
        self.edit(action='place', asset_id=media['holiday.mp4'].asset.id, track_id='v1', start_frame=0)
        self.edit(action='place', asset_id=media['my-intro.mp4'].asset.id, track_id='v2', start_frame=90)
        self.edit(action='place', asset_id=media['music.wav'].asset.id, track_id='a2', start_frame=0)
        first = next(c['id'] for c in self.server._last.layout['clips'] if c['track_id'] == 'v1')
        self.edit(action='split_clips', clip_ids=[first], at_frame=30)
        placed = self.clips()
        self.assertEqual(sorted(placed), [('a1', 0, 30, False), ('a1', 30, 60, False), ('a1', 90, 90, False), ('a2', 0, 60, False),
                                          ('v1', 0, 30, False), ('v1', 30, 60, False), ('v2', 90, 90, False)])
        source = self.server.m_screen_text_sources({})['sources'][0]
        self.server.m_screen_text_save({'asset_id': source['asset_id'], 'source_sha256': source['sha256'],
                                        'start_s': 0, 'end_s': 1, 'hits': []})
        self.assertEqual(len(self.server.m_screen_text_sources({})['sources']), 2)
        root, report = self.export(finishing_kit='/no/such/kit.json')
        self.assertEqual({item.findtext('enabled') for item in root.iter('clipitem')}, {'TRUE'})
        self.assertEqual((report['presets'], report['notes'], {track['role'] for track in report['tracks']}),
                         ({}, [], {'video', 'audio'}))
        self.assertEqual(self.clips(self.opened()), placed)

    def test_the_timeline_tells_the_real_facts_of_each_file(self):
        rates = {'film.mp4': (24, 1), 'camera.mp4': (30000, 1001), 'phone.mp4': (60, 1), 'sound.wav': None}
        for name, rate in rates.items():
            source = f'color=s=32x32:r={rate[0]}/{rate[1]}:d=2' if rate else 'sine=duration=2'
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', source, str(self.root / name)], check=True)
        self.server.m_media_add({'paths': [str(self.root / name) for name in rates]})
        media = {entry.asset.filename: entry.asset for entry in self.server._last.media.values()}
        for index, (name, rate) in enumerate(rates.items()):
            self.edit(action='place', asset_id=media[name].id, track_id='v1' if rate else 'a1', start_frame=index * 90)
        assets = {asset['filename']: asset for asset in self.server.m_timeline_get({})['assets'].values()}
        self.assertEqual({name: (assets[name]['fps']['num'], assets[name]['fps']['den']) for name, rate in rates.items() if rate},
                         {name: rate for name, rate in rates.items() if rate})
        self.assertEqual((assets['sound.wav']['width'], assets['sound.wav']['height']), (0, 0))
        self.assertEqual({name: asset['duration_s'] for name, asset in assets.items()},
                         {name: asset.duration_s for name, asset in media.items()})

    def test_clips_can_be_moved_and_pasted_onto_the_first_video_track(self):
        media = self.add('holiday.mp4')
        self.edit(action='place', asset_id=media['holiday.mp4'].asset.id, track_id='v2', start_frame=0)
        clip = next(c['id'] for c in self.server._last.layout['clips'] if c['kind'] == 'video')
        self.edit(action='move_clips', clip_ids=[clip], delta_frames=0, track_targets={clip: 'v1'})
        copied = self.server.m_clipboard_copy({'clip_ids': [clip], 'expected_revision': self.server._session.history.revision})
        self.edit(action='paste_clips', snapshot=copied, start_frame=200)
        self.assertEqual([c[:2] for c in self.clips() if c[0][0] == 'v'], [('v1', 0), ('v1', 200)])

    def test_files_of_other_templates_are_refused(self):
        with self.assertRaises(RpcError):
            self.server.m_media_add({'paths': [tiny_media(self.root, 'screen.mp4')], 'role': 'screencast'})
        with self.assertRaises(ValueError):
            register_media([tiny_media(self.root, 'holiday.mp4')], 'video', {}, 30)

    def test_every_track_can_be_deleted(self):
        media = self.add('holiday.mp4')
        self.edit(action='place', asset_id=media['holiday.mp4'].asset.id, track_id='v2', start_frame=0)
        self.edit(action='remove_track', track_id='v1')
        self.assertEqual([t['id'] for t in self.opened()._last.layout['tracks']], ['v2', 'a1', 'a2'])

    def test_a_sequence_of_any_size_is_an_ordinary_sequence(self):
        media = self.add('phone.mp4')
        for shape, size in (({'shape': 'tall'}, ['1080', '1920']), ({'width': 1080, 'height': 1920}, ['1080', '1920']),
                            ({'width': 1280, 'height': 720}, ['1280', '720'])):
            with self.subTest(shape):
                made = self.server.m_sequences_create({'name': 'Tall', **shape})['sequence']['id']
                self.server.m_sequences_open({'id': made})
                self.edit(action='place', asset_id=media['phone.mp4'].asset.id, track_id='v1', start_frame=0)
                self.assertNotIn('tall', self.server.m_timeline_get({}))
                self.assertIsNone(self.server._shorts_layout())
                self.assertFalse(any('shorts_layout' in row for row in self.server.m_sequences_list({})['sequences']))
                root, report = self.export()
                self.assertEqual([root.findtext(f'.//format/samplecharacteristics/{side}') for side in ('width', 'height')], size)
                self.assertEqual({item.findtext('enabled') for item in root.iter('clipitem')}, {'TRUE'})
                self.assertEqual([track['role'] for track in report['tracks']], ['video', 'video', 'audio', 'audio'])

    def timeline_with_lost_file(self, name, sequence='main'):
        self.server = self.opened(sequence)
        timeline = self.server.m_timeline_get({})
        problems = {asset['filename']: asset['problem'] for asset in timeline['assets'].values() if asset['problem']}
        sounds = [{'id': clip['asset_id'], 'kind': 'external'} for clip in timeline['track_layout']['clips'] if clip['kind'] == 'audio']
        ready = {timeline['assets'][aid]['filename'] for aid in self.server.m_audio_prepare({'assets': sounds})['paths']}
        self.assertEqual(ready, {'one.mp4', 'two.mp4', 'music.wav'} - {name})
        return problems, timeline.get('lost_files')

    def test_a_project_with_a_lost_file_opens_edits_and_refuses_to_export_until_the_clip_is_deleted(self):
        with wave.open(str(self.root / 'music.wav'), 'wb') as sound:
            sound.setparams((1, 2, 16000, 0, 'NONE', ''))
            sound.writeframes(bytes(96000))
        self.server.m_media_add({'paths': [tiny_media(self.root, 'one.mp4'), tiny_media(self.root, 'two.mp4', color='red'),
                                           tiny_media(self.root, 'silent.mp4', audio=False), str(self.root / 'music.wav')]})
        ids = {entry.asset.filename: entry.asset.id for entry in self.server._last.media.values()}
        tall = self.server.m_sequences_create({'name': 'Tall', 'shape': 'tall'})['sequence']['id']
        placed = {}
        for sequence in ('main', tall):
            self.server = self.opened(sequence)
            for name, track, start in (('one.mp4', 'v1', 0), ('two.mp4', 'v1', 90), ('silent.mp4', 'v1', 180), ('music.wav', 'a2', 0)):
                self.edit(action='place', asset_id=ids[name], track_id=track, start_frame=start)
            placed[sequence] = self.clips()
        away = self.root / 'away'
        for name in ids:
            for problem, folder in (('missing', False), ('missing', True), ('changed', False)):
                for sequence in placed:
                    with self.subTest(name=name, problem=problem, folder=folder, sequence=sequence):
                        source = self.root / name
                        source.rename(away)
                        if folder:
                            source.mkdir()
                        if problem == 'changed':
                            source.write_bytes(b'another file')
                        try:
                            text = (f'Cannot export. These files are missing: {name}. Put them back, or delete their clips.'
                                    if problem == 'missing' else
                                    f'Cannot export. These files have changed: {name}. Put the old files back, or delete their clips.')
                            self.assertEqual(self.timeline_with_lost_file(name, sequence), ({name: problem}, text))
                            self.assertEqual(self.clips(), placed[sequence])
                            out = str(self.root / 'out.mp4')
                            for refused in (self.export, lambda: self.export(resolve=True),
                                            lambda: self.server.m_render_preflight({'out': out, 'asset_ids': [ids[name]]})):
                                with self.assertRaises(RpcError) as raised:
                                    refused()
                                self.assertEqual(raised.exception.message, text)
                            other = 'two.mp4' if name == 'one.mp4' else 'one.mp4'
                            clip = next(c for c in self.server._last.layout['clips'] if c['asset_id'] == ids[other] and c['kind'] == 'video')
                            self.edit(action='split_clips', clip_ids=[clip['id']], at_frame=clip['start_frame'] + 30)
                            self.server._move_history(-1)
                            self.assertEqual(self.clips(), placed[sequence])
                            self.edit(action='delete_clips', clip_ids=[c['id'] for c in self.server._last.layout['clips'] if c['asset_id'] == ids[name]])
                            self.assertNotIn('lost_files', self.server.m_timeline_get({}))
                            self.export()
                            self.server._move_history(-1)
                            self.assertEqual(self.clips(), placed[sequence])
                        finally:
                            if folder:
                                source.rmdir()
                            away.replace(source)
                        self.assertEqual(self.timeline_with_lost_file(None, sequence), ({}, None))
                        self.assertEqual(self.clips(), placed[sequence])
                        self.export()

    def test_a_hidden_vertical_clip_does_not_decide_the_size(self):
        entry = self.add('holiday.mp4')['holiday.mp4']
        tall, wide = (replace(entry.asset, id=name, width=w, height=h) for name, w, h in (('tall', 1080, 1920), ('wide', 1920, 1080)))
        self.assertEqual(sequence_size({'tall': tall, 'wide': wide}, [replace(entry, asset=wide)]), (1920, 1080))

    def test_a_hidden_clip_does_not_decide_the_size_of_an_export_or_a_new_sequence(self):
        self.server.m_media_add({'paths': [tiny_media(self.root, 'tall.mp4', size='36x64'), tiny_media(self.root, 'wide.mp4', size='64x36')]})
        media = {entry.asset.filename: entry for entry in self.server._last.media.values()}
        self.server.m_media_hide({'media_id': media['tall.mp4'].id})
        self.edit(action='place', asset_id=media['wide.mp4'].asset.id, track_id='v1', start_frame=0)
        root, _ = self.export()
        self.assertEqual([root.findtext(f'.//format/samplecharacteristics/{side}') for side in ('width', 'height')], ['64', '36'])
        for made in (self.server.m_sequences_duplicate({'id': 'main'}), self.server.m_sequences_create({'name': 'Wide', 'shape': 'wide'})):
            self.assertEqual((made['sequence']['width'], made['sequence']['height']), (64, 36))

    def test_review_shows_private_text_but_no_pacing_advice_or_left_out_lines(self):
        asset = self.add('holiday.mp4')['holiday.mp4'].asset
        for start in (0, 1000):
            self.edit(action='place', asset_id=asset.id, track_id='v1', start_frame=start)
        self.server.m_screen_text_save({'asset_id': asset.id, 'source_sha256': asset.sha256, 'start_s': 0, 'end_s': 3, 'hits': [
            {'kind': 'email', 'start_s': 1, 'end_s': 2, 'box': {'x': 0, 'y': 0, 'width': 0.5, 'height': 0.5}}]})
        found = self.server.m_review_get({})
        self.assertEqual(([item['key'].split(':')[0] for item in found['items']], found['cut_numbers']), (['private-text'] * 2, ''))
        with self.assertRaisesRegex(RpcError, 'not in the Review list'):
            self.server.m_edits_apply({'kind': 'put_back', 'key': f'extra-line:{asset.sha256[:12]}:0.000'})

    def test_the_chat_knows_that_there_is_no_talking_head(self):
        tutorial = SimpleNamespace(_has=lambda kind: kind in template.TUTORIAL['files'], _features={'graphics_jobs', 'render_graphics'})
        self.server._features = tutorial._features
        self.assertNotIn(chat.NO_TAKES, chat.instructions(tutorial))
        self.assertEqual(chat._kinds(tutorial), (*chat.OFFERED_KINDS, 'render_graphics'))
        self.assertTrue(chat.instructions(self.server).endswith(chat.NO_TAKES))
        self.assertEqual(chat._kinds(self.server), ('export_xml',))
        tools = {spec['name']: spec for spec in chat.offered_tools(self.server)}
        self.assertFalse(tools.keys() & {*chat.GRAPHICS_TOOLS, *chat.SCENE_TOOLS, 'set_lexicon'})
        self.assertEqual(tools['offer_job']['inputSchema']['properties'], {'kind': {'type': 'string', 'enum': ['export_xml']}})

    def test_a_template_file_that_cannot_be_used_stops_the_project_from_opening(self):
        blank = json.loads((template.FOLDER / 'blank.json').read_text())
        track = blank['tracks'][0]
        for reason, text in (('Expecting', '{'), ('newer version', json.dumps({**blank, 'version': 2})),
                             ('tracks', json.dumps({**blank, 'tracks': [track, track]})),
                             *(('tracks', json.dumps({**blank, 'tracks': [{**track, **wrong}]})) for wrong in (
                                 {'gain_db': 'loud'}, {'gain_db': 40}, {'gain_db': float('nan')}, {'id': ''}, {'id': 1},
                                 {'kind': 'text'}, {'name': 1})),
                             ('kinds of files', json.dumps({**blank, 'files': ['video', 'slides']})),
                             ('kinds of files', json.dumps({**blank, 'files': ['audio']}))):
            with self.subTest(text[-40:]):
                (self.project / template.FILE).write_text(text)
                with self.assertRaisesRegex(HistoryError, f'Cannot read .*{template.FILE}: .*{reason}'):
                    self.opened()
        (self.project / template.FILE).unlink()
        (self.project / template.FILE).symlink_to(self.root / 'gone.json')
        with self.assertRaisesRegex(HistoryError, 'Cannot read'):
            self.opened()


if __name__ == '__main__':
    unittest.main()
