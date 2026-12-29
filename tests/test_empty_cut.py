import io
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from graycut.broll_sections import parse_sections
from graycut.chat import NOT_SPOKEN, _transcript
from graycut.edits import save_history
from graycut.models import Asset, EditSegment
from graycut.script_norm import normalize_script
from graycut.server import RpcError, Server, capabilities
from graycut.visual_brief import estimate_times


class EmptyCutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.script = self.root / 'script.md'
        self.script.write_text('# Hook\nFirst sentence. Second sentence.\n# Demo\nThird sentence.')
        self.screen = self.root / 'screen.mp4'
        self.screen.write_bytes(b'media')
        self.server = Server(io.StringIO())
        for target, side_effect in (('graycut.broll_media.ingest.external_asset', self.asset),
                                    ('graycut.server.build_segments', self.forbidden)):
            patcher = patch(target, side_effect=side_effect)
            patcher.start()
            self.addCleanup(patcher.stop)

    def asset(self, path, timebase=30):
        return Asset(Path(path).stem, str(Path(path).resolve()), Path(path).name, 4, '30/1', '30/1',
                     timebase, 32, 32, 48000, 1, 'a' * 64, is_external=True)

    def forbidden(self, *args, **kwargs):
        raise AssertionError('build_segments must not run without takes')

    def open(self, media=None):
        payload = {'project': str(self.root / 'project'), 'inputs': [], 'script': str(self.script)}
        if media is not None:
            payload['media'] = media
        return self.server.m_project_open(payload)

    def clip(self):
        clip = self.root / 'clip.mp4'
        clip.write_bytes(b'clip')
        return clip

    def test_open_without_takes_gives_an_empty_cut_with_sections_and_media(self):
        opened = self.open([{'path': str(self.screen), 'role': 'screencast'}])
        self.assertEqual(opened['takes'], 0)
        summary = self.server._align()
        self.assertEqual((summary['takes'], summary['segments'], summary['sentences']), (0, 0, 0))
        timeline = self.server.m_timeline_get({})
        self.assertEqual((timeline['segments'], timeline.get('overlays', [])), ([], []))
        self.assertEqual([m['id'] for m in self.server.m_media_list({})['media']], ['screen'])
        sections = self.server.m_broll_sections({})['sections']
        self.assertEqual([(s['id'], s['title'], s['span_ids']) for s in sections],
                         [('section:0', 'Hook', [0, 1]), ('section:1', 'Demo', [2])])
        self.assertEqual([s['slots'] for s in sections], [[], []])
        self.assertEqual(self.server.m_words_get({})['words'], [])
        self.assertTrue((self.root / 'project' / 'timeline.json').is_file())

    def test_media_add_and_hide_work_without_takes(self):
        self.open()
        self.server._align()
        result = self.server.m_media_add({'paths': [str(self.screen)]})
        self.assertEqual([m['id'] for m in result['media']], ['screen'])
        self.assertEqual(result['timeline']['segments'], [])
        self.assertEqual(self.server._session.history.cursor, 0)
        hidden = self.server.m_media_hide({'media_id': 'screen'})
        self.assertEqual((hidden['media'], hidden['timeline']['segments']), ([], []))
        self.assertEqual([m['id'] for m in self.server.m_media_add({'paths': [str(self.screen)]})['media']], ['screen'])
        self.server._align()
        self.assertEqual([m['id'] for m in self.server.m_media_list({})['media']], ['screen'])

    def test_script_without_takes_has_estimated_cues_at_planner_times(self):
        self.script.write_text('# Hook\nFirst sentence. Another longer sentence!\n\nNew paragraph here.\n'
                               '# Demo\nThird section sentence.\n# End\nLast sentence.')
        self.open([{'path': str(self.screen), 'role': 'screencast'}])
        self.server._align()
        project = self.root / 'project'
        before = {p.relative_to(project): p.read_bytes() for p in project.rglob('*') if p.is_file()}
        rows = self.server.m_transcript_get({})['cues']
        spans = normalize_script(self.script.read_text())[0]
        times = estimate_times(parse_sections(self.script.read_text(), spans), spans)
        self.assertEqual([row['text'] for row in rows], [span.text for span in spans])
        self.assertEqual({row['span_id']: (row['start_ms'] / 1000, row['end_ms'] / 1000) for row in rows}, times)
        self.assertTrue(all(row['estimated'] is True for row in rows))
        self.assertEqual(len({row['id'] for row in rows}), len(spans))
        self.assertEqual(self.server._edit_result()['cues'], rows)
        self.assertEqual(self.server.m_transcript_get({'original': True})['cues'], [])
        self.assertEqual(self.server._transcript().cues, [])
        self.assertEqual(_transcript(SimpleNamespace(server=self.server), self.server._last,
                                     {'start': 0, 'end': 60}), NOT_SPOKEN)
        self.assertEqual(self.server.m_review_get({})['items'], [])
        self.assertEqual(self.server.m_words_get({})['words'], [])
        self.assertEqual({p.relative_to(project): p.read_bytes() for p in project.rglob('*') if p.is_file()}, before)

    def test_estimated_cue_cannot_be_corrected_or_exported_as_speech(self):
        self.open()
        self.server._align()
        rows = self.server.m_transcript_get({})['cues']
        self.assertEqual(len(rows), 3)
        history = self.server._session.history
        saved = (self.root / 'project' / 'transcript.edited.md').read_bytes()
        with self.assertRaises(RpcError) as raised:
            self.server.m_transcript_correct({'id': rows[0]['id'], 'revision': history.revision, 'text': 'Changed.'})
        self.assertEqual(raised.exception.message, 'Estimated cues cannot be corrected; add talking-head takes first')
        self.assertEqual(self.server._session.history, history)
        self.assertEqual((self.root / 'project' / 'transcript.edited.md').read_bytes(), saved)
        self.assertNotIn(b'First sentence.', saved)
        for kind in ('transcript_srt', 'transcript_txt', 'srt', 'words_txt'):
            out = self.root / f'{kind}.txt'
            self.server.m_export({f'out_{kind}': str(out)})
            self.assertEqual(out.read_bytes(), b'')

    def test_no_script_and_no_takes_has_no_cues(self):
        self.server.m_project_open({'project': str(self.root / 'project'), 'inputs': [],
                                    'media': [{'path': str(self.screen), 'role': 'screencast'}]})
        self.server._align()
        self.assertEqual(self.server.m_transcript_get({}), {'cues': []})
        self.assertEqual(self.server.m_transcript_get({'original': True}), {'cues': []})

    def test_capabilities_gate_takes_only_actions(self):
        self.open([{'path': str(self.screen), 'role': 'screencast'}])
        self.server._align()
        caps = self.server.m_broll_sections({})['capabilities']
        self.assertIsNone(caps['plan_coverage'])
        self.assertIsNone(caps['motion_graphics_brief'])
        for action in ('cut', 'fill_screencasts', 'import_motion_graphics', 'export', 'render'):
            self.assertEqual(caps[action], 'Add talking-head takes first', action)
        self.assertEqual(self.server.m_media_add({'paths': [str(self.screen)]})['capabilities'], caps)
        for call in (lambda: self.server.m_export({'out_xml': str(self.root / 'out.xml')}),
                     lambda: self.server._render({'out': str(self.root / 'out.mp4')}),
                     lambda: self.server.m_motion_graphics_import({'folder': str(self.root)})):
            with self.assertRaises(RpcError) as raised:
                call()
            self.assertEqual(raised.exception.message, 'Add talking-head takes first')
        self.assertFalse((self.root / 'out.xml').exists())

    def test_broll_run_without_takes_is_refused_before_the_provider(self):
        self.open([{'path': str(self.screen), 'role': 'screencast'}])
        self.server._align()
        with patch('graycut.broll_run.run_provider', side_effect=AssertionError('provider must not run')) as provider, \
                self.assertRaises(RpcError) as raised:
            self.server._run_broll({'section_ids': ['section:0'], 'provider': 'claude', 'model': 'sonnet'})
        self.assertEqual(raised.exception.message, 'Add talking-head takes first')
        provider.assert_not_called()

    def test_insert_without_takes_is_refused_and_saves_nothing(self):
        self.open([{'path': str(self.screen), 'role': 'screencast'}])
        self.server._align()
        edits = self.root / 'project' / 'edits.json'
        saved = edits.read_bytes()
        with self.assertRaises(RpcError) as raised:
            self.server.m_edits_apply({'kind': 'insert', 'after_seg_id': 'start', 'path': str(self.clip())})
        self.assertEqual(raised.exception.message,
                         'V1 and A1 are kept for the talking-head takes. Add takes before inserting clips.')
        self.assertEqual(edits.read_bytes(), saved)
        self.assertEqual(self.server._last.segments, [])

    def test_an_old_insert_without_takes_keeps_take_only_actions_refused(self):
        self.open([{'path': str(self.screen), 'role': 'screencast'}])
        self.server._align()
        history = self.server._session.history
        insert = {'kind': 'insert', 'after_seg_id': 'start', 'path': str(self.clip()), 'id': history.next_id,
                  'insert_seg_id': f'ext:{history.next_id}'}
        save_history(self.root / 'project', history.append(insert), history.revision)
        self.open()
        self.server._align()
        self.assertEqual([s.kind for s in self.server._last.segments], ['external'])
        caps = self.server.m_broll_sections({})['capabilities']
        for action in ('cut', 'fill_screencasts', 'import_motion_graphics', 'export', 'render'):
            self.assertEqual(caps[action], 'Add talking-head takes first', action)
        out = {kind: self.root / f'cut.{kind}' for kind in ('mp4', 'otio', 'xml')}
        with patch('graycut.render.render', side_effect=AssertionError('render must not run')), \
                patch('graycut.broll_run.run_provider', side_effect=AssertionError('provider must not run')):
            for gate, call in (
                    ('fill', lambda: self.server._run_broll({'section_ids': ['section:0'], 'provider': 'claude',
                                                             'model': 'sonnet'})),
                    ('render', lambda: self.server._render({'out': str(out['mp4'])})),
                    ('motion graphics', lambda: self.server.m_motion_graphics_import({'folder': str(self.root)})),
                    ('otio', lambda: self.server.m_export({'out_otio': str(out['otio'])})),
                    ('xml', lambda: self.server.m_export({'out_xml': str(out['xml'])}))):
                with self.subTest(gate=gate):
                    with self.assertRaises(RpcError) as raised:
                        call()
                    self.assertEqual(raised.exception.message, 'Add talking-head takes first')
        self.assertEqual([path for path in out.values() if path.exists()], [])
        self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'place', 'asset_id': 'screen',
                                   'track_id': 'v2', 'start_frame': 0})
        self.assertIsNone(self.server.m_broll_sections({})['capabilities']['export'])
        with self.assertRaises(RpcError) as raised:
            self.server.m_export({'out_otio': str(out['otio'])})
        self.assertEqual(raised.exception.message, 'Add talking-head takes first')
        with patch('graycut.export_tracks.write_tracks') as written:
            self.assertEqual(self.server.m_export({'out_xml': str(out['xml'])})['xml'], str(out['xml']))
        written.assert_called_once()

    def test_capabilities_table(self):
        self.assertEqual(capabilities(True, True, True), dict.fromkeys(
            ('cut', 'fill_screencasts', 'plan_coverage', 'motion_graphics_brief', 'import_motion_graphics',
             'export', 'render')))
        self.assertEqual(capabilities(True, False, False),
                         {'cut': None, 'fill_screencasts': 'Add a screencast first',
                          'plan_coverage': 'Add a script first', 'motion_graphics_brief': 'Add a script first',
                          'import_motion_graphics': None, 'export': None, 'render': None})

    def test_takes_project_still_builds_segments_and_keeps_its_sections(self):
        take = self.root / '1.mp4'
        take.write_bytes(b'take')
        spans, tokens = normalize_script(self.script.read_text())
        asset = replace(self.asset(str(take)), is_external=False, duration_s=20)
        st = SimpleNamespace(assets=[asset], by_id={asset.id: asset}, spoken_by_asset={asset.id: []},
                             corrected={asset.id: []}, regions_by_asset={}, tokens=tokens, script_sha='sha',
                             spans=spans, attempts=[])
        base = [EditSegment(asset.id, span.span_id, i * 2, (i + 1) * 2, 0, 0, 1, seg_id=str(span.span_id))
                for i, span in enumerate(spans)]
        with patch('graycut.server.build_segments',
                   return_value=(st, base, {s.span_id: s for s in spans}, {}, {})) as built:
            self.server.m_project_open({'project': str(self.root / 'project'), 'inputs': [str(take)],
                                        'script': str(self.script)})
            self.server._align()
        self.assertEqual(built.call_count, 1)
        result = self.server.m_broll_sections({})
        self.assertEqual([(s['id'], s['title'], s['span_ids']) for s in result['sections']],
                         [('section:0', 'Hook', [0, 1]), ('section:1', 'Demo', [2])])
        self.assertEqual(len(self.server._last.segments), 3)
        self.assertEqual(result['capabilities']['export'], None)

    def test_open_still_requires_a_project_and_an_inputs_list(self):
        for payload in ({'inputs': []}, {'project': str(self.root / 'project')},
                        {'project': str(self.root / 'project'), 'inputs': 'take.mp4'}):
            with self.assertRaises(RpcError):
                self.server.m_project_open(payload)


if __name__ == '__main__':
    unittest.main()
