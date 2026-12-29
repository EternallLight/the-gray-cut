import io
import json
import os
import shutil
import signal
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from broll_fixtures import tiny_media
from graycut import broll_media, footage_map, ingest
from graycut.ai_provider import ProviderError
from graycut.cancel import Cancelled, CancelToken
from graycut.cli import main
from graycut.server import BUSY, CANCELLED, RpcError, Server


def read(result):
    return json.loads(result['content'][0]['text'])


def images(result):
    return sum(item['type'] == 'image' for item in result['content'])


def watch(call, start):
    shown = 0
    while start is not None:
        result = call('footage_frames', {'start': start})
        shown += images(result)
        start = read(result)['next_start']
    return shown


def log(call, *entries):
    return read(call('footage_log', {'entries': [dict(zip(('start_s', 'end_s', 'text'), entry)) for entry in entries]}))


def good(call, lo, hi):
    watch(call, lo)
    assert log(call, (lo, hi, f'screen {lo:g}'))['valid']


class Stub:
    def __init__(self, act=None):
        self.act, self.calls, self.options, self.lock = act, [], [], threading.Lock()

    def __call__(self, name, prompt, tools, call, **options):
        lo, hi = (float(part) for part in prompt.split('from ')[1].split(' seconds')[0].split(' to '))
        with self.lock:
            self.calls.append((lo, hi))
            self.options.append({'provider': name, **options})
            number = len(self.calls)
        if self.act:
            self.act(number, call, lo, hi, options)
        else:
            good(call, lo, hi)
        return {'total_cost_usd': 0.01}


def never(*args, **options):
    raise AssertionError('the model was called')


class FootageCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = directory.name
        ingest._external_cache.clear()
        self.addCleanup(ingest._external_cache.clear)
        self.settings(STRETCH_S=1.0, EVERY_S=0.5, PARALLEL=1)
        self.entry = self.screencast()

    def settings(self, **values):
        for name, value in values.items():
            patcher = patch.object(footage_map, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def screencast(self, name='screen.mp4', role='screencast', **options):
        return broll_media.register_media([tiny_media(self.project, name, **options)], role, {}, 30)[0]

    def map(self, stub, *entries, token=None, events=None):
        with patch('graycut.footage_map.run_provider', side_effect=stub):
            return footage_map.map_footage(self.project, entries or [self.entry], token or CancelToken(),
                                           (events if events is not None else []).append)

    def state(self, entry=None):
        return footage_map.map_state(self.project, (entry or self.entry).asset)

    def maps(self, *entries):
        return footage_map.load_maps(self.project, {entry.id: entry for entry in entries or [self.entry]})


class LogTests(unittest.TestCase):
    def errors(self, *entries):
        return footage_map.checked([dict(zip(('start_s', 'end_s', 'text'), entry)) for entry in entries], 120.0, 240.0)[1]

    def test_a_log_must_tile_its_stretch(self):
        self.assertEqual(self.errors((120, 180, 'a'), (180, 240, 'b')), [])
        self.assertEqual(self.errors((120, 180, 'a'), (190, 240, 'b')), ['entry 1 must start at 180 and end later'])
        self.assertEqual(self.errors((120, 180, 'a'), (170, 240, 'b')), ['entry 1 must start at 180 and end later'])
        self.assertEqual(self.errors((121, 240, 'a')), ['entry 0 must start at 120 and end later'])
        self.assertEqual(self.errors((120, 230, 'a')), ['the last entry must end at 240'])
        self.assertEqual(self.errors((120, 250, 'a')), ['the last entry must end at 240'])
        self.assertEqual(self.errors((120, 180, 'a'), (180, 180, 'b'), (180, 240, 'c')),
                         ['entry 1 must start at 180 and end later'])

    def test_a_log_needs_numbers_and_a_text_of_at_most_300_characters(self):
        self.assertEqual(self.errors((120, 240, 'x' * 300)), [])
        self.assertEqual(self.errors((120, 240, 'x' * 301)), ['entry 0 text must be at most 300 characters'])
        for entry in ((120, 240, ' '), (120, 240, 5), ('120', 240, 'a'), (120, float('nan'), 'a'), (120, True, 'a')):
            self.assertEqual(self.errors(entry), ['entry 0 needs start_s, end_s and a text'], entry)
        for entries in (None, [], 'log', [5]):
            self.assertTrue(footage_map.checked(entries, 120.0, 240.0)[1], entries)

    def test_times_within_the_tolerance_are_snapped_so_entries_tile_exactly(self):
        tiled, errors = footage_map.checked([{'start_s': 120.04, 'end_s': 180, 'text': ' one\n line '},
                                             {'start_s': 179.96, 'end_s': 239.97, 'text': 'b'}], 120.0, 240.0)
        self.assertEqual(errors, [])
        self.assertEqual(tiled, [{'start_s': 120.0, 'end_s': 180.0, 'text': 'one line'},
                                 {'start_s': 180.0, 'end_s': 240.0, 'text': 'b'}])
        self.assertTrue(self.errors((120.06, 240, 'a')))

    def test_the_grid_is_fixed_and_ends_at_the_file_length(self):
        self.assertEqual(footage_map.grid(998.233)[-2:], [(840.0, 960.0), (960.0, 998.233)])
        self.assertEqual(len(footage_map.grid(998.233)), 9)
        self.assertEqual(footage_map.grid(240.0), [(0.0, 120.0), (120.0, 240.0)])


class MapTests(FootageCase):
    def test_a_run_covers_every_screencast_from_start_to_end_with_no_gap(self):
        self.settings(PARALLEL=6)
        other, events, stub = self.screencast('other.mp4', color='red'), [], Stub()
        result = self.map(stub, self.entry, other, events=events)
        self.assertEqual((result['sessions'], result['error'], round(result['cost_usd'], 2)), (6, None, 0.06))
        self.assertEqual([(item['media_id'], item['state'], item['done_s'], item['error']) for item in result['files']],
                         [(self.entry.id, 'mapped', 3.0, None), (other.id, 'mapped', 3.0, None)])
        for entries in self.maps(self.entry, other).values():
            self.assertEqual(entries[0]['start_s'], 0)
            self.assertEqual(entries[-1]['end_s'], 3.0)
            self.assertEqual([entry['start_s'] for entry in entries[1:]], [entry['end_s'] for entry in entries[:-1]])
        self.assertEqual(sorted(event['stretches_done'] for event in events), [1, 2, 3, 4, 5, 6])
        self.assertEqual({event['stretches_total'] for event in events}, {6})
        self.assertEqual(round(max(event['cost_usd'] for event in events), 2), 0.06)
        self.assertEqual({(event['media_id'], event['duration_s']) for event in events},
                         {(self.entry.id, 3.0), (other.id, 3.0)})
        self.assertEqual({(o['provider'], o['model'], o['effort'], o['timeout'], o['executable']) for o in stub.options},
                         {('claude', 'claude-haiku-5-5', 'low', 600, None)})

    def test_a_log_is_saved_only_after_every_frame_was_shown_and_it_tiles_the_stretch(self):
        self.settings(STRETCH_S=3.0, EVERY_S=0.2)
        replies = []

        def act(number, call, lo, hi, options):
            replies.append(log(call, (0, 3, 'early')))
            last = call('footage_frames', {'start': 2.4})
            self.assertEqual((images(last), read(last)['next_start']), (3, 0.0))
            replies.append(log(call, (0, 3, 'after the last frames only')))
            self.assertEqual(watch(call, 0.0), 12)
            replies.extend([log(call, (0, 1, 'a'), (1.5, 3, 'gap')), log(call, (0, 2, 'a'), (1, 3, 'overlap')),
                            log(call, (0, 2.5, 'early end')), log(call, (0, 3, 'x' * 301))])
            self.assertEqual(self.state()['state'], 'none')
            replies.append(log(call, (0.03, 1.02, ' a\n b '), (1.0, 2.96, 'c')))

        self.assertEqual(self.map(Stub(act))['files'][0]['state'], 'mapped')
        self.assertEqual([reply['valid'] for reply in replies], [False] * 6 + [True])
        self.assertEqual([reply['errors'] for reply in replies[:6]], [
            [footage_map.UNSEEN], [footage_map.UNSEEN], ['entry 1 must start at 1 and end later'],
            ['entry 1 must start at 2 and end later'], ['the last entry must end at 3'],
            ['entry 0 text must be at most 300 characters']])
        self.assertEqual(self.maps()[self.entry.asset.id], [{'start_s': 0.0, 'end_s': 1.02, 'text': 'a b'},
                                                            {'start_s': 1.02, 'end_s': 3.0, 'text': 'c'}])

    def test_a_repeated_frame_request_returns_no_image(self):
        def act(number, call, lo, hi, options):
            first, again = call('footage_frames', {'start': lo}), call('footage_frames', {'start': lo})
            self.assertEqual((images(first), images(again)), (2, 0))
            self.assertEqual((read(first), read(again)), ({'next_start': None}, {'next_start': None}))
            good(call, lo, hi)

        self.assertEqual(self.map(Stub(act))['files'][0]['state'], 'mapped')

    def test_a_file_without_sound_gets_a_map(self):
        silent = self.screencast('silent.mp4', audio=False)
        self.assertFalse(silent.asset.has_audio)
        self.assertEqual(self.map(Stub(), silent)['files'][0]['state'], 'mapped')
        self.assertEqual(len(self.maps(silent)[silent.asset.id]), 3)

    def test_a_second_run_makes_no_ai_call(self):
        self.map(Stub())
        result = self.map(never)
        self.assertEqual((result['sessions'], result['cost_usd'], result['error']), (0, 0, None))
        self.assertEqual(result['files'][0]['state'], 'mapped')

    def test_other_content_model_rate_or_version_make_a_new_map_and_a_renamed_file_does_not(self):
        self.map(Stub())
        renamed = broll_media.register_media(
            [shutil.copy(self.entry.asset.path, Path(self.project) / 'renamed.mp4')], 'screencast', {}, 30)[0]
        self.assertNotEqual(renamed.id, self.entry.id)
        self.assertEqual(self.map(never, renamed)['files'][0]['state'], 'mapped')
        for name, value in (('MODEL', 'another-model'), ('EVERY_S', 0.25), ('VERSION', 2)):
            with patch.object(footage_map, name, value):
                self.assertEqual(self.state()['state'], 'none', name)
                stub = Stub()
                self.assertEqual(self.map(stub)['sessions'], 3, name)
                self.assertEqual(self.map(never)['sessions'], 0, name)
        self.assertEqual(self.map(never)['sessions'], 0)
        self.assertEqual(self.map(Stub(), self.screencast('other.mp4', color='red'))['sessions'], 3)
        self.assertEqual(len(list((Path(self.project) / 'cache' / 'footage-map').glob('*.json'))), 5)

    def test_the_model_name_reaches_the_session(self):
        with patch.object(footage_map, 'MODEL', 'another-model'):
            stub = Stub()
            self.map(stub)
        self.assertEqual({options['model'] for options in stub.options}, {'another-model'})

    def test_codex_uses_terra_and_reports_no_cost_or_time(self):
        plan = footage_map.estimate(self.project, [self.entry], 'codex')
        self.assertEqual((plan['provider'], plan['stretches'], plan['cost_usd'], plan['time_s'], plan['files'][0]['cost_usd']),
                         ('codex', 3, None, None, None))
        events, stub = [], Stub()
        with patch('graycut.footage_map.run_provider', side_effect=stub):
            result = footage_map.map_footage(self.project, [self.entry], CancelToken(), events.append, provider='codex')
        self.assertEqual({(o['provider'], o['model'], o['effort']) for o in stub.options}, {('codex', 'gpt-6.1-terra', 'low')})
        self.assertEqual((result['cost_usd'], {event['cost_usd'] for event in events}), (None, {None}))
        self.assertEqual({stretch['model'] for stretch in footage_map.read_map(self.project, self.entry.asset)}, {'gpt-6.1-terra'})

    def test_switching_provider_keeps_finished_parts_and_pays_only_for_the_rest(self):
        def act(number, call, lo, hi, options):
            if number == 2:
                raise ProviderError('usage limit reached')
            good(call, lo, hi)

        self.map(Stub(act))
        stub = Stub()
        with patch('graycut.footage_map.run_provider', side_effect=stub):
            footage_map.map_footage(self.project, [self.entry], CancelToken(), provider='codex')
        self.assertEqual((stub.calls, self.state()['state']), ([(1.0, 2.0), (2.0, 3.0)], 'mapped'))
        self.assertEqual([stretch['model'] for stretch in footage_map.read_map(self.project, self.entry.asset)],
                         ['claude-haiku-5-5', 'gpt-6.1-terra', 'gpt-6.1-terra'])
        self.assertEqual(self.map(never)['files'][0]['state'], 'mapped')

    def test_a_map_saved_before_codex_support_is_still_found(self):
        asset = replace(self.entry.asset, sha256='a' * 64)
        with patch.object(footage_map, 'EVERY_S', 2.0):
            self.assertEqual(footage_map.map_path('p', asset)[0].name, 'ea8d61d989459a3f6a19318a4f2952039cfb1c061aaf48f6208aa9e0267b4f4a.json')

    def test_a_failed_session_stops_the_run_and_the_next_run_asks_only_for_the_rest(self):
        other = self.screencast('other.mp4', color='red')

        def act(number, call, lo, hi, options):
            if number == 2:
                raise ProviderError('usage limit reached')
            good(call, lo, hi)

        result = self.map(Stub(act), self.entry, other)
        self.assertEqual((result['sessions'], result['error'], result['cost_usd']), (2, 'usage limit reached', 0.01))
        self.assertEqual([(item['state'], item['done_s'], item['error']) for item in result['files']],
                         [('partial', 1.0, 'usage limit reached'),
                          ('none', 0, 'Stopped after another screencast failed: usage limit reached')])
        self.assertEqual(self.maps(self.entry, other), {})
        stub = Stub()
        result = self.map(stub, self.entry, other)
        self.assertEqual(stub.calls, [(1.0, 2.0), (2.0, 3.0), (0.0, 1.0), (1.0, 2.0), (2.0, 3.0)])
        self.assertEqual([(item['state'], item['error']) for item in result['files']], [('mapped', None)] * 2)

    def test_sessions_already_running_when_one_fails_finish_and_are_saved(self):
        self.settings(PARALLEL=6)
        started = threading.Barrier(3)

        def act(number, call, lo, hi, options):
            started.wait(10)
            if lo == 1.0:
                raise ProviderError('usage limit reached')
            good(call, lo, hi)

        result = self.map(Stub(act))
        self.assertEqual((result['sessions'], result['error'], round(result['cost_usd'], 2)), (3, 'usage limit reached', 0.02))
        self.assertEqual(self.state(), {'state': 'partial', 'done_s': 2.0})
        stub = Stub()
        self.assertEqual((self.map(stub)['files'][0]['state'], stub.calls), ('mapped', [(1.0, 2.0)]))

    def test_a_model_that_never_hands_in_a_valid_log_fails_its_stretch(self):
        result = self.map(Stub(lambda *args: None))
        self.assertEqual((result['sessions'], result['cost_usd'], result['files'][0]['state']), (1, 0.01, 'none'))
        self.assertIn('ended without a valid log', result['files'][0]['error'])

    def test_a_cancel_keeps_finished_stretches_and_saves_nothing_after_it(self):
        token = CancelToken()

        def act(number, call, lo, hi, options):
            good(call, lo, hi)
            if number == 2:
                options['cancel'].cancel()

        stub = Stub(act)
        with self.assertRaises(Cancelled):
            self.map(stub, token=token)
        self.assertEqual(stub.calls, [(0.0, 1.0), (1.0, 2.0)])
        self.assertEqual(self.state(), {'state': 'partial', 'done_s': 1.0})

    def test_a_stretch_whose_file_changed_under_it_is_thrown_away(self):
        def act(number, call, lo, hi, options):
            good(call, lo, hi)
            with open(self.entry.asset.path, 'ab') as source:
                source.write(b'changed')

        result = self.map(Stub(act))
        self.assertEqual((result['sessions'], result['cost_usd'], result['error']), (1, 0.01, footage_map.CHANGED))
        self.assertEqual((result['files'][0]['state'], result['files'][0]['error']), ('none', footage_map.CHANGED))
        self.assertFalse(list((Path(self.project) / 'cache' / 'footage-map').glob('*.json')))

    def test_two_entries_with_the_same_content_are_paid_for_once(self):
        copy = Path(self.project) / 'copy.mp4'
        shutil.copy(self.entry.asset.path, copy)
        twin = broll_media.register_media([str(copy)], 'screencast', {self.entry.id: self.entry}, 30)[0]
        self.assertEqual(footage_map.estimate(self.project, [self.entry, twin])['stretches'], 3)
        stub = Stub()
        result = self.map(stub, self.entry, twin)
        self.assertEqual(len(stub.calls), 3)
        self.assertEqual([item['state'] for item in result['files']], ['mapped', 'mapped'])

    def test_a_missing_or_changed_file_is_reported_and_not_mapped(self):
        gone, changed = self.screencast('gone.mp4', color='red'), self.screencast('changed.mp4', color='green')
        Path(gone.asset.path).unlink()
        with open(changed.asset.path, 'ab') as source:
            source.write(b'changed')
        stub = Stub()
        result = self.map(stub, gone, self.entry, changed)
        self.assertEqual([(item['state'], item['error']) for item in result['files']],
                         [('none', 'Source is missing'), ('mapped', None), ('none', footage_map.CHANGED)])
        self.assertEqual((len(stub.calls), result['error']), (3, None))

    def test_a_finished_map_is_not_used_once_its_file_changed_on_disk(self):
        self.map(Stub())
        self.assertEqual(self.state()['state'], 'mapped')
        with open(self.entry.asset.path, 'ab') as source:
            source.write(b'changed')
        self.assertEqual((self.state(), self.maps()), ({'state': 'none', 'done_s': 0}, {}))
        result = self.map(never)
        self.assertEqual((result['files'][0]['state'], result['files'][0]['error']), ('none', footage_map.CHANGED))

    def test_a_damaged_map_file_counts_as_absent_and_is_made_again(self):
        self.map(Stub())
        path = footage_map.map_path(self.project, self.entry.asset)[0]
        saved = json.loads(path.read_text())
        self.assertEqual(set(saved), {'identity', 'duration_s', 'stretches'})
        self.assertEqual(saved['identity'], {'sha256': self.entry.asset.sha256, 'model': 'claude-haiku-5-5',
                                             'every_s': 0.5, 'version': 1})
        self.assertEqual(saved['stretches'][0], {'start_s': 0.0, 'end_s': 1.0, 'cost_usd': 0.01,
                                                 'model': 'claude-haiku-5-5', 'entries': [{'start_s': 0.0, 'end_s': 1.0, 'text': 'screen 0'}]})

        def damaged(change):
            data = json.loads(json.dumps(saved))
            change(data)
            return json.dumps(data)

        for text in ('{not json', '[]',
                     damaged(lambda data: data['stretches'][1]['entries'][0].update(end_s=1.5)),
                     damaged(lambda data: data['stretches'][1].update(start_s=0.5)),
                     damaged(lambda data: data['stretches'].reverse()),
                     damaged(lambda data: data['stretches'][0]['entries'][0].update(note='extra')),
                     damaged(lambda data: data.update(duration_s=4.0))):
            path.write_text(text)
            self.assertEqual(self.state(), {'state': 'none', 'done_s': 0}, text)
        self.assertEqual(self.map(Stub())['sessions'], 3)
        self.assertEqual(self.state()['state'], 'mapped')

    def test_only_a_complete_map_of_a_screencast_is_handed_out_as_text(self):
        intro = self.screencast('intro.mp4', role='intro', color='red')
        self.map(Stub(), self.entry, intro)
        maps = self.maps(self.entry, intro)
        self.assertEqual(list(maps), [self.entry.asset.id])
        assets = {self.entry.asset.id: replace(self.entry.asset, duration_s=998.233), 'b': self.entry.asset}
        self.assertEqual(footage_map.map_text(maps, assets),
                         f'## {self.entry.asset.id} (998.2 s)\n0.0-1.0 screen 0\n1.0-2.0 screen 1\n2.0-3.0 screen 2')
        both = {**maps, 'b': [{'start_s': 0.0, 'end_s': 28.06, 'text': 'Chrome, GitHub'}]}
        self.assertTrue(footage_map.map_text(both, assets).endswith('screen 2\n\n## b (3.0 s)\n0.0-28.0 Chrome, GitHub'))

    def test_the_estimate_is_arithmetic_on_what_is_left(self):
        def fail(number, call, lo, hi, options):
            if number == 2:
                raise ProviderError('stop')
            good(call, lo, hi)

        self.map(Stub(fail))
        plan = footage_map.estimate(self.project, [self.entry, self.screencast('intro.mp4', role='intro', color='red')])
        self.assertEqual((plan['screencasts'], plan['seconds'], plan['stretches'], plan['time_s']), (1, 2.0, 2, 90))
        self.assertEqual(plan['files'], [{'media_id': self.entry.id, 'seconds': 2.0, 'stretches': 2,
                                          'cost_usd': 2.0 * 0.000135}])
        self.map(Stub())
        self.assertEqual(footage_map.estimate(self.project, [self.entry]),
                         {'provider': 'claude', 'screencasts': 0, 'seconds': 0, 'stretches': 0, 'cost_usd': 0, 'time_s': 0, 'files': []})
        self.settings(STRETCH_S=120.0, EVERY_S=2.0)
        long = replace(self.entry, asset=replace(self.entry.asset, duration_s=998.233))
        plan = footage_map.estimate(self.project, [long])
        self.assertEqual((plan['screencasts'], plan['stretches']), (1, 9))
        self.assertAlmostEqual(plan['seconds'], 998.233)
        self.assertAlmostEqual(plan['cost_usd'], 998.233 * 0.000135)
        self.assertAlmostEqual(plan['time_s'], 998.233 * 0.121)
        self.assertEqual(footage_map.estimate(self.project, [self.entry])['time_s'], 90)


class ServerTests(FootageCase):
    def server(self, *entries):
        broll_media.seed_media(self.project, [self.entry, *entries])
        server = Server(io.StringIO())
        server.m_project_open({'project': self.project, 'inputs': []})
        return server

    def messages(self, server):
        return [json.loads(line) for line in server._out.getvalue().splitlines()]

    def rows(self, server):
        return {row['asset']['filename']: row for row in server.m_media_list({})['media']}

    def test_footage_map_sends_progress_and_cost_and_the_media_list_shows_the_state(self):
        silent, intro = self.screencast('silent.mp4', audio=False), self.screencast('intro.mp4', role='intro', color='red')
        server, stub = self.server(silent, intro), Stub()
        self.assertEqual(server._methods['footage.map'], (server._map_footage, True))
        self.assertEqual(self.rows(server)['screen.mp4']['footage_map'], {'state': 'none', 'done_s': 0})
        self.assertEqual(server.m_footage_estimate({})['stretches'], 6)
        with patch('graycut.footage_map.run_provider', side_effect=stub):
            server._dispatch({'id': 1, 'method': 'footage.map', 'params': {'executable': '/opt/claude'}})
            server._worker.join(20)
        self.assertFalse(server._busy)
        messages = self.messages(server)
        events = [message['params'] for message in messages if message.get('method') == 'footage.progress']
        self.assertEqual([event['stretches_done'] for event in events], [1, 2, 3, 4, 5, 6])
        self.assertEqual(set(events[0]), {'media_id', 'done_s', 'duration_s', 'stretches_done', 'stretches_total', 'cost_usd'})
        self.assertEqual((events[-1]['media_id'], events[-1]['done_s'], events[-1]['stretches_total'],
                          round(events[-1]['cost_usd'], 2)), (silent.id, 3.0, 6, 0.06))
        result = messages[-1]['result']
        self.assertEqual((messages[-1]['id'], result['sessions'], round(result['cost_usd'], 2)), (1, 6, 0.06))
        self.assertEqual([(item['media_id'], item['state']) for item in result['files']],
                         [(self.entry.id, 'mapped'), (silent.id, 'mapped')])
        self.assertEqual({options['executable'] for options in stub.options}, {'/opt/claude'})
        rows = self.rows(server)
        self.assertEqual((rows['silent.mp4']['readiness'], rows['silent.mp4']['footage_map']),
                         ('no_audio', {'state': 'mapped', 'done_s': 3.0}))
        self.assertEqual((rows['screen.mp4']['readiness'], rows['screen.mp4']['footage_map']['state']), ('pending', 'mapped'))
        self.assertIsNone(rows['intro.mp4']['footage_map'])
        self.assertEqual(server.m_footage_estimate({})['screencasts'], 0)
        with patch('graycut.footage_map.run_provider', side_effect=never):
            self.assertEqual(server._map_footage({})['sessions'], 0)

    def test_the_server_passes_codex_on_and_refuses_an_unknown_provider(self):
        server, stub = self.server(), Stub()
        self.assertIsNone(server.m_footage_estimate({'provider': 'codex'})['cost_usd'])
        with patch('graycut.footage_map.run_provider', side_effect=stub):
            server._map_footage({'provider': 'codex', 'executable': '/opt/codex'})
        self.assertEqual({(o['provider'], o['model'], o['executable']) for o in stub.options},
                         {('codex', 'gpt-6.1-terra', '/opt/codex')})
        with self.assertRaises(RpcError):
            server._map_footage({'provider': 'other'})

    def test_while_mapping_other_long_requests_and_edits_are_refused_and_cancel_keeps_finished_parts(self):
        server, entered, release = self.server(), threading.Event(), threading.Event()

        def act(number, call, lo, hi, options):
            good(call, lo, hi)
            if number == 2:
                entered.set()
                release.wait(10)
                options['cancel'].check()

        with patch('graycut.footage_map.run_provider', side_effect=Stub(act)):
            server._dispatch({'id': 1, 'method': 'footage.map'})
            try:
                self.assertTrue(entered.wait(10))
                for rid, method in ((2, 'plan.coverage'), (3, 'footage.map'), (4, 'broll.settings.save')):
                    server._dispatch({'id': rid, 'method': method})
                    self.assertEqual(self.messages(server)[-1]['error']['code'], BUSY, method)
                server._dispatch({'id': 5, 'method': 'footage.estimate'})
                self.assertEqual(self.messages(server)[-1]['result']['stretches'], 2)
                self.assertEqual(self.rows(server)['screen.mp4']['footage_map'], {'state': 'partial', 'done_s': 1.0})
                server._dispatch({'id': 6, 'method': 'cancel'})
            finally:
                release.set()
                server._worker.join(20)
        self.assertEqual(self.messages(server)[-1]['error']['code'], CANCELLED)
        self.assertFalse(server._busy)
        self.assertEqual(self.rows(server)['screen.mp4']['footage_map'], {'state': 'partial', 'done_s': 1.0})

    def test_a_failed_run_answers_normally_with_the_error_and_a_bad_executable_is_refused(self):
        server = self.server()

        def fail(*args, **options):
            raise ProviderError('claude is not installed')

        with patch('graycut.footage_map.run_provider', side_effect=fail):
            result = server._map_footage({})
        self.assertEqual((result['error'], result['files'][0]['error'], result['sessions']),
                         ('claude is not installed', 'claude is not installed', 1))
        with self.assertRaises(RpcError):
            server._map_footage({'executable': 5})

    def test_a_run_maps_only_the_approved_files_and_pays_nothing_when_the_work_grew(self):
        later = self.screencast('later.mp4', color='red')
        server = self.server(later)
        approved = server.m_footage_estimate({})
        self.assertEqual(approved['stretches'], 6)
        with patch('graycut.footage_map.run_provider', side_effect=never):
            grown = server._map_footage({'media_ids': [self.entry.id, later.id], 'stretches': 5})
        self.assertEqual((grown['error'], grown['sessions'], grown['cost_usd']),
                         ('The footage changed after the cost question was shown', 0, 0.0))
        stub = Stub()
        with patch('graycut.footage_map.run_provider', side_effect=stub):
            result = server._map_footage({'media_ids': [self.entry.id], 'stretches': 3})
        self.assertEqual((result['error'], result['sessions'], [item['media_id'] for item in result['files']]),
                         (None, 3, [self.entry.id]))
        self.assertEqual(self.rows(server)['later.mp4']['footage_map'], {'state': 'none', 'done_s': 0})
        for bad in ({'media_ids': 'all'}, {'media_ids': [1]}, {'stretches': -1}, {'stretches': 2.5}, {'stretches': True}):
            with self.assertRaises(RpcError):
                server._map_footage(bad)


class CliTests(FootageCase):
    def cli(self, stub, *flags):
        out, err = io.StringIO(), io.StringIO()
        with patch('graycut.footage_map.run_provider', side_effect=stub), redirect_stdout(out), redirect_stderr(err):
            code = main(['footage-map', '--project', self.project, *flags])
        return code, out.getvalue().splitlines(), err.getvalue().splitlines()

    def setUp(self):
        super().setUp()
        broll_media.seed_media(self.project, [self.entry])

    def test_the_dry_run_prints_the_estimate_and_calls_no_model(self):
        self.assertEqual(self.cli(never, '--dry-run'), (0, [
            'screen.mp4: 3 s to map in 3 parts, about $0.00',
            'To map: 1 screencasts, 3 s, 3 parts, about $0.00 and 2 min'], []))
        self.assertEqual(self.state()['state'], 'none')

    def test_the_command_maps_the_project_and_a_second_run_starts_no_session(self):
        code, out, err = self.cli(Stub())
        self.assertEqual((code, out), (0, ['screen.mp4: mapped, 3 of 3 s', '3 sessions, $0.03, 0 s']))
        self.assertEqual(err, ['screen.mp4: 1 of 3 s, part 1 of 3, $0.01', 'screen.mp4: 2 of 3 s, part 2 of 3, $0.02',
                               'screen.mp4: 3 of 3 s, part 3 of 3, $0.03'])
        self.assertEqual(self.cli(never), (0, ['screen.mp4: mapped, 3 of 3 s', '0 sessions, $0.00, 0 s'], []))
        self.assertEqual(self.cli(never, '--dry-run'), (0, ['To map: 0 screencasts, 0 s, 0 parts, about $0.00 and 0 min'], []))

    def test_a_stopped_run_names_the_error_and_exits_2(self):
        def fail(*args, **options):
            raise ProviderError('usage limit reached')

        code, out, err = self.cli(fail)
        self.assertEqual((code, out[0]), (2, 'screen.mp4: none, 0 of 3 s: usage limit reached'))

    def test_ctrl_c_stops_the_run_and_keeps_the_finished_parts(self):
        before = signal.getsignal(signal.SIGINT)

        def act(number, call, lo, hi, options):
            good(call, lo, hi)
            if number == 2:
                os.kill(os.getpid(), signal.SIGINT)
                deadline = time.monotonic() + 5
                while not options['cancel'].cancelled() and time.monotonic() < deadline:
                    time.sleep(0.01)

        stub = Stub(act)
        code, out, err = self.cli(stub)
        self.assertEqual((code, out, err[-1]), (130, [], 'footage-map cancelled; every finished part is saved'))
        self.assertEqual(stub.calls, [(0.0, 1.0), (1.0, 2.0)])
        self.assertEqual(self.state(), {'state': 'partial', 'done_s': 1.0})
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_a_project_that_cannot_be_read_fails_with_one_line(self):
        (Path(self.project) / 'media.json').write_text('{not json')
        code, out, err = self.cli(never)
        self.assertEqual((code, out), (2, []))
        self.assertTrue(err[0].startswith('footage-map failed: Cannot load media.json'), err)



class WordListTests(FootageCase):
    PR = ('Same Release Notes chat. Composer draft gains a second paragraph: "PR 413 in acme/ai is approved. '
          'Tell me if anything blocks merging..."')
    CD = ("Orca shows subagent 'Gray Cat review loop PR 220' appearing under Ship Cat, with a Bash command row "
          "'cd /work/AcmeProjects/thegraycut-shorts-layouts && ls ~/.claude/skills/graycat-review-loop'.")
    LAUNCHER = ("The Gray Cut launcher window: 'New Project', 'Open...', Recent projects 'sandcastle.thegraycut' and "
                "'plannotator-vs-crit.thegraycut'.")
    SETTINGS = ("Meeting Notes settings page: Agent Claude Code, Look around and Memory upkeep toggled on, Soul, "
                "Memory '1 file', Tools 10, Skills 1.")

    def words(self, folder, data):
        Path(folder).mkdir(parents=True, exist_ok=True)
        (Path(folder) / 'sensitive-footage.json').write_text(data if isinstance(data, str) else json.dumps(data))

    def test_never_show_words_match_on_word_edges_only(self):
        words = {'never_show': ['acme'], 'fine_to_show': ['The Gray Cut']}
        for text, hits in ((self.PR, ['acme']), (self.CD, ['acme']), (self.LAUNCHER, []), (self.SETTINGS, []),
                           ('acme-leads, acme_web_fe and Acme Projects', ['acme']),
                           ('It acmes twice', []), ('ACME', ['acme'])):
            self.assertEqual(footage_map.never_shown(words, text), hits, text)

    def test_a_fine_to_show_phrase_covers_the_never_show_word_inside_it(self):
        words = {'never_show': ['Gray', 'acme', 'Gray'], 'fine_to_show': ['The Gray Cut']}
        self.assertEqual(footage_map.never_shown(words, 'The Gray Cut launcher'), [])
        self.assertEqual(footage_map.never_shown(words, 'The Gray Cut opens Gray Cat review in acme'), ['Gray', 'acme'])

    def test_the_nearest_word_list_wins_and_a_parent_folder_counts(self):
        project = Path(self.project) / 'channel' / 'video'
        project.mkdir(parents=True)
        self.assertIsNone(footage_map.word_list(project))
        self.words(Path(self.project) / 'channel', {'never_show': ['acme']})
        self.assertEqual(footage_map.word_list(project), {'never_show': ['acme'], 'fine_to_show': []})
        self.words(project, {'fine_to_show': ['The Gray Cut']})
        self.assertEqual(footage_map.word_list(project), {'never_show': [], 'fine_to_show': ['The Gray Cut']})

    def test_a_broken_word_list_fails_naming_its_file(self):
        for data in ('{not json', '[]', {'never_show': 'acme'}, {'never_show': ['']}, {'never_show': [3]},
                     {'nevershow': ['acme']}):
            with self.subTest(data=data):
                self.words(self.project, data)
                with self.assertRaises(ValueError) as caught:
                    footage_map.word_list(self.project)
                self.assertIn(str(Path(self.project) / 'sensitive-footage.json'), str(caught.exception))
                with self.assertRaises(ValueError):
                    self.maps()

    def test_mapped_lines_carry_their_never_show_words_without_touching_the_cache(self):
        self.map(Stub(lambda number, call, lo, hi, options: (watch(call, lo), log(call, (lo, hi, [
            self.PR, self.LAUNCHER, self.SETTINGS][int(lo)])))))
        plain = self.maps()
        self.assertTrue(all('never_show' not in item for entries in plain.values() for item in entries))
        path = footage_map.map_path(self.project, self.entry.asset)[0]
        before = path.read_bytes()
        self.words(self.project, {'never_show': ['acme'], 'fine_to_show': ['The Gray Cut']})
        tagged = self.maps()
        self.assertEqual([item.get('never_show') for item in tagged[self.entry.asset.id]], [['acme'], None, None])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(footage_map.map_text(tagged, {self.entry.asset.id: self.entry.asset}).splitlines()[1:], [
            f'0.0-1.0 {self.PR} [never show: acme]', f'1.0-2.0 {self.LAUNCHER}', f'2.0-3.0 {self.SETTINGS}'])


if __name__ == '__main__':
    unittest.main()
