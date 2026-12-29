import hashlib
import json
import unittest
from dataclasses import asdict, replace
from unittest.mock import patch

import test_broll_server as fixtures
from graycut.sequences import COVERAGE
from graycut.server import BUSY, RpcError
from graycut.visual_brief import REFS_DIR
from graycut.words import CorrectedWord


class ScriptMappingTests(fixtures.BrollServerTests):
    def build(self, *args, **kwargs):
        st, base, spans, stats, forces = fixtures.BrollServerTests.build(self, *args, **kwargs)
        words = []
        for i, span in enumerate(st.spans):
            offset = 0
            for j, token in enumerate(span.text.split()):
                words.append(CorrectedWord(len(words), '1', span.span_id, i * 2 + j * .5,
                                           i * 2 + j * .5 + .4, token, offset, offset + len(token)))
                offset += len(token) + 1
        st.corrected = {'1': words}
        return st, base, spans, stats, forces

    def replacement(self, text):
        path = self.root / 'replacement.md'
        path.write_text(text, encoding='utf-8')
        return self.server._methods['script.replace'][0]({'path': str(path)})

    def test_replacement_preserves_cut_and_maps_only_evidenced_words(self):
        self.open()
        self.server._align()
        self.add()
        self.place(owner_section_id='section:1', run_id='old-run')
        self.server.m_edits_apply({'kind': 'adjust', 'seg_id': '0', 'edge': 'in', 'delta_ms': 200})
        before = self.server._edit_result()
        segments = [asdict(segment) for segment in self.server._last.segments]
        overlays = [asdict(clip) for clip in self.server._last.overlays]
        history = asdict(self.server._session.history)
        script = self.script.read_bytes()
        result = self.replacement('# New hook\nFirst sentence.\n# Changed\nInvented sentence.\n# Finish\nThird sentence.')
        for key in ('timeline', 'words', 'cues', 'log', 'summary'):
            self.assertEqual(result[key], before[key])
        self.assertEqual(asdict(self.server._session.history), history)
        self.assertEqual([asdict(segment) for segment in self.server._last.segments], segments)
        self.assertEqual([asdict(clip) for clip in self.server._last.overlays], overlays)
        self.assertEqual(self.script.read_bytes(), script)
        self.assertEqual(self.server._session.script, str(self.script))
        self.assertEqual(result['section_script_name'], 'replacement.md')
        sections = result['sections']
        self.assertEqual([s['title'] for s in sections], ['New hook', 'Changed', 'Finish'])
        self.assertEqual([s['spoken_ranges'] for s in sections],
                         [[{'start_frame': 0, 'end_frame': 54}], [], [{'start_frame': 114, 'end_frame': 174}]])
        self.assertTrue(all(s['id'] not in {'section:0', 'section:1'} for s in sections))
        same = self.replacement('# New hook\nFirst sentence.\n# Changed\nInvented sentence.\n# Finish\nThird sentence.')
        self.assertEqual(same['sections'], sections)
        self.open()
        self.server._align()
        restored = self.server._edit_result()
        self.assertEqual(restored['timeline'], before['timeline'])
        self.assertEqual(restored['sections'], sections)
        self.assertEqual(restored['section_script_name'], 'replacement.md')

    def test_headingless_replacement_and_invalid_input_are_atomic(self):
        self.open()
        self.server._align()
        self.assertEqual(self.replacement('First sentence.')['sections'], [])
        document = self.root / 'project' / 'section-script.json'
        before = document.read_bytes()
        for content in (b'', b'   ', b'\xff'):
            path = self.root / 'bad.md'
            path.write_bytes(content)
            with self.assertRaises(RpcError):
                self.server._methods['script.replace'][0]({'path': str(path)})
            self.assertEqual(document.read_bytes(), before)
        with self.assertRaises(RpcError):
            self.server._methods['script.replace'][0]({'path': str(self.root / 'missing.md')})
        self.assertEqual(document.read_bytes(), before)
        self.assertEqual(self.server.m_broll_sections({})['sections'], [])

    def test_dispatcher_rejects_replacement_while_busy(self):
        self.open()
        self.server._align()
        self.server._busy = True
        self.server._dispatch({'id': 11, 'method': 'script.replace', 'params': {'path': str(self.script)}})
        self.assertEqual(json.loads(self.server._out.getvalue().splitlines()[-1])['error']['code'], BUSY)
        self.assertFalse((self.root / 'project' / 'section-script.json').exists())

    def test_cached_source_reopen_preserves_replacement_and_cut(self):
        import hashlib
        from graycut.edits import save_history
        from graycut.models import SpokenToken
        from graycut.source import save_generation
        self.open()
        self.server._align()
        st = self.server._last.st
        asset = replace(st.assets[0], sha256=hashlib.sha256(self.take.read_bytes()).hexdigest())
        spoken = {'1': [SpokenToken(word.idx, '1', word.start, word.end, word.text, 1)
                        for word in st.corrected['1']]}
        generation = save_generation(self.server._session.project, [asset], spoken,
                                     {'1': [(0, 6)]}, 'local', 'fake', [])
        revision = self.server._session.history.revision
        self.server._session.history = replace(self.server._session.history, source_generation=generation,
                                                revision=revision + 1)
        save_history(self.server._session.project, self.server._session.history, revision)
        with patch('graycut.server.build_segments', side_effect=AssertionError('Cached reopen must not rebuild')), \
                patch('graycut.source.transcribe', side_effect=AssertionError('Cached reopen must not transcribe')):
            self.server._align()
            result = self.replacement('# Hook\nFirst sentence.\n# Demo\nThird sentence.')
            before = result['timeline']
            self.open()
            self.server._align()
            self.assertEqual(self.server._edit_result()['timeline'], before)
            self.assertEqual(self.server.m_broll_sections({})['sections'], result['sections'])

    def test_partial_correction_fallback_never_claims_original_span_ids(self):
        self.open()
        self.server._align()
        originals = tuple(self.server._last.st.corrected['1'][:2])
        changed = replace(originals[0], text='Corrected sentence.', end=.9, original_words=originals)
        self.server._last.st.corrected['1'] = [changed]
        self.server._last.ctx.corrected['1'] = [changed]
        self.server.m_edits_apply({'kind': 'adjust', 'seg_id': '0', 'edge': 'out', 'delta_ms': -1500})
        result = self.replacement('# Other\nOther words.\n# Corrected\nCorrected sentence.')
        self.assertEqual([section['spoken_ranges'] for section in result['sections']], [[], []])

    def test_replacement_hook_intro_split_keeps_original_span_identity(self):
        self.open()
        self.server._align()
        self.replacement('# Hook\nFirst.\n# Rest\nSentence.')
        before = [asdict(segment) for segment in self.server._last.segments]
        result = self.add('intro.mp4')
        self.assertEqual(len(result['timeline']['segments']), 5)
        left, intro, right = self.server._last.segments[:3]
        self.assertEqual((left.span_id, right.span_id), (0, 0))
        self.assertEqual(intro.kind, 'external')
        self.assertEqual((left.source_out_s, right.source_in_s), (.5, .5))
        self.server._move_history(-1)
        self.assertEqual([asdict(segment) for segment in self.server._last.segments], before)

    def test_new_map_protects_old_owned_and_manual_overlays(self):
        from graycut.broll_run import BrollRun
        self.open()
        self.server._align()
        self.add()
        self.place(owner_section_id='section:0', run_id='old-run', start_frame=0, duration_frames=15,
                   source_out_s=.5)
        self.place(clip_id='manual', start_frame=15, duration_frames=15, source_out_s=.5)
        self.replacement('# Hook\nFirst sentence.')
        sections = self.server._effective_sections()
        run = BrollRun(self.server._session.project, sections, self.server._broll_slots(),
                       self.server._last.media, self.server._last.overlays, self.server._session.history,
                       '', self.server._cancel, lambda event: None, sequence=(32, 32))
        self.assertEqual(run._eligible(sections[0].id), [(30, 60)])

    def test_section_settings_do_not_return_obsolete_selection_ids(self):
        self.open()
        self.server._align()
        self.server.m_broll_settings_save({'notes': 'Keep notes', 'selected_section_ids': ['section:1']})
        self.replacement('# Hook\nFirst sentence.\n# Demo\nThird sentence.')
        self.assertEqual(self.server.m_broll_settings_get({}), {'notes': 'Keep notes', 'selected_section_ids': []})
        section_id = self.server.m_broll_sections({})['sections'][1]['id']
        self.server.m_broll_settings_save({'notes': 'Keep notes', 'selected_section_ids': [section_id]})
        self.assertEqual(self.server.m_broll_settings_get({})['selected_section_ids'], [section_id])

    def test_headingless_original_and_correction_history_survive_replacement(self):
        self.script.write_text('First sentence. Second sentence. Third sentence.')
        self.open()
        self.server._align()
        cue = self.server.m_transcript_get({})['cues'][0]
        self.server.m_transcript_correct({'id': cue['id'], 'revision': self.server._session.history.revision,
                                          'text': 'Corrected sentence.'})
        before = self.server._edit_result()
        result = self.replacement('# Hook\nCorrected sentence.\n# Demo\nThird sentence.')
        for key in ('timeline', 'words', 'cues', 'log'):
            self.assertEqual(result[key], before[key])
        self.assertTrue(result['sections'][0]['spoken_ranges'])
        self.open()
        self.server._align()
        self.assertEqual(self.server._edit_result()['sections'], result['sections'])
        self.assertEqual(self.server._edit_result()['words'], before['words'])

    def test_external_mapping_change_prevents_broll_commit(self):
        from graycut.section_script import document
        self.open()
        self.server._align()
        self.add()
        result = self.replacement('# Hook\nFirst sentence.')
        history = asdict(self.server._session.history)
        before = result['timeline']
        path = self.root / 'project' / 'section-script.json'

        def provider(name, prompt, tool_defs, call, **kwargs):
            context = json.loads(prompt.split('Context:\n')[1])
            verdict = call('section_draft', {'matches': [],
                                            'unmatched': [{'start_frame': a, 'end_frame': b, 'reason': 'No match'}
                                                          for a, b in context['eligible']], 'excluded': []})
            self.assertTrue(json.loads(verdict['content'][0]['text'])['valid'])
            path.write_text(json.dumps(document('external.md', '# External\nThird sentence.')))
            return {}

        with patch('graycut.broll_run.screencast_status', return_value={'readiness': 'not_prepared'}), \
                patch('graycut.broll_run.run_provider', side_effect=provider):
            with self.assertRaisesRegex(ValueError, 'Section script changed'):
                self.server._run_broll({'section_ids': [result['sections'][0]['id']],
                                       'provider': 'fake', 'model': 'fake'})
        self.assertEqual(asdict(self.server._session.history), history)
        self.assertEqual(self.server.m_timeline_get({}), before)
        self.assertEqual(self.server.m_broll_sections({})['section_script_name'], 'external.md')

    def test_stale_replacement_leaves_external_document_intact(self):
        from graycut.section_script import document
        self.open()
        self.server._align()
        self.replacement('# Hook\nFirst sentence.')
        path = self.root / 'project' / 'section-script.json'
        external = document('external.md', '# External\nThird sentence.')
        original = self.server._section_result

        def changed(sections, data):
            result = original(sections, data)
            path.write_text(json.dumps(external))
            return result

        with patch.object(self.server, '_section_result', side_effect=changed):
            with self.assertRaises(RpcError):
                self.replacement('# New\nSecond sentence.')
        self.assertEqual(json.loads(path.read_text()), external)

    def test_failed_atomic_write_preserves_old_mapping_and_cut(self):
        self.open()
        self.server._align()
        result = self.replacement('# Hook\nFirst sentence.')
        path = self.root / 'project' / 'section-script.json'
        old = path.read_bytes()
        with patch('graycut.server.atomic_write', side_effect=OSError('Disk unavailable')):
            with self.assertRaises(RpcError):
                self.replacement('# New\nThird sentence.')
        self.assertEqual(path.read_bytes(), old)
        self.assertEqual(self.server._edit_result(), result)

    def test_realign_does_not_insert_previously_unplaced_seeded_intro(self):
        self.script.write_text('First sentence. Second sentence. Third sentence.')
        intro = self.root / 'intro.mp4'
        intro.write_bytes(b'intro')
        seed = [{'path': str(intro), 'role': 'intro'}]
        self.open(seed)
        self.server._align()
        result = self.replacement('# Hook\nFirst sentence.\n# Demo\nThird sentence.')
        self.open(seed)
        self.server._align()
        self.assertEqual(self.server.m_timeline_get({}), result['timeline'])
        self.assertEqual(self.server._session.history.ops, [])

    def test_replan_still_refuses_a_replacement_of_the_project_script(self):
        self.open()
        self.server._align()
        self.add()
        sections = self.replacement('# New hook\nFirst sentence.\n# Finish\nThird sentence.')['sections']
        with self.assertRaisesRegex(RpcError, 'The section script replacement.md replaced the original script'):
            self.server._run_broll({'section_ids': [sections[0]['id']], 'provider': 'fake', 'model': 'fake',
                                    'replan_graphics': True})


