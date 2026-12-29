import copy
import errno
import functools
import io
import json
import multiprocessing
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from graycut import asr, asr_elevenlabs, credentials, pipeline, source
from graycut.ai_provider import ProviderError
from graycut.cancel import CancelToken, Cancelled
from graycut.edits import HistoryError
from graycut.server import CANCELLED, Server


RAW = {'segments': [{'words': [
    {'word': 'Hello', 'start': 0.1, 'end': 0.4, 'probability': 0.9},
    {'word': 'world.', 'start': 0.5, 'end': 0.9, 'probability': 0.9}]}]}
REAL_WORKER = source._prepare_worker


def processing_worker(entered, release, pids, phase, connection, prepare, args, engine, key, stop):
    def block():
        descendant = subprocess.Popen([sys.executable, '-c',
            'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'],
            start_new_session=True)
        Path(pids).write_text(json.dumps([os.getpid(), descendant.pid]))
        entered.set()
        if not release.wait(30):
            raise RuntimeError('test release timed out')

    def transcribe(*args, **kwargs):
        if phase == 'transcribe':
            block()
        return copy.deepcopy(RAW)

    def run_media(token, command, **kwargs):
        if phase == 'extract' and command[0] == 'ffmpeg':
            temporary = Path(command[-1])
            script = ('import pathlib,time; '
                      f'pathlib.Path({str(temporary)!r}).write_bytes(b"partial"); '
                      f'pathlib.Path({pids!r}).write_text(str(__import__("os").getpid())); '
                      'time.sleep(60)')
            command = [sys.executable, '-c', script]
            watcher = threading.Thread(target=lambda: (wait_for_path(Path(pids)), entered.set()), daemon=True)
            watcher.start()
        return run(token, command, **kwargs)

    def lexicon(*args, **kwargs):
        block()
        return {}

    def refine(*args, **kwargs):
        block()
        return {'used': False}

    run = CancelToken.run
    with patch.object(asr, 'speech_regions', return_value=[[0.0, 1.0]]), \
            patch.object(asr.LocalWhisperEngine, 'raw_transcribe', side_effect=transcribe), \
            patch.object(asr_elevenlabs.ElevenLabsEngine, 'raw_transcribe', side_effect=transcribe), \
            patch.object(CancelToken, 'run', new=run_media):
        if phase == 'lexicon':
            pipeline.build_lexicon = lexicon
        if phase == 'mfa':
            pipeline.mfa_adapter.refine = refine
        REAL_WORKER(connection, prepare, args, engine, key, stop)


def wait_for_path(path):
    deadline = time.monotonic() + 10
    while not path.exists():
        if time.monotonic() > deadline:
            raise RuntimeError(f'timed out waiting for {path}')
        time.sleep(0.01)


def partial_worker(entered, release, connection, prepare, args, engine, key, stop):
    os.setsid()
    os.write(connection.fileno(), struct.pack('!i', 1_000_000) + b'partial')
    entered.set()
    release.wait(30)


def malformed_worker(connection, prepare, args, engine, key, stop):
    os.setsid()
    connection.send_bytes(b'invalid pickle')
    connection.recv()


def abrupt_worker(connection, prepare, args, engine, key, stop, detached=False):
    os.setsid()
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                             pass_fds=(connection.fileno(),), start_new_session=detached)
    Path(args[0]).write_text(str(child.pid))
    os._exit(7)


def result_worker(value, log, cancel):
    log('worker progress')
    return value


def failing_worker(kind, log, cancel):
    if kind == 'missing':
        raise credentials.MissingAPIKey('elevenlabs')
    if kind == 'history':
        raise HistoryError('history changed')
    if kind == 'provider':
        raise ProviderError('usage limit reached', 'usage_limit')
    error = asr.EngineFailure('refused fake-secret-key')
    error.kind = asr.AUTH_REJECTED
    raise error


class ScriptedCancellationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.media_directory = tempfile.TemporaryDirectory()
        cls.media = Path(cls.media_directory.name) / 'take.mp4'
        subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=32x32:d=1',
                        '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1', '-shortest', str(cls.media)],
                       check=True, stdout=subprocess.DEVNULL, timeout=30)

    @classmethod
    def tearDownClass(cls):
        cls.media_directory.cleanup()

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.project = self.root / 'project'
        self.script = self.root / 'script.md'
        self.script.write_text('Hello world.')
        self.context = multiprocessing.get_context('spawn')
        self.before = {child.pid for child in multiprocessing.active_children()}
        self.readers = {thread for thread in threading.enumerate() if thread.name.endswith("(receive)")}

    def tearDown(self):
        self.assertEqual({child.pid for child in multiprocessing.active_children()}, self.before)
        self.assertEqual({thread for thread in threading.enumerate()
                          if thread.name.endswith("(receive)")}, self.readers)

    def server(self, engine='local', **options):
        server = Server(io.StringIO(), engine=engine)
        server.m_project_open({'project': str(self.project), 'script': str(self.script),
                               'inputs': [str(self.media)], **options})
        for name in ('timeline.json', 'transcript.edited.md', 'script.edited.md'):
            (self.project / name).write_text('previous successful result')
        return server

    def saved(self):
        return {p.name: p.read_bytes() for p in self.project.iterdir() if p.is_file() and p.name != 'lexicon.json'}

    def assert_dead(self, pids):
        for pid in pids:
            status = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
            self.assertTrue(not status or status.startswith('Z'), (pid, status))

    def cancel_stage(self, phase, engine='local', **options):
        server = self.server(engine, **options)
        before = self.saved()
        prior_result = SimpleNamespace()
        server._last = prior_result
        entered, release = self.context.Event(), self.context.Event()
        pids = self.root / 'pids.json'
        worker = functools.partial(processing_worker, entered, release, str(pids), phase)
        with patch.object(source, '_prepare_worker', worker):
            server._start_async(1, server._align)
            try:
                self.assertTrue(entered.wait(15), server._out.getvalue())
                started = time.monotonic()
                server.m_cancel({})
                server._worker.join(5)
                self.assertFalse(server._worker.is_alive(), server._out.getvalue())
                self.assertLess(time.monotonic() - started, 5)
            finally:
                if server._worker.is_alive():
                    release.set()
                server._worker.join(5)
        responses = [json.loads(line) for line in server._out.getvalue().splitlines()]
        self.assertEqual(responses[-1]['error']['code'], CANCELLED, responses)
        self.assertTrue(any(r.get('method') == 'progress' for r in responses))
        self.assertIs(server._last, prior_result)
        self.assertEqual(self.saved(), before)
        ids = json.loads(pids.read_text())
        self.assert_dead(ids if isinstance(ids, list) else [ids])
        caches = list((self.project / 'cache' / 'asr').glob('*.json'))
        if phase == 'mfa':
            self.assertEqual(len(caches), 1)
            self.assertIsNotNone(asr.load_asr_cache(caches[0]))
        else:
            self.assertEqual(caches, [])
        self.assertFalse(list((self.project / 'cache' / 'audio').glob('.audio-*')))

    def test_cancel_during_extraction_keeps_previous_result_and_removes_partial_audio(self):
        self.cancel_stage('extract')

    def test_cancel_during_local_transcription_kills_worker_and_detached_descendant(self):
        self.cancel_stage('transcribe')

    def test_cancel_during_fake_hosted_transcription_makes_no_paid_call(self):
        with patch.dict(os.environ, {'ELEVENLABS_API_KEY': 'fake-secret-key'}):
            self.cancel_stage('transcribe', 'elevenlabs')

    def test_cancel_interrupts_optional_lexicon_and_mfa(self):
        for phase, options in [('lexicon', {'use_llm': True}), ('mfa', {'use_mfa': True})]:
            with self.subTest(phase=phase):
                self.cancel_stage(phase, **options)

    def test_cancel_before_start_does_no_work(self):
        token = CancelToken()
        token.cancel()
        with patch('multiprocessing.context.SpawnProcess.start', side_effect=AssertionError('spawned')):
            with self.assertRaises(Cancelled):
                pipeline.prepare(str(self.script), [str(self.media)], str(self.project), cancel=token)
        self.assertFalse(self.project.exists())

    def test_partial_result_frame_does_not_block_cancel(self):
        entered, release = self.context.Event(), self.context.Event()
        token, outcomes = CancelToken(), []

        def work():
            try:
                source._prepare_in_process(result_worker, ('unused',), 'local', lambda _: None, token)
            except Exception as exc:
                outcomes.append(exc)

        with patch.object(source, '_prepare_worker', functools.partial(partial_worker, entered, release)):
            thread = threading.Thread(target=work)
            thread.start()
            try:
                self.assertTrue(entered.wait(10))
                token.cancel()
                thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertEqual([type(e) for e in outcomes], [Cancelled])
            finally:
                if thread.is_alive():
                    release.set()
                thread.join(5)

    def test_malformed_result_from_live_child_fails_without_waiting_for_cancel(self):
        token, outcomes = CancelToken(), []

        def work():
            try:
                source._prepare_in_process(result_worker, ('unused',), 'local', lambda _: None, token)
            except Exception as exc:
                outcomes.append(exc)

        with patch.object(source, '_prepare_worker', malformed_worker):
            thread = threading.Thread(target=work)
            thread.start()
            thread.join(5)
            if thread.is_alive():
                token.cancel()
                thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual([type(e) for e in outcomes], [RuntimeError])
            self.assertIn('could not read a result', str(outcomes[0]))

    def test_abrupt_exit_with_inherited_pipe_fails_and_kills_descendant(self):
        pids = self.root / 'pid'
        with patch.object(source, '_prepare_worker', abrupt_worker):
            started = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, 'exited without a result'):
                source._prepare_in_process(result_worker, (str(pids),), 'local', lambda _: None, CancelToken())
            self.assertLess(time.monotonic() - started, 5)
        self.assert_dead([int(pids.read_text())])

    def test_abrupt_detached_child_cannot_hold_receiver_open(self):
        pids = self.root / 'pid'
        try:
            with patch.object(source, '_prepare_worker', functools.partial(abrupt_worker, detached=True)):
                started = time.monotonic()
                with self.assertRaisesRegex(RuntimeError, 'exited without a result'):
                    source._prepare_in_process(result_worker, (str(pids),), 'local', lambda _: None, CancelToken())
                self.assertLess(time.monotonic() - started, 5)
                self.assertEqual({thread for thread in threading.enumerate()
                                  if thread.name.endswith("(receive)")}, self.readers)
        finally:
            if pids.exists():
                try:
                    os.killpg(int(pids.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_disconnected_socket_preserves_cancellation_and_worker_failure(self):
        from graycut.ai_provider import _worker_process_groups
        shutdown = socket.socket.shutdown
        pids = self.root / 'pid'
        for cancelled in (False, True):
            token, calls = CancelToken(), []

            def disconnect(channel, mode):
                calls.append(True)
                shutdown(channel, mode)
                raise OSError(errno.ENOTCONN, 'Socket is not connected')

            def groups_before_cleanup(pid):
                groups = _worker_process_groups(pid)
                if cancelled:
                    token.cancel()
                return groups

            try:
                with self.subTest(cancelled=cancelled), \
                        patch.object(source, '_prepare_worker', functools.partial(abrupt_worker, detached=True)), \
                        patch.object(socket.socket, 'shutdown', new=disconnect), \
                        patch('graycut.ai_provider._worker_process_groups', side_effect=groups_before_cleanup):
                    with self.assertRaises(Cancelled if cancelled else RuntimeError):
                        source._prepare_in_process(result_worker, (str(pids),), 'local', lambda _: None, token)
                    self.assertEqual(calls, [True])
            finally:
                if pids.exists():
                    try:
                        os.killpg(int(pids.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_large_result_and_progress_round_trip_under_spawn(self):
        messages = []
        value = b'x' * 8_000_000
        result = source._prepare_in_process(result_worker, (value,), 'local', messages.append, CancelToken())
        self.assertEqual(result, value)
        self.assertEqual(messages, ['worker progress'])

    def test_child_failures_keep_rpc_error_categories_and_redact_keys(self):
        with patch.dict(os.environ, {'ELEVENLABS_API_KEY': 'fake-secret-key'}):
            for kind, error_type in [('missing', credentials.MissingAPIKey), ('history', HistoryError),
                                     ('engine', asr.EngineFailure)]:
                with self.subTest(kind=kind), self.assertRaises(error_type) as error:
                    source._prepare_in_process(failing_worker, (kind,), 'elevenlabs', lambda _: None, CancelToken())
                self.assertNotIn('fake-secret-key', str(error.exception))
                if kind == 'engine':
                    self.assertEqual(error.exception.kind, asr.AUTH_REJECTED)

    def test_a_provider_error_kind_is_not_a_transcription_failure(self):
        with self.assertRaises(RuntimeError) as error:
            source._prepare_in_process(failing_worker, ('provider',), 'local', lambda _: None, CancelToken())
        self.assertEqual(str(error.exception), 'usage limit reached')

    def test_cancel_during_worker_cleanup_wins_over_completed_result(self):
        from graycut.ai_provider import _worker_process_groups
        token = CancelToken()

        def cancel_after_result(pid):
            groups = _worker_process_groups(pid)
            token.cancel()
            return groups

        with patch('graycut.ai_provider._worker_process_groups', side_effect=cancel_after_result):
            with self.assertRaises(Cancelled):
                source._prepare_in_process(result_worker, ('complete',), 'local', lambda _: None, token)

    def test_nondefault_settings_apply_in_parent_and_spawned_build(self):
        from graycut import trim
        from graycut.settings import EngineSettings
        server = self.server()
        (self.project / 'settings.json').write_text(json.dumps({'pre_roll_ms': 375}))
        entered, release = self.context.Event(), self.context.Event()
        worker = functools.partial(processing_worker, entered, release, str(self.root / 'pids'), 'success')
        try:
            with patch.object(source, '_prepare_worker', worker):
                server._align()
            self.assertEqual(trim.PRE_ROLL_MS, 375)
            server._reapply()
            self.assertEqual(trim.PRE_ROLL_MS, 375)
        finally:
            EngineSettings().apply()

    def test_cancelled_script_free_build_does_not_publish_derived_script_pair(self):
        server = self.server(script=None)
        entered, release = self.context.Event(), self.context.Event()
        worker = functools.partial(processing_worker, entered, release, str(self.root / 'pids'), 'success')
        commit = server._cancel.commit

        def cancel_before_commit(action):
            server._cancel.cancel()
            return commit(action)

        with patch.object(source, '_prepare_worker', worker), \
                patch.object(server._cancel, 'commit', side_effect=cancel_before_commit):
            with self.assertRaises(Cancelled):
                server._align()
        self.assertFalse((self.project / pipeline.AUTOSCRIPT_MD).exists())
        self.assertFalse((self.project / 'cache' / pipeline.AUTOSCRIPT_PROVENANCE).exists())
        server._cancel.reset()
        with patch.object(source, '_prepare_worker', worker):
            server._align()
        markdown = (self.project / pipeline.AUTOSCRIPT_MD).read_text()
        provenance = json.loads((self.project / 'cache' / pipeline.AUTOSCRIPT_PROVENANCE).read_text())
        self.assertEqual(pipeline._text_sha(markdown), provenance['markdown_sha'])

    def test_completed_caches_survive_cancellation_then_retry_and_progress_work(self):
        server = self.server()
        before = self.saved()
        entered, release = self.context.Event(), self.context.Event()
        release.set()
        worker = functools.partial(processing_worker, entered, release, str(self.root / 'pids'), 'success')
        original = server._cancel.commit
        with patch.object(source, '_prepare_worker', worker), \
                patch.object(server._cancel, 'commit', side_effect=lambda action: (server._cancel.cancel(), original(action))[-1]):
            with self.assertRaises(Cancelled):
                server._align()
        self.assertEqual(self.saved(), before)
        self.assertIsNone(server._last)
        cache = next((self.project / 'cache' / 'asr').glob('*.json'))
        cached = cache.read_bytes()
        server._cancel.reset()
        with patch.object(source, '_prepare_worker', worker):
            summary = server._align()
        self.assertEqual(summary['segments'], 1)
        self.assertEqual(cache.read_bytes(), cached)
        self.assertIsNotNone(server._last)
        self.assertNotEqual(self.saved()['timeline.json'], before['timeline.json'])
        self.assertIn('[8/9]', server._out.getvalue())


if __name__ == '__main__':
    unittest.main()
