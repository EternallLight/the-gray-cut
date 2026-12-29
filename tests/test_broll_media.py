import json
import os
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from graycut import asr, credentials, ingest
from graycut.broll_media import (MediaEntry, load_initial_media, prepare_screencast, register_media, screencast_status,
                                 seed_media)
from graycut.broll_timeline import OverlayClip
from graycut.cancel import CancelToken
from graycut.edits import EditContext, EditHistory, HistoryError, ReplayState, load_history, replay_edits, save_history
from graycut.models import EditSegment


class BrollMediaTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.project = self.directory.name
        ingest._external_cache.clear()
        self.addCleanup(ingest._external_cache.clear)
        self.probe = patch('graycut.ingest._probe', return_value={
            'duration': 3, 'v': {'duration': '3', 'r_frame_rate': '30/1',
                              'avg_frame_rate': '30/1', 'width': 32, 'height': 32}, 'a': {}})
        self.probe.start()
        self.addCleanup(self.probe.stop)

    def file(self, name):
        path = Path(self.project) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'original media bytes')
        return str(path)

    def entry(self, name='screen.mp4', role='screencast'):
        return register_media([self.file(name)], role, {}, 30)[0]

    def test_atomic_batch_probe_rejects_without_registry_write(self):
        existing = {}
        good, bad = self.file('good.mp4'), self.file('bad.mp4')
        with patch('graycut.ingest._probe', side_effect=[
            {'duration': 3, 'v': {'duration': '3', 'r_frame_rate': '30/1', 'avg_frame_rate': '30/1'}, 'a': {}},
            ValueError('bad metadata')]):
            with self.assertRaisesRegex(ValueError, 'metadata'):
                register_media([good, bad], 'screencast', existing, 30)
        self.assertEqual(existing, {})
        self.assertFalse((Path(self.project) / 'media.json').exists())

    def test_duplicate_path_is_noop_and_duplicate_names_reject_batch(self):
        entry = self.entry()
        self.assertEqual(register_media([entry.asset.path, entry.asset.path], 'screencast', {entry.id: entry}, 30), [])
        other = self.file('other/screen.mp4')
        with self.assertRaisesRegex(ValueError, 'screen.mp4') as error:
            register_media([other], 'screencast', {entry.id: entry}, 30)
        self.assertIn(entry.asset.path, str(error.exception))
        self.assertIn(other, str(error.exception))
        with self.assertRaises(ValueError):
            register_media([entry.asset.path, other], 'screencast', {}, 30)

    def test_intro_capacity_overflows_to_screencasts(self):
        paths = [self.file('intro.mp4'), self.file('intro2.mp4')]
        entries = register_media(paths, 'intro', {}, 30)
        self.assertEqual([entry.role for entry in entries], ['intro', 'screencast'])
        self.assertEqual(register_media([self.file('intro3.mp4')], 'intro', {e.id: e for e in entries}, 30)[0].role, 'screencast')

    def test_initial_seed_reopens_and_old_projects_default_empty(self):
        self.assertEqual(load_initial_media(self.project), {})
        entry = self.entry()
        seed_media(self.project, [entry])
        self.assertEqual(load_initial_media(self.project), {entry.id: entry})
        before = (Path(self.project) / 'media.json').read_bytes()
        with self.assertRaises(ValueError):
            seed_media(self.project, [])
        self.assertEqual((Path(self.project) / 'media.json').read_bytes(), before)
        state = replay_edits([], [], EditContext({}, {}, {}, initial_media=load_initial_media(self.project)))
        self.assertEqual(state.media, {entry.id: entry})
        self.assertEqual(state.assets, {entry.asset.id: entry.asset})

    def test_grouped_removal_filters_all_linked_clips_without_mutating_input(self):
        from graycut.broll_media import apply_media_operation
        screen, other = self.entry(), self.entry('other.mp4')
        clips = [OverlayClip('one', screen.asset.id, 0, 1, 5, 30, 1),
                 OverlayClip('two', screen.asset.id, 1, 3, 60, 30, 2, 'section', 'run'),
                 OverlayClip('other', other.asset.id, 0, 1, 100, 30, 1)]
        initial = ReplayState([], [], {e.asset.id: e.asset for e in [screen, other]}, media={e.id: e for e in [screen, other]}, overlays=clips)
        removed = apply_media_operation(initial, {'id': 1, 'kind': 'media_remove', 'media_id': screen.id}, EditContext({}, {}, {}))
        self.assertEqual(removed.overlays, [clips[2]])
        self.assertEqual(set(removed.media), {other.id})
        self.assertEqual(initial.overlays, clips)
        self.assertEqual(Path(screen.asset.path).read_bytes(), b'original media bytes')

    def test_remove_intro_undo_restores_exact_v1_values_and_membership(self):
        entry = self.entry('intro.mp4', 'intro')
        segment = EditSegment(entry.asset.id, None, .2, 2.8, 0, 0, 1, kind='external', seg_id='intro')
        ctx = EditContext({}, {}, {}, initial_media={entry.id: entry})
        history = EditHistory().append({'kind': 'media_remove', 'media_id': entry.id})
        removed = replay_edits([segment], history.active, ctx)
        self.assertEqual(removed.segments, [])
        self.assertEqual(removed.media, {})
        restored = replay_edits([segment], history.move(-1).active, ctx)
        self.assertEqual(restored.media, {entry.id: entry})
        self.assertEqual(restored.segments, [segment])
        self.assertEqual(Path(entry.asset.path).read_bytes(), b'original media bytes')

    def test_history_add_replays_metadata_and_invalid_batch_is_atomic(self):
        entry = self.entry()
        ctx = EditContext({}, {}, {})
        op = {'kind': 'media_add', 'entries': [asdict(entry)]}
        history = EditHistory().append(op)
        save_history(self.project, history, 0)
        state = replay_edits([], load_history(self.project).active, ctx)
        self.assertEqual(state.media, {entry.id: entry})
        invalid = replace(entry, id='other', asset=replace(entry.asset, id='other', path=self.file('other/screen.mp4')))
        state = replay_edits([], [{'id': 1, 'kind': 'media_add', 'entries': [asdict(entry), asdict(invalid)]}], ctx)
        self.assertEqual(state.media, {})
        self.assertEqual(state.assets, {})
        self.assertEqual(state.log[-1]['status'], 'rejected')

    def test_missing_original_undo_preserves_history(self):
        entry = self.entry()
        history = EditHistory().append({'kind': 'media_add', 'entries': [asdict(entry)]})
        save_history(self.project, history, 0)
        previous = history
        history = history.append({'kind': 'media_remove', 'media_id': entry.id})
        save_history(self.project, history, previous.revision)
        Path(entry.asset.path).unlink()
        reopened = load_history(self.project)
        with patch('graycut.ingest.external_asset', side_effect=AssertionError('replay probed original')):
            restored = replay_edits([], reopened.move(-1).active, EditContext({}, {}, {}))
        self.assertEqual(restored.media, {entry.id: entry})
        self.assertEqual(restored.log[-1]['status'], 'applied')
        self.assertEqual(load_history(self.project), history)

    def test_intro_add_uses_persisted_metadata_and_explicit_anchor(self):
        entry = self.entry('intro.mp4', 'intro')
        source = replace(entry.asset, id='source', is_external=False)
        hook = EditSegment('source', None, 0, 1, 0, 0, 1, seg_id='hook', kind='source')
        after = replace(hook, seg_id='after')
        intro = EditSegment(entry.asset.id, None, 0, 3, 0, 0, 1, seg_id='intro', kind='external')
        op = {'id': 1, 'kind': 'media_add', 'entries': [asdict(entry)],
              'intro_segment': asdict(intro), 'after_seg_id': 'hook'}
        Path(entry.asset.path).unlink()
        ctx = EditContext({}, {}, {'source': source})
        state = replay_edits([hook, after], [op], ctx)
        self.assertEqual(state.segments, [hook, intro, after])
        self.assertEqual(state.media, {entry.id: entry})
        from graycut.server import serialize_timeline
        wire = serialize_timeline(state.segments, state.assets)
        self.assertEqual([clip['seg_id'] for clip in wire['segments']], ['hook', 'intro', 'after'])
        self.assertEqual(wire['segments'][1]['confidence'], 1)
        self.assertEqual(wire['segments'][1]['markers'], [])
        missing = replay_edits([hook, after], [{**op, 'after_seg_id': 'gone'}], ctx)
        self.assertEqual(missing.media, {})
        self.assertEqual(missing.segments, [hook, after])
        self.assertEqual(missing.log[-1]['status'], 'orphaned')
        invalid = {key: value for key, value in op.items() if key != 'after_seg_id'}
        self.assertEqual(replay_edits([hook], [invalid], ctx).log[-1]['status'], 'rejected')

    def test_invalid_intro_clip_payload_rejects_history_and_replay_atomically(self):
        from graycut.broll_media import validate_media_operation
        entry = self.entry('intro.mp4', 'intro')
        source = replace(entry.asset, id='source', is_external=False)
        hook = EditSegment('source', None, 0, 1, 0, 0, 1, seg_id='hook', kind='source')
        intro = EditSegment(entry.asset.id, None, 0, 3, 0, 0, 1, seg_id='intro', kind='external')
        for changes in [{'confidence': 'invalid'}, {'confidence': float('inf')},
                        {'confidence': True}, {'confidence': -1}, {'reasons': None},
                        {'reasons': [3]}, {'markers': 'invalid'}, {'markers': [None]},
                        {'alternates': None}, {'alternates': [['source', 0, 1]]},
                        {'alternates': [['source', 0, 1, 'invalid']]},
                        {'alternates': [['source', True, 1, .5]]},
                        {'boundary_source': None}, {'handle_before_ms': 'invalid'},
                        {'handle_after_ms': -1}, {'quiet_in_s': 'invalid'},
                        {'quiet_out_s': float('inf')}]:
            with self.subTest(changes=changes):
                op = {'id': 1, 'kind': 'media_add', 'entries': [asdict(entry)],
                      'intro_segment': {**asdict(intro), **changes}, 'after_seg_id': 'hook'}
                with self.assertRaises(ValueError):
                    validate_media_operation(op)
                state = replay_edits([hook], [op], EditContext({}, {}, {'source': source}))
                self.assertEqual(state.log[-1]['status'], 'rejected')
                self.assertEqual(state.segments, [hook])
                self.assertEqual(state.media, {})
                self.assertEqual(state.assets, {'source': source})
                with self.assertRaises(HistoryError):
                    save_history(self.project, EditHistory().append(op), 0)
                self.assertFalse((Path(self.project) / 'edits.json').exists())

    def test_project_open_loads_seed_and_surfaces_missing_original(self):
        import io
        from graycut.server import Server
        entry = self.entry()
        seed_media(self.project, [entry])
        Path(entry.asset.path).unlink()
        source = self.file('take.mp4')
        server = Server(io.StringIO())
        result = server.m_project_open({'project': self.project, 'inputs': [source]})
        self.assertEqual(server._session.bin.entries, {entry.id: entry})
        self.assertTrue(any(entry.asset.path in warning for warning in result['warnings']))

    def test_corrupt_initial_media_is_not_silent_reset(self):
        path = Path(self.project) / 'media.json'
        for content in ['{', json.dumps({'schema_version': 999, 'entries': []}), json.dumps({'schema_version': 1, 'entries': [{}]})]:
            path.write_text(content)
            with self.assertRaises(ValueError):
                load_initial_media(self.project)
            self.assertEqual(path.read_text(), content)

    def test_invalid_asset_metadata_is_rejected_without_seed_write(self):
        entry = self.entry()
        for changes in [{'mtime': float('nan')}, {'sha256': None}, {'r_frame_rate': 'bad'},
                        {'has_audio': 'yes'}, {'size': -1}]:
            with self.subTest(changes=changes), tempfile.TemporaryDirectory() as project:
                with self.assertRaises(ValueError):
                    seed_media(project, [replace(entry, asset=replace(entry.asset, **changes))])
                self.assertFalse((Path(project) / 'media.json').exists())

    def test_corrupt_seed_project_open_preserves_session_and_history(self):
        import io
        from graycut.server import Server
        server = Server(io.StringIO())
        source = self.file('take.mp4')
        server.m_project_open({'project': self.project, 'inputs': [source]})
        session = server._session
        history = (Path(self.project) / 'edits.json').read_bytes()
        (Path(self.project) / 'media.json').write_text('{')
        with self.assertRaises(HistoryError):
            server.m_project_open({'project': self.project, 'inputs': [source]})
        self.assertIs(server._session, session)
        self.assertEqual((Path(self.project) / 'edits.json').read_bytes(), history)

    def test_invalid_media_history_is_rejected_even_when_undone(self):
        path = Path(self.project) / 'edits.json'
        path.write_text(json.dumps({'ops': [{'id': 1, 'kind': 'media_add', 'entries': [{}]}], 'cursor': 0}))
        with self.assertRaises(HistoryError):
            load_history(self.project)

    def failure(self, transcribe):
        ingest._probe.return_value['audio_timing'] = ''
        entry, progress = self.entry(), []
        entry = replace(entry, asset=replace(entry.asset, has_audio=True))
        with patch('graycut.ingest._extract_wav'), patch('graycut.asr.transcribe', side_effect=transcribe):
            result = prepare_screencast(self.project, entry, 'elevenlabs', None, CancelToken(), progress.append)
        listed = screencast_status(self.project, entry, 'elevenlabs', None, words=False)
        self.assertEqual([result['readiness'], listed['readiness'], progress[-1]], ['failed', 'failed', result])
        self.assertEqual({item['error_kind'] for item in progress[:-1]}, {None})
        self.assertEqual(result['error_kind'], listed['error_kind'])
        return entry, result

    def test_a_failed_screencast_says_which_kind_of_failure_it_was(self):
        self.addCleanup(credentials.clear_all)
        credentials.clear_all()
        with patch.dict(os.environ):
            os.environ.pop('ELEVENLABS_API_KEY', None)
            for _ in range(2):
                _, result = self.failure(lambda *args, **kwargs: credentials.get_api_key('elevenlabs'))
                self.assertEqual(result['error_kind'], 'missing_key')
        for kind in ['auth_rejected', 'unreachable', 'rate_limited']:
            refused = asr.EngineFailure('fixture refusal')
            refused.kind = kind
            self.assertEqual(self.failure(refused)[1]['error_kind'], kind)
        self.assertIsNone(self.failure(ValueError('fixture failure'))[1]['error_kind'])

    def test_a_failure_saved_by_an_older_version_gets_its_kind_from_the_text(self):
        entry, _ = self.failure(ValueError('fixture failure'))
        manifest = next(Path(self.project).glob('cache/screencasts/*/transcript.json'))
        saved = json.loads(manifest.read_text())
        del saved['error_kind']
        for text, kind in [("no API key for transcription engine 'elevenlabs': supply it", 'missing_key'),
                           ('ElevenLabs rejected the API key (HTTP 401). Check that the key', 'auth_rejected'),
                           ('could not reach ElevenLabs. Check the internet connection', None)]:
            manifest.write_text(json.dumps({**saved, 'error': text}))
            for words in [True, False]:
                status = screencast_status(self.project, entry, 'elevenlabs', None, words=words)
                self.assertEqual((status['readiness'], status['error'], status['error_kind']), ('failed', text, kind))


if __name__ == '__main__':
    unittest.main()
