from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))

from graycut.edits import snapshot_path
from graycut.models import Asset, EditSegment
from graycut.server import CANCELLED, INVALID_PARAMS, RpcError, Server
from test_waveform_async import Wire


def asset(aid):
    return Asset(aid, f'/source/{aid}.mp4', f'{aid}.mp4', 2, '30/1', '30/1', 30,
                 160, 90, 16000, 1, f'{aid}0123456789abcdef')


class PreviewBesideJobsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.wire = Wire()
        self.server = Server(self.wire)
        self.server._session = SimpleNamespace(project=str(self.root / 'first'))
        self.server._last = SimpleNamespace(assets={'take': asset('take'), 'a': asset('a'), 'b': asset('b')})
        self.job_release = threading.Event()
        self.job_started = threading.Event()
        self.server._methods['footage.map'] = (self.held_job, True)
        read, write = os.pipe()
        self.input = os.fdopen(write, 'w', buffering=1)
        self.reader = os.fdopen(read)
        self.loop = threading.Thread(target=self.server.run, args=(self.reader,))
        self.loop.start()
        self.pending = {}

    def tearDown(self):
        self.job_release.set()
        if not self.input.closed:
            self.input.close()
        self.loop.join(5)
        self.reader.close()
        self.directory.cleanup()
        self.assertFalse(self.loop.is_alive())

    def held_job(self, params):
        self.job_started.set()
        while not self.job_release.wait(0.01):
            self.server._cancel.check()
        self.server._cancel.check()
        return {'ok': True}

    def send(self, rid, method, params=None):
        self.input.write(json.dumps({'id': rid, 'method': method, 'params': params or {}}) + '\n')

    def response(self, rid, timeout=2):
        if rid in self.pending:
            return self.pending.pop(rid)
        while True:
            message = self.wire.responses.get(timeout=timeout)
            if message.get('id') == rid:
                return message
            self.pending[message.get('id')] = message

    def hold_job(self):
        self.send(1, 'footage.map')
        self.assertTrue(self.job_started.wait(2))

    @staticmethod
    def fake_audio(asset, kind, cache_dir, cancel=None):
        return f'{cache_dir}/{asset.id}-{kind}.wav'

    @staticmethod
    def sleeping_audio():
        children = []
        started = threading.Event()
        original = subprocess.Popen

        def remember(*args, **kwargs):
            proc = original(*args, **kwargs)
            children.append(proc)
            started.set()
            return proc

        def sleeping(asset, kind, cache_dir, cancel=None):
            with patch('graycut.cancel.subprocess.Popen', side_effect=remember):
                cancel.run(['sleep', '30'])
            return 'never'
        return children, started, sleeping

    def test_audio_prepare_answers_while_a_job_runs(self):
        with patch('graycut.render.normalized_audio', side_effect=self.fake_audio):
            self.hold_job()
            self.send(2, 'audio.prepare', {'assets': [{'id': 'take', 'kind': 'speech'}]})
            reply = self.response(2)
            self.assertIn('take', reply['result']['paths'], reply)
            self.assertFalse(self.job_release.is_set())
            self.job_release.set()
            self.assertEqual(self.response(1)['result'], {'ok': True})

    def test_audio_beside_a_job_keeps_the_jobs_cancel(self):
        with patch('graycut.render.normalized_audio', side_effect=self.fake_audio):
            self.hold_job()
            self.send(2, 'cancel')
            self.assertTrue(self.response(2)['result']['cancelled'])
            self.send(3, 'audio.prepare', {'assets': [{'id': 'take', 'kind': 'speech'}]})
            self.assertIn('take', self.response(3)['result']['paths'])
            self.assertEqual(self.response(1)['error']['code'], CANCELLED)

    def test_cancel_stops_audio_preparation(self):
        children, started, sleeping = self.sleeping_audio()
        with patch('graycut.render.normalized_audio', side_effect=sleeping):
            self.send(2, 'audio.prepare', {'assets': [{'id': 'take', 'kind': 'speech'}]})
            self.assertTrue(started.wait(2))
            self.send(3, 'cancel')
            self.assertEqual(self.response(2)['error']['code'], CANCELLED)
            self.assertIsNotNone(children[0].wait(2))

    def test_audio_inputs_are_taken_on_arrival(self):
        seen = []
        waiting = threading.Event()
        go = threading.Event()

        def recording(asset, kind, cache_dir, cancel=None):
            seen.append(str(cache_dir))
            if len(seen) == 1:
                waiting.set()
                go.wait(2)
            return f'{cache_dir}/{asset.id}.wav'

        with patch('graycut.render.normalized_audio', side_effect=recording):
            self.send(2, 'audio.prepare', {'assets': [{'id': 'a', 'kind': 'speech'}, {'id': 'b', 'kind': 'speech'}]})
            self.assertTrue(waiting.wait(2))
            self.server._session = SimpleNamespace(project=str(self.root / 'second'))
            go.set()
            self.assertIn('result', self.response(2))
            self.assertEqual(seen, [str(self.root / 'first' / 'cache')] * 2)

    def test_bad_audio_request_is_refused_at_once(self):
        self.hold_job()
        self.send(2, 'audio.prepare', {'assets': 'x'})
        self.send(3, 'audio.prepare', {'assets': [{'id': 'take', 'kind': 'loud'}]})
        self.assertEqual(self.response(2)['error']['code'], INVALID_PARAMS)
        self.assertEqual(self.response(3)['error']['code'], INVALID_PARAMS)

    def write_ai_run(self, run_id, after_asset, after_kind):
        root = snapshot_path(self.server._session.project, run_id).parent
        root.mkdir(parents=True)
        before = asdict(EditSegment('take', 1, 0.0, 1.0, 0, 0, 1.0, seg_id='1'))
        after = {**before, 'asset_id': after_asset, 'kind': after_kind}
        (root / 'capture.json').write_text(json.dumps({'assets': {'take': asdict(asset('take'))}, 'current': [before]}))
        (root / 'result.json').write_text(json.dumps({'segments': [after]}))
        (root / 'validation.json').write_text('{}')

    def test_ai_details_prepares_audio_for_both_timelines(self):
        self.write_ai_run('good', 'take', 'external')
        with patch('graycut.render.normalized_audio', side_effect=self.fake_audio):
            details = self.server.m_ai_details({'id': 'good'})
        cache = self.root / 'first' / 'cache'
        expected = {'take': {'speech': f'{cache}/take-speech.wav', 'external': f'{cache}/take-external.wav'}}
        self.assertEqual(details['before']['audio_paths'], expected)
        self.assertEqual(details['after']['audio_paths'], expected)

    def test_ai_details_refuses_unknown_audio_sources(self):
        self.write_ai_run('missing', 'b', 'speech')
        self.write_ai_run('loud', 'take', 'loud')
        for run_id in ('missing', 'loud'):
            with self.subTest(run_id), patch('graycut.render.normalized_audio', side_effect=self.fake_audio), \
                 self.assertRaises(RpcError) as refused:
                self.server.m_ai_details({'id': run_id})
            self.assertEqual(refused.exception.code, INVALID_PARAMS)

    def test_end_of_input_cancels_audio_work(self):
        children, started, sleeping = self.sleeping_audio()
        with patch('graycut.render.normalized_audio', side_effect=sleeping):
            self.send(2, 'audio.prepare', {'assets': [{'id': 'take', 'kind': 'speech'}]})
            self.assertTrue(started.wait(2))
            began = time.monotonic()
            self.input.close()
            self.loop.join(5)
            self.assertFalse(self.loop.is_alive())
            self.assertLess(time.monotonic() - began, 5)
            self.assertIsNotNone(children[0].poll())


if __name__ == '__main__':
    unittest.main()
