import hashlib
import io
import json
import tempfile
import threading
import unittest
import wave
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from broll_fixtures import tiny_media
from graycut import broll_media, footage_map, ingest
from graycut.ai_edit import EditRun
from graycut.broll_run import load_settings, save_settings, switched_off
from graycut.cli import main
from graycut.edits import EditHistory, load_history, save_history
from graycut.models import Asset, SpokenToken
from graycut.server import BUSY, INVALID_PARAMS, RpcError, Server
from graycut.source import save_generation
from test_footage_map import FootageCase, Stub, good, never


def switch(project, media_id, enabled):
    settings = load_settings(project)
    off = [item for item in settings.get('screencasts_off', []) if item != media_id]
    save_settings(project, {**settings, 'screencasts_off': off if enabled else [*off, media_id]})


class MappingTests(FootageCase):
    def setUp(self):
        super().setUp()
        self.other = self.screencast('other.mp4', color='red')

    def test_a_switched_off_file_is_not_mapped_and_has_no_map(self):
        switch(self.project, self.other.id, False)
        stub = Stub()
        result = self.map(stub, self.entry, self.other)
        self.assertEqual(stub.calls, [(0.0, 1.0), (1.0, 2.0), (2.0, 3.0)])
        self.assertEqual([(item['media_id'], item['state'], item['done_s'], item['error']) for item in result['files']],
                         [(self.entry.id, 'mapped', 3.0, None), (self.other.id, 'off', 0, None)])
        self.assertFalse(footage_map.map_path(self.project, self.other.asset)[0].exists())
        self.assertEqual(list(self.maps(self.entry, self.other)), [self.entry.asset.id])
        plan = footage_map.estimate(self.project, [self.entry, self.other])
        self.assertEqual((plan['screencasts'], plan['stretches']), (0, 0))

    def test_a_map_made_before_the_switch_is_hidden_and_comes_back_without_a_run(self):
        self.map(Stub(), self.entry, self.other)
        switch(self.project, self.other.id, False)
        self.assertEqual(list(self.maps(self.entry, self.other)), [self.entry.asset.id])
        self.assertTrue(footage_map.map_path(self.project, self.other.asset)[0].exists())
        switch(self.project, self.other.id, True)
        self.assertEqual(set(self.maps(self.entry, self.other)), {self.entry.asset.id, self.other.asset.id})
        self.assertEqual(self.map(never, self.entry, self.other)['sessions'], 0)

    def test_a_file_switched_off_during_a_run_gets_no_new_session(self):
        def act(number, call, lo, hi, options):
            good(call, lo, hi)
            if number == 1:
                switch(self.project, self.entry.id, False)

        stub = Stub(act)
        result = self.map(stub, self.entry, self.other)
        self.assertEqual(stub.calls, [(0.0, 1.0), (0.0, 1.0), (1.0, 2.0), (2.0, 3.0)])
        self.assertEqual([(item['state'], item['error']) for item in result['files']], [('off', None), ('mapped', None)])
        self.assertEqual((result['error'], result['sessions']), (None, 4))
        switch(self.project, self.entry.id, True)
        self.assertEqual(self.state(), {'state': 'partial', 'done_s': 1.0})

    def test_sessions_already_running_for_a_file_that_is_switched_off_finish_and_are_saved(self):
        self.settings(PARALLEL=2)
        both = threading.Barrier(2)

        def act(number, call, lo, hi, options):
            both.wait(10)
            if number == 1:
                switch(self.project, self.entry.id, False)
            good(call, lo, hi)

        stub = Stub(act)
        result = self.map(stub)
        self.assertEqual((sorted(stub.calls), result['sessions'], result['error']), ([(0.0, 1.0), (1.0, 2.0)], 2, None))
        self.assertEqual(result['files'][0]['state'], 'off')
        self.assertEqual(self.maps(), {})
        switch(self.project, self.entry.id, True)
        self.assertEqual(self.state(), {'state': 'partial', 'done_s': 2.0})

    def test_the_command_obeys_a_switch_that_a_server_writes_during_its_run(self):
        broll_media.seed_media(self.project, [self.entry, self.other])
        server = Server(io.StringIO())
        server.m_project_open({'project': self.project, 'inputs': []})

        def act(number, call, lo, hi, options):
            good(call, lo, hi)
            if number == 1:
                server._dispatch({'id': 1, 'method': 'media.enable', 'params': {'media_id': self.entry.id, 'enabled': False}})

        stub, out = Stub(act), io.StringIO()
        with patch('graycut.footage_map.run_provider', side_effect=stub), redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = main(['footage-map', '--project', self.project])
        self.assertEqual(stub.calls, [(0.0, 1.0), (0.0, 1.0), (1.0, 2.0), (2.0, 3.0)])
        self.assertEqual((code, out.getvalue().splitlines()), (0, [
            'screen.mp4: off, 0 of 3 s', 'other.mp4: mapped, 3 of 3 s', '4 sessions, $0.04, 0 s']))


class ServerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.project = str(self.root / 'p.thegraycut')
        ingest._external_cache.clear()
        self.addCleanup(ingest._external_cache.clear)
        self.transcribed = []
        transcriber = patch('graycut.asr.transcribe', side_effect=self.transcribe)
        transcriber.start()
        self.addCleanup(transcriber.stop)
        self.server = Server(io.StringIO())
        self.server.m_project_open({'project': self.project, 'inputs': [], 'media': [
            {'path': tiny_media(self.root), 'role': 'screencast'},
            {'path': tiny_media(self.root, 'other.mp4', color='red'), 'role': 'screencast'},
            {'path': tiny_media(self.root, 'intro.mp4', color='green'), 'role': 'intro'}]})
        self.server._align()
        self.screen, self.other, self.intro = (self.rows()[name]['id'] for name in ('screen.mp4', 'other.mp4', 'intro.mp4'))

    def transcribe(self, asset_id, *args, **kwargs):
        self.transcribed.append(asset_id)
        return [SpokenToken(0, asset_id, .1, .3, 'Hello.', .9)], [[.1, .3]]

    def rows(self, reply=None):
        return {row['asset']['filename']: row for row in (reply or self.server.m_media_list({}))['media']}

    def enable(self, media_id, enabled):
        return self.rows(self.server.m_media_enable({'media_id': media_id, 'enabled': enabled}))

    def test_media_enable_stores_the_switch_and_the_media_list_shows_it(self):
        self.assertEqual(self.server._methods['media.enable'], (self.server.m_media_enable, False))
        self.assertIn('media.enable', Server._MUTATORS)
        self.assertEqual({name: row['enabled'] for name, row in self.rows().items()},
                         {'screen.mp4': True, 'other.mp4': True, 'intro.mp4': True})
        revision = load_history(self.project).revision
        rows = self.enable(self.other, False)
        self.assertEqual(load_history(self.project).revision, revision)
        self.assertEqual((rows['screen.mp4']['enabled'], rows['other.mp4']['enabled'], rows['intro.mp4']['enabled']),
                         (True, False, True))
        self.assertEqual((rows['screen.mp4']['footage_map'], rows['other.mp4']['footage_map']),
                         ({'state': 'none', 'done_s': 0}, None))
        self.assertEqual(json.loads((Path(self.project) / 'broll.json').read_text())['screencasts_off'], [self.other])
        self.enable(self.other, False)
        self.assertEqual(load_settings(self.project)['screencasts_off'], [self.other])
        self.assertTrue(self.enable(self.other, True)['other.mp4']['enabled'])
        self.assertEqual(load_settings(self.project)['screencasts_off'], [])

    def test_media_enable_refuses_what_is_not_a_screencast_in_the_bin(self):
        for params in ({'media_id': 'nowhere', 'enabled': False}, {'media_id': self.intro, 'enabled': False},
                       {'media_id': self.other, 'enabled': 'no'}, {'enabled': False}, {'media_id': [self.other], 'enabled': False}):
            with self.assertRaises(RpcError, msg=params) as refused:
                self.server.m_media_enable(params)
            self.assertEqual(refused.exception.code, INVALID_PARAMS)
        self.assertEqual(switched_off(self.project), set())

    def test_saving_fill_settings_keeps_the_switches(self):
        self.enable(self.other, False)
        saved = self.server.m_broll_settings_save({'notes': 'Prefer the terminal', 'selected_section_ids': []})
        self.assertEqual((saved['notes'], saved['screencasts_off']), ('Prefer the terminal', [self.other]))
        self.server.m_broll_settings_save({'notes': '', 'selected_section_ids': [], 'screencasts_off': []})
        self.assertEqual(switched_off(self.project), {self.other})
        with self.assertRaises(ValueError):
            save_settings(self.project, {'notes': '', 'selected_section_ids': [], 'screencasts_off': [self.other, self.other]})
        with self.assertRaises(ValueError):
            save_settings(self.project, {'notes': '', 'selected_section_ids': [], 'screencasts_off': ['']})

    def test_a_damaged_settings_file_switches_everything_on_again(self):
        self.enable(self.other, False)
        (Path(self.project) / 'broll.json').write_text('{"notes": 5}')
        with redirect_stderr(io.StringIO()):
            self.assertTrue(self.rows()['other.mp4']['enabled'])

    def test_a_switched_off_file_is_not_transcribed_until_it_is_switched_on(self):
        self.enable(self.other, False)
        reply = self.server._prepare_media({'media_ids': [self.screen, self.other]})
        self.assertEqual(([status['media_id'] for status in reply['media']], self.transcribed), ([self.screen], [self.screen]))
        self.assertEqual(self.rows()['other.mp4']['readiness'], 'pending')
        self.enable(self.other, True)
        self.server._prepare_media({'media_ids': [self.other]})
        self.assertEqual((self.transcribed, self.rows()['other.mp4']['readiness']), ([self.screen, self.other], 'ready'))

    def test_the_transcript_export_leaves_a_switched_off_file_out_and_says_so(self):
        out = self.root / 'screencasts.txt'
        self.server._prepare_media({'media_ids': [self.screen]})
        self.enable(self.other, False)
        reply = self.server.m_export({'out_screencasts': str(out)})
        self.assertEqual(reply['warnings'], ['1 switched-off screencast was left out.'])
        self.assertIn('## screen.mp4', out.read_text())
        self.assertNotIn('other.mp4', out.read_text())
        self.enable(self.screen, False)
        with self.assertRaises(RpcError) as caught:
            self.server.m_export({'out_screencasts': str(out)})
        self.assertEqual(caught.exception.message, 'Every screencast is switched off. Switch one on to export its transcript.')

    def test_the_switch_is_refused_while_footage_is_being_mapped(self):
        entered, release = threading.Event(), threading.Event()

        def act(number, call, lo, hi, options):
            entered.set()
            release.wait(10)
            good(call, lo, hi)

        with patch('graycut.footage_map.run_provider', side_effect=Stub(act)):
            self.server._dispatch({'id': 1, 'method': 'footage.map'})
            try:
                self.assertTrue(entered.wait(10))
                self.server._dispatch({'id': 2, 'method': 'media.enable', 'params': {'media_id': self.other, 'enabled': False}})
                refused = json.loads(self.server._out.getvalue().splitlines()[-1])
            finally:
                release.set()
                self.server._worker.join(30)
        self.assertEqual((refused['id'], refused['error']['code']), (2, BUSY))
        self.assertEqual(switched_off(self.project), set())


