import io
import json
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import test_footage_map as fixtures
from graycut import broll_media, footage_map
from graycut.broll_timeline import OverlayClip
from graycut.cancel import CancelToken
from graycut.server import INVALID_PARAMS, RpcError, Server


class FootageMapReaderTests(fixtures.FootageCase):
    def server(self, *entries):
        broll_media.seed_media(self.project, [self.entry, *entries])
        server = Server(io.StringIO())
        server.m_project_open({'project': self.project, 'inputs': []})
        return server

    def save_map(self, starts=(0, 1, 2)):
        path, identity = footage_map.map_path(self.project, self.entry.asset)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'identity': identity, 'duration_s': self.entry.asset.duration_s,
                                    'stretches': [{'start_s': lo, 'end_s': lo + 1, 'cost_usd': 0.01,
                                                   'entries': [{'start_s': lo, 'end_s': lo + 1,
                                                                'text': f'Editor, part {lo}'}]}
                                                  for lo in starts]}))
        return path

    def read(self, server, media_id=None):
        with patch('graycut.footage_map.run_provider', side_effect=fixtures.never):
            server._dispatch({'id': 1, 'method': 'footage.read',
                              'params': {'media_id': media_id if media_id is not None else self.entry.id}})
        reply = json.loads(server._out.getvalue().splitlines()[-1])
        self.assertNotIn('error', reply, reply.get('error'))
        return reply['result']

    def test_a_mapped_file_returns_readable_lines_without_changing_the_cache(self):
        server = self.server()
        path = self.save_map()
        before = path.read_bytes()
        self.assertEqual(self.read(server), {
            'state': 'mapped', 'done_s': 3.0, 'duration_s': 3.0,
            'text': '0:00.0-0:01.0 Editor, part 0\n0:01.0-0:02.0 Editor, part 1\n0:02.0-0:03.0 Editor, part 2'})
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(server._methods['footage.read'][1])

    def test_a_partial_map_returns_only_the_saved_stretches_and_says_it_is_partial(self):
        server = self.server()
        self.save_map((1,))
        self.assertEqual(self.read(server), {
            'state': 'partial', 'done_s': 1.0, 'duration_s': 3.0,
            'text': 'This footage is partly mapped. Only saved parts are shown.\n\n0:01.0-0:02.0 Editor, part 1'})

    def test_an_unmapped_file_returns_a_plain_sentence(self):
        self.assertEqual(self.read(self.server()), {
            'state': 'none', 'done_s': 0, 'duration_s': 3.0, 'text': 'This footage has not been mapped yet.'})

    def test_a_missing_file_does_not_show_its_old_map(self):
        server = self.server()
        self.save_map()
        Path(self.entry.asset.path).unlink()
        self.assertEqual(self.read(server), {
            'state': 'none', 'done_s': 0, 'duration_s': 3.0, 'text': 'Source is missing.'})

    def test_a_changed_file_does_not_show_its_old_map(self):
        server = self.server()
        self.save_map()
        with open(self.entry.asset.path, 'ab') as source:
            source.write(b'changed')
        self.assertEqual(self.read(server), {
            'state': 'none', 'done_s': 0, 'duration_s': 3.0,
            'text': 'Source has changed; import it again.'})

    def test_only_a_screencast_in_this_project_can_be_read(self):
        intro = self.screencast('intro.mp4', role='intro')
        server = self.server(intro)
        for media_id in ('unknown', intro.id, [], 4):
            server._dispatch({'id': 1, 'method': 'footage.read', 'params': {'media_id': media_id}})
            reply = json.loads(server._out.getvalue().splitlines()[-1])
            self.assertEqual(reply['error']['code'], INVALID_PARAMS)

    def export(self, server):
        server._align()
        out = Path(self.project) / 'exports' / 'footage map.txt'
        return out, server.m_export({'out_footage_map': str(out)})

    def test_exporting_a_mapped_screencast_writes_its_timed_notes_under_its_name(self):
        server = self.server()
        self.save_map()
        out, result = self.export(server)
        self.assertEqual(result['footage_map'], str(out))
        self.assertEqual(out.read_text(), '## screen.mp4 (0:03.0)\n'
                                          '0:00.0-0:01.0 Editor, part 0\n'
                                          '0:01.0-0:02.0 Editor, part 1\n'
                                          '0:02.0-0:03.0 Editor, part 2\n')

    def test_exporting_without_a_full_map_refuses_and_writes_nothing(self):
        server = self.server()
        for starts in ((), (1,)):
            with self.subTest(starts=starts):
                if starts:
                    self.save_map(starts)
                with self.assertRaises(RpcError) as caught:
                    self.export(server)
                self.assertEqual(caught.exception.code, INVALID_PARAMS)
                self.assertFalse((Path(self.project) / 'exports' / 'footage map.txt').exists())

    def export_xml(self, server, *clips):
        for clip in clips:
            server._session.history = server._session.history.append({'kind': 'overlay_place', 'clip': asdict(clip)})
        server._align()
        out = Path(self.project) / 'exports' / 'orca-bots.xml'
        out.parent.mkdir(exist_ok=True)
        return out.with_name('orca-bots redactions.json'), server.m_export({'out_xml': str(out)})

    def place(self, name, source_in, source_out, start, frames, asset=None):
        return OverlayClip(name, (asset or self.entry.asset).id, source_in, source_out, start, frames, 1)

    def words(self, never_show):
        (Path(self.project) / 'sensitive-footage.json').write_text(json.dumps({'never_show': never_show}))

    def test_an_xml_export_lists_the_clips_that_show_never_show_words(self):
        other = self.screencast('other.mp4', color='red')
        server = self.server(other)
        self.save_map()
        self.words(['part 1'])
        path, result = self.export_xml(server, self.place('a', 0.5, 1.5, 30, 30), self.place('b', 1.25, 2.75, 90, 45),
                                       self.place('clean', 2.1, 2.9, 150, 24), self.place('c', 0, 1, 200, 30, other.asset))
        self.assertEqual(result['redactions'], str(path))
        self.assertIn('2 screencast stretches show never-show words. They are listed in orca-bots redactions.json.',
                      result['warnings'])
        row = {'file': 'screen.mp4', 'never_show': ['part 1'], 'screen': 'Editor, part 1'}
        self.assertEqual(json.loads(path.read_text()), {
            'never_show': ['part 1'], 'fine_to_show': [], 'unmapped': ['other.mp4'], 'redactions': [
                {'clip_id': 'overlay:a', **row, 'timeline_frames': [45, 60], 'timeline_s': [1.5, 2.0], 'source_s': [1.0, 1.5]},
                {'clip_id': 'overlay:b', **row, 'timeline_frames': [90, 113], 'timeline_s': [3.0, 3.767],
                 'source_s': [1.25, 2.0]}]})

    def flagged(self, server, *clips):
        with patch('graycut.footage_map.run_provider', side_effect=fixtures.never):
            path, result = self.export_xml(server, *clips)
        self.assertTrue(any('never-show words' in warning for warning in result['warnings']), result['warnings'])
        report = json.loads(path.read_text())
        return [(row['clip_id'], row['timeline_frames']) for row in report['redactions']], report['unmapped']

    def test_a_switched_off_or_hidden_screencast_is_still_checked(self):
        server = self.server()
        self.save_map()
        self.words(['part 1'])
        expected = ([('overlay:a', [45, 60])], [])
        self.assertEqual(self.flagged(server, self.place('a', 0.5, 1.5, 30, 30)), expected)
        server.m_media_enable({'media_id': self.entry.id, 'enabled': False})
        self.assertEqual(self.flagged(server), expected)
        server.m_media_enable({'media_id': self.entry.id, 'enabled': True})
        server.m_media_hide({'media_id': self.entry.id})
        self.assertEqual(self.flagged(server), expected)

    def test_a_partly_mapped_screencast_is_checked_and_still_listed_as_unmapped(self):
        server = self.server()
        self.save_map((1,))
        self.words(['part 1'])
        self.assertEqual(self.flagged(server, self.place('a', 0.5, 1.5, 30, 30)),
                         ([('overlay:a', [45, 60])], ['screen.mp4']))

    def test_a_clean_export_writes_an_empty_list_and_no_word_list_writes_nothing(self):
        server = self.server()
        self.save_map()
        path, plain = self.export_xml(server, self.place('clean', 2.1, 2.9, 30, 24))
        self.assertFalse(path.exists())
        self.words(['acme'])
        _, result = self.export_xml(server)
        self.assertEqual(result, {**plain, 'redactions': str(path)})
        self.assertEqual(json.loads(path.read_text()),
                         {'never_show': ['acme'], 'fine_to_show': [], 'unmapped': [], 'redactions': []})
        (Path(self.project) / 'sensitive-footage.json').write_text('{')
        with self.assertRaises(RpcError) as caught:
            self.export_xml(server)
        self.assertEqual(caught.exception.code, INVALID_PARAMS)

    def test_a_cancel_after_the_xml_is_moved_into_place_still_writes_the_redactions(self):
        class CancelAfterCommit(CancelToken):
            def commit(self, action):
                result = super().commit(action)
                self.cancel()
                return result
        server = self.server()
        self.save_map()
        self.words(['part 1'])
        self.export_xml(server, self.place('a', 0.5, 1.5, 30, 30))
        out = Path(self.project) / 'exports' / 'late.xml'
        server._cancel = CancelAfterCommit()
        result = server.m_export({'out_xml': str(out), 'track_export': True})
        self.assertTrue(server._cancel.cancelled())
        self.assertEqual(result['xml'], str(out))
        path = out.with_name('late redactions.json')
        self.assertEqual(result['redactions'], str(path))
        self.assertEqual([row['clip_id'] for row in json.loads(path.read_text())['redactions']], ['overlay:a'])
        self.assertIn('1 screencast stretch shows never-show words. They are listed in late redactions.json.',
                      result['warnings'])

    def test_clips_on_a_hidden_track_or_disabled_are_not_listed(self):
        clip = {'id': 'overlay:a', 'kind': 'video', 'track_id': 'v2', 'asset_id': 'a', 'start_frame': 0,
                'duration_frames': 30, 'source_in_s': 0, 'source_out_s': 1, 'visible': True, 'suppressed': False}
        maps = {'a': [{'start_s': 0, 'end_s': 1, 'text': 'acme', 'never_show': ['acme']}]}
        words = {'never_show': ['acme'], 'fine_to_show': []}
        def listed(visible=True, **change):
            layout = {'tracks': [{'id': 'v2', 'kind': 'video', 'visible': visible}], 'clips': [{**clip, **change}]}
            return [row['clip_id'] for row in footage_map.redactions(words, layout, maps, {'a'}, {'a': 'a.mp4'}, 30)['redactions']]
        self.assertEqual(listed(), ['overlay:a'])
        self.assertEqual(listed(visible=False), [])
        self.assertEqual(listed(suppressed=True), [])

    def test_readable_times_keep_tenths_and_minutes_without_rounding_to_sixty_seconds(self):
        entries = [{'start_s': 59.999, 'end_s': 3600.06, 'text': 'Editor'}]
        self.assertEqual(footage_map.map_text({'a': entries}, {'a': self.entry.asset}, readable=True),
                         '0:59.9-60:00.0 Editor')


if __name__ == '__main__':
    unittest.main()
