from __future__ import annotations

import io
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))

from graycut import waveform
from graycut.cancel import CancelToken, Cancelled
from graycut.models import Asset, EditSegment
from graycut.script_norm import normalize_script
from graycut.server import CANCELLED, INTERNAL_ERROR, Server


class Wire:
    def __init__(self):
        self.responses = queue.Queue()

    def write(self, line):
        self.responses.put(json.loads(line))

    def flush(self):
        pass


class WaveformLoopTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.wire = Wire()
        self.server = Server(self.wire)
        self.asset = Asset('one', '/source/one.mp4', 'one.mp4', 2, '30/1', '30/1', 30,
                           160, 90, 16000, 1, 'abcdef0123456789')
        self.server._session = SimpleNamespace(project=str(self.root / 'old'))
        self.server._last = SimpleNamespace(assets={'one': self.asset},
                                            st=SimpleNamespace(regions_by_asset={'one': [(0.12345, 1.9)]}),
                                            summary={'owner': 'old'})
        read, write = os.pipe()
        self.input = os.fdopen(write, 'w', buffering=1)
        self.reader = os.fdopen(read)
        self.loop = threading.Thread(target=self.server.run, args=(self.reader,))
        self.loop.start()
        self.release = threading.Event()
        self.entered = threading.Event()
        self.calls = []
        self.pending = {}
        self.regions = [(0.12345, 1.9)]

    def tearDown(self):
        self.release.set()
        self.input.close()
        self.loop.join(5)
        self.reader.close()
        self.directory.cleanup()
        self.assertFalse(self.loop.is_alive())

    def send(self, rid, method, params=None):
        self.input.write(json.dumps({'id': rid, 'method': method, 'params': params or {}}) + '\n')

    def response(self, rid):
        if rid in self.pending:
            return self.pending.pop(rid)
        while True:
            message = self.wire.responses.get(timeout=2)
            if message.get('id') == rid:
                return message
            self.pending[message.get('id')] = message

    def blocked(self, asset, cache, cancel):
        self.calls.append((asset, cache, cancel))
        self.entered.set()
        if not self.release.wait(5):
            raise TimeoutError('test did not release decoder')
        cancel.check()
        return {'rate': 20, 'peaks': [0.25, 1.0]}

    def start_cold(self):
        self.send(1, 'waveform.get', {'asset_id': 'one'})
        self.assertTrue(self.entered.wait(2))

    def build(self, *args, **kwargs):
        spans, tokens = normalize_script('Hello world.')
        st = SimpleNamespace(assets=[self.asset], by_id={'one': self.asset},
            spoken_by_asset={'one': []}, corrected={'one': []}, regions_by_asset={'one': self.regions},
            tokens=tokens, script_sha='fixture', spans=spans, attempts=[])
        base = [EditSegment('one', spans[0].span_id, 0, 2, 0, 0, 1, seg_id='one')]
        return st, base, {span.span_id: span for span in spans}, {}, {}

    def prepare_timeline(self):
        take = self.root / 'one.mp4'
        take.write_bytes(b'fixture')
        script = self.root / 'script.md'
        script.write_text('Hello world.')
        self.send(40, 'project.open', {'project': str(self.root / 'old'), 'inputs': [str(take)],
                                      'script': str(script)})
        self.assertIn('result', self.response(40))
        self.send(41, 'align')
        self.assertIn('result', self.response(41))

    def test_cancel_read_and_real_edit_are_processed_before_decoder_release(self):
        with patch('graycut.server.build_segments', side_effect=self.build), \
                patch('graycut.server.peaks_for_asset', side_effect=self.blocked):
            self.prepare_timeline()
            self.start_cold()
            self.send(2, 'diagnostics.get')
            self.send(3, 'edits.apply', {'kind': 'delete', 'seg_id': 'one'})
            self.send(4, 'cancel')
            self.assertEqual(self.response(2)['result']['segments'], 1)
            edited = self.response(3)['result']
            self.assertEqual(edited['timeline']['segments'], [])
            self.assertEqual(edited['log'][-1]['status'], 'applied')
            self.assertTrue(self.response(4)['result']['cancelled'])
            self.assertFalse(self.release.is_set())
            self.assertTrue(self.calls[0][2].cancelled())
            self.release.set()
            self.assertEqual(self.response(1)['error']['code'], CANCELLED)

    def test_duplicates_share_preparation_and_each_get_regions(self):
        with patch('graycut.server.peaks_for_asset', side_effect=self.blocked):
            self.start_cold()
            self.send(2, 'waveform.get', {'asset_id': 'one'})
            self.send(3, 'diagnostics.get')
            self.response(3)
            self.release.set()
            expected = {'rate': 20, 'peaks': [0.25, 1.0], 'regions': [[0.123, 1.9]]}
            self.assertEqual(self.response(1)['result'], expected)
            self.assertEqual(self.response(2)['result'], expected)
            self.assertEqual(len(self.calls), 1)

    def test_failed_preparation_retries(self):
        with patch('graycut.server.peaks_for_asset', side_effect=[RuntimeError('bad media'),
                                                               {'rate': 20, 'peaks': [1.0]}]):
            self.send(1, 'waveform.get', {'asset_id': 'one'})
            self.assertEqual(self.response(1)['error']['code'], INTERNAL_ERROR)
            self.send(2, 'waveform.get', {'asset_id': 'one'})
            self.assertEqual(self.response(2)['result']['peaks'], [1.0])

    def test_cancelled_job_does_not_capture_retry(self):
        with patch('graycut.server.peaks_for_asset', side_effect=self.blocked):
            self.start_cold()
            self.send(2, 'cancel')
            self.response(2)
            self.send(3, 'waveform.get', {'asset_id': 'one'})
            self.release.set()
            self.assertEqual(self.response(1)['error']['code'], CANCELLED)
            self.assertEqual(self.response(3)['result']['peaks'], [0.25, 1.0])
            self.assertEqual(len(self.calls), 2)

    def test_cached_and_silent_reads_do_not_wait_for_cold_job(self):
        cached = Asset(**{**self.asset.__dict__, 'id': 'cached', 'sha256': 'cached'})
        silent = Asset(**{**self.asset.__dict__, 'id': 'silent', 'has_audio': False})
        self.server._last.assets.update(cached=cached, silent=silent)
        cache = waveform.waveform_cache(cached, self.root / 'old' / 'cache')
        cache.parent.mkdir(parents=True)
        cache.write_text(json.dumps({'rate': 20, 'peaks': [0.5]}))
        with patch('graycut.server.peaks_for_asset', side_effect=self.blocked):
            self.start_cold()
            self.send(2, 'waveform.get', {'asset_id': 'cached'})
            self.send(3, 'waveform.get', {'asset_id': 'silent'})
            self.assertEqual(self.response(2)['result']['peaks'], [0.5])
            self.assertEqual(self.response(3)['result']['peaks'], [])
            self.assertFalse(self.release.is_set())
            self.release.set()
            self.response(1)

    def test_project_replacement_keeps_captured_source_and_discards_old_result(self):
        take = self.root / 'new.mp4'
        take.write_bytes(b'fixture')
        with patch('graycut.server.peaks_for_asset', side_effect=self.blocked):
            self.start_cold()
            old_asset, cache, token = self.calls[0]
            self.send(2, 'project.open', {'project': str(self.root / 'new'), 'inputs': [str(take)]})
            self.assertIn('result', self.response(2))
            self.assertEqual(cache, self.root / 'old' / 'cache')
            self.assertIsNot(old_asset, self.asset)
            self.assertTrue(token.cancelled())
            self.release.set()
            self.assertEqual(self.response(1)['error']['code'], CANCELLED)
            self.assertIsNone(self.server._last)
            self.assertFalse((self.root / 'new' / 'cache').exists())

    def test_alignment_replacement_rejects_old_regions_in_same_session(self):
        with patch('graycut.server.build_segments', side_effect=self.build), \
                patch('graycut.server.peaks_for_asset', side_effect=self.blocked):
            self.prepare_timeline()
            session = self.server._session
            self.start_cold()
            self.regions = [(4.0, 5.0)]
            self.send(2, 'align')
            self.assertIn('result', self.response(2))
            self.assertIs(self.server._session, session)
            self.assertTrue(self.calls[0][2].cancelled())
            self.send(3, 'waveform.get', {'asset_id': 'one'})
            self.release.set()
            self.assertEqual(self.response(1)['error']['code'], CANCELLED)
            self.assertEqual(self.response(3)['result']['regions'], [[4.0, 5.0]])

    def replacement_during_fast_reply(self, silent):
        self.asset.has_audio = not silent
        with patch('graycut.server.build_segments', side_effect=self.build):
            self.prepare_timeline()
        aligning, finish_align = threading.Event(), threading.Event()
        captured, finish_read = threading.Event(), threading.Event()
        source = self.server._waveform_source

        def build(*args, **kwargs):
            aligning.set()
            self.assertTrue(finish_align.wait(3))
            return self.build(*args, **kwargs)

        def read(*args, **kwargs):
            captured.set()
            self.assertTrue(finish_read.wait(3))
            return {'rate': 20, 'peaks': [0.5]}

        def snapshot(params):
            result = source(params)
            if silent:
                read()
            return result

        try:
            with patch('graycut.server.build_segments', side_effect=build), \
                    patch('graycut.server.cached_peaks', side_effect=read), \
                    patch.object(self.server, '_waveform_source', side_effect=snapshot):
                self.send(2, 'align')
                self.assertTrue(aligning.wait(2))
                self.send(3, 'waveform.get', {'asset_id': 'one'})
                self.assertTrue(captured.wait(2))
                self.regions = [(4.0, 5.0)]
                finish_align.set()
                time.sleep(0.3)
                while not self.wire.responses.empty():
                    message = self.wire.responses.get()
                    self.pending[message.get('id')] = message
                self.assertNotIn(2, self.pending)
                finish_read.set()
                reply = self.response(3)
                self.assertEqual(reply['result']['regions'], [] if silent else [[0.123, 1.9]], reply)
                self.assertIn('result', self.response(2))
                self.assertEqual(self.server._last.st.regions_by_asset['one'], self.regions)
        finally:
            finish_align.set()
            finish_read.set()

    def test_alignment_waits_for_a_cached_waveform_read(self):
        self.replacement_during_fast_reply(silent=False)

    def test_alignment_waits_for_a_silent_waveform_reply(self):
        self.replacement_during_fast_reply(silent=True)

    def test_command_loop_cancel_terminates_decode_child(self):
        popen = subprocess.Popen
        processes = []

        def decoder(*args, **kwargs):
            proc = popen([sys.executable, '-c', 'import time; time.sleep(60)'], **kwargs)
            processes.append(proc)
            self.entered.set()
            return proc

        with patch('graycut.waveform.audio_input', side_effect=lambda path, cancel: ['-i', str(path)]), \
                patch('graycut.waveform.subprocess.Popen', side_effect=decoder):
            try:
                self.start_cold()
                self.send(2, 'cancel')
                self.assertTrue(self.response(2)['result']['cancelled'])
                self.send(3, 'diagnostics.get')
                self.assertEqual(self.response(3)['result'], {'owner': 'old'})
                self.assertEqual(self.response(1)['error']['code'], CANCELLED)
                self.assertIsNotNone(processes[0].poll())
                self.assertTrue(processes[0].stdout.closed)
            finally:
                for proc in processes:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait()

    def test_shutdown_cancels_and_joins_work(self):
        with patch('graycut.server.peaks_for_asset', side_effect=self.blocked):
            self.start_cold()
            self.send(2, 'shutdown')
            self.assertEqual(self.response(2)['result'], {'ok': True})
            self.assertTrue(self.calls[0][2].cancelled())
            self.release.set()
            self.assertEqual(self.response(1)['error']['code'], CANCELLED)
            self.loop.join(2)
            self.assertFalse(self.loop.is_alive())

    def test_eof_cancels_and_joins_work(self):
        stopped = threading.Event()
        original = self.server._cancel_waveforms

        def cancel():
            original()
            stopped.set()

        with patch('graycut.server.peaks_for_asset', side_effect=self.blocked), \
                patch.object(self.server, '_cancel_waveforms', side_effect=cancel):
            self.start_cold()
            self.input.close()
            self.assertTrue(stopped.wait(2))
            self.assertTrue(self.calls[0][2].cancelled())
            self.release.set()
            self.loop.join(2)
            self.assertFalse(self.loop.is_alive())


