import io
import json
import unittest
from contextlib import redirect_stderr
from dataclasses import asdict
from pathlib import Path

import test_footage_map as fixtures
from graycut import broll_media
from graycut.broll_timeline import OverlayClip
from graycut.screen_text import NOTHING_FOUND
from graycut.server import INVALID_PARAMS, Server

BOX = {'x': 0.1, 'y': 0.2, 'width': 0.3, 'height': 0.02}
MADE_UP = 'sk-' + 'made0up1' * 5


def hit(kind='key', start=1.0, end=1.5, **box):
    return {'kind': kind, 'start_s': start, 'end_s': end, 'box': {**BOX, **box}}


class ScreenTextTests(fixtures.FootageCase):
    def setUp(self):
        super().setUp()
        broll_media.seed_media(self.project, [self.entry])
        self.server = Server(io.StringIO())
        self.server.m_project_open({'project': self.project, 'inputs': []})
        self.server._align()

    def place(self, name, source_in=0.0, source_out=3.0, start=30, **options):
        clip = OverlayClip(name, self.entry.asset.id, source_in, source_out, start, round((source_out - source_in) * 30), 1, **options)
        self.server._session.history = self.server._session.history.append({'kind': 'overlay_place', 'clip': asdict(clip)})
        self.server._align()

    def call(self, method, **params):
        self.server._dispatch({'id': 1, 'method': method, 'params': params})
        return json.loads(self.server._out.getvalue().splitlines()[-1])

    def state(self):
        return self.call('screen_text.sources')['result']

    def left(self):
        return [source['ranges'] for source in self.state()['sources']]

    def save(self, start, end, *hits):
        return self.call('screen_text.save', asset_id=self.entry.asset.id, source_sha256=self.entry.asset.sha256,
                         start_s=start, end_s=end, hits=list(hits))

    def saved(self):
        return json.loads((Path(self.project) / 'cache/screen-text' / f'{self.entry.asset.sha256}.json').read_text())

    def review(self):
        return [item for item in self.call('review.get')['result']['items'] if item['kind'] == 'private-text']

    def export(self, name='cut'):
        out = Path(self.project) / 'exports' / f'{name}.xml'
        out.parent.mkdir(exist_ok=True)
        result = self.server.m_export({'out_xml': str(out), 'track_export': True})
        return result, out.with_name(f'{name} redactions.json')

    def test_only_visible_screencast_ranges_that_were_not_checked_are_listed(self):
        self.assertEqual(self.state(), {'sources': [], 'warnings': [], 'note': None})
        self.place('hidden', 2.0, 3.0, visible=False)
        self.assertEqual(self.left(), [])
        self.place('a', 0.0, 1.0)
        self.place('b', 0.5, 2.0, start=90)
        source = self.state()['sources'][0]
        self.assertEqual((source['path'], source['sha256'], source['ranges']),
                         (self.entry.asset.path, self.entry.asset.sha256, [[0.0, 2.0]]))
        self.save(0.0, 1.5)
        self.assertEqual(self.left(), [[[1.5, 2.0]]])
        self.assertIsNone(self.state()['note'])
        self.save(1.5, 2.0)
        self.assertEqual(self.left(), [])
        self.assertEqual(self.state()['note'], NOTHING_FOUND)
        self.assertEqual(self.saved()['scanned'], [[0.0, 2.0]])

    def test_a_stopped_scan_continues_and_a_new_part_of_a_clip_is_checked_alone(self):
        self.place('a', 0.0, 2.0)
        self.save(0.0, 1.0, hit(start=0.5, end=0.75))
        self.server = Server(io.StringIO())
        self.server.m_project_open({'project': self.project, 'inputs': []})
        self.place('a', 0.0, 2.0)
        self.assertEqual(self.left(), [[[1.0, 2.0]]])
        self.assertEqual(self.state()['warnings'], [
            '1 possible private text hit is not reviewed. Open Review to check it.',
            'screen.mp4 was not fully checked for private text.'])
        self.save(1.0, 2.0)
        self.place('b', 1.5, 2.5, start=120)
        self.assertEqual(self.left(), [[[2.0, 2.5]]])

    def test_hits_of_one_kind_in_one_place_join_when_they_are_close_in_time(self):
        self.place('a')
        self.save(0.0, 1.25, hit(start=0.5, end=0.75), hit(start=0.75, end=1.0, x=0.11), hit('email', 0.75, 1.0), hit(start=1.0, end=1.25, y=0.5))
        self.save(1.25, 3.0, hit(start=1.45, end=1.7), hit(start=2.25, end=2.5))
        self.assertEqual([(item['kind'], item['start_s'], item['end_s'], item['box']['y']) for item in self.saved()['hits']], [
            ('key', 0.5, 1.7, 0.2), ('email', 0.75, 1.0, 0.2), ('key', 1.0, 1.25, 0.5), ('key', 2.25, 2.5, 0.2)])
        self.assertAlmostEqual(self.saved()['hits'][0]['box']['width'], 0.31)

    def test_a_hit_with_the_text_in_it_is_refused_and_the_text_goes_nowhere(self):
        self.place('a')
        log = io.StringIO()
        with redirect_stderr(log):
            for bad in ({**hit(), 'text': MADE_UP}, {**hit(), 'kind': MADE_UP}, {**hit(), 'kind': [MADE_UP]}, {**hit(), 'start_s': MADE_UP},
                        {**hit(), 'box': {**BOX, 'x': MADE_UP}}, {**hit(), 'box': {**BOX, 'text': MADE_UP}}, {**hit(), 'box': MADE_UP}, MADE_UP,
                        hit(width=0.95), hit(start=2.9, end=3.4), hit(start=float('nan'))):
                self.assertEqual(self.save(0.0, 3.0, bad)['error']['code'], INVALID_PARAMS)
            self.assertEqual(self.save(MADE_UP, 3.0)['error']['code'], INVALID_PARAMS)
            self.export()
            self.review()
        self.assertEqual(self.left(), [[[0.0, 3.0]]])
        self.assertNotIn(MADE_UP, log.getvalue() + self.server._out.getvalue())
        for path in Path(self.project).rglob('*'):
            if path.is_file():
                self.assertNotIn(MADE_UP.encode(), path.read_bytes(), path.name)

    def test_review_lists_each_place_a_hit_is_shown_and_keeps_its_tick(self):
        self.place('a', 0.0, 2.0, start=30)
        self.save(0.0, 2.0, hit(), hit('email', 1.0, 2.0, y=0.6))
        items = self.review()
        self.assertEqual([(item['text'], item['at_s']) for item in items],
                         [('Possible key on screen', 2.0), ('Possible email address on screen', 2.0)])
        self.assertTrue(self.state()['warnings'][0].startswith('2 possible private text hits are not reviewed.'))
        self.call('review.mark', key=items[0]['key'])
        self.place('b', 1.2, 1.4, start=300)
        items = self.review()
        self.assertEqual([(item['at_s'], item['reviewed']) for item in items], [(2.0, True), (2.0, False), (10.0, False), (10.0, False)])
        for item in items:
            self.call('review.mark', key=item['key'])
        self.assertEqual(self.state(), {'sources': [], 'warnings': [], 'note': None})

    def test_a_tick_stays_with_its_clip_when_an_earlier_copy_is_added(self):
        self.place('b', 0.0, 2.0, start=300)
        self.save(0.0, 2.0, hit())
        self.call('review.mark', key=self.review()[0]['key'])
        self.place('a', 0.0, 2.0, start=30)
        self.assertEqual([(item['at_s'], item['reviewed']) for item in self.review()], [(2.0, False), (11.0, True)])

    def test_a_ticked_hit_that_grows_with_new_footage_asks_again(self):
        self.place('a', 0.0, 3.0)
        self.save(0.0, 1.0, hit(start=0.75, end=1.0))
        self.call('review.mark', key=self.review()[0]['key'])
        self.assertEqual([item['reviewed'] for item in self.review()], [True])
        self.save(1.0, 3.0, hit(start=1.0, end=1.25))
        self.assertEqual([(item['at_s'], item['reviewed']) for item in self.review()], [(1.767, False)])

    def test_hits_do_not_join_across_footage_that_was_not_checked(self):
        self.place('a', 0.0, 2.0)
        self.save(0.0, 1.0, hit(start=0.75, end=1.0))
        self.save(1.25, 2.0, hit(start=1.25, end=1.5))
        for item in self.review():
            self.call('review.mark', key=item['key'])
        self.assertEqual([item['reviewed'] for item in self.review()], [True, True])
        self.save(1.0, 1.25, hit(start=1.0, end=1.25))
        self.assertEqual([(item['at_s'], item['reviewed']) for item in self.review()], [(1.767, False)])

    def test_a_redactions_file_that_cannot_be_saved_does_not_stop_the_export(self):
        self.place('a', 0.0, 2.0)
        self.save(0.0, 2.0, hit())
        (Path(self.project) / 'exports/cut redactions.json').mkdir(parents=True)
        result, _ = self.export()
        self.assertTrue(Path(result['xml']).is_file())
        self.assertIn('cut redactions.json could not be saved.', result['warnings'])

    def test_a_clip_that_ends_just_before_the_first_checked_frame_with_text_keeps_the_hit(self):
        self.place('a', 0.0, 1.2)
        self.save(0.0, 2.0, hit(start=1.25, end=1.5))
        self.assertEqual([item['at_s'] for item in self.review()], [2.167])
        self.assertTrue(self.state()['warnings'][0].startswith('1 possible'))

    def test_an_export_lists_hits_without_a_word_list_and_beside_word_rows(self):
        self.place('a', 0.5, 2.5, start=30)
        self.save(0.5, 2.5)
        self.assertEqual(self.state()['note'], NOTHING_FOUND)
        result, path = self.export('clean')
        self.assertNotIn('redactions', result)
        self.assertFalse(path.exists())
        self.save(0.5, 2.5, hit())
        result, path = self.export()
        self.assertEqual(result['redactions'], str(path))
        row = {'clip_id': 'overlay:a', 'file': 'screen.mp4', 'timeline_frames': [37, 60], 'timeline_s': [1.233, 2.0],
               'source_s': [0.75, 1.5], 'kind': 'key', 'box': BOX}
        self.assertEqual(json.loads(path.read_text())['redactions'], [row])
        (Path(self.project) / 'sensitive-footage.json').write_text(json.dumps({'never_show': ['nothing']}))
        result, path = self.export('words')
        report = json.loads(path.read_text())
        self.assertEqual((report['never_show'], report['redactions']), (['nothing'], [row]))
        self.assertFalse([warning for warning in result['warnings'] if 'never-show' in warning])

    def test_a_changed_or_missing_screencast_is_reported_and_not_marked_as_checked(self):
        self.place('a')
        with open(self.entry.asset.path, 'ab') as source:
            source.write(b'changed')
        self.assertEqual(self.state(), {'sources': [], 'note': None, 'warnings': [
            'screen.mp4 was not fully checked for private text. Source has changed; import it again.']})
        self.assertEqual(self.save(0.0, 3.0)['error']['code'], INVALID_PARAMS)
        self.assertEqual(self.call('screen_text.save', asset_id=self.entry.asset.id, source_sha256='0' * 64,
                                   start_s=0, end_s=1, hits=[])['error']['code'], INVALID_PARAMS)

    def test_a_damaged_result_file_is_checked_again(self):
        self.place('a')
        self.save(0.0, 3.0)
        path = Path(self.project) / 'cache/screen-text' / f'{self.entry.asset.sha256}.json'
        for text in ('{', '[]', '{"version": 1}', path.read_text().replace('"version": 1', '"version": 0')):
            path.write_text(text)
            self.assertEqual(self.left(), [[[0.0, 3.0]]])


if __name__ == '__main__':
    unittest.main()