class AIEditTests(unittest.TestCase):
    def test_the_frame_and_boundary_tools_refuse_a_switched_off_screencast_but_not_a_hidden_one(self):
        with tempfile.TemporaryDirectory() as project:
            ingest._external_cache.clear()
            self.addCleanup(ingest._external_cache.clear)
            path = Path(project) / 'audio.wav'
            with wave.open(str(path), 'wb') as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(16000)
                output.writeframes(bytes(16000 * 2 * 3))
            take = Asset('take', str(path), path.name, 3, '30/1', '30/1', 30, 64, 64, 16000, 1,
                         hashlib.sha256(path.read_bytes()).hexdigest())
            generation = save_generation(project, [take], {'take': [SpokenToken(0, 'take', 0.5, 0.9, 'Hello.', 0.9)]},
                                         {'take': [(0.5, 0.9)]}, 'test', 'test', [])
            save_history(project, EditHistory(revision=1, source_generation=generation), 0)
            screen = broll_media.register_media([tiny_media(project)], 'screencast', {}, 30)[0]
            broll_media.seed_media(project, [screen])
            frames = {'asset_id': screen.asset.id, 'start': 0, 'end': 1}
            shown = {'content': [], 'inspected': [], 'next_start': None}
            with patch('graycut.ai_edit.inspect_frames', return_value=shown) as inspect:
                EditRun(project, 'Look at the screencast').call('frames', frames)
                self.assertEqual(inspect.call_count, 1)
                broll_media.change_bin(project, lambda b: broll_media.Bin(b.entries, b.hidden | {screen.id}))
                EditRun(project, 'Look at the screencast').call('frames', frames)
                self.assertEqual(inspect.call_count, 2)
                switch(project, screen.id, False)
                run = EditRun(project, 'Look at the screencast')
                for name, arguments in (('frames', frames), ('boundary', {'asset_id': screen.asset.id, 'time': 1})):
                    with self.assertRaisesRegex(ValueError, 'This screencast is switched off'):
                        run.call(name, arguments)
                self.assertEqual(inspect.call_count, 2)


if __name__ == '__main__':
    unittest.main()