class AddedScriptTests(unittest.TestCase):
    setUp, asset, add, place = (fixtures.BrollServerTests.setUp, fixtures.BrollServerTests.asset,
                                fixtures.BrollServerTests.add, fixtures.BrollServerTests.place)
    build, replacement = ScriptMappingTests.build, ScriptMappingTests.replacement
    BRIEF_FILES = {'section-script.json', 'motion-graphics-brief.md', 'motion-graphics-brief.json', 'record-this.md'}

    def open(self):
        self.server.m_project_open({'project': str(self.root / 'project'), 'inputs': [str(self.take)]})
        self.server._align()

    def snapshot(self):
        result = self.server._edit_result()
        project = self.root / 'project'
        files = {str(path.relative_to(project)): hashlib.sha256(path.read_bytes()).hexdigest()
                 for path in sorted(project.rglob('*')) if path.is_file()
                 and path.name not in self.BRIEF_FILES and path.relative_to(project).parts[0] not in {'cache', REFS_DIR}}
        return {**{key: result[key] for key in ('timeline', 'words', 'cues', 'log', 'summary', 'can_undo', 'can_redo')},
                'history': asdict(self.server._session.history), 'files': files,
                'segments': [asdict(segment) for segment in self.server._last.segments],
                'overlays': [asdict(clip) for clip in self.server._last.overlays]}

    def test_adding_a_script_keeps_the_cut_byte_for_byte(self):
        self.open()
        self.add()
        self.place()
        self.server.m_edits_apply({'kind': 'adjust', 'seg_id': '0', 'edge': 'in', 'delta_ms': 200})
        before = self.snapshot()
        self.replacement('# Opening\nFirst sentence. Second sentence.\n# Close\nThird sentence.')
        self.server.m_motion_graphics_brief({})
        self.assertEqual(self.snapshot(), before)
        self.assertIsNone(self.server._session.script)
        self.assertTrue((self.root / 'project' / 'section-script.json').exists())
        self.open()
        reopened = self.server._edit_result()
        self.assertEqual((reopened['timeline'], reopened['section_script_name']), (before['timeline'], 'replacement.md'))

    def test_adding_a_script_refreshes_the_graphics_list(self):
        self.open()
        self.add()
        with patch.object(self.server._graphics_state, 'request') as request:
            self.replacement('# Opening\nFirst sentence. Second sentence.')
        request.assert_called_once_with()

    def test_an_added_script_unlocks_planning_and_the_brief(self):
        self.open()
        self.add()
        needs = lambda: {key: self.server.m_broll_sections({})['capabilities'][key]
                         for key in ('plan_coverage', 'motion_graphics_brief')}
        self.assertEqual(needs(), {'plan_coverage': 'Add a script first', 'motion_graphics_brief': 'Add a script first'})
        self.replacement('# Opening\nFirst sentence.\n# Close\nThird sentence.')
        self.assertEqual(needs(), {'plan_coverage': None, 'motion_graphics_brief': None})

    def test_planning_the_graphics_again_plans_the_added_script(self):
        self.open()
        self.add()
        sections = self.replacement('# Opening\nFirst sentence.\n# Close\nThird sentence.')['sections']
        calls = []

        def plan_project(*args, **kwargs):
            calls.append(kwargs)
            raise ValueError('planned the added script')
        with patch('graycut.broll_run.plan_project', side_effect=plan_project):
            with self.assertRaisesRegex(RpcError, 'planned the added script'):
                self.server._run_broll({'section_ids': [sections[0]['id']], 'provider': 'fake', 'model': 'fake',
                                        'replan_graphics': True})
        stored = json.loads((self.root / 'project' / 'section-script.json').read_text())
        self.assertEqual((calls[0]['added'], calls[0]['section_ids']), (stored, [sections[0]['id']]))
        self.assertTrue(sections[0]['id'].startswith(f"replacement:{stored['digest']}:"))

    def test_replacing_an_added_script_after_a_plan_asks_for_every_section(self):
        self.open()
        self.add()
        self.replacement('# Opening\nFirst sentence.\n# Close\nThird sentence.')
        text = json.loads((self.root / 'project' / 'section-script.json').read_text())['text']
        self.server._sequence_path(COVERAGE).write_text(json.dumps(
            {'script_sha256': hashlib.sha256(text.encode('utf-8')).hexdigest(), 'passages': []}))
        self.assertFalse(self.server.m_broll_new_files({})['plan_script_changed'])
        self.replacement('# Opening\nFirst sentence.\n# Close\nNever said here.')
        self.assertTrue(self.server.m_broll_new_files({})['plan_script_changed'])

    def test_keep_and_add_sends_an_added_script_to_start_over(self):
        self.open()
        self.add()
        self.replacement('# Opening\nFirst sentence.')
        self.assertEqual(self.server.m_broll_new_files({})['refusal'],
                         "Keep and add needs the project's own script. Use Start over to plan with replacement.md.")


if __name__ == '__main__':
    unittest.main()