class WaveformProcessTests(unittest.TestCase):
    def test_cancel_kills_decoder_closes_pipe_and_leaves_cache_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            token = CancelToken()
            asset = Asset('one', '/source', 'one', 1, '30/1', '30/1', 30, 1, 1, 16000, 1, 'abc')
            processes, outcomes = [], []
            started = threading.Event()
            popen = subprocess.Popen

            def decoder(*args, **kwargs):
                proc = popen([sys.executable, '-c', 'import time; time.sleep(60)'], **kwargs)
                processes.append(proc)
                started.set()
                return proc

            def work():
                try:
                    waveform.peaks_for_asset(asset, Path(directory), token)
                except Exception as error:
                    outcomes.append(error)

            with patch('graycut.waveform.audio_input', side_effect=lambda path, cancel: ['-i', str(path)]), \
                patch('graycut.waveform.subprocess.Popen', side_effect=decoder):
                thread = threading.Thread(target=work)
                thread.start()
                try:
                    self.assertTrue(started.wait(2))
                    token.cancel()
                    thread.join(2)
                    self.assertFalse(thread.is_alive(), 'decoder outlived cancellation deadline')
                    self.assertIsInstance(outcomes[0], Cancelled)
                    self.assertIsNotNone(processes[0].poll())
                    self.assertTrue(processes[0].stdout.closed)
                    self.assertEqual(token._procs, set())
                    self.assertFalse(waveform.waveform_cache(asset, Path(directory)).exists())
                finally:
                    for proc in processes:
                        if proc.poll() is None:
                            proc.kill()
                        proc.wait()
                    thread.join(2)

    def test_watchdog_reaps_child_and_closes_pipe(self):
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                stdout=subprocess.PIPE)
        token = CancelToken()
        try:
            with patch('graycut.waveform.audio_input', side_effect=lambda path, cancel: ['-i', str(path)]), \
                patch('graycut.waveform.subprocess.Popen', return_value=proc):
                with self.assertRaisesRegex(RuntimeError, 'decode failed'):
                    waveform.decode_peaks('/source', timeout_s=0.02, cancel=token)
            self.assertIsNotNone(proc.poll())
            self.assertTrue(proc.stdout.closed)
            self.assertEqual(token._procs, set())
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()

    def test_decode_exception_reaps_child_and_pipe(self):
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                stdout=subprocess.PIPE)
        try:
            with patch('graycut.waveform.audio_input', side_effect=lambda path, cancel: ['-i', str(path)]), \
                patch('graycut.waveform.subprocess.Popen', return_value=proc), \
                    patch('graycut.waveform._stream_peaks', side_effect=ValueError('invalid PCM')):
                with self.assertRaisesRegex(ValueError, 'invalid PCM'):
                    waveform.decode_peaks('/source')
            self.assertIsNotNone(proc.poll())
            self.assertTrue(proc.stdout.closed)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()


if __name__ == '__main__':
    unittest.main()
