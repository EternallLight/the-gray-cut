import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from graycut import ingest, pipeline, source
from graycut.cancel import CancelToken
from graycut.edits import EditHistory, save_history
from graycut.models import Asset
from graycut.server import INVALID_PARAMS, Server


class RecordingIDTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.project = self.root / 'project'
        self.script = self.root / 'script.md'
        self.script.write_text('Hello world.')

    def collisions(self):
        return [(self.root / 'take.mp4', self.root / 'take.mov'),
                (self.root / 'take.mp4', self.root / 'other' / 'take.mp4')]

    def test_ingest_and_callers_reject_before_media_work_or_writes(self):
        callers = {
            'ingest': lambda paths: ingest.ingest(paths, self.project / 'cache'),
            'pipeline': lambda paths: pipeline.prepare(str(self.script), paths, str(self.project)),
            'script-free': lambda paths: pipeline.prepare(None, paths, str(self.project)),
            'raw-ai': lambda paths: source.prepare_sources(paths, str(self.project), 'local', None, []),
        }
        with ExitStack() as stack:
            mocks = [stack.enter_context(patch(target, side_effect=AssertionError(target)))
                     for target in ['graycut.ingest._probe', 'graycut.ingest._sha256',
                                    'graycut.ingest._extract_wav', 'graycut.pipeline.transcribe',
                                    'graycut.source.transcribe']]
            for first, second in self.collisions():
                for name, call in callers.items():
                    with self.subTest(caller=name, second=second):
                        with self.assertRaises(ValueError) as error:
                            call([str(first), str(second)])
                        self.assertIn(str(first), str(error.exception))
                        self.assertIn(str(second), str(error.exception))
                        self.assertFalse(self.project.exists())
            for mock in mocks:
                mock.assert_not_called()

    def test_repeated_path_is_rejected_before_processing(self):
        path = str(self.root / 'take.mp4')
        with patch.object(ingest, '_probe') as probe:
            with self.assertRaisesRegex(ValueError, 'take'):
                ingest.ingest([path, path], self.project / 'cache')
            probe.assert_not_called()

    def test_distinct_stems_keep_ids_paths_and_order(self):
        paths = [self.root / 'take.mp4', self.root / 'Take.mov', self.root / 'other.mp4']
        for path in paths:
            path.touch()
        info = {'duration': 1.0, 'v': {'r_frame_rate': '30/1', 'avg_frame_rate': '30/1'},
                'a': {'sample_rate': '48000', 'channels': 2}}
        with patch.object(ingest, '_probe', return_value=info), \
                patch.object(ingest, '_sha256', side_effect=['a', 'b', 'c']), \
                patch.object(ingest, '_extract_wav'):
            assets = ingest.ingest([str(path) for path in paths], self.project / 'cache')
        self.assertEqual([asset.id for asset in assets], ['take', 'Take', 'other'])
        self.assertEqual([asset.path for asset in assets], [str(path) for path in paths])
        self.assertEqual(len({asset.id: asset for asset in assets}), 3)

    def test_scripted_cli_reports_both_paths_without_creating_a_project(self):
        for first, second in self.collisions():
            for command in ('align', 'render', 'qa'):
                with self.subTest(command=command, second=second):
                    args = [command, '--script', str(self.script), '--inputs', str(first), str(second),
                            '--project', str(self.project)]
                    if command == 'align':
                        args += ['--out', str(self.project / 'out.xml'), '--otio',
                                 str(self.project / 'out.otio'), '--diagnostics', str(self.project / 'diagnostics')]
                    elif command == 'render':
                        args += ['--out', str(self.project / 'out.mp4')]
                    else:
                        args += ['--mp4', str(self.project / 'out.mp4')]
                    result = subprocess.run([sys.executable, '-m', 'graycut.cli', *args],
                                            capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn(str(first), result.stderr)
                    self.assertIn(str(second), result.stderr)
                    self.assertNotIn('Traceback', result.stderr)
                    self.assertFalse(self.project.exists())

    def test_legacy_source_loading_preserves_stored_ids(self):
        paths = self.collisions()[1]
        for path in paths:
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b'legacy media')
        assets = [Asset(f'legacy-{index}', str(path), path.name, 1, '30/1', '30/1', 30,
                        64, 64, 48000, 1, hashlib.sha256(path.read_bytes()).hexdigest())
                  for index, path in enumerate(paths)]
        generation = source.save_generation(self.project, assets, {a.id: [] for a in assets},
                                            {a.id: [] for a in assets}, 'local', None, [])
        save_history(self.project, EditHistory(source_generation=generation, revision=1), 0)
        state, segments = source.source_state(self.project, generation)
        self.assertEqual(list(state.by_id), ['legacy-0', 'legacy-1'])
        self.assertEqual([segment.asset_id for segment in segments], ['legacy-0', 'legacy-1'])
        server = Server(io.StringIO())
        opened = server.m_project_open({'project': str(self.project), 'inputs': [str(p) for p in paths]})
        self.assertEqual(opened['source_generation'], generation)
        self.assertEqual(server._align()['segments'], 2)
        self.assertEqual(list(server._last.assets), ['legacy-0', 'legacy-1'])
        for project_args in ([], ['--project', str(self.project)]):
            result = subprocess.run(
                [sys.executable, '-m', 'graycut.cli', 'align', '--inputs', *[str(p) for p in paths],
                 '--out', str(self.project / 'out.xml'), '--otio', str(self.project / 'out.otio'),
                 '--diagnostics', str(self.project / 'diagnostics'), *project_args],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('file-legacy-0', (self.project / 'out.xml').read_text())
            self.assertIn('file-legacy-1', (self.project / 'out.xml').read_text())
            self.assertTrue((self.project / 'out.otio').is_file())

    def test_app_rpc_rejects_before_project_or_media_changes(self):
        output = io.StringIO()
        server = Server(output)
        for first, second in self.collisions():
            second.parent.mkdir(exist_ok=True)
            first.touch()
            second.touch()
            for script in (None, str(self.script)):
                with self.subTest(script=script, second=second):
                    params = {'project': str(self.project), 'inputs': [str(first), str(second)],
                              'script': script, 'media': [{'path': '/missing/intro.mp4', 'role': 'intro'}]}
                    with patch('graycut.server.register_media') as register:
                        server._dispatch({'id': 1, 'method': 'project.open', 'params': params})
                        register.assert_not_called()
                    error = json.loads(output.getvalue().splitlines()[-1])['error']
                    self.assertEqual(error['code'], INVALID_PARAMS)
                    self.assertIn(str(first), error['message'])
                    self.assertIn(str(second), error['message'])
                    self.assertIsNone(server._session)
                    self.assertFalse(self.project.exists())

    def test_rejection_preserves_existing_project_files(self):
        self.project.mkdir()
        saved = self.project / 'edits.json'
        saved.write_text('existing project data')
        first, second = self.collisions()[0]
        with self.assertRaises(ValueError):
            pipeline.prepare(str(self.script), [str(first), str(second)], str(self.project))
        self.assertEqual(saved.read_text(), 'existing project data')
        self.assertEqual(list(self.project.iterdir()), [saved])

    def test_cancellable_probe_keeps_diagnostics_out_of_json_and_preserves_failures(self):
        probe = self.root / 'ffprobe'
        data = {'streams': [], 'format': {'duration': '1.0'}}
        diagnostic = 'recoverable probe diagnostic\n' * 8192
        for status in (0, 3):
            probe.write_text(f'#!{sys.executable}\nimport sys\n'
                             f'sys.stdout.write({json.dumps(data)!r})\n'
                             f'sys.stderr.write({diagnostic!r})\nraise SystemExit({status})\n')
            probe.chmod(0o755)
            with patch.dict(os.environ, {'PATH': str(self.root) + os.pathsep + os.environ['PATH']}):
                for cancel in (None, CancelToken()):
                    with self.subTest(status=status, cancellable=cancel is not None):
                        if status == 0:
                            self.assertEqual(ingest._probe(self.root / 'unused.mp4', cancel),
                                             {'duration': 1.0, 'v': {}, 'a': {}, 'audio_timing': ''})
                        else:
                            with self.assertRaises(subprocess.CalledProcessError) as error:
                                ingest._probe(self.root / 'unused.mp4', cancel)
                            self.assertEqual(error.exception.returncode, status)
                            self.assertEqual(json.loads(error.exception.stdout), data)
                            self.assertEqual(error.exception.stderr, diagnostic)

    def test_raw_ai_worker_surfaces_both_paths_without_writes(self):
        first, second = self.collisions()[0]
        with self.assertRaises(RuntimeError) as error:
            source.prepare_sources([str(first), str(second)], str(self.project), 'local', None, [],
                                   cancel=CancelToken())
        self.assertIn(str(first), str(error.exception))
        self.assertIn(str(second), str(error.exception))
        self.assertFalse(self.project.exists())


INGEST_IN_FRESH_PROCESS = '''
import json, sys
from dataclasses import asdict
from pathlib import Path
from graycut import ingest
calls = []
for name in ('_probe', '_sha256'):
    real = getattr(ingest, name)
    setattr(ingest, name, lambda *a, _real=real, _name=name, **k: calls.append(_name) or _real(*a, **k))
assets = ingest.ingest(sys.argv[2:], Path(sys.argv[1]))
print(json.dumps({'calls': calls, 'assets': [asdict(a) for a in assets]}))
'''


@unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg not found')
class MediaFactsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.facts = self.root / 'facts'
        self.cache = self.root / 'cache'
        self.takes = [self.root / f'take{index}.mp4' for index in range(2)]
        for index, take in enumerate(self.takes):
            subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=64x64:r=30:d=1',
                            '-f', 'lavfi', '-i', f'sine=f={300 + 100 * index}:d=1', '-c:v', 'mpeg4',
                            '-c:a', 'aac', '-shortest', str(take)], check=True)

    def ingest_in_fresh_process(self):
        result = subprocess.run([sys.executable, '-c', INGEST_IN_FRESH_PROCESS, str(self.cache),
                                 *map(str, self.takes)], capture_output=True, text=True, check=True, timeout=60,
                                env={**os.environ, 'GRAYCUT_MEDIA_FACTS_DIR': str(self.facts)})
        return json.loads(result.stdout)

    def flip_last_byte_keeping_size_and_time(self, path):
        before = path.stat()
        with path.open('r+b') as handle:
            handle.seek(-1, 2)
            byte = handle.read(1)[0]
            handle.seek(-1, 2)
            handle.write(bytes([byte ^ 1]))
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = path.stat()
        self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))

    def test_fresh_process_reuses_checks_for_unchanged_takes_only(self):
        time.sleep(1.1)
        first = self.ingest_in_fresh_process()
        self.assertEqual(sorted(first['calls']), ['_probe', '_probe', '_sha256', '_sha256'])
        second = self.ingest_in_fresh_process()
        self.assertEqual(second['calls'], [])
        self.assertEqual(second['assets'], first['assets'])

        self.flip_last_byte_keeping_size_and_time(self.takes[0])
        third = self.ingest_in_fresh_process()
        self.assertEqual(sorted(third['calls']), ['_probe', '_sha256'])
        self.assertEqual(third['assets'][0]['sha256'], hashlib.sha256(self.takes[0].read_bytes()).hexdigest())
        self.assertNotEqual(third['assets'][0]['sha256'], first['assets'][0]['sha256'])
        self.assertEqual(third['assets'][1], first['assets'][1])

        Path(third['assets'][1]['wav_path']).unlink()
        fourth = self.ingest_in_fresh_process()
        self.assertTrue(Path(fourth['assets'][1]['wav_path']).is_file())
        self.assertEqual(fourth['assets'], third['assets'])

    def test_recently_changed_or_unreadable_records_are_not_trusted(self):
        take = self.takes[0]
        expected = hashlib.sha256(take.read_bytes()).hexdigest()
        with patch.object(ingest, 'FACTS_DIR', self.facts), \
                patch.object(ingest, '_sha256', wraps=ingest._sha256) as hashed:
            self.assertEqual(ingest.media_facts(take)['sha256'], expected)
            self.assertEqual(ingest.media_facts(take)['sha256'], expected)
            self.assertEqual(hashed.call_count, 2)
            self.assertFalse(list(self.facts.glob('*.json')))
            with patch.object(ingest, 'SETTLE_NS', 0):
                ingest.media_facts(take)
                records = list(self.facts.glob('*.json'))
                self.assertEqual(len(records), 1)
                saved = json.loads(records[0].read_text())
                for broken in ('not json', '[]', json.dumps({**saved, 'sha256': 'x'}),
                               json.dumps({**saved, 'version': 0}), json.dumps({**saved, 'probe': {'v': {}}})):
                    records[0].write_text(broken)
                    self.assertEqual(ingest.media_facts(take)['sha256'], expected)
                hashed.reset_mock()
                self.assertEqual(ingest.media_facts(take)['sha256'], expected)
                hashed.assert_not_called()
                with patch.object(ingest, '_trusted_change_times', return_value=False):
                    records[0].unlink()
                    ingest.media_facts(take)
                    self.assertFalse(records[0].exists())
                    ingest.media_facts(take)
                    records[0].write_text(json.dumps(saved))
                    self.assertEqual(ingest.media_facts(take)['sha256'], expected)
                self.assertEqual(hashed.call_count, 3)
                self.assertTrue(ingest._trusted_change_times(take))
                self.assertFalse(ingest._trusted_change_times(Path('/dev/null')))


if __name__ == '__main__':
    unittest.main()
