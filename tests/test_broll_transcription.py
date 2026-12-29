import functools
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import patch

from graycut import asr_elevenlabs, broll_media, ingest, source
from graycut.cancel import Cancelled, CancelToken
from graycut.models import SpokenToken
from graycut.server import BUSY, CANCELLED, Server
from broll_fixtures import tiny_media

REAL_WORKER = source._prepare_worker


def wait_for(path, lines=1):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if path.exists() and len(path.read_text().splitlines()) >= lines:
            return True
        time.sleep(0.01)
    return False


def posts_before_hold(mode):
    return 2 if mode == 'gap' else 1


@contextmanager
def fake_elevenlabs(folder, mode):
    def post(*args):
        with open(Path(folder) / 'posts', 'a') as log:
            log.write('post\n')
        if len((Path(folder) / 'posts').read_text().splitlines()) >= posts_before_hold(mode):
            wait_for(Path(folder) / 'release', 0)
        if mode == 'retry':
            raise asr_elevenlabs.ElevenLabsServiceError('fixture outage')
        return b'{"words":[{"type":"word","text":"here","start":0.1,"end":0.3}]}'

    with patch.object(asr_elevenlabs, '_post', side_effect=post), \
            patch.object(asr_elevenlabs, 'time', SimpleNamespace(sleep=lambda delay: None)), \
            patch('graycut.credentials.get_api_key', return_value='fixture'):
        yield


def run_inline(prepare, args, engine, log, cancel):
    return prepare(*args, log=log, cancel=cancel)


def elevenlabs_worker(folder, mode, *args):
    with fake_elevenlabs(folder, mode):
        REAL_WORKER(*args)


class BrollTranscriptionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = directory.name
        ingest._external_cache.clear()
        self.addCleanup(ingest._external_cache.clear)
        self.entry = broll_media.register_media([tiny_media(self.project)], 'screencast', {}, 30)[0]
        self.words = [SpokenToken(0, self.entry.asset.id, .1, .3, 'first', .9),
                      SpokenToken(1, self.entry.asset.id, 2.2, 2.8, 'later', .8)]
        self.calls = []
        self.transcriber = patch('graycut.asr.transcribe', side_effect=self.transcribe)
        self.transcriber.start()
        self.addCleanup(self.transcriber.stop)

    def transcribe(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.words, [[.1, .3], [2.2, 2.8]]

    def prepare(self, entry=None, engine='local', model=None, token=None, vocabulary=()):
        return broll_media.prepare_screencast(self.project, entry or self.entry, engine, model,
                                             token or CancelToken(), lambda event: None, vocabulary)

    def status(self, entry=None, engine='local', model=None, vocabulary=()):
        return broll_media.screencast_status(self.project, entry or self.entry, engine, model, vocabulary)

    def server(self):
        broll_media.seed_media(self.project, [self.entry])
        server = Server(io.StringIO())
        server.m_project_open({'project': self.project, 'inputs': [self.entry.asset.path]})
        return server

    def test_silent_source_never_transcribes(self):
        silent = broll_media.register_media([tiny_media(self.project, 'silent.mp4', False)], 'screencast', {}, 30)[0]
        self.assertEqual(self.prepare(silent)['readiness'], 'no_audio')
        self.assertEqual(self.calls, [])

    def test_cache_reuse_preserves_source_times_and_full_source_arguments(self):
        result = self.prepare()
        self.assertEqual(result['readiness'], 'ready')
        self.assertEqual(result['words'][1]['start'], 2.2)
        self.assertEqual(result['words'][1]['end'], 2.8)
        self.assertEqual(self.prepare(), result)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.calls[0][1]['full_source'])
        self.assertEqual(self.calls[0][1]['engine'], 'local')

    def test_dictionary_terms_partition_caches_and_reach_both_asr_engines(self):
        for engine in ('local', 'elevenlabs'):
            with self.subTest(engine=engine):
                vocabulary = ['Claude Code', 'OpenSpec']
                ready = self.prepare(engine=engine, vocabulary=vocabulary)
                self.assertEqual(self.calls[-1][1]['vocab'], tuple(vocabulary))
                self.assertEqual(self.prepare(engine=engine, vocabulary=vocabulary), ready)
                self.assertEqual(self.status(engine=engine, vocabulary=['Changed'])['readiness'], 'pending')
                changed = self.prepare(engine=engine, vocabulary=['Changed'])
                self.assertNotEqual(changed['cache_key'], ready['cache_key'])
                self.assertEqual(self.status(engine=engine, vocabulary=vocabulary), ready)
        self.assertEqual(len(self.calls), 4)

    def test_saved_source_transcript_stays_accepted_while_screencast_dictionary_changes(self):
        from graycut.edits import EditHistory, load_history, save_history
        from graycut.source import save_generation
        self.server()
        generation = save_generation(self.project, [self.entry.asset], {self.entry.asset.id: self.words},
                                     {self.entry.asset.id: [[.1, .3], [2.2, 2.8]]}, 'local', None, ['Old'])
        history = EditHistory(source_generation=generation, revision=1)
        save_history(self.project, history, 0)
        server = Server(io.StringIO())
        params = {'project': self.project, 'inputs': [self.entry.asset.path], 'vocabulary': 'Old'}
        self.assertEqual(server.m_project_open(params)['warnings'], [])
        server._prepare_ai({})
        server._prepare_media({'media_ids': [self.entry.id]})
        self.assertEqual(self.calls[-1][1]['vocab'], ('Old',))
        opened = server.m_project_open({**params, 'vocabulary': 'New'})
        self.assertTrue(any('saved talking-head transcript' in warning for warning in opened['warnings']))
        server._prepare_ai({})
        self.assertEqual(server.m_media_list({})['media'][0]['readiness'], 'pending')
        server._prepare_media({'media_ids': [self.entry.id]})
        self.assertEqual(self.calls[-1][1]['vocab'], ('New',))
        self.assertEqual(server.m_media_list({})['media'][0]['readiness'], 'ready')
        self.assertEqual(load_history(self.project), history)
        self.assertEqual(server._last.st.spoken_by_asset[self.entry.asset.id], self.words)

    def test_screencast_dictionary_reaches_real_adapter_requests_without_provider_calls(self):
        self.transcriber.stop()
        from graycut import asr
        from graycut import asr_elevenlabs as el
        raw = {'segments': [{'words': [{'word': 'Claude', 'start': .1, 'end': .3, 'probability': .9}]}]}
        with patch('graycut.asr.speech_regions', return_value=[[.1, .3]]), \
                patch('graycut.asr._raw_transcribe', return_value=raw) as local:
            self.assertEqual(self.prepare(vocabulary=['Claude Code'])['readiness'], 'ready')
            self.assertEqual(local.call_args.args[1], 'Claude Code')
        response = b'{"words": [{"type": "word", "text": "OpenSpec", "start": 0.1, "end": 0.3}]}'
        with patch('graycut.asr.speech_regions', return_value=[[.1, .3]]), \
                patch('graycut.credentials.get_api_key', return_value='fixture'), \
                patch.object(source, '_prepare_in_process', side_effect=run_inline), \
                patch.object(el, '_post', return_value=response) as hosted:
            self.assertEqual(self.prepare(engine='elevenlabs', vocabulary=['OpenSpec', 'Claude Code'])['readiness'], 'ready')
            body = hosted.call_args.args[0].decode('utf-8', 'replace')
            self.assertEqual(body.count('name="keyterms"'), 2)
            self.assertIn('\r\n\r\nOpenSpec\r\n', body)
            self.assertIn('\r\n\r\nClaude Code\r\n', body)
            self.assertEqual(self.prepare(engine='elevenlabs', vocabulary=['OpenSpec', 'Claude Code'])['readiness'], 'ready')
            self.assertEqual(hosted.call_count, 1)

    def test_empty_dictionary_reads_exact_legacy_manifest(self):
        from graycut import asr
        identity = {'sha256': self.entry.asset.sha256, 'engine': 'local',
                    'model': asr.resolve_model(asr.get_engine('local'), None)}
        key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        root = Path(self.project) / 'cache' / 'screencasts' / key
        root.mkdir(parents=True)
        (root / 'transcript.json').write_text(json.dumps({
            'identity': identity, 'readiness': 'ready', 'words': [asdict(w) for w in self.words],
            'regions': [[.1, .3], [2.2, 2.8]]}))
        self.assertEqual(self.prepare(vocabulary=[])['cache_key'], key)
        self.assertEqual(self.status(vocabulary=())['readiness'], 'ready')
        self.assertEqual(self.status(vocabulary=['Claude'])['readiness'], 'pending')
        self.assertEqual(self.calls, [])

    def test_rpc_readiness_and_preparation_use_captured_project_dictionary(self):
        server = self.server()
        server._session.vocabulary = ['Claude Code']
        self.assertEqual(server.m_media_list({})['media'][0]['readiness'], 'pending')
        server._prepare_media({'media_ids': [self.entry.id]})
        first = server.m_media_list({})['media'][0]
        self.assertEqual(first['readiness'], 'ready')
        self.assertEqual(self.calls[-1][1]['vocab'], ('Claude Code',))
        server._session.vocabulary = ['OpenSpec']
        second = server.m_media_list({})['media'][0]
        self.assertEqual(second['readiness'], 'pending')
        self.assertNotEqual(first['cache_key'], second['cache_key'])
        with patch('graycut.broll_media.ingest._extract_wav', side_effect=lambda *args: server._session.vocabulary.append('Late')):
            server._prepare_media({'media_ids': [self.entry.id]})
        self.assertEqual(self.calls[-1][1]['vocab'], ('OpenSpec',))
        self.assertEqual(server.m_media_list({})['media'][0]['readiness'], 'pending')
        self.assertEqual(self.status(vocabulary=['OpenSpec'])['readiness'], 'ready')

    def test_rounded_final_word_keeps_cached_source_in_the_transcript(self):
        from graycut.broll_run import BrollRun, transcript_text
        from graycut.broll_sections import ScriptSection, SectionSlot
        from graycut.edits import EditHistory
        duration = self.entry.asset.duration_s
        self.words.append(SpokenToken(2, self.entry.asset.id, duration - .058, duration + .022, 'right', .6))
        ready = self.prepare()
        manifest = Path(self.project) / 'cache' / 'screencasts' / ready['cache_key'] / 'transcript.json'
        original = manifest.read_bytes()
        self.assertEqual(self.prepare()['readiness'], 'ready')
        self.assertEqual(len(self.calls), 1)
        run = BrollRun(self.project, [ScriptSection('demo', 'Demo', 0, [0])],
                       [SectionSlot('demo', 0, 30, 'Show the first step')],
                       {self.entry.id: self.entry}, [], EditHistory(), '', CancelToken(), lambda _: None, sequence=(32, 32))
        self.assertEqual(transcript_text(run._sources(), run.assets).split('\n'), [
            f'## {self.entry.asset.id} ({duration:.1f} s)', '0.1-0.3 first', f'2.2-{duration:.1f} later right'])
        self.assertEqual(manifest.read_bytes(), original)

    def test_invalid_cached_words_are_not_marked_ready(self):
        ready = self.prepare()
        manifest = Path(self.project) / 'cache' / 'screencasts' / ready['cache_key'] / 'transcript.json'
        valid = json.loads(manifest.read_text())
        for changed in ({'start': -.1}, {'end': self.entry.asset.duration_s + .1},
                        {'start': float('nan')}, {'end': float('inf')},
                        {'confidence': 1.1}, {'confidence': -.1}, {'end': .05}):
            with self.subTest(changed=changed):
                word = {**valid['words'][0], **changed}
                manifest.write_text(json.dumps({**valid, 'words': [word]}))
                self.assertEqual(self.status()['readiness'], 'pending')

    def test_rounding_outside_source_does_not_create_zero_length_words(self):
        duration = self.entry.asset.duration_s
        self.words.extend([SpokenToken(2, self.entry.asset.id, -.022, .022, 'opening', .8),
                           SpokenToken(3, self.entry.asset.id, duration + .01, duration + .022, 'tail', .8)])
        result = self.prepare()
        self.assertEqual(result['readiness'], 'ready')
        self.assertEqual([word['text'] for word in result['words']], ['first', 'later', 'opening'])
        self.assertEqual(result['words'][-1]['start'], 0)
        self.assertTrue(all(0 <= word['start'] < word['end'] <= duration for word in result['words']))

    def test_corrupt_regions_are_rebuilt_without_resetting_valid_sources(self):
        ready = self.prepare()
        manifest = Path(self.project) / 'cache' / 'screencasts' / ready['cache_key'] / 'transcript.json'
        valid = json.loads(manifest.read_text())
        for regions in (None, 'bad', [[0]], [[-.1, .3]], [[.3, .1]],
                        [[0, self.entry.asset.duration_s + 1]], [[0, True]], [[0, float('inf')]]):
            with self.subTest(regions=regions):
                manifest.write_text(json.dumps({**valid, 'regions': regions}))
                self.assertEqual(self.status()['readiness'], 'pending')
                self.assertEqual(self.prepare()['regions'], [[.1, .3], [2.2, 2.8]])
        calls = len(self.calls)
        self.assertEqual(self.prepare(), ready)
        self.assertEqual(len(self.calls), calls)

    def test_engine_and_model_select_separate_caches(self):
        first = self.prepare(model='model-a')
        second = self.prepare(engine='elevenlabs', model='model-b')
        self.assertNotEqual(first['cache_key'], second['cache_key'])
        self.assertEqual(second['engine'], 'elevenlabs')
        self.assertEqual(second['model'], 'model-b')
        self.assertEqual(self.status(model='model-a')['readiness'], 'ready')
        self.assertEqual(self.status(engine='elevenlabs', model='model-b')['readiness'], 'ready')
        self.assertEqual(self.status(model='model-c')['readiness'], 'pending')
        self.assertEqual(len(self.calls), 2)

    def test_failure_is_visible_and_retryable(self):
        with patch('graycut.asr.transcribe', side_effect=RuntimeError('transcription refused')):
            self.assertEqual(self.prepare()['readiness'], 'failed')
        self.assertIn('refused', self.status()['error'])
        self.assertEqual(self.prepare()['readiness'], 'ready')

    def test_cancellation_after_transcription_cannot_publish_ready(self):
        token = CancelToken()
        def stop(*args, **kwargs):
            token.cancel()
            return self.words, []
        with patch('graycut.asr.transcribe', side_effect=stop), self.assertRaises(Cancelled):
            self.prepare(token=token)
        self.assertEqual(self.status()['readiness'], 'pending')
        self.assertEqual(self.prepare()['readiness'], 'ready')

    def test_cancelled_extraction_never_transcribes_or_publishes(self):
        token = CancelToken()
        with patch.object(token, 'run', side_effect=Cancelled), self.assertRaises(Cancelled):
            self.prepare(token=token)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.status()['readiness'], 'pending')

    def test_missing_and_changed_source_invalidate_ready_cache(self):
        self.prepare()
        path = Path(self.entry.asset.path)
        original = path.read_bytes()
        path.unlink()
        self.assertEqual(self.status()['readiness'], 'missing')
        path.write_bytes(original + b'changed')
        self.assertEqual(self.status()['readiness'], 'failed')
        self.assertIn('changed', self.status()['error'])
        self.assertEqual(len(self.calls), 1)

    def test_rpc_queue_reports_real_phases_and_cache_readiness(self):
        server = self.server()
        self.assertIn('media.prepare', server._methods)
        server._dispatch({'id': 1, 'method': 'media.prepare', 'params': {'media_ids': [self.entry.id]}})
        server._worker.join(5)
        self.assertFalse(server._busy)
        events = [json.loads(line) for line in server._out.getvalue().splitlines()]
        progress = [event['params'] for event in events if event.get('method') == 'media.progress']
        self.assertEqual([event['phase'] for event in progress], ['extracting', 'transcribing', 'complete'])
        self.assertTrue(all(event['media_id'] == self.entry.id for event in progress))
        self.assertEqual(progress[-1]['readiness'], 'ready')
        self.assertEqual(server.m_media_list({})['media'][0]['readiness'], 'ready')

    def test_only_screencasts_probe_audio_timing(self):
        graphic = broll_media.register_media([tiny_media(self.project, 'graphic.mp4')], 'motion_graphics', {}, 30)[0]
        intro = broll_media.register_media([tiny_media(self.project, 'intro.mp4', False)], 'intro', {}, 30)[0]
        key = self.status()['cache_key']
        broll_media._audio_timing.cache_clear()
        with patch('graycut.ingest._probe', wraps=ingest._probe) as probe:
            self.assertEqual(self.status(graphic)['readiness'], 'pending')
            self.assertEqual(self.status(intro)['readiness'], 'no_audio')
            self.assertEqual(probe.call_count, 0)
            self.assertEqual(self.status()['cache_key'], key)
            self.assertEqual(probe.call_count, 1)

    def test_media_list_reuses_readiness_until_the_transcript_changes(self):
        server = self.server()
        server._prepare_media({'media_ids': [self.entry.id]})
        reads = []
        real_read = Path.read_bytes

        def counted(path, *args, **kwargs):
            if path.name == 'transcript.json':
                reads.append(path)
            return real_read(path, *args, **kwargs)

        def readiness():
            with patch.object(Path, 'read_bytes', counted):
                return server.m_media_list({})['media'][0]['readiness']

        self.assertEqual(readiness(), 'ready')
        self.assertEqual(len(reads), 1)
        self.assertEqual(readiness(), 'ready')
        self.assertEqual(len(reads), 1)
        manifest = reads[0]
        saved = manifest.read_text()
        broken = json.loads(saved)
        broken['words'][0]['start'] = 99
        broll_media.atomic_write(manifest, json.dumps(broken))
        self.assertEqual(readiness(), 'pending')
        manifest.write_text(saved)
        self.assertEqual(readiness(), 'ready')
        self.assertEqual(len(server._media_status(self.entry, ())['words']), 2)
        os.remove(self.entry.asset.path)
        self.assertEqual(readiness(), 'missing')

    def test_media_list_does_not_remember_a_failed_transcript_read(self):
        server = self.server()
        server._prepare_media({'media_ids': [self.entry.id]})
        real_read = Path.read_bytes

        def flaky(path, *args, **kwargs):
            if path.name == 'transcript.json':
                raise OSError('disk hiccup')
            return real_read(path, *args, **kwargs)

        with patch.object(Path, 'read_bytes', flaky):
            self.assertEqual(server.m_media_list({})['media'][0]['readiness'], 'pending')
        self.assertEqual(server.m_media_list({})['media'][0]['readiness'], 'ready')

    def test_hidden_queued_source_is_skipped(self):
        server = self.server()
        server._session.bin = broll_media.Bin(server._session.bin.entries, frozenset({self.entry.id}))
        server._methods['media.prepare'][0]({'media_ids': [self.entry.id]})
        self.assertEqual(self.calls, [])
        self.assertEqual(server.m_media_list({})['media'], [])

    def test_replayed_history_cache_and_missing_status_are_derived(self):
        server = self.server()
        self.prepare(model=server._session.model)
        self.assertEqual(server.m_media_list({})['media'][0]['readiness'], 'ready')
        Path(self.entry.asset.path).unlink()
        self.assertEqual(server.m_media_list({})['media'][0]['readiness'], 'missing')

    def test_rpc_skips_intro_and_silent_sources(self):
        intro = broll_media.register_media([tiny_media(self.project, 'intro.mp4')], 'intro', {}, 30)[0]
        silent = broll_media.register_media([tiny_media(self.project, 'silent.mp4', False)], 'screencast', {}, 30)[0]
        broll_media.seed_media(self.project, [intro, silent])
        server = Server(io.StringIO())
        server.m_project_open({'project': self.project, 'inputs': [self.entry.asset.path]})
        result = server._methods['media.prepare'][0]({'media_ids': [intro.id, silent.id]})
        self.assertEqual(result['media'], [])
        self.assertEqual(self.calls, [])
        self.assertFalse((Path(self.project) / 'cache' / 'screencasts').exists())

    def test_batch_failure_preserves_other_ready_caches(self):
        other = broll_media.register_media([tiny_media(self.project, 'other.mp4', color='red')], 'screencast', {}, 30)[0]
        broll_media.seed_media(self.project, [self.entry, other])
        server = Server(io.StringIO())
        server.m_project_open({'project': self.project, 'inputs': [self.entry.asset.path]})
        def partial(asset_id, *args, **kwargs):
            if asset_id == self.entry.asset.id:
                raise RuntimeError('first source refused')
            return self.words, []
        with patch('graycut.asr.transcribe', side_effect=partial):
            result = server._methods['media.prepare'][0]({'media_ids': [self.entry.id, other.id]})
        self.assertEqual([item['readiness'] for item in result['media']], ['failed', 'ready'])
        self.assertEqual(self.status(other, model=server._session.model)['readiness'], 'ready')

    def test_active_status_exposes_transcribing_and_clears_after_cancel(self):
        server = self.server()
        entered, release = threading.Event(), threading.Event()
        def blocking(*args, **kwargs):
            entered.set()
            release.wait(5)
            return self.words, []
        with patch('graycut.asr.transcribe', side_effect=blocking):
            server._dispatch({'id': 1, 'method': 'media.prepare', 'params': {'media_ids': [self.entry.id]}})
            try:
                self.assertTrue(entered.wait(5))
                active = server.m_media_list({})['media'][0]
                self.assertEqual(active['readiness'], 'transcribing')
                self.assertEqual(active['phase'], 'transcribing')
                self.assertEqual(active['progress'], 0)
                server._cancel.cancel()
            finally:
                release.set()
                server._worker.join(5)
        self.assertEqual(server.m_media_list({})['media'][0]['readiness'], 'pending')
        self.assertFalse(server._busy)
        events = [json.loads(line) for line in server._out.getvalue().splitlines()]
        progress = [event['params'] for event in events if event.get('method') == 'media.progress']
        self.assertEqual(progress[-1]['readiness'], 'pending')

    def test_edits_made_while_a_screencast_transcribes_are_kept(self):
        from graycut.edits import EditHistory, load_history, save_history
        from graycut.source import save_generation
        generation = save_generation(self.project, [self.entry.asset], {self.entry.asset.id: self.words},
                                     {self.entry.asset.id: [[.1, .3], [2.2, 2.8]]}, 'local', None, [])
        save_history(self.project, EditHistory(source_generation=generation, revision=1), 0)
        server = self.server()
        server._prepare_ai({})
        entered, release = threading.Event(), threading.Event()

        def blocking(*args, **kwargs):
            entered.set()
            release.wait(30)
            return self.words, [[.1, .3], [2.2, 2.8]]

        def send(rid, method, **params):
            server._dispatch({'id': rid, 'method': method, 'params': params})
            return replies().get(rid)

        def replies():
            return {event['id']: event for event in map(json.loads, server._out.getvalue().splitlines()) if 'id' in event}

        def sound():
            return next(clip for clip in server.m_timeline_get({})['track_layout']['clips'] if clip['kind'] == 'audio')

        def state():
            saved = load_history(self.project)
            return saved.cursor, [op['enabled'] for op in saved.ops], sound()['suppressed']
        edit = {'kind': 'timeline_edit', 'action': 'audio_enabled', 'clip_id': sound()['id']}
        with patch('graycut.asr.transcribe', side_effect=blocking):
            self.assertIsNone(send(1, 'media.prepare', media_ids=[self.entry.id]))
            try:
                self.assertTrue(entered.wait(30))
                self.assertIn('result', send(2, 'edits.apply', **edit, enabled=False))
                self.assertIn('result', send(3, 'edits.apply', **edit, enabled=True))
                self.assertIn('result', send(4, 'edits.undo'))
                self.assertTrue(server._busy)
                self.assertEqual(state(), (1, [False, True], True))
            finally:
                release.set()
                server._worker.join(30)
        self.assertFalse(server._worker.is_alive())
        prepared, = replies()[1]['result']['media']
        self.assertEqual((prepared['readiness'], [word['text'] for word in prepared['words']]), ('ready', ['first', 'later']))
        self.assertEqual(server.m_media_list({})['media'][0]['readiness'], 'ready')
        self.assertEqual(state(), (1, [False, True], True))
        self.assertIn('result', send(5, 'edits.redo'))
        self.assertEqual(state(), (2, [False, True], False))

    def cancel_hosted_upload(self, mode, regions):
        self.transcriber.stop()
        folder = Path(self.project)
        self.addCleanup((folder / 'release').touch)
        broll_media.seed_media(self.project, [self.entry])
        server = Server(io.StringIO(), engine='elevenlabs')
        server.m_project_open({'project': self.project, 'inputs': [self.entry.asset.path]})
        worker = functools.partial(elevenlabs_worker, str(folder), mode)
        with fake_elevenlabs(folder, mode), \
                patch('graycut.credentials.has_api_key', return_value=False), \
                patch('graycut.asr.speech_regions', return_value=regions), \
                patch.object(source, '_prepare_worker', worker):
            server._dispatch({'id': 1, 'method': 'media.prepare', 'params': {'media_ids': [self.entry.id]}})
            self.assertTrue(wait_for(folder / 'posts', posts_before_hold(mode)))
            start = time.monotonic()
            server._dispatch({'id': 2, 'method': 'cancel'})
            server._worker.join(1)
            freed = time.monotonic() - start
            server._dispatch({'id': 3, 'method': 'lexicon.save'})
            (folder / 'release').touch()
            server._worker.join(10)
        print(f'{mode}: worker free {freed:.3f} s after Cancel', file=sys.stderr)
        replies = {event['id']: event for event in map(json.loads, server._out.getvalue().splitlines())
                   if 'id' in event}
        outcome = (len((folder / 'posts').read_text().splitlines()), replies[1].get('error', {}).get('code'),
                   replies[3].get('error', {}).get('code') == BUSY,
                   server.m_media_list({})['media'][0]['readiness'], freed < 1)
        self.assertEqual(outcome, (posts_before_hold(mode), CANCELLED, False, 'pending', True))

    def test_cancel_frees_the_worker_while_the_upload_is_blocked(self):
        self.cancel_hosted_upload('blocked', [[0, 1]])

    def test_cancel_frees_the_worker_during_an_unheard_gap_upload(self):
        self.cancel_hosted_upload('gap', [[0, 2.95]])

    def test_cancel_stops_retries_after_a_service_error(self):
        self.cancel_hosted_upload('retry', [[0, 1]])

    def test_cancelled_raw_asr_cache_never_counts_as_ready(self):
        self.transcriber.stop()
        token = CancelToken()
        def raw(*args, **kwargs):
            token.cancel()
            return {'segments': [{'words': [{'word': 'later', 'start': 2.2, 'end': 2.8, 'probability': .8}]}]}
        with patch('graycut.asr._raw_transcribe', side_effect=raw), patch('graycut.asr.speech_regions', return_value=[]):
            with self.assertRaises(Cancelled):
                self.prepare(token=token)
        self.assertTrue(list((Path(self.project) / 'cache' / 'screencasts').glob('*/full-source/asr/*.json')))
        self.assertEqual(self.status()['readiness'], 'pending')
        with patch('graycut.asr._raw_transcribe', side_effect=AssertionError('raw cache was not reused')):
            self.assertEqual(self.prepare()['readiness'], 'ready')

    def test_corrupt_manifest_is_pending_and_can_be_rebuilt(self):
        prepared = self.prepare()
        manifest = Path(self.project) / 'cache' / 'screencasts' / prepared['cache_key'] / 'transcript.json'
        for data in ['null', '[]', '{']:
            manifest.write_text(data)
            self.assertEqual(self.status()['readiness'], 'pending')
        self.assertEqual(self.prepare()['readiness'], 'ready')

    def test_unchanged_source_poll_uses_metadata_fingerprint(self):
        self.prepare()
        with patch('graycut.ingest._sha256', side_effect=AssertionError('unchanged source was rehashed')):
            self.assertEqual(self.status()['readiness'], 'ready')

    def test_touched_source_is_rehashed_once_until_its_content_changes(self):
        self.prepare()
        path = Path(self.entry.asset.path)
        os.utime(path, (1, 1))
        with patch('graycut.ingest._sha256', wraps=ingest._sha256) as sha:
            for _ in range(3):
                self.assertEqual(self.status()['readiness'], 'ready')
            self.assertEqual(sha.call_count, 1)
            path.write_bytes(path.read_bytes() + b'changed')
            self.assertEqual(self.status()['readiness'], 'failed')
            self.assertEqual(sha.call_count, 2)

    def test_same_size_rewrite_with_restored_mtime_is_rehashed(self):
        self.prepare()
        path = Path(self.entry.asset.path)
        os.utime(path, (1, 1))
        self.assertEqual(self.status()['readiness'], 'ready')
        original = path.read_bytes()
        path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        os.utime(path, (1, 1))
        self.assertEqual(self.status()['readiness'], 'failed')

    def test_history_import_uses_cache_before_alignment_and_checks_missing_source(self):
        server = Server(io.StringIO())
        server.m_project_open({'project': self.project, 'inputs': [self.entry.asset.path]})
        self.prepare(model=server._session.model)
        server._session.history = server._session.history.append({'kind': 'media_add', 'entries': [asdict(self.entry)]})
        self.assertEqual(server.m_media_list({})['media'][0]['readiness'], 'ready')
        Path(self.entry.asset.path).unlink()
        self.assertEqual(server.m_media_list({})['media'][0]['readiness'], 'missing')


if __name__ == '__main__':
    unittest.main()
