import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import opentimelineio as otio

from graycut import pipeline
from graycut.diagnostics import write_diagnostics
from graycut.export_otio import write_otio
from graycut.export_xmeml import write_xmeml
from graycut.models import Asset, EditSegment
from graycut.server import INVALID_PARAMS, RpcError, Server


class ExportSafetyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.assets = {}
        for name in ('take', 'unused-external'):
            source = self.root / f'{name}.mov'
            source.write_bytes(b'original recording')
            self.assets[name] = Asset(name, str(source), source.name, 1, '30/1', '30/1',
                                      30, 320, 240, 48000, 1, '',
                                      is_external=name != 'take')
        self.segments = [EditSegment('take', None, 0, 1, 0, 0, 1, kind='external')]
        self.server = Server(io.StringIO())
        self.server._last = SimpleNamespace(segments=self.segments, assets=self.assets,
                                            span_by_id={}, overlays=[],
                                            st=SimpleNamespace(corrected={}))

    def aliases(self, source):
        (self.root / 'nested').mkdir(exist_ok=True)
        symlink = self.root / 'source-symlink.mov'
        symlink.unlink(missing_ok=True)
        symlink.symlink_to(source)
        hardlink = self.root / 'source-hardlink.mov'
        hardlink.unlink(missing_ok=True)
        hardlink.hardlink_to(source)
        return source, self.root / 'nested' / '..' / source.name, symlink, hardlink

    def assert_sources_preserved(self):
        for asset in self.assets.values():
            self.assertEqual(Path(asset.path).read_bytes(), b'original recording')

    def test_rpc_rejects_every_source_alias_before_any_output(self):
        for asset in self.assets.values():
            for alias in self.aliases(Path(asset.path)):
                for kind in ('xml', 'otio', 'srt', 'transcript_srt', 'words_txt', 'transcript_txt'):
                    with self.subTest(asset=asset.id, alias=alias, kind=kind):
                        safe = self.root / 'safe.xml'
                        safe.write_bytes(b'previous export')
                        safe_text = self.root / 'safe.txt'
                        safe_text.write_bytes(b'previous text export')
                        request = {'out_xml': str(safe), 'out_words_txt': str(safe_text),
                                   f'out_{kind}': str(alias)}
                        with self.assertRaises(RpcError) as error:
                            self.server.m_export(request)
                        self.assertEqual(error.exception.code, INVALID_PARAMS)
                        self.assertIn('source', str(error.exception))
                        self.assertEqual(safe.read_bytes(), b'previous export')
                        self.assertEqual(safe_text.read_bytes(), b'previous text export')
                        self.assert_sources_preserved()

    def test_direct_writers_reject_every_registered_source_alias(self):
        for asset in self.assets.values():
            for alias in self.aliases(Path(asset.path)):
                for writer in (write_xmeml, write_otio):
                    with self.subTest(asset=asset.id, alias=alias, writer=writer.__name__):
                        with self.assertRaisesRegex(ValueError, 'source'):
                            if writer is write_xmeml:
                                writer(self.segments, self.assets, {}, str(alias))
                            else:
                                writer(self.segments, self.assets, str(alias))
                        self.assert_sources_preserved()

    def test_pipeline_checks_all_outputs_before_first_writer(self):
        state = SimpleNamespace(spans=[])
        source = Path(self.assets['unused-external'].path)
        with patch.object(pipeline, 'build_segments', return_value=(state, self.segments, {}, {}, [])), \
                patch.object(pipeline, 'apply_project_edits', return_value=(self.segments, [], self.assets, [])):
            for alias in self.aliases(source):
                with self.subTest(alias=alias):
                    safe = self.root / 'safe.xml'
                    safe.write_bytes(b'previous export')
                    with self.assertRaisesRegex(ValueError, 'source'):
                        pipeline.align(None, [], str(safe), str(alias), str(self.root / 'diagnostics'),
                                       str(self.root), log=lambda _: None)
                    self.assertEqual(safe.read_bytes(), b'previous export')
                    self.assert_sources_preserved()

    def test_rpc_still_writes_valid_outputs(self):
        request = {f'out_{kind}': str(self.root / f'export.{kind}')
                   for kind in ('xml', 'otio', 'srt', 'transcript_srt', 'words_txt', 'transcript_txt')}
        result = self.server.m_export(request)
        for key, path in request.items():
            self.assertEqual(result[key.removeprefix('out_')], path)
            self.assertTrue(Path(path).is_file())
        self.assertEqual(ET.parse(request['out_xml']).getroot().tag, 'xmeml')
        self.assertEqual(len(otio.adapters.read_from_file(request['out_otio']).tracks[0]), 1)
        self.assert_sources_preserved()

    def test_diagnostics_rejects_source_aliases_before_any_export(self):
        directory = self.root / 'diagnostics'
        directory.mkdir()
        state = SimpleNamespace(spans=[], attempts=[], spoken_by_asset={})
        source = Path(self.assets['unused-external'].path)
        for filename in ('tokens.csv', 'attempts.csv', 'segments.json', 'report.html'):
            path = directory / filename
            for kind in ('identical', 'symlink', 'hardlink'):
                with self.subTest(filename=filename, kind=kind):
                    if kind == 'identical':
                        path.write_bytes(b'original recording')
                        self.assets['unused-external'].path = str(path)
                    elif kind == 'symlink':
                        path.symlink_to(source)
                    else:
                        path.hardlink_to(source)
                    safe = self.root / 'safe.xml'
                    safe.write_bytes(b'previous export')
                    with self.assertRaisesRegex(ValueError, 'source'):
                        write_diagnostics(str(directory), [], [], self.segments, {}, self.assets)
                    with patch.object(pipeline, 'build_segments', return_value=(state, self.segments, {}, {}, [])), \
                            patch.object(pipeline, 'apply_project_edits', return_value=(self.segments, [], self.assets, [])):
                        with self.assertRaisesRegex(ValueError, 'source'):
                            pipeline.align(None, [], str(safe), str(self.root / 'safe.otio'),
                                           str(directory), str(self.root), log=lambda _: None)
                    self.assertEqual(safe.read_bytes(), b'previous export')
                    self.assert_sources_preserved()
                    self.assertEqual(list(directory.iterdir()), [path])
                    path.unlink()
                    self.assets['unused-external'].path = str(source)

    def test_diagnostics_still_writes_valid_outputs(self):
        directory = self.root / 'diagnostics'
        write_diagnostics(str(directory), [], [], self.segments, {}, self.assets)
        self.assertEqual({path.name for path in directory.iterdir()},
                         {'tokens.csv', 'attempts.csv', 'segments.json', 'report.html'})
        self.assertIn('thegraycut diagnostics', (directory / 'report.html').read_text())
        self.assert_sources_preserved()

    def test_xml_replacement_preserves_private_permissions(self):
        out = self.root / 'private.xml'
        out.write_text('previous export')
        out.chmod(0o600)
        write_xmeml(self.segments, self.assets, {}, str(out))
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        self.assertEqual(ET.parse(out).getroot().tag, 'xmeml')


if __name__ == '__main__':
    unittest.main()
