import io
import json
import os
import shutil
import tempfile
import unittest
import wave
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from broll_fixtures import tiny_media
from graycut import ingest, template
from graycut.broll_media import MediaEntry, load_bin
from graycut.edits import load_history
from graycut.motion_graphics import update_record, write_record
from graycut.server import CANCELLED, INVALID_PARAMS, Server

NAMES = {'one.mp4': 'footage', 'two.mp4': 'footage', 'three.mp4': 'screens', 'music.wav': 'sound/deep', 'four.mp4': 'cards'}
COLORS = dict(zip(NAMES, ('blue', 'red', 'green', '', 'pink')))


def sound(path):
    with wave.open(str(path), 'wb') as out:
        out.setparams((1, 2, 16000, 0, 'NONE', ''))
        out.writeframes(bytes(96000))
    return str(path)


class FindFilesTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        facts = patch.object(ingest, 'FACTS_DIR', self.root / 'facts')
        facts.start()
        self.addCleanup(facts.stop)
        self.project, self.video = self.root / 'project', self.root / 'My Video'
        self.project.mkdir()
        (self.project / 'project.json').write_text('{}')
        shutil.copy(template.FOLDER / 'blank.json', self.project / template.FILE)
        self.server = self.opened()
        for name, place in NAMES.items():
            (self.video / place).mkdir(parents=True, exist_ok=True)
        self.server.m_media_add({'paths': [
            sound(self.video / place / name) if name == 'music.wav' else tiny_media(self.video / place, name, color=COLORS[name])
            for name, place in NAMES.items()]})
        self.ids = {entry.asset.filename: entry.id for entry in load_bin(self.project).entries.values()}

    def opened(self, sequence='main'):
        server = Server(io.StringIO())
        server.m_project_open({'project': str(self.project), 'inputs': [], 'sequence': sequence})
        server._align()
        return server

    def place(self, server, name, track, start):
        server.m_edits_apply({'kind': 'timeline_edit', 'action': 'place', 'asset_id': self.ids[name],
                              'track_id': track, 'start_frame': start})

    def call(self, method, server=None, **params):
        server = server or Server(io.StringIO())
        server._out = io.StringIO()
        server._dispatch({'id': 1, 'method': method, 'params': {'project': str(self.project), **params}})
        if server._worker is not None:
            server._worker.join()
        *events, answer = map(json.loads, server._out.getvalue().splitlines())
        return answer.get('result'), answer.get('error'), [event['params'] for event in events]

    def missing(self, server=None):
        result, error, _ = self.call('files.missing', server)
        self.assertIsNone(error)
        return result['files']

    def names(self, server=None):
        return sorted(item['name'] for item in self.missing(server))

    def find(self, name, path, server=None):
        return self.call('files.find', server, id=self.ids.get(name, name), path=str(path))

    def assert_refused(self, name, path, message):
        before = (self.project / 'bin.json').read_bytes(), (self.project / 'edits.json').read_bytes()
        result, error, _ = self.find(name, path)
        self.assertEqual((result, error), (None, {'code': INVALID_PARAMS, 'message': message}))
        self.assertEqual(((self.project / 'bin.json').read_bytes(), (self.project / 'edits.json').read_bytes()), before)

    def cut(self, server):
        timeline = server.m_timeline_get({})
        self.assertNotIn('lost_files', timeline)
        return timeline['track_layout']['clips']

    def test_one_picked_file_brings_back_the_others_and_every_cut_stays_the_same(self):
        for at, name in enumerate(NAMES):
            self.place(self.server, name, 'a2' if name == 'music.wav' else 'v1', at * 90)
        copy = self.server.m_sequences_duplicate({'id': 'main'})['sequence']['id']
        tall = self.server.m_sequences_create({'name': 'Tall', 'shape': 'tall'})['sequence']['id']
        server = self.opened(tall)
        self.place(server, 'three.mp4', 'v1', 0)
        cuts = {sequence: self.cut(self.opened(sequence)) for sequence in ('main', copy, tall)}
        history = load_history(self.project)
        moved = self.root / 'My Video final'
        self.video.rename(moved)
        self.assertEqual(self.names(), sorted(NAMES))
        self.assertEqual({(item['kind'], item['disk']) for item in self.missing()}, {('media', None)})

        result, error, events = self.find('one.mp4', moved / 'footage/one.mp4')
        self.assertIsNone(error)
        self.assertEqual((sorted(result['found']), result['files']), (sorted(self.ids.values()), []))
        self.assertEqual([(event['number'], event['total']) for event in events], [(n, 5) for n in range(1, 6)])
        self.assertEqual(load_history(self.project), history)
        for entry in load_bin(self.project).entries.values():
            source = moved / NAMES[entry.asset.filename] / entry.asset.filename
            self.assertEqual((entry.asset.path, entry.asset.mtime), (str(source), source.stat().st_mtime))
        for sequence, cut in cuts.items():
            self.assertEqual(self.cut(self.opened(sequence)), cut)
        server = self.opened()
        for _ in history.active:
            server._move_history(-1)
        self.assertEqual(self.cut(server), [])
        for _ in history.active:
            server._move_history(1)
        self.assertEqual(self.cut(server), cuts['main'])
        out = self.root / 'out.xml'
        server.m_export({'out_xml': str(out), 'track_export': True})
        self.assertIn('My%20Video%20final/footage/one.mp4', out.read_text())

    def test_an_open_project_sees_the_found_file_at_once(self):
        self.place(self.server, 'one.mp4', 'v1', 0)
        cut = self.cut(self.server)
        moved = self.root / 'moved'
        self.video.rename(moved)
        self.assertIn('lost_files', self.server.m_timeline_get({}))
        self.assertIsNone(self.find('one.mp4', moved / 'footage/one.mp4', self.server)[1])
        self.assertEqual(self.cut(self.server), cut)
        self.server._move_history(-1)
        self.server._move_history(1)
        self.assertEqual(self.cut(self.server), cut)
        self.assertEqual(self.names(self.server), [])

    def test_other_files_are_found_in_subfolders_that_were_not_there_before(self):
        moved = self.root / 'sorted'
        (moved / 'deep/red').mkdir(parents=True)
        (self.video / 'footage/one.mp4').rename(moved / 'one.mp4')
        (self.video / 'footage/two.mp4').rename(moved / 'deep/red/two.mp4')
        tiny_media(moved / 'deep', 'two.mp4', color='white')
        self.assertEqual(len(self.find('one.mp4', moved / 'one.mp4')[0]['found']), 2)
        self.assertEqual(load_bin(self.project).entries[self.ids['two.mp4']].asset.path, str(moved / 'deep/red/two.mp4'))

    def test_only_the_same_recording_is_accepted_under_any_name(self):
        moved, different = self.root / 'moved', 'This is a different file. Nothing was changed.'
        self.video.rename(moved)
        source = moved / 'footage/one.mp4'
        wrong = self.root / 'wrong'
        wrong.mkdir()
        self.assert_refused('one.mp4', tiny_media(wrong, 'one.mp4', color='white', seconds=1), different)
        content = bytearray(source.read_bytes())
        content[-1] ^= 1
        (wrong / 'one.mp4').write_bytes(content)
        self.assert_refused('one.mp4', wrong / 'one.mp4', different)
        self.assert_refused('one.mp4', wrong / 'gone.mp4', 'gone.mp4 cannot be read.')
        self.assert_refused('one.mp4', wrong, different)
        self.assert_refused('nobody', source, 'This file is not missing.')
        renamed = source.rename(source.with_name('first take.mp4'))
        os.utime(renamed, (1, 1))
        self.assertIn(self.ids['one.mp4'], self.find('one.mp4', renamed)[0]['found'])
        self.assertEqual(self.names(), [])
        asset = load_bin(self.project).entries[self.ids['one.mp4']].asset
        self.assertEqual((asset.id, asset.filename, asset.mtime), (self.ids['one.mp4'], 'first take.mp4', 1))

    def test_a_name_that_another_file_has_is_refused(self):
        self.video.rename(self.root / 'moved')
        twin = self.root / 'twin'
        twin.mkdir()
        self.server.m_media_add({'paths': [tiny_media(twin, 'new.mp4', color='white')]})
        shutil.copy2(self.root / 'moved/footage/one.mp4', twin / 'sub.mp4')
        (twin / 'sub').mkdir()
        (twin / 'sub.mp4').rename(twin / 'sub/new.mp4')
        self.assert_refused('one.mp4', twin / 'sub/new.mp4', '“new.mp4” is already used by another file in this project.')

    def test_cancel_and_a_crash_keep_the_files_found_so_far(self):
        moved = self.root / 'moved'
        for stop, code in ((lambda server: server.m_cancel({}), CANCELLED), (self.crash, None)):
            with self.subTest(code=code):
                self.video.rename(moved)
                server = self.server = self.opened()
                notify = server._notify

                def third(method, params):
                    notify(method, params)
                    if params['number'] == 3:
                        stop(server)

                with patch.object(server, '_notify', third):
                    if code is None:
                        with self.assertRaises(KeyboardInterrupt):
                            server._find_file({'project': str(self.project), 'id': self.ids['one.mp4'],
                                               'path': str(moved / 'footage/one.mp4')})
                    else:
                        self.assertEqual(self.find('one.mp4', moved / 'footage/one.mp4', server)[1]['code'], code)
                self.assertEqual(self.names(), ['four.mp4', 'music.wav', 'three.mp4'])
                self.assertEqual(self.names(server), ['four.mp4', 'music.wav', 'three.mp4'])
                self.assertEqual(len(self.find('three.mp4', moved / 'screens/three.mp4')[0]['found']), 3)
                moved.rename(self.video)
                self.assertEqual(len(self.find('one.mp4', self.video / 'footage/one.mp4')[0]['found']), 5)

    def crash(self, server):
        raise KeyboardInterrupt

    def test_a_long_check_can_be_stopped_inside_one_file(self):
        moved = self.root / 'moved'
        self.video.rename(moved)
        source = moved / 'footage/one.mp4'
        os.utime(source, (1, 1))
        server, before = Server(io.StringIO()), (self.project / 'bin.json').read_bytes()
        with patch.object(server, '_notify', lambda *_: server._cancel.cancel()):
            self.assertEqual(self.find('one.mp4', source, server)[1]['code'], CANCELLED)
        self.assertEqual((self.project / 'bin.json').read_bytes(), before)

    def test_a_disk_that_is_not_there_is_named(self):
        text = (self.project / 'bin.json').read_text()
        (self.project / 'bin.json').write_text(text.replace(str(self.video), '/Volumes/No Such Disk 28/My Video'))
        self.assertEqual({item['disk'] for item in self.missing()}, {'No Such Disk 28'})
        self.video.rename(self.root / 'moved')
        self.assertEqual(len(self.find('one.mp4', self.root / 'moved/footage/one.mp4')[0]['found']), 5)

    def test_a_new_file_at_the_old_place_gets_its_own_identity(self):
        moved = self.root / 'moved'
        self.place(self.server, 'one.mp4', 'v1', 0)
        self.video.rename(moved)
        (moved / 'footage/one.mp4').rename(moved / 'footage/first.mp4')
        self.assertIsNone(self.find('one.mp4', moved / 'footage/first.mp4')[1])
        server = self.opened()
        cut = self.cut(server)
        (self.video / 'footage').mkdir(parents=True)
        new = tiny_media(self.video / 'footage', 'one.mp4', color='white', seconds=1)
        server.m_media_add({'paths': [new]})
        media = {entry.asset.path: entry for entry in server._visible_media().values()}
        self.assertEqual(media[str(moved / 'footage/first.mp4')].id, self.ids['one.mp4'])
        self.assertNotEqual(media[new].id, self.ids['one.mp4'])
        self.assertEqual(self.cut(server), cut)
        for path in (new, str(moved / 'footage/first.mp4')):
            server.m_media_hide({'media_id': media[path].id})
            server.m_media_add({'paths': [path]})
        self.assertEqual({entry.asset.path: entry for entry in server._visible_media().values()}, media)
        self.place(server, 'one.mp4', 'v1', 200)
        server.m_edits_apply({'kind': 'timeline_edit', 'action': 'place', 'asset_id': media[new].id, 'track_id': 'v1', 'start_frame': 300})
        self.assertEqual(self.cut(self.opened()), self.cut(server))

    def test_a_hidden_file_is_listed_only_when_a_cut_needs_it(self):
        self.place(self.server, 'one.mp4', 'v1', 0)
        for name in ('one.mp4', 'two.mp4'):
            self.server.m_media_hide({'media_id': self.ids[name]})
        self.video.rename(self.root / 'moved')
        self.assertEqual(self.names(), ['four.mp4', 'music.wav', 'one.mp4', 'three.mp4'])

    def test_a_hidden_file_is_found_where_its_replacement_already_is(self):
        self.place(self.server, 'one.mp4', 'v1', 0)
        cut, source = self.cut(self.server), self.root / 'moved/footage/one.mp4'
        self.server.m_media_hide({'media_id': self.ids['one.mp4']})
        self.video.rename(self.root / 'moved')
        self.server.m_media_add({'paths': [str(source)]})
        self.assertIsNone(self.find('one.mp4', source)[1])
        self.assertEqual(self.cut(self.opened()), cut)

    def test_takes_and_graphics_are_listed_and_refused(self):
        take = self.video / '1.mp4'
        shutil.copy2(self.video / 'footage/one.mp4', take)
        (self.project / 'project.json').write_text(json.dumps({'inputs': [str(take)]}))
        cards = self.video / 'cards'
        scene = tiny_media(cards, '01__hook__a.mp4')
        record, by_source = update_record(None, cards, [(1, Path(scene))], [], 30)
        write_record(self.project, record)
        asset = by_source[scene]
        saved = json.loads((self.project / 'bin.json').read_text())
        saved['entries'].append({'id': asset.id, 'role': 'motion_graphics', 'asset': asdict(asset)})
        (self.project / 'bin.json').write_text(json.dumps(saved))
        moved = self.root / 'moved'
        self.video.rename(moved)
        self.assertEqual({item['name']: item['kind'] for item in self.missing()},
                         {'1.mp4': 'take', '01__hook__a.mp4': 'graphics', **dict.fromkeys(NAMES, 'media')})
        self.assert_refused('1', moved / '1.mp4', '1.mp4 is a talking-head file. Put it back in its old folder.')
        self.assert_refused(asset.id, moved / 'cards/01__hook__a.mp4',
                            '01__hook__a.mp4 belongs to a motion graphics folder. Put the folder back in its old place.')
        self.find('one.mp4', moved / 'footage/one.mp4')
        self.assertEqual(self.names(), ['01__hook__a.mp4', '1.mp4'])

    def test_a_new_render_at_the_old_place_of_a_found_graphic_gets_its_own_identity(self):
        old, moved = self.root / 'render', self.root / 'moved'
        for folder, color in ((moved, 'red'), (old, 'blue')):
            folder.mkdir()
            tiny_media(folder, '01__hook__a.mp4', color=color)
        found = ingest.external_asset(str(moved / '01__hook__a.mp4'))
        entry = MediaEntry(ingest.external_id(old / '01__hook__a.mp4'), 'motion_graphics',
                           replace(found, id=ingest.external_id(old / '01__hook__a.mp4')))
        _, by_source = update_record(None, old, [(1, old / '01__hook__a.mp4')], [entry], 30)
        self.assertNotIn(entry.id, [asset.id for asset in by_source.values()])


if __name__ == '__main__':
    unittest.main()
