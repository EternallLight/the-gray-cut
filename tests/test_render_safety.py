import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from graycut import ingest, render as renderer
from graycut.cancel import CancelToken, Cancelled
from graycut.models import Asset, EditSegment
from graycut.qa import QAStaleRender, run_qa, timeline_sig
from graycut.server import RpcError, Server


class RenderSafetyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / 'source.mp4'
        self.source.write_bytes(b'original recording')
        stat = self.source.stat()
        self.asset = Asset('take', str(self.source), self.source.name, 1, '30/1', '30/1',
                           30, 320, 240, 48000, 2, self.sha(self.source),
                           mtime=stat.st_mtime, size=stat.st_size)
        self.assets = {'take': self.asset}
        self.segments = [EditSegment('take', 0, 0, 1, 0, 0, 1)]
        self.cache = self.root / 'cache'
        self.out = self.root / 'exports' / 'review.mp4'
        self.out.parent.mkdir()
        self.stamp = self.root / 'render_stamp.json'
        self.stamp.write_bytes(b'previous stamp')
        self.token = CancelToken()
        for name, replacement in [('_cut_source', self.cut), ('normalized_audio', lambda *args: None),
                                  ('_clip_ok', lambda *args: True), ('_probe_av', lambda *args: self.probe())]:
            patcher = patch.object(renderer, name, side_effect=replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(self.token, 'run', side_effect=self.concat)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def sha(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    @staticmethod
    def probe():
        return {'v_frames': 30, 'v_dur': 1.0, 'a_dur': 1.0}

    @staticmethod
    def cut(base, segments, clip_path, *args):
        for segment in segments:
            clip_path(segment).write_bytes(b'completed cache clip')

    def concat(self, command):
        self.token.check()
        target = Path(command[-1])
        self.assertNotEqual(target, self.out)
        self.assertEqual(target.parent, self.out.parent)
        self.assertEqual(target.suffix, self.out.suffix)
        target.write_bytes(b'new export')

    def render(self):
        return renderer.render(self.segments, self.assets, str(self.out), str(self.cache),
                               cancel=self.token, log=lambda _: None)

    def assert_preserved(self, existed):
        self.assertEqual(self.out.exists(), existed)
        if existed:
            self.assertEqual(self.out.read_bytes(), b'previous export')
        self.assertEqual(self.stamp.read_bytes(), b'previous stamp')
        self.assertEqual(self.source.read_bytes(), b'original recording')
        self.assertEqual(list(self.out.parent.iterdir()), [self.out] if existed else [])
        self.assertFalse([p for p in self.root.rglob('*') if p.name.startswith('.')])

    def assert_failure_preserves(self, error):
        for existed in (False, True):
            with self.subTest(existed=existed):
                if existed:
                    self.out.write_bytes(b'previous export')
                with self.assertRaises(error):
                    self.render()
                self.assert_preserved(existed)

    def test_cancel_before_cut_preserves_export(self):
        self.token.cancel()
        self.assert_failure_preserves(Cancelled)

    def test_cancel_during_source_cut_preserves_export(self):
        with patch.object(renderer, '_cut_source', side_effect=Cancelled):
            self.assert_failure_preserves(Cancelled)

    def test_cancel_during_concat_keeps_completed_cache(self):
        def cancel(command):
            self.concat(command)
            raise Cancelled()
        self.token.run.side_effect = cancel
        self.assert_failure_preserves(Cancelled)
        clips = list((self.cache / 'render').glob('seg_*.mov'))
        self.assertTrue(clips)
        self.token.run.side_effect = self.concat
        with patch.object(renderer, '_cut_source', side_effect=AssertionError('cache was not reused')):
            self.render()
        self.assertEqual([p.read_bytes() for p in clips], [b'completed cache clip'])

    def test_encoding_failure_preserves_export(self):
        def fail(command):
            self.concat(command)
            raise subprocess.CalledProcessError(1, command)
        self.token.run.side_effect = fail
        self.assert_failure_preserves(subprocess.CalledProcessError)

    def test_probe_failure_preserves_export(self):
        with patch.object(renderer, '_probe_av', side_effect=ValueError('missing stream')):
            self.assert_failure_preserves(ValueError)

    def test_invalid_media_preserves_export(self):
        for values in ({'v_dur': 0.1}, {'a_dur': 0.1}, {'v_dur': float('nan')},
                       {'a_dur': float('inf')}, {'v_frames': 0}, {'a_dur': 0}):
            with self.subTest(values=values):
                self.out.unlink(missing_ok=True)
                with patch.object(renderer, '_probe_av', return_value={**self.probe(), **values}):
                    self.assert_failure_preserves(renderer.RenderError)

    def test_cancel_after_validation_preserves_export(self):
        def cancel(path):
            self.token.cancel()
            return self.probe()
        with patch.object(renderer, '_probe_av', side_effect=cancel):
            for existed in (False, True):
                with self.subTest(existed=existed):
                    self.token.reset()
                    if existed:
                        self.out.write_bytes(b'previous export')
                    with self.assertRaises(Cancelled):
                        self.render()
                    self.assert_preserved(existed)

    def test_hash_failure_preserves_export(self):
        with patch.object(renderer, '_sha256', side_effect=OSError('hash failed')):
            self.assert_failure_preserves(OSError)

    def test_stamp_preparation_failure_preserves_export(self):
        with patch.object(renderer.json, 'dump', side_effect=OSError('stamp write failed')):
            self.assert_failure_preserves(OSError)

    def test_publication_failure_preserves_export(self):
        with patch.object(renderer.os, 'replace', side_effect=OSError('rename failed')):
            self.assert_failure_preserves(OSError)

    def test_success_replaces_export_and_stamps_published_path(self):
        for existed in (False, True):
            with self.subTest(existed=existed):
                self.out.unlink(missing_ok=True)
                if existed:
                    self.out.write_bytes(b'previous export')
                result = self.render()
                self.assertEqual(self.out.read_bytes(), b'new export')
                self.assertEqual(result['out'], str(self.out))
                self.assertEqual(json.loads(self.stamp.read_text()), {
                    'mp4': str(self.out.resolve()), 'mp4_sha': self.sha(self.out), 'timebase': 30,
                    'timeline_sig': timeline_sig(self.segments, 30, self.assets)})
                self.assertEqual(list(self.out.parent.iterdir()), [self.out])
                self.assertFalse([p for p in self.root.rglob('*') if p.name.startswith('.')])

    def test_direct_render_does_not_stamp_parent(self):
        renderer.render(self.segments, self.assets, str(self.out), str(self.root / 'bare-cache'),
                        cancel=self.token, log=lambda _: None)
        self.assertEqual(self.out.read_bytes(), b'new export')
        self.assertEqual(self.stamp.read_bytes(), b'previous stamp')

    def test_output_symlink_is_replaced_and_stamp_names_published_file(self):
        target = self.root / 'old-export.mp4'
        target.write_bytes(b'previous export')
        self.out.symlink_to(target)
        self.render()
        self.assertFalse(self.out.is_symlink())
        self.assertEqual(target.read_bytes(), b'previous export')
        self.assertEqual(json.loads(self.stamp.read_text())['mp4'], str(self.out.resolve()))

    def test_stamp_publication_failure_keeps_validated_video(self):
        self.out.write_bytes(b'previous export')
        old_stamp = json.dumps({'mp4': str(self.out.resolve()), 'mp4_sha': self.sha(self.out),
                                'timebase': 30, 'timeline_sig': timeline_sig(self.segments, 30, self.assets)})
        self.stamp.write_text(old_stamp)
        replace = os.replace
        def fail_stamp(source, destination):
            if destination == self.stamp:
                raise OSError('stamp rename failed')
            return replace(source, destination)
        with patch.object(renderer.os, 'replace', side_effect=fail_stamp):
            with self.assertRaisesRegex(renderer.RenderError, 'saved.*stamp'):
                self.render()
        self.assertEqual(self.out.read_bytes(), b'new export')
        self.assertEqual(self.stamp.read_text(), old_stamp)
        self.assertEqual(list(self.out.parent.iterdir()), [self.out])
        self.assertFalse([p for p in self.root.rglob('*') if p.name.startswith('.')])
        with patch('graycut.qa._transcribe_chunked') as transcribe:
            with self.assertRaises(QAStaleRender):
                run_qa(str(self.out), [], self.segments, str(self.root), self.assets)
            transcribe.assert_not_called()

    def test_cleanup_failure_preserves_cancellation(self):
        self.out.write_bytes(b'previous export')
        with patch.object(renderer, '_cut_source', side_effect=Cancelled):
            with patch.object(Path, 'unlink', side_effect=PermissionError('cleanup denied')):
                with self.assertRaises(Cancelled):
                    self.render()
        self.assertEqual(self.out.read_bytes(), b'previous export')
        self.assertEqual(self.stamp.read_bytes(), b'previous stamp')

    def test_cleanup_failure_preserves_stamp_publication_error(self):
        replace = os.replace
        def fail_stamp(source, destination):
            if destination == self.stamp:
                raise OSError('stamp rename failed')
            return replace(source, destination)
        with patch.object(renderer.os, 'replace', side_effect=fail_stamp):
            with patch.object(Path, 'unlink', side_effect=PermissionError('cleanup denied')):
                with self.assertRaisesRegex(renderer.RenderError, 'saved.*stamp'):
                    self.render()
        self.assertEqual(self.out.read_bytes(), b'new export')
        self.assertEqual(self.stamp.read_bytes(), b'previous stamp')

    def test_source_destination_aliases_are_rejected(self):
        aliases = [self.source, self.source.parent / '.' / self.source.name, self.out]
        self.out.symlink_to(self.source)
        hardlink = self.root / 'hardlink.mp4'
        hardlink.hardlink_to(self.source)
        aliases.append(hardlink)
        for alias in aliases:
            with self.subTest(alias=alias):
                with self.assertRaisesRegex(renderer.RenderError, 'source'):
                    renderer.render(self.segments, self.assets, str(alias), str(self.cache), log=lambda _: None)
        self.assertEqual(self.source.read_bytes(), b'original recording')
        self.assertEqual(self.stamp.read_bytes(), b'previous stamp')

    def test_swapped_source_with_same_size_and_time_keeps_previous_export(self):
        with patch.object(ingest, 'FACTS_DIR', self.root / 'facts'), patch.object(ingest, 'SETTLE_NS', 0):
            renderer._verify_sources([self.asset], verify_content=True)
            replacement = self.root / 'replacement.mp4'
            replacement.write_bytes(b'Original recording')
            before = self.source.stat()
            os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
            os.replace(replacement, self.source)
            self.out.write_bytes(b'previous export')
            with self.assertRaisesRegex(renderer.SourceChangedError, 'source.mp4'):
                self.render()
        self.assertEqual(self.out.read_bytes(), b'previous export')
        self.assertEqual(self.stamp.read_bytes(), b'previous stamp')


class SourceCheckReuseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for target, value in [('FACTS_DIR', self.root / 'facts'), ('SETTLE_NS', 0)]:
            patcher = patch.object(ingest, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.source = self.root / 'take.mp4'
        self.source.write_bytes(b'original recording')
        self.asset = Asset('take', str(self.source), self.source.name, 1, '30/1', '30/1', 30, 320, 240,
                           48000, 2, hashlib.sha256(b'original recording').hexdigest(),
                           mtime=self.source.stat().st_mtime, size=self.source.stat().st_size)
        self.server = Server(io.StringIO())
        self.server._last = SimpleNamespace(assets={'take': self.asset})
        self.checks = {
            'ffmpeg': lambda: renderer._verify_sources([self.asset], verify_content=True),
            'native': lambda: self.server.m_render_preflight({'out': str(self.root / 'movie.mp4'),
                                                             'asset_ids': ['take']}),
        }

    def hashes(self, check):
        with patch.object(ingest, '_sha256', wraps=ingest._sha256) as hashed:
            check()
        return hashed.call_count

    def rewrite_keeping_size_and_time(self, content, *, swap):
        before = self.source.stat()
        target = self.root / 'replacement.mp4' if swap else self.source
        target.write_bytes(content)
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
        if swap:
            os.replace(target, self.source)
        after = self.source.stat()
        self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))

    def test_repeat_check_reads_no_unchanged_source(self):
        for name, check in self.checks.items():
            with self.subTest(path=name):
                self.hashes(check)
                self.assertEqual(self.hashes(check), 0)

    def test_changed_source_with_same_size_and_time_is_refused(self):
        for swap in (False, True):
            for name, check in self.checks.items():
                with self.subTest(swap=swap, path=name):
                    self.rewrite_keeping_size_and_time(b'original recording', swap=swap)
                    self.hashes(check)
                    self.rewrite_keeping_size_and_time(b'Original recording', swap=swap)
                    with self.assertRaisesRegex((renderer.SourceChangedError, RpcError), 'These files have changed: take.mp4'):
                        check()

    def test_touched_source_with_original_bytes_is_accepted_after_one_read(self):
        for name, check in self.checks.items():
            with self.subTest(path=name):
                self.hashes(check)
                os.utime(self.source)
                self.assertEqual(self.hashes(check), 1)
                self.assertEqual(self.hashes(check), 0)


if __name__ == '__main__':
    unittest.main()
