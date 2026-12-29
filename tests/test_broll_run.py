import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from dataclasses import asdict, replace
from itertools import product
from pathlib import Path
from unittest.mock import patch

from broll_fixtures import WORD, text_page
from graycut.broll_media import MediaEntry
from graycut.broll_sections import ScriptSection, SectionSlot
from graycut.broll_timeline import OverlayClip
from graycut.cancel import CancelToken, Cancelled
from graycut.edits import EditContext, EditHistory, load_history, replay_edits, save_history
from graycut.models import Asset, EditSegment


class BrollRunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = self.temp.name
        source = Path(self.project) / 'screen.mp4'
        source.write_bytes(b'generated fixture')
        self.asset = Asset('screen', str(source), source.name, 40, '30/1', '30/1',
                           30, 32, 32, 16000, 1, 'a'*64, is_external=True)
        self.media = {'screen': MediaEntry('screen', 'screencast', self.asset)}
        self.sections = [ScriptSection('A', 'Demo', 0, [0]), ScriptSection('B', 'Next', 1, [1])]
        self.slots = [SectionSlot('A', 0, 120, 'Open settings and save.'),
                      SectionSlot('A', 150, 210, 'Return to settings.')]
        self.status = {'readiness': 'ready', 'cache_key': 'ready', 'words': [
            {'idx': 0, 'asset_id': 'screen', 'start': 20, 'end': 21, 'text': 'settings', 'confidence': 1}],
            'regions': [[20, 21]], 'engine': 'local', 'model': 'fake'}
        self.status_patch = patch('graycut.broll_run.screencast_status', side_effect=lambda *a: dict(self.status))
        self.status_patch.start()
        self.addCleanup(self.status_patch.stop)
        self.frame_patch = patch('graycut.broll_run.inspect_frames', side_effect=self.frames)
        self.frame_patch.start()
        self.addCleanup(self.frame_patch.stop)
        self.still_patch = patch('graycut.broll_run.region_change', return_value=None)
        self.still = self.still_patch.start()
        self.addCleanup(self.still_patch.stop)

    def frames(self, asset, start, end, directory, cancel, fps=1, crop=None, boxes=None, cache=None):
        times = [start + i / fps for i in range(min(12, max(1, int((end-start)*fps))))]
        next_start = start + len(times)/fps
        return {'content': [{'type': 'image', 'data': [t, crop, boxes]} for t in times] if boxes is not None else [],
                'inspected': [{'asset_id': asset.id, 'time': t, 'image_id': f'{asset.id}@{t}'} for t in times],
                'next_start': next_start if next_start < end else None}

    def run_object(self, overlays=(), history=None, sections=None, slots=None, redo=None, **options):
        from graycut.broll_run import BrollRun
        return BrollRun(self.project, sections or self.sections[:1], slots or self.slots,
                        self.media, list(overlays), history or load_history(self.project), '', CancelToken(), lambda e: None,
                        redo=redo, sequence=(32, 32), script='# Demo\nOpen settings and save.', **options)

    def three(self, overlays=(), frames=30):
        # A middle section filled end to end between two others is refused.
        self.enterContext(patch('graycut.broll_run.limits_stretches', return_value=False))
        return self.run_object(overlays, sections=[ScriptSection(s, s, i, [i]) for i, s in enumerate('ABC')],
                               slots=[SectionSlot(s, frames*i, frames*i+frames, s) for i, s in enumerate('ABC')])

    @staticmethod
    def section_of(prompt):
        return json.loads(prompt.split('Context:\n')[1])['section']['id']

    @staticmethod
    def emphasis(prompt, call):
        from graycut.broll_run import EMPHASIS_INSTRUCTIONS
        if not prompt.startswith(EMPHASIS_INSTRUCTIONS):
            return False
        call('emphasis_draft', {'effects': []})
        return True

    @staticmethod
    def trail(run):
        return [json.loads(line) for line in (run.directory / 'events.jsonl').read_text().splitlines()]

    @staticmethod
    def fill(call, sid):
        index = 'ABC'.index(sid)
        call('screencast_frames', {'asset_id': 'screen', 'start': 10*index, 'end': 10*index+1})
        return json.loads(call('section_draft', {'matches': [{'asset_id': 'screen', 'source_in_s': 10*index,
            'source_out_s': 10*index+1, 'start_frame': 30*index, 'end_frame': 30*index+30, 'reason': 'Matches'}],
            'unmatched': [], 'excluded': []})['content'][0]['text'])

    def fill_every_section(self, name, prompt, tools, call, **kwargs):
        if not self.emphasis(prompt, call):
            self.assertTrue(self.fill(call, self.section_of(prompt))['valid'])
        return {}

    def test_completed_section_is_previewable_while_another_worker_is_running(self):
        run = self.three()
        ready = threading.Event()
        events = []
        def progress(event):
            events.append(event)
            if event.get('section_id') == 'A' and event.get('phase') == 'validated':
                self.assertEqual(load_history(self.project).revision, 0)
                self.assertEqual([clip['owner_section_id'] for clip in event['clips']], ['A'])
                ready.set()
        run.progress = progress
        def provider(name, prompt, tools, call, **kwargs):
            sid = self.section_of(prompt)
            if sid == 'B':
                self.assertTrue(ready.wait(5), 'A was not previewed while B was running')
            return self.fill_every_section(name, prompt, tools, call, **kwargs)
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            run.execute('fake', model='fake')
        self.assertEqual(load_history(self.project).revision, 1)
        self.assertEqual({e['section_id'] for e in events if 'clips' in e}, {'A', 'B', 'C'})

    def draft(self, run, matches=None):
        session = run.sessions['A']
        run.call_tool(session, 'screencast_frames', {'asset_id': 'screen', 'start': 20, 'end': 24})
        return run.call_tool(session, 'section_draft', {'matches': matches or [
            {'asset_id': 'screen', 'source_in_s': 20, 'source_out_s': 24,
             'start_frame': 0, 'end_frame': 120, 'reason': 'Shows settings'}],
            'unmatched': [{'start_frame': 150, 'end_frame': 180, 'reason': 'No corresponding action'}],
            'excluded': [{'start_frame': 180, 'end_frame': 210, 'reason': 'Saved notes exclusion'}]})

    def execute(self, run, action=None):
        def provider(*args, **kwargs):
            if action:
                action(run)
            else:
                self.assertTrue(self.draft(run)['valid'])
            return {'summary': 'Filled matching action'}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            return run.execute('fake', model='fake')

    def state(self, history=None):
        ctx = EditContext({}, {}, {'screen': self.asset, **getattr(self, 'extra_assets', {})}, initial_media=self.media)
        return replay_edits(getattr(self, 'base', []), (history or load_history(self.project)).active, ctx)

    def redo(self, section=None, feedback='  Wrong screen. Use screen.mp4 at 00:20 instead.\nKeep the save action.  '):
        section = section or self.sections[0]
        slots = [asdict(slot) for slot in self.slots if slot.section_id == section.id]
        return {'section': {'id': section.id, 'title': section.title, 'heading_index': section.heading_index,
                            'span_ids': section.span_ids, 'slots': slots,
                            'spoken_ranges': [{k: slot[k] for k in ('start_frame', 'end_frame')} for slot in slots]},
                'revision': load_history(self.project).revision, 'feedback': feedback}

    def test_match_can_turn_off_the_talking_head(self):
        match = {'asset_id': 'screen', 'source_in_s': 20, 'source_out_s': 24,
                 'start_frame': 0, 'end_frame': 120, 'reason': 'Shows settings'}
        report = self.draft(self.run_object(), [{**match, 'talking_head': 'no'}])
        self.assertIn('talking_head must be true or false', report['errors'][0]['error'])
        for extra in ({}, {'talking_head_off_reason': '  '}, {'talking_head_off_reason': 7}):
            report = self.draft(self.run_object(), [{**match, 'talking_head': False, **extra}])
            self.assertFalse(report['valid'])
            self.assertIn('talking_head_off_reason', report['errors'][0]['error'])
        self.execute(self.run_object(), lambda run: self.assertTrue(self.draft(run, [
            {**match, 'talking_head': False, 'talking_head_off_reason': 'The read-out code fills that corner'}])['valid']))
        self.assertEqual([clip.talking_head for clip in self.state().overlays], [False])

    def test_prompt_keeps_the_talking_head_unless_the_corner_is_critical(self):
        run, prompts = self.run_object(), []
        def provider(name, prompt, tools, call, **kwargs):
            prompts.append(prompt)
            self.assertTrue(self.draft(run)['valid'])
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            run.execute('fake', model='fake')
        for rule in ('Keep talking_head true by default', 'must see to follow the narration',
                     'talking_head_off_reason', 'When in doubt, keep it', "creator's own face inside the recording",
                     'speaks straight to the viewer'):
            self.assertIn(rule, prompts[0])

    def test_prompt_omits_the_inset_corner_when_the_talking_head_is_off(self):
        from graycut.broll_run import INSET_INSTRUCTIONS, save_settings
        save_settings(self.project, {'notes': '', 'selected_section_ids': [], 'include_talking_head': False})
        run, prompts = self.run_object(), []
        def provider(name, prompt, tools, call, **kwargs):
            prompts.append(prompt)
            self.assertTrue(self.draft(run)['valid'])
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            run.execute('fake', model='fake')
        self.assertNotIn(INSET_INSTRUCTIONS, prompts[0])
        self.assertTrue(self.draft(self.run_object(), [{'asset_id': 'screen', 'source_in_s': 20, 'source_out_s': 24,
            'start_frame': 0, 'end_frame': 120, 'reason': 'Shows settings', 'talking_head': False}])['valid'])

    def test_redo_captures_exact_feedback_current_fragments_and_source_labels_without_leaking(self):
        self.execute(self.run_object())
        before = [replace(c, effects=[{'id': 'h1', 'kind': 'highlight', 'in_s': c.source_in_s,
                                       'out_s': c.source_out_s, 'rect': [0, 0, .5, .5], 'enabled': True}])
                  for c in self.state().overlays]
        correction = self.redo()
        run = self.run_object(before, redo=correction)
        correction['feedback'] = 'Changed after queue'
        contexts = []
        def provider(name, prompt, tools, call, **kwargs):
            context = json.loads(prompt.split('Context:\n')[1])
            contexts.append(context)
            self.assertEqual(context['feedback'], self.redo()['feedback'])
            self.assertEqual(context['notes'], '')
            self.assertEqual(context['current_generated_choices'],
                             [{k: v for k, v in asdict(c).items() if k != 'effects'} for c in before])
            self.assertEqual(context['source_labels'], [{'filename': 'screen.mp4', 'asset_id': 'screen', 'duration_s': 40}])
            self.assertTrue(self.draft(run)['valid'])
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            run.execute('fake', model='fake')
        for filename in ('capture.json', 'evidence.json'):
            self.assertEqual(json.loads((run.directory / filename).read_text())['redo']['feedback'], self.redo()['feedback'])
        contexts.clear()
        next_run = self.three(self.state().overlays)
        def unrelated(name, prompt, tools, call, **kwargs):
            context = json.loads(prompt.split('Context:\n')[1])
            contexts.append(context)
            self.assertNotIn('feedback', context)
            self.assertNotIn(self.redo()['feedback'], prompt)
            call('section_draft', {'matches': [], 'unmatched': [
                {'start_frame': a, 'end_frame': b, 'reason': 'No match'} for a, b in context['eligible']], 'excluded': []})
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=unrelated):
            next_run.execute('fake', model='fake')
        self.assertEqual({c['section']['id'] for c in contexts}, set('ABC'))

    def test_redo_failed_cancelled_and_stale_runs_keep_whole_previous_result_and_capture(self):
        self.execute(self.run_object())
        before = self.state().overlays
        original = load_history(self.project)
        for mode in ('failure', 'cancel', 'settings', 'history'):
            run = self.run_object(before, redo=self.redo())
            def fail(r):
                if mode == 'failure':
                    raise RuntimeError('Provider failed')
                self.draft(r)
                if mode == 'cancel':
                    r.cancel.cancel()
                if mode == 'settings':
                    from graycut.broll_run import save_settings
                    save_settings(self.project, {'notes': 'Changed', 'selected_section_ids': ['A']})
                if mode == 'history':
                    save_history(self.project, replace(original, revision=original.revision+1), original.revision)
            with self.assertRaises((RuntimeError, Cancelled, ValueError)):
                self.execute(run, fail)
            self.assertEqual(self.state().overlays, before)
            self.assertEqual(load_history(self.project).ops, original.ops)
            self.assertEqual(json.loads((run.directory / 'capture.json').read_text())['redo']['feedback'], self.redo()['feedback'])
            Path(self.project, 'broll.json').unlink(missing_ok=True)
            original = load_history(self.project)

    def test_server_redo_validates_target_and_revision_before_provider_and_captures_feedback(self):
        from test_broll_server import BrollServerTests
        from graycut.server import RpcError
        fixture = BrollServerTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.open()
        fixture.server._align()
        server = fixture.server
        target = server.m_broll_sections({})['sections'][0]
        redo = {'section': target, 'revision': server._session.history.revision, 'feedback': '  Exact correction\n00:20  '}
        params = {'section_ids': [target['id']], 'provider': 'fake', 'model': 'fake', 'redo': redo}
        before = load_history(server._session.project)
        invalid = [[], {}, {**redo, 'feedback': 4}, {**redo, 'feedback': 'a'*20001},
                   {**redo, 'revision': True}, {**redo, 'revision': redo['revision']+1},
                   {**redo, 'section': {**target, 'title': 'Old title'}},
                   {**redo, 'section': {**target, 'id': 'stale'}}]
        with patch('graycut.broll_run.run_provider', side_effect=AssertionError('Invalid redo called provider')):
            for value in invalid:
                with self.subTest(value=str(value)[:100]), self.assertRaises(RpcError):
                    server._run_broll({**params, 'redo': value})
        self.assertEqual(load_history(server._session.project), before)
        def provider(name, prompt, tools, call, **kwargs):
            context = json.loads(prompt.split('Context:\n')[1])
            self.assertEqual(context['feedback'], redo['feedback'])
            self.assertEqual(context['section']['id'], target['id'])
            call('section_draft', {'matches': [], 'unmatched': [
                {'start_frame': a, 'end_frame': b, 'reason': 'No match'} for a, b in context['eligible']], 'excluded': []})
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            result = server._run_broll(params)
        capture = Path(server._session.project, 'broll', 'runs', result['broll']['run_id'], 'capture.json')
        self.assertEqual(json.loads(capture.read_text())['redo'], redo)

    def test_reference_tools_inform_matching_and_capture_fixed_selection(self):
        from graycut.context import add_attachment, remove_attachment
        reference = Path(self.project) / 'research.markdown'
        reference.write_text('The save panel appears at 26 seconds.')
        selected = add_attachment(self.project, reference)
        unselected = Path(self.project) / 'private.txt'
        unselected.write_text('Unselected research')
        other = add_attachment(self.project, unselected)
        remove_attachment(self.project, other['id'])
        run = self.run_object(redo=self.redo())
        reference.rename(reference.with_suffix('.moved'))
        remove_attachment(self.project, selected['id'])
        add_attachment(self.project, unselected)
        def provider(name, prompt, tools, call, **kwargs):
            names = {tool['name'] for tool in tools}
            self.assertTrue({'context_files', 'context_read', 'context_search'} <= names)
            submitted = json.loads(prompt.split('Context:\n')[1])
            self.assertEqual(submitted['feedback'], self.redo()['feedback'])
            captured = submitted['reference_files']
            self.assertEqual([item['id'] for item in captured], [selected['id']])
            listed = json.loads(call('context_files', {})['content'][0]['text'])
            self.assertEqual(listed['files'], captured)
            with self.assertRaisesRegex(ValueError, 'outside'):
                call('context_read', {'id': other['id']})
            found = json.loads(call('context_search', {'query': 'save panel'})['content'][0]['text'])
            identity = found['matches'][0]['id']
            page = call('context_read', {'id': identity})['content'][1]['text']
            at = int(page.split('at ')[1].split()[0])
            call('screencast_frames', {'asset_id': 'screen', 'start': at, 'end': at + 4})
            verdict = call('section_draft', {'matches': [{'asset_id': 'screen', 'source_in_s': at,
                'source_out_s': at + 4, 'start_frame': 0, 'end_frame': 120, 'reason': page}],
                'unmatched': [{'start_frame': 150, 'end_frame': 210, 'reason': 'No action'}], 'excluded': []})
            self.assertTrue(json.loads(verdict['content'][0]['text'])['valid'])
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            run.execute('fake', model='fake')
        capture = json.loads((run.directory / 'capture.json').read_text())
        evidence = json.loads((run.directory / 'evidence.json').read_text())
        self.assertEqual(capture['context'], [selected])
        self.assertEqual(capture['redo']['feedback'], self.redo()['feedback'])
        self.assertEqual(len(evidence['context']), 2)
        self.assertEqual(load_history(self.project).active[-1]['clips'][0]['source_in_s'], 26)

    def test_changed_reference_copy_fails_before_provider_and_before_commit(self):
        from graycut.context import add_attachment
        reference = Path(self.project) / 'research.txt'
        reference.write_text('Save panel')
        item = add_attachment(self.project, reference)
        copied = Path(self.project) / 'context' / f"{item['id']}.txt"
        run = self.run_object()
        copied.write_text('Tampered')
        with patch('graycut.broll_run.run_provider') as provider, self.assertRaisesRegex(ValueError, 'changed'):
            run.execute('fake', model='fake')
        provider.assert_not_called()
        add_attachment(self.project, reference)
        def tamper(run):
            self.draft(run)
            copied.write_text('Tampered')
        with self.assertRaisesRegex(ValueError, 'changed'):
            self.execute(self.run_object(), tamper)
        self.assertFalse(load_history(self.project).ops)

    def test_source_configuration_captures_dictionary_for_readiness_and_commit(self):
        vocabulary = ['Claude Code']
        run = self.run_object()
        run.configure_sources('local', 'fake', vocabulary)
        vocabulary.append('Late')
        with patch('graycut.broll_run.screencast_status', return_value=dict(self.status)) as status:
            self.assertIn('screen', run._sources())
            run._guard()
        self.assertEqual([call.args[-1] for call in status.call_args_list], [('Claude Code',), ('Claude Code',)])
        with self.assertRaisesRegex(ValueError, 'already captured'):
            run.configure_sources('local', 'fake', ['Changed'])

    def test_changed_dictionary_refuses_server_commit_without_losing_the_edit(self):
        from test_broll_server import BrollServerTests
        fixture = BrollServerTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.open()
        fixture.server._align()
        server = fixture.server
        section = server._last.ctx.sections[0]
        before = load_history(server._session.project)
        server._session.vocabulary = ['Claude']
        def provider(name, prompt, tools, call, **kwargs):
            context = json.loads(prompt.split('Context:\n')[1])
            call('section_draft', {'matches': [], 'unmatched': [
                {'start_frame': a, 'end_frame': b, 'reason': 'No match'} for a, b in context['eligible']], 'excluded': []})
            server._session.vocabulary.append('Changed')
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider), self.assertRaisesRegex(ValueError, 'source settings'):
            server._run_broll({'section_ids': [section.id], 'provider': 'fake', 'model': 'fake'})
        self.assertEqual(load_history(server._session.project), before)

    def test_completed_elapsed_is_persisted_with_the_run(self):
        clock = [100.0]
        def matched(run):
            self.assertTrue(self.draft(run)['valid'])
            clock[0] = 172.0
        with patch('graycut.broll_run.time.monotonic', side_effect=lambda: clock[0]):
            run = self.run_object()
            events = []
            run.progress = events.append
            result = self.execute(run, matched)
        self.assertEqual(next(e for e in events if e['phase'] == 'validated').get('clip_count'), 1)
        self.assertTrue(events)
        self.assertTrue(all(e.get('total_sections') == 1 for e in events))
        self.assertEqual(result.get('elapsed_s'), 72.0)
        self.assertEqual(load_history(self.project).active[-1].get('elapsed_s'), 72.0)

    def test_partial_match_crosses_v1_and_protected_boundaries(self):
        protected = [OverlayClip('manual', 'screen', 0, 1, 30, 30, 1),
                     OverlayClip('B', 'screen', 1, 2, 90, 30, 1, 'B', 'old')]
        history = EditHistory()
        for clip in protected:
            previous = history
            history = history.append({'kind': 'overlay_place', 'clip': asdict(clip)})
            save_history(self.project, history, previous.revision)
        self.base = [EditSegment('screen', 0, 0, 2, 0, 0, 1, seg_id='v1-a'),
                     EditSegment('screen', 1, 2, 4, 0, 0, 1, seg_id='v1-b')]
        slots = [SectionSlot('A', 0, 60, 'Open settings'), SectionSlot('A', 60, 120, 'Save'), self.slots[1]]
        self.execute(self.run_object(protected, slots=slots))
        state = self.state()
        self.assertEqual([c for c in state.overlays if c.owner_section_id != 'A'], protected)
        for frame in range(210):
            covering = [c for c in state.overlays if c.start_frame <= frame < c.end_frame]
            self.assertEqual(len(covering), int(frame < 120))
        self.assertEqual(state.segments, self.base)

    def test_screencast_frames_keep_full_size_for_small_text(self):
        self.frame_patch.stop()
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=s=1920x1080:r=10', '-t', '1',
                        '-c:v', 'libx264', '-f', 'mp4', self.asset.path], check=True)
        run = self.run_object()
        a = run.sessions['A']
        run.call_tool(a, 'screencast_frames', {'asset_id': 'screen', 'start': 0, 'end': 0.5})
        image = run.directory / 'frames' / f"{a.inspected[0]['image_id']}.jpg"
        width = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'stream=width', '-of', 'csv=p=0', str(image)],
                               capture_output=True, text=True, check=True).stdout
        self.assertEqual(int(width), 1280)

    def test_later_runs_reuse_frames_and_keep_them_in_their_own_folder(self):
        self.frame_patch.stop()
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=s=64x64:r=10', '-t', '1',
                        '-c:v', 'libx264', '-f', 'mp4', self.asset.path], check=True)
        self.asset.mtime, self.asset.size = os.stat(self.asset.path).st_mtime, os.stat(self.asset.path).st_size
        args = {'asset_id': 'screen', 'start': 0, 'end': 0.5, 'fps': 4}
        first, second = self.run_object(), self.run_object()
        original = first.call_tool(first.sessions['A'], 'screencast_frames', args)
        launches, popen = [], subprocess.Popen
        with patch('subprocess.Popen', lambda cmd, **kw: launches.append(cmd) or popen(cmd, **kw)):
            reused = second.call_tool(second.sessions['A'], 'screencast_frames', args)
        self.assertEqual(launches, [])
        self.assertEqual(reused['content'], original['content'])
        images = [f['image_id'] for f in second.sessions['A'].inspected]
        self.assertEqual(len(images), 2)
        cached = Path(self.project) / 'cache' / 'frames'
        self.assertTrue(all(os.path.samefile(run.directory / 'frames' / f'{i}.jpg', cached / f'{i}.jpg')
                            for run in (first, second) for i in images))

    def test_frame_pagination_reaches_late_candidate(self):
        run = self.run_object()
        a = run.sessions['A']
        result = run.call_tool(a, 'screencast_frames', {'asset_id': 'screen', 'start': 0, 'end': 30})
        self.assertEqual(result['next_start'], 12)
        result = run.call_tool(a, 'screencast_frames', {'asset_id': 'screen', 'start': result['next_start'], 'end': 30})
        self.assertEqual(result['next_start'], 24)
        result = run.call_tool(a, 'screencast_frames', {'asset_id': 'screen', 'start': 24, 'end': 30})
        self.assertIsNone(result['next_start'])
        self.assertTrue(self.draft(run, [{'asset_id': 'screen', 'source_in_s': 26, 'source_out_s': 30,
            'start_frame': 0, 'end_frame': 120, 'reason': 'Late matching action'}])['valid'])

    def test_frames_tool_states_its_image_limit_sampling_range_and_crop_format(self):
        from graycut.broll_run import emphasis_tools, matching_tools
        frames = next(tool for tool in matching_tools() if tool['name'] == 'screencast_frames')
        properties = frames['inputSchema']['properties']
        self.assertIn('at most 12 source images per call', frames['description'])
        self.assertIn('0.05 to 10', properties['fps']['description'])
        self.assertIn('[x, y, width, height] as fractions of the frame', properties['crop']['description'])
        self.assertIn(frames, emphasis_tools())

    def test_session_must_submit_a_valid_draft_before_more_than_400_images(self):
        run, wide = self.run_object(), {'asset_id': 'screen', 'start': 0, 'end': 40, 'fps': 10}
        draft = {'matches': [{'asset_id': 'screen', 'source_in_s': 20, 'source_out_s': 24,
                              'start_frame': 0, 'end_frame': 120, 'reason': 'Shows settings'}],
                 'unmatched': [{'start_frame': 150, 'end_frame': 180, 'reason': 'No corresponding action'}],
                 'excluded': [{'start_frame': 180, 'end_frame': 210, 'reason': 'Saved notes exclusion'}]}
        def provider(name, prompt, tools, call, **kwargs):
            if self.emphasis(prompt, call):
                return {}
            self.assertIn('submit a small valid draft early', prompt)
            self.assertIn('after 400 images without one, screencast_frames refuses', prompt)
            call('screencast_frames', {'asset_id': 'screen', 'start': 20, 'end': 24})
            for _ in range(33):
                call('screencast_frames', wide)
            with self.assertRaisesRegex(ValueError, '^400 images inspected without a valid draft. Submit a valid section_draft'):
                call('screencast_frames', wide)
            self.assertTrue(json.loads(call('section_draft', draft)['content'][0]['text'])['valid'])
            call('screencast_frames', wide)
            self.assertFalse(json.loads(call('section_draft', {**draft, 'excluded': []})['content'][0]['text'])['valid'])
            call('screencast_frames', wide)
            self.assertTrue(json.loads(call('section_draft', draft)['content'][0]['text'])['valid'])
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            result = run.execute('fake', model='fake')
        images = [len(e.get('images', [])) for e in self.trail(run)
                  if e['type'] == 'tool_result' and e['name'] == 'screencast_frames']
        self.assertEqual((sum(images), images[-3:], result['results'][0].get('stopped_early')), (424, [0, 12, 12], None))

    def test_a_section_covered_by_hand_clips_finishes_without_a_session(self):
        manual = OverlayClip('manual', 'screen', 0, 1, 30, 30, 1)
        save_history(self.project, EditHistory().append({'kind': 'overlay_place', 'clip': asdict(manual)}), 0)
        run, sessions = self.three([manual]), []
        def provider(name, prompt, tools, call, **kwargs):
            if not self.emphasis(prompt, call):
                sessions.append(self.section_of(prompt))
                self.assertTrue(self.fill(call, sessions[-1])['valid'])
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            result = run.execute('fake', model='fake')
        self.assertEqual(sorted(sessions), ['A', 'C'])
        self.assertEqual(next(r['clips'] for r in result['results'] if r['section_id'] == 'B'), [])
        self.assertIn(manual, self.state().overlays)

    def test_cancel_and_failure_leave_lane_identical(self):
        manual = OverlayClip('manual', 'screen', 0, 1, 30, 30, 1)
        original = EditHistory().append({'kind': 'overlay_place', 'clip': asdict(manual)})
        save_history(self.project, original, 0)
        for failure in ('cancel', 'provider'):
            run = self.run_object([manual])
            def fail(r):
                if failure == 'provider':
                    raise RuntimeError('Provider failed')
                self.draft(r)
                r.cancel.cancel()
            with self.assertRaises((Cancelled, RuntimeError)):
                self.execute(run, fail)
            self.assertEqual(load_history(self.project), original)
            self.assertEqual(self.state().overlays, [manual])

    def test_stale_revision_and_changed_notes_refuse_commit(self):
        for change in ('revision', 'notes', 'cache'):
            run = self.run_object()
            def stale(r):
                self.draft(r)
                if change == 'revision':
                    current = load_history(self.project)
                    save_history(self.project, replace(current, revision=current.revision+1), current.revision)
                elif change == 'notes':
                    from graycut.broll_run import save_settings
                    save_settings(self.project, {'notes': 'Changed', 'selected_section_ids': ['A']})
                else:
                    self.status['readiness'] = 'pending'
            with self.assertRaises(ValueError):
                self.execute(run, stale)
            self.assertFalse(load_history(self.project).ops)
            Path(self.project, 'broll.json').unlink(missing_ok=True)
            self.status['readiness'] = 'ready'

    def test_entire_run_one_undo(self):
        run = self.run_object(sections=self.sections, slots=[SectionSlot('A', 0, 30, 'Settings'), SectionSlot('B', 30, 60, 'Save')])
        def provider(name, prompt, tools, call, **kwargs):
            self.assertTrue(self.fill(call, self.section_of(prompt))['valid'])
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            run.execute('fake', model='fake')
        self.assertEqual(len(self.state().overlays), 2)
        history = load_history(self.project)
        self.assertEqual(len(history.ops), 1)
        self.assertEqual(history.ops[0]['section_ids'], ['A', 'B'])
        save_history(self.project, history.move(-1), history.revision)
        self.assertEqual(self.state().overlays, [])

    def test_reopen_redo_owner_identity(self):
        self.execute(self.run_object())
        first = self.state().overlays
        history = load_history(self.project)
        for delta in (-1, 1):
            updated = history.move(delta)
            save_history(self.project, updated, history.revision)
            history = load_history(self.project)
        self.assertEqual(self.state().overlays, first)
        self.execute(self.run_object(first), lambda r: self.empty_draft(r))
        self.assertEqual(self.state().overlays, [])
        history = load_history(self.project)
        self.assertEqual(self.state(history.move(-1)).overlays, first)

    def empty_draft(self, run):
        self.assertTrue(run.call_tool(run.sessions['A'], 'section_draft', {'matches': [],
            'unmatched': [{'start_frame': s.start_frame, 'end_frame': s.end_frame, 'reason': 'No match'} for s in self.slots],
            'excluded': []})['valid'])

    def test_owner_survives_manual_fragments_and_redo_removes_all(self):
        self.execute(self.run_object())
        history = load_history(self.project)
        clip = self.state().overlays[0]
        split = history.append({'kind': 'overlay_split', 'clip_id': clip.clip_id, 'at_frame': 60})
        save_history(self.project, split, history.revision)
        history = split
        fragment = self.state().overlays[-1]
        moved = history.append({'kind': 'overlay_move', 'clip_id': fragment.clip_id, 'start_frame': 300})
        save_history(self.project, moved, history.revision)
        history = moved
        fragment = self.state().overlays[-1]
        trimmed_clip = replace(fragment, source_out_s=fragment.source_out_s-0.5, duration_frames=fragment.duration_frames-15)
        trimmed = history.append({'kind': 'overlay_trim', 'clip_id': fragment.clip_id, 'clip': asdict(trimmed_clip)})
        save_history(self.project, trimmed, history.revision)
        manual = OverlayClip('manual-overwrite', 'screen', 0, 0.5, 15, 15, 1)
        overwritten = trimmed.append({'kind': 'overlay_place', 'clip': asdict(manual)})
        save_history(self.project, overwritten, trimmed.revision)
        fragments = self.state().overlays
        self.assertTrue(all(c.owner_section_id == 'A' for c in fragments if c.clip_id != manual.clip_id))
        self.execute(self.run_object(fragments, redo=self.redo()), lambda r: self.empty_draft(r))
        self.assertEqual(self.state().overlays, [manual])
        redone = load_history(self.project)
        self.assertEqual(self.state(redone.move(-1)).overlays, fragments)
        undone = redone.move(-1)
        self.assertEqual(self.state(undone.move(1)).overlays, [manual])

    def test_provider_dispatch_selects_visual_candidate_and_returns_images(self):
        self.status['words'].insert(0, {**self.status['words'][0], 'start': 1, 'end': 2})
        def provider(name, prompt, tools, call, **kwargs):
            transcript = prompt.split('Screencast transcripts:\n')[1].split('\n\nContext:\n')[0]
            self.assertEqual(transcript, '## screen (40.0 s)\n1.0-2.0 settings\n20.0-21.0 settings')
            selected = None
            for line in transcript.splitlines()[1:]:
                start = float(line.split('-')[0])
                images = call('screencast_frames', {'asset_id': 'screen', 'start': start, 'end': start+4})
                self.assertEqual(images['content'][-1]['type'], 'image')
                if images['content'][-1]['data'] == 'settings':
                    selected = start
            self.assertEqual(selected, 20)
            verdict = call('section_draft', {'matches': [{
                'asset_id': 'screen', 'source_in_s': selected, 'source_out_s': selected+4,
                'start_frame': 0, 'end_frame': 120, 'reason': 'Inspected matching action'}],
                'unmatched': [{'start_frame': 150, 'end_frame': 210, 'reason': 'No match'}], 'excluded': []})
            self.assertTrue(json.loads(verdict['content'][0]['text'])['valid'])
            return {'summary': 'Selected settings'}
        original = self.frames
        def image_frames(*args, **kwargs):
            return {**original(*args, **kwargs), 'content': [{'type': 'image', 'mimeType': 'image/jpeg', 'data': 'settings' if args[1] == 20 else 'unrelated'}]}
        with patch('graycut.broll_run.inspect_frames', side_effect=image_frames), patch('graycut.broll_run.run_provider', side_effect=provider):
            self.run_object().execute('fake', model='fake')
        self.assertEqual(self.state().overlays[0].source_in_s, 20)

    def test_backend_only_gate_and_retained_narration_context(self):
        from test_broll_server import BrollServerTests
        from graycut.server import RpcError
        from graycut.words import CorrectedWord
        fixture = BrollServerTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.script.write_text('# Hook\nRemoved action and Retained settings. Second sentence.\n# Demo\nThird sentence.')
        fixture.open()
        fixture.server._align()
        server = fixture.server
        with self.assertRaisesRegex(RpcError, 'validated AI run'):
            server.m_edits_apply({'kind': 'broll_replace'})
        fixture.add('screen.mp4', 'screencast')
        server.m_edits_apply({'kind': 'adjust', 'seg_id': '0', 'edge': 'in', 'delta_ms': 1000})
        server._last.ctx.corrected['1'] = [CorrectedWord(0, '1', 0, 0, 0.8, 'Removed action', 0, 1),
                                          CorrectedWord(1, '1', 0, 1.1, 1.4, 'Retained', 1, 2),
                                          CorrectedWord(2, '1', 0, 1.5, 1.8, 'settings', 2, 3)]
        server._reapply()
        section = server._last.ctx.sections[0]
        def provider(name, prompt, tools, call, **kwargs):
            context = json.loads(prompt.split('Context:\n')[1])
            self.assertEqual(context['slots'][0]['text'], 'Retained settings')
            self.assertNotIn('Removed action', prompt)
            self.assertEqual(context['narration_words'], '3-12 Retained\n15-24 settings')
            self.assertEqual(context['eligible'], [[0, 90]])
            call('screencast_frames', {'asset_id': 'screen', 'start': 0, 'end': 1})
            first = context['slots'][0]
            call('section_draft', {'matches': [{'asset_id': 'screen',
                'source_in_s': 0, 'source_out_s': 1, 'start_frame': first['start_frame'],
                'end_frame': first['end_frame'], 'reason': 'Matches retained settings action'}],
                'unmatched': [{'start_frame': first['end_frame'], 'end_frame': 90, 'reason': 'No match'}], 'excluded': []})
            return {}
        self.status['words'] = [{'asset_id': 'screen', 'start': 0, 'end': 1, 'text': 'Retained settings', 'confidence': 1}]
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            result = server._run_broll({'section_ids': [section.id], 'provider': 'fake', 'model': 'fake'})
        self.assertIn('broll', result)
        self.assertEqual(server._session.history.ops[-1]['kind'], 'broll_replace')
        self.assertEqual(server._last.overlays[0].owner_section_id, section.id)
        self.assertEqual(server._last.overlays[0].duration_frames, 30)

    def test_timeout_refuses_final_commit(self):
        run = self.run_object()
        clock = [0.0]
        def provider(*args, **kwargs):
            self.draft(run)
            clock[0] = 100.0
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider), patch('graycut.broll_run.time.monotonic', side_effect=lambda: clock[0]):
            with self.assertRaises((Cancelled, TimeoutError)):
                run.execute('fake', model='fake', timeout=1)
        self.assertEqual(load_history(self.project), EditHistory())

    def test_malformed_ready_words_stay_out_of_the_prompt(self):
        self.status['words'][0]['end'] = 100
        prompts = []
        def provider(name, prompt, tools, call, **kwargs):
            prompts.append(prompt)
            raise RuntimeError('Stop after the prompt')
        with patch('graycut.broll_run.run_provider', side_effect=provider), self.assertRaises(RuntimeError):
            self.run_object().execute('fake', model='fake')
        self.assertIn('Screencast transcripts:\n\n\nContext:\n', prompts[0])
        self.assertNotIn('settings', prompts[0].split('Context:\n')[0])

    def test_a_switched_off_screencast_is_not_a_source(self):
        from graycut.broll_run import save_settings, transcript_text
        self.media['other-media'] = MediaEntry('other-media', 'screencast',
                                               replace(self.asset, id='other', filename='other.mp4'))
        def ready(project, entry, *rest):
            return {**self.status, 'words': [{**word, 'asset_id': entry.asset.id} for word in self.status['words']]}
        match = {'asset_id': 'other', 'source_in_s': 20, 'source_out_s': 24, 'start_frame': 0, 'end_frame': 120,
                 'reason': 'Shows settings'}
        rest = {'unmatched': [{'start_frame': 150, 'end_frame': 210, 'reason': 'No corresponding action'}], 'excluded': []}
        with patch('graycut.broll_run.screencast_status', side_effect=ready):
            self.assertEqual(set(self.run_object()._sources()), {'screen', 'other'})
            save_settings(self.project, {'notes': '', 'selected_section_ids': [], 'screencasts_off': ['other-media']})
            run = self.run_object()
            session = run.sessions['A']
            self.assertEqual(list(run._sources()), ['screen'])
            self.assertEqual(transcript_text(run._sources(), run.assets).split('\n')[0], '## screen (40.0 s)')
            self.assertNotIn('other', transcript_text(run._sources(), run.assets))
            with self.assertRaisesRegex(ValueError, 'Inspect a ready screencast source'):
                run.call_tool(session, 'screencast_frames', {'asset_id': 'other', 'start': 20, 'end': 24})
            verdict = run.call_tool(session, 'section_draft', {'matches': [match], **rest})
            self.assertEqual((verdict['valid'], verdict['errors'][0]['error']),
                             (False, 'matches 0 0-120: Match source is not ready'))
            run.call_tool(session, 'screencast_frames', {'asset_id': 'screen', 'start': 20, 'end': 24})
            self.assertTrue(run.call_tool(session, 'section_draft', {'matches': [{**match, 'asset_id': 'screen'}], **rest})['valid'])

    def test_transcript_lines_split_at_sentence_ends_pauses_and_25_words(self):
        from graycut.broll_run import transcript_text
        timed = [(' Open', 0.04, 0.4), ('settings."', 0.5, 1.06), ('Then', 1.1, 1.15), ('wait', 1.15, 1.2),
                 ('here', 2.0, 2.25), ('and', 3.0, 3.1), ('there', 3.15, 3.5),
                 *((f'w{i}', 5 + i/5, 5.1 + i/5) for i in range(27))]
        sources = {'screen': {'words': [{'start': s, 'end': e, 'text': t} for t, s, e in timed]},
                   'other': {'words': [{'start': 1, 'end': 2, 'text': 'Done!)'}, {'start': 2.1, 'end': 2.5, 'text': 'Next'}]}}
        assets = {'screen': replace(self.asset, duration_s=1292.34), 'other': self.asset}
        self.assertEqual(transcript_text(sources, assets).split('\n'), [
            '## screen (1292.3 s)', '0.0-1.0 Open settings."', '1.1-1.2 Then wait', '2.0-3.5 here and there',
            '5.0-9.9 ' + ' '.join(f'w{i}' for i in range(25)), '10.0-10.3 w25 w26', '',
            '## other (40.0 s)', '1.0-2.0 Done!)', '2.1-2.5 Next'])

    def test_oversized_transcript_refuses_before_any_provider_call(self):
        events = []
        run = self.run_object()
        run.progress = events.append
        with patch('graycut.broll_run.MAX_TRANSCRIPT_CHARS', 36), \
                patch('graycut.broll_run.run_provider', side_effect=AssertionError('Provider started')):
            with self.assertRaisesRegex(ValueError, r'37 characters, over the 36 limit\. Remove screencasts you do not need'):
                run.execute('fake', model='fake')
        self.assertEqual(events, [])
        self.assertEqual(load_history(self.project), EditHistory())
        with patch('graycut.broll_run.MAX_TRANSCRIPT_CHARS', 37):
            self.execute(self.run_object())
        self.assertEqual(len(load_history(self.project).ops), 1)

    def test_adjacent_matches_have_no_gap_and_pacing_only_warns(self):
        run = self.run_object(slots=[SectionSlot('A', 0, 30, 'Settings')])
        run.call_tool(run.sessions['A'], 'screencast_frames', {'asset_id': 'screen', 'start': 0, 'end': 10})
        run.call_tool(run.sessions['A'], 'section_draft', {'matches': [
            {'asset_id': 'screen', 'source_in_s': 0, 'source_out_s': 0.5, 'start_frame': 0, 'end_frame': 15, 'reason': 'First action'},
            {'asset_id': 'screen', 'source_in_s': 0.5, 'source_out_s': 1, 'start_frame': 15, 'end_frame': 30, 'reason': 'Second action'}],
            'unmatched': [], 'excluded': []})
        result = run.validate()
        self.assertTrue(result['valid'])
        self.assertEqual([c['speed'] for c in result['results'][0]['clips']], [1, 1])
        run = self.run_object(slots=[SectionSlot('A', 0, 160, 'Settings')])
        run.call_tool(run.sessions['A'], 'screencast_frames', {'asset_id': 'screen', 'start': 0, 'end': 10})
        verdict = run.call_tool(run.sessions['A'], 'section_draft', {'matches': [
            {'asset_id': 'screen', 'source_in_s': 0, 'source_out_s': 1, 'start_frame': 0, 'end_frame': 10, 'reason': 'Flash', 'waiting': True},
            {'asset_id': 'screen', 'source_in_s': 1, 'source_out_s': 1.5, 'start_frame': 10, 'end_frame': 30, 'reason': 'Sliver'},
            {'asset_id': 'screen', 'source_in_s': 2, 'source_out_s': 3, 'start_frame': 30, 'end_frame': 160, 'reason': 'Crawl'}],
            'unmatched': [], 'excluded': []})
        self.assertTrue(verdict['valid'])
        self.assertEqual(verdict['warnings'], [
            {'start_frame': 0, 'warning': 'output piece 10 frames is under 15 frames'},
            {'start_frame': 10, 'warning': 'source span 0.50 s is under 1 s'},
            {'start_frame': 30, 'warning': 'speed 0.23x is below 0.25x'}])

    def test_drafted_speed_is_capped_and_the_error_carries_the_fix(self):
        run = self.run_object(slots=[SectionSlot('A', 0, 240, 'Settings')])
        session = run.sessions['A']
        for start in (0, 12, 24):
            run.call_tool(session, 'screencast_frames', {'asset_id': 'screen', 'start': start, 'end': start + 12})
        def draft(*outs, starts=(2.01, 20), **extra):
            return run.call_tool(session, 'section_draft', {'matches': [
                {'asset_id': 'screen', 'source_in_s': start, 'source_out_s': out, 'start_frame': lo, 'end_frame': lo + 120,
                 'reason': 'Matches', **extra} for start, lo, out in zip(starts, (0, 120), outs)],
                'unmatched': [], 'excluded': []})
        verdict = draft(10.01, 28)
        self.assertFalse(verdict['valid'])
        self.assertIsNone(session.validated)
        self.assertEqual([e['error'] for e in verdict['errors']], [
            'matches 0 0-120: Speed 2.000x is over the 1.25x limit. With source_out_s 10.01, set source_in_s to 5.00 or '
            'later to cut the lead-up, or with source_in_s 2.01, set source_out_s to 7.00 or earlier to cut the end. '
            'Keep the part where the thing the words name is on screen',
            'matches 1 120-240: Speed 2.000x is over the 1.25x limit. With source_out_s 28, set source_in_s to 23.00 or '
            'later to cut the lead-up, or with source_in_s 20, set source_out_s to 25.00 or earlier to cut the end. '
            'Keep the part where the thing the words name is on screen'])
        verdict = draft(7, 25)
        self.assertEqual((verdict['valid'], verdict['clips']), (True, [[0, 1.25], [120, 1.25]]))
        self.assertFalse(draft(7, 25.04)['valid'])
        self.assertEqual(draft(10.01, 28, starts=(5, 23))['clips'], [[0, 1.25], [120, 1.25]])
        self.assertFalse(draft(10.01, 28, starts=(4.96, 23))['valid'])
        self.assertTrue(draft(14, 32, waiting=True)['valid'])
        verdict = draft(14, 32.04, waiting=True)
        self.assertFalse(verdict['valid'])
        self.assertIn('over the 3.0x limit. With source_out_s 32.04, set source_in_s to 20.04 or later to cut the '
                      'lead-up, or with source_in_s 20, set source_out_s to 32.00 or earlier', verdict['errors'][0]['error'])

    def test_a_screencast_stretch_over_30_s_needs_a_break_of_2_s(self):
        from graycut.broll_run import stretch_errors
        self.assertEqual(stretch_errors([(0, 930)]), [
            'Screencast runs 31.0 s without the face over frames 0-930; the limit is 30 s. Leave one whole sentence of '
            'at least 2 s inside it unmatched, or neighbouring short sentences that add up to at least 2 s, so the face '
            'fills the screen. Choose the sentence that is least about the screen: a reaction, an opinion, a joke, a '
            'reason, a summary, or a step to the next thing; never one that names something the viewer must see, unless '
            'every sentence in the stretch does'])
        self.assertEqual(stretch_errors([(0, 900)]), [])
        self.assertEqual(stretch_errors([(660, 1260), (0, 600)]), [])
        self.assertIn('runs 41.0 s without the face over frames 0-1230', stretch_errors([(0, 600), (630, 1230)])[0])

    def test_a_stretch_gets_half_the_limit_where_a_section_filled_alongside_touches_it(self):
        from graycut.broll_run import stretch_errors
        before, after = (0, 400), (880, 1300)
        for neighbour in (before, after):
            self.assertEqual(stretch_errors([(400, 850)], neighbours=[neighbour]), [])
            self.assertIn('runs 16.0 s without the face over frames 400-880; the limit is 15 s here, half the usual',
                          stretch_errors([(400, 880)], neighbours=[neighbour])[0])
        self.assertIn('frames 430-910; the limit is 15 s here', stretch_errors([(430, 910)], neighbours=[before])[0])
        self.assertEqual(stretch_errors([(460, 940)], neighbours=[before]), [])
        self.assertEqual(stretch_errors([(340, 820)], neighbours=[after]), [])

    def test_a_stretch_between_two_sections_filled_alongside_is_refused_whatever_its_length(self):
        from graycut.broll_run import stretch_errors
        sides = [(0, 400), (820, 1300)]
        for clips in ([(400, 820)], [(400, 430), (460, 820)], [(430, 790)]):
            self.assertIn(
                f'over frames {clips[0][0]}-{clips[-1][1]}; sections filled at the same time can add screencast right '
                'before it and right after it, so all three could join into one long stretch. This section needs a face '
                'break of its own, whatever the length of this stretch. Leave one whole sentence of at least 2 s inside '
                'it unmatched', stretch_errors(clips, neighbours=sides)[0])
        self.assertIn('runs 1.0 s without the face over frames 400-430; sections filled at the same time',
                      stretch_errors([(400, 430)], neighbours=[(0, 400), (430, 1300)])[0])
        for clips in ([(400, 600), (660, 820)], [(460, 820)], [(400, 760)]):
            self.assertEqual(stretch_errors(clips, neighbours=sides), [])
        for side in sides:
            self.assertEqual(stretch_errors([(400, 820)], neighbours=[side]), [])

    def test_clips_the_draft_cannot_change_count_in_a_stretch_but_are_never_reported_alone(self):
        from graycut.broll_run import stretch_errors
        self.assertEqual(stretch_errors([], fixed=[(0, 1200)]), [])
        self.assertEqual(stretch_errors([(1260, 1500)], fixed=[(0, 1200)]), [])
        error, = stretch_errors([(1200, 1290)], fixed=[(0, 1200)])
        self.assertIn('runs 43.0 s without the face over frames 0-1290; the limit is 30 s.', error)
        self.assertTrue(error.endswith('unless every sentence in the stretch does. Clips this draft cannot change hold '
                                       'frames 0-1200 of it, so break it among your own matches'), error)
        self.assertNotIn('cannot change', stretch_errors([(0, 930)], fixed=[(990, 1200)])[0])

    def test_a_match_inside_a_stretch_that_fixed_clips_already_span_is_not_refused(self):
        from graycut.broll_run import stretch_errors
        self.assertEqual(stretch_errors([(600, 630)], fixed=[(0, 600), (630, 1230)]), [])
        self.assertEqual(stretch_errors([(600, 630)], fixed=[(400, 600), (630, 820)], neighbours=[(0, 400), (820, 1300)]), [])
        error, = stretch_errors([(600, 690)], fixed=[(0, 600), (690, 1290), (1300, 1320)])
        self.assertIn('runs 44.0 s without the face over frames 0-1320; the limit is 30 s.', error)
        self.assertIn('Clips this draft cannot change hold frames 0-600, 690-1320 of it, so break it', error)

    def test_section_draft_refuses_a_long_stretch_only_in_a_fill_of_the_main_sequence(self):
        from graycut.broll_run import BrollRun
        def verdict(slots, matches, unmatched=(), overlays=(), sections=None, seed=None, **options):
            run = BrollRun(self.project, sections or self.sections[:1], slots, self.media, list(overlays),
                           load_history(self.project), '', CancelToken(), lambda e: None, sequence=(32, 32), **options)
            session = run.sessions['A']
            if seed:
                run.seeds['A'] = seed, []
            for start in (0, 12, 24):
                run.call_tool(session, 'screencast_frames', {'asset_id': 'screen', 'start': start, 'end': start + 12})
            reply = run.call_tool(session, 'section_draft', {'matches': matches, 'unmatched': list(unmatched), 'excluded': [],
                                                             **({'graphics': []} if run.plan else {})})
            self.assertEqual(reply['valid'], session.validated is not None)
            return reply
        def match(lo, hi, source):
            return {'asset_id': 'screen', 'source_in_s': source, 'source_out_s': source + (hi - lo) / 30,
                    'start_frame': lo, 'end_frame': hi, 'reason': 'Shows it'}
        long = [SectionSlot('A', 0, 930, 'One long section.')]
        refused = verdict(long, [match(0, 930, 0)])
        self.assertFalse(refused['valid'])
        self.assertIn('Screencast runs 31.0 s without the face over frames 0-930; the limit is 30 s.',
                      refused['errors'][0]['error'])
        broken = verdict(long, [match(0, 360, 18), match(420, 930, 0)],
                         [{'start_frame': 360, 'end_frame': 420, 'reason': 'A reaction'}])
        self.assertEqual((broken['valid'], broken['warnings']), (True, [{'start_frame': 420, 'warning': (
            'source 0.0 s is 18.0 s earlier in the recording than the previous match at frames 0-360 (source 18.0 s); '
            'keep it only if the screen does not show an earlier state of something the viewer has already seen')}]))
        self.assertTrue(verdict(long, [match(0, 930, 0)], plan=True)['valid'])
        self.assertTrue(verdict(long, [match(0, 930, 0)], sequence_id='a' * 12)['valid'])
        short = [SectionSlot('A', 0, 480, 'A'), SectionSlot('B', 480, 960, 'B')]
        self.assertTrue(verdict(short[:1], [match(0, 480, 0)])['valid'])
        self.assertIn('the limit is 15 s here',
                      verdict(short, [match(0, 480, 0)], sections=self.sections)['errors'][0]['error'])
        middle = [SectionSlot('B', 0, 300, 'B'), SectionSlot('A', 300, 720, 'A'), SectionSlot('C', 720, 1000, 'C')]
        three = [*self.sections, ScriptSection('C', 'Last', 2, [2])]
        self.assertIn('frames 300-720; sections filled at the same time can add screencast right before it and right after',
                      verdict(middle, [match(300, 720, 0)], sections=three)['errors'][0]['error'])
        self.assertTrue(verdict(middle, [match(300, 660, 0)], [{'start_frame': 660, 'end_frame': 720, 'reason': 'A joke'}],
                                sections=three)['valid'])
        self.assertTrue(verdict(middle[:2], [match(300, 720, 0)], sections=self.sections)['valid'])
        placed = OverlayClip('placed', 'screen', 20, 40, 480, 600, 1)
        error = verdict(short[:1], [match(0, 480, 0)], overlays=[placed])['errors'][0]['error']
        self.assertIn('Screencast runs 36.0 s without the face over frames 0-1080; the limit is 30 s.', error)
        self.assertIn('Clips this draft cannot change hold frames 480-1080 of it, so break it among your own', error)
        around = [OverlayClip('left', 'screen', 0, 20, 0, 600, 1), OverlayClip('right', 'screen', 20, 40, 630, 600, 1)]
        self.assertTrue(verdict([SectionSlot('A', 600, 630, 'Hole')], [match(600, 630, 0)], overlays=around)['valid'])
        self.assertIn('runs 44.0 s without the face over frames 0-1320',
                      verdict([SectionSlot('A', 600, 720, 'Gap')], [match(600, 720, 0)],
                              overlays=[around[0], replace(around[1], start_frame=720)])['errors'][0]['error'])
        for face in (replace(placed, visible=False), replace(placed, kind='motion_graphics')):
            self.assertTrue(verdict(short[:1], [match(0, 480, 0)], overlays=[face])['valid'])
        self.assertTrue(verdict(short, [match(0, 480, 0)], sections=self.sections,
                                overlays=[replace(placed, visible=False)])['valid'])
        seeded = [SectionSlot('A', 0, 990, 'Mostly placed by the plan.')]
        seed = {'matches': [match(0, 930, 0)], 'unmatched': [], 'excluded': []}
        self.assertTrue(verdict(seeded, [], [{'start_frame': 930, 'end_frame': 990, 'reason': 'Open'}], seed=seed)['valid'])
        self.assertIn('Clips this draft cannot change hold frames 0-930 of it',
                      verdict(seeded, [match(930, 990, 32)], seed=seed)['errors'][0]['error'])
        self.assertIn('Clips this draft cannot change hold frames 60-990 of it', verdict(
            seeded, [match(0, 60, 0)], seed={**seed, 'matches': [match(60, 990, 2)]})['errors'][0]['error'])
        back = {'matches': [match(0, 300, 20), match(300, 600, 10)], 'unmatched': [], 'excluded': []}
        self.assertEqual(verdict([SectionSlot('A', 0, 690, 'The plan went back.')], [match(600, 690, 0)], seed=back)['warnings'], [
            {'start_frame': 600, 'warning': (
                'source 0.0 s is 10.0 s earlier in the recording than the previous match at frames 300-600 (source 10.0 s); '
                'keep it only if the screen does not show an earlier state of something the viewer has already seen')}])

    def test_a_match_that_goes_back_in_its_recording_gets_a_warning(self):
        from graycut.broll_run import back_in_time_warnings
        def match(lo, source, asset='screen'):
            return {'asset_id': asset, 'start_frame': lo, 'end_frame': lo + 90, 'source_in_s': source}
        self.assertEqual(back_in_time_warnings([match(0, 100), match(90, 95), match(180, 100)]), [])
        self.assertEqual(back_in_time_warnings([match(180, 94.9), match(0, 100), match(90, 300, 'other')]), [
            {'start_frame': 180, 'warning': (
                'source 94.9 s is 5.1 s earlier in the recording than the previous match at frames 0-90 (source 100.0 s); '
                'keep it only if the screen does not show an earlier state of something the viewer has already seen')}])
        self.assertEqual(back_in_time_warnings([match(0, 100)], fixed=[match(90, 50)]), [])
        self.assertEqual([w['start_frame'] for w in back_in_time_warnings([match(180, 40)], fixed=[match(0, 100), match(90, 50)])],
                         [180])

    def test_settings_round_trip_and_invalid_selection(self):
        from test_broll_server import BrollServerTests
        from graycut.server import RpcError
        fixture = BrollServerTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.open()
        fixture.server._align()
        sid = fixture.server._last.ctx.sections[0].id
        saved = fixture.server.m_broll_settings_save({'notes': 'Exclude login screens.', 'selected_section_ids': [sid]})
        self.assertEqual(fixture.server.m_broll_settings_get({}), saved)
        with self.assertRaises(RpcError):
            fixture.server.m_broll_settings_save({'notes': '', 'selected_section_ids': ['unknown']})
        self.assertEqual(fixture.server.m_broll_settings_get({}), saved)

    def test_commit_checks_source_content_and_run_artifact(self):
        from graycut.edits import HistoryError
        run = self.run_object()
        def changed(r):
            self.draft(r)
            self.status['words'][0]['text'] = 'different source action'
        with self.assertRaises(ValueError):
            self.execute(run, changed)
        self.assertEqual(load_history(self.project), EditHistory())
        self.status['words'][0]['text'] = 'settings'
        self.execute(self.run_object())
        history = load_history(self.project)
        from graycut.broll_run import result_path
        result_path(self.project, history.ops[-1]['run_id']).write_text('{}')
        with self.assertRaises(HistoryError):
            load_history(self.project)

    def test_changed_script_refuses_server_commit(self):
        from test_broll_server import BrollServerTests
        fixture = BrollServerTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.open()
        fixture.server._align()
        server = fixture.server
        section = server._last.ctx.sections[0]
        def provider(name, prompt, tools, call, **kwargs):
            context = json.loads(prompt.split('Context:\n')[1])
            call('section_draft', {'matches': [],
                'unmatched': [{'start_frame': a, 'end_frame': b, 'reason': 'No match'} for a,b in context['eligible']], 'excluded': []})
            fixture.script.write_text('# Changed\nDifferent narration.')
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            with self.assertRaises(ValueError):
                server._run_broll({'section_ids': [section.id], 'provider': 'fake', 'model': 'fake'})
        self.assertEqual(server._session.history, load_history(server._session.project))
        self.assertEqual(server._last.overlays, [])

    def test_manual_v1_source_overlay_is_preserved(self):
        self.extra_assets = {'narration': replace(self.asset, id='narration', is_external=False)}
        manual = OverlayClip('manual-v1', 'narration', 0, 1, 30, 30, 1)
        history = EditHistory().append({'kind': 'overlay_place', 'clip': asdict(manual)})
        save_history(self.project, history, 0)
        self.execute(self.run_object([manual]))
        self.assertEqual([c for c in self.state().overlays if c.owner_section_id is None], [manual])

    def test_second_section_failure_keeps_the_first_valid_draft_and_its_own_old_clips(self):
        slots = [SectionSlot('A', 0, 30, 'Settings'), SectionSlot('B', 30, 60, 'Save')]
        with patch('graycut.broll_run.run_provider', side_effect=self.fill_every_section):
            self.run_object(sections=self.sections, slots=slots).execute('fake', model='fake')
        old_b = [c for c in self.state().overlays if c.owner_section_id == 'B']
        run, first_valid = self.run_object(self.state().overlays, sections=self.sections, slots=slots), threading.Event()
        def provider(name, prompt, tools, call, **kwargs):
            if self.emphasis(prompt, call):
                return {}
            if self.section_of(prompt) == 'B':
                self.assertTrue(first_valid.wait(5))
                raise RuntimeError("You've hit your 5-hour limit")
            self.assertTrue(self.fill(call, 'A')['valid'])
            first_valid.set()
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            result = run.execute('fake', model='fake')
        failed = [{'section_id': 'B', 'error': "RuntimeError: You've hit your 5-hour limit"}]
        op = load_history(self.project).ops[-1]
        self.assertEqual([op['section_ids'], op['failed'], result['failed']], [['A'], failed, failed])
        self.assertEqual([r['section_id'] for r in result['results']], ['A'])
        self.assertEqual([c for c in self.state().overlays if c.owner_section_id == 'B'], old_b)
        self.assertEqual([c.run_id for c in self.state().overlays if c.owner_section_id == 'A'], [run.run_id])
        self.assertFalse((run.directory / 'failure.json').exists())

    def test_a_finished_section_blocked_by_a_failed_sections_old_clips_fails_alone(self):
        with patch('graycut.broll_run.run_provider', side_effect=self.fill_every_section):
            self.three().execute('fake', model='fake')
        before = {c.owner_section_id: c for c in self.state().overlays}
        run = self.run_object(self.state().overlays, sections=[ScriptSection(s, s, i, [i]) for i, s in enumerate('ABC')],
                              slots=[SectionSlot('A', 0, 45, 'A'), SectionSlot('B', 45, 60, 'B'), SectionSlot('C', 60, 90, 'C')])
        def provider(name, prompt, tools, call, **kwargs):
            sid = self.section_of(prompt)
            if self.emphasis(prompt, call):
                return {}
            if sid == 'B':
                raise RuntimeError('Provider B failed')
            if sid == 'C':
                self.assertTrue(self.fill(call, 'C')['valid'])
                return {}
            call('screencast_frames', {'asset_id': 'screen', 'start': 0, 'end': 2})
            self.assertTrue(json.loads(call('section_draft', {'matches': [{'asset_id': 'screen', 'source_in_s': 0,
                'source_out_s': 1.5, 'start_frame': 0, 'end_frame': 45, 'reason': 'Matches'}],
                'unmatched': [], 'excluded': []})['content'][0]['text'])['valid'])
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            result = run.execute('fake', model='fake')
        self.assertEqual(result['failed'], [
            {'section_id': 'A', 'error': 'ValueError: New clips overlap clips that a failed section keeps'},
            {'section_id': 'B', 'error': 'RuntimeError: Provider B failed'}])
        after = {c.owner_section_id: c for c in self.state().overlays}
        self.assertEqual([after['A'], after['B'], after['C'].run_id], [before['A'], before['B'], run.run_id])

    def test_uninspected_and_unaccounted_drafts_fail(self):
        run = self.run_object(redo=self.redo(feedback='Use 00:20 without inspecting any frames'))
        run.call_tool(run.sessions['A'], 'section_draft', {'matches': [{
            'asset_id': 'screen', 'source_in_s': 20, 'source_out_s': 24,
            'start_frame': 0, 'end_frame': 120, 'reason': 'Match'}], 'unmatched': [], 'excluded': []})
        self.assertEqual(run.validate()['errors'], [{'section_id': 'A', 'error': 'Draft must completely account for '
                         'eligible slots exactly once: frames 150-210 are covered 0 times'}])
        with patch('graycut.broll_run.run_provider', return_value={}):
            with self.assertRaises(ValueError):
                run.execute('fake', model='fake')

    def test_sections_fill_at_the_same_time(self):
        inside = threading.Barrier(3, timeout=5)
        def provider(name, prompt, tools, call, **kwargs):
            inside.wait()
            self.assertTrue(self.fill(call, self.section_of(prompt))['valid'])
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            result = self.three().execute('fake', model='fake')
        self.assertEqual([r['section_id'] for r in result['results']], ['A', 'B', 'C'])

    def test_results_and_evidence_keep_the_selected_order_when_sections_finish_out_of_order(self):
        run, events, done, waits = self.three(), [], {sid: threading.Event() for sid in 'ABC'}, {'A': 'B', 'B': 'C'}
        def progress(event):
            events.append(event)
            if event.get('phase') == 'validated':
                done[event['section_id']].set()
        run.progress = progress
        def provider(name, prompt, tools, call, **kwargs):
            sid = self.section_of(prompt)
            if self.emphasis(prompt, call):
                return {'model': sid}
            if sid in waits:
                self.assertTrue(done[waits[sid]].wait(5))
            self.fill(call, sid)
            return {'model': sid}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            run.execute('fake', model='fake')
        self.assertEqual([e['section_id'] for e in events if e.get('phase') == 'validated'], ['C', 'B', 'A'])
        op = load_history(self.project).ops[0]
        self.assertEqual([op['section_ids'], [r['section_id'] for r in op['results']],
                          [c['owner_section_id'] for c in op['clips']]], [['A', 'B', 'C']] * 3)
        evidence = json.loads((run.directory / 'evidence.json').read_text())
        self.assertEqual([p['model'] for p in evidence['providers']], ['A', 'B', 'C'])
        self.assertEqual([round(f['time'], 2) for f in evidence['frames']], [0, 0, 0.97, 10, 10, 10.97, 20, 20, 20.97])
        self.assertEqual([c[1] for c in evidence['coverage']], [0, 10, 20])

    def test_failed_section_leaves_the_running_sections_alone_and_logs_its_traceback(self):
        run, stopped, events = self.three(), [], []
        run.progress = events.append
        def provider(name, prompt, tools, call, cancel, **kwargs):
            sid = self.section_of(prompt)
            if self.emphasis(prompt, call):
                return {}
            if sid == 'B':
                raise RuntimeError('Provider B failed')
            waited = time.monotonic()
            while '"session_end"' not in (run.directory / 'events.jsonl').read_text() and time.monotonic() - waited < 5:
                time.sleep(0.01)
            self.assertIn('"session_end"', (run.directory / 'events.jsonl').read_text())
            try:
                cancel.check()
            except Cancelled:
                stopped.append(sid)
                raise
            self.assertTrue(self.fill(call, sid)['valid'])
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            result = run.execute('fake', model='fake')
        self.assertEqual(stopped, [])
        self.assertEqual([r['section_id'] for r in result['results']], ['A', 'C'])
        trail = self.trail(run)
        ends = {e['section_id']: e for e in trail if e['type'] == 'session_end'}
        self.assertEqual({sid: (e['status'], e['error']) for sid, e in ends.items()},
                         {'A': ('validated', None), 'B': ('failed', 'RuntimeError: Provider B failed'),
                          'C': ('validated', None)})
        self.assertTrue(ends['B']['traceback'].rstrip().endswith('RuntimeError: Provider B failed'))
        self.assertEqual([ends['A']['traceback'], ends['C']['traceback']], [None, None])
        self.assertEqual((trail[-1]['type'], trail[-1]['status']), ('run_end', 'committed'))
        self.assertEqual([e for e in events if e['section_id'] == 'B'][-1],
                         {'section_id': 'B', 'total_sections': 3, 'phase': 'failed', 'text': 'RuntimeError: Provider B failed'})

    @patch('graycut.broll_run.MAX_SCREENCAST_RUN_S', 60)
    def test_failed_sections_keep_their_effects_in_the_spacing_check(self):
        slots = [SectionSlot('A', 600, 1200, 'A'), SectionSlot('B', 0, 600, 'B')]
        def provider_for(effects, failing=''):
            def provider(name, prompt, tools, call, **kwargs):
                sid, context = self.section_of(prompt), json.loads(prompt.split('Context:\n')[1])
                if not self.is_emphasis(prompt):
                    if sid in failing:
                        raise RuntimeError("You've hit your 5-hour limit")
                    slot = context['slots'][0]
                    call('screencast_frames', {'asset_id': 'screen', 'start': 10, 'end': 30, 'fps': .5})
                    call('section_draft', {'matches': [{'asset_id': 'screen', 'source_in_s': 10, 'source_out_s': 30,
                        'start_frame': slot['start_frame'], 'end_frame': slot['end_frame'], 'reason': 'Long'}],
                        'unmatched': [], 'excluded': []})
                    return {}
                call('screencast_frames', {'asset_id': 'screen', 'start': 10, 'end': 30, 'fps': .5, 'crop': [0, 0, 1, 1]})
                clip_id = context['clips'][0]['clip_id']
                call('emphasis_draft', {'effects': [{'clip_id': clip_id, **effect} for effect in effects.get(sid, [])]})
                return {}
            return provider
        with patch('graycut.broll_run.run_provider', side_effect=provider_for(
                {'B': [{'kind': 'highlight', 'in_s': 24, 'out_s': 28, 'rect': [.25, .25, .5, .5]}]})):
            self.run_object(sections=self.sections, slots=slots).execute('fake', model='fake')
        run = self.run_object(self.state().overlays, sections=self.sections, slots=slots)
        with patch('graycut.broll_run.run_provider', side_effect=provider_for(
                {'A': [{'kind': 'highlight', 'in_s': 10, 'out_s': 14, 'rect': [.25, .25, .5, .5]}]}, failing='B')):
            result = run.execute('fake', model='fake')
        self.assertEqual([(r['section_id'], r.get('dropped_effects')) for r in result['results']], [('A', 1)])
        self.assertEqual([e['kind'] for c in self.state().overlays for e in c.effects], ['highlight'])

    def test_history_rejects_a_malformed_failed_list(self):
        from graycut.broll_run import validate_replace
        self.execute(self.run_object())
        op = {k: v for k, v in load_history(self.project).ops[0].items() if k != 'id'}
        validate_replace({**op, 'failed': [{'section_id': 'B', 'error': 'RuntimeError: Provider B failed'}]})
        for failed in ('B', [{'section_id': 'A', 'error': 'Overlaps a kept section'}], [{'section_id': 'B'}],
                       [{'section_id': 'B', 'error': 7}]):
            with self.subTest(failed=failed), self.assertRaises(ValueError):
                validate_replace({**op, 'failed': failed})

    def test_every_section_failing_fails_the_run_after_starting_the_queued_ones(self):
        run, started, events = self.three(), [], []
        run.progress = events.append
        def provider(name, prompt, tools, call, **kwargs):
            started.append(self.section_of(prompt))
            raise RuntimeError(f'Provider {started[-1]} failed')
        with patch('graycut.broll_run.MAX_PARALLEL_SECTIONS', 1), patch('graycut.broll_run.run_provider', side_effect=provider):
            with self.assertRaisesRegex(RuntimeError, 'Provider A failed'):
                run.execute('fake', model='fake')
        self.assertEqual(started, ['A', 'B', 'C'])
        self.assertEqual([e['section_id'] for e in events if e.get('phase') == 'matching'], ['A', 'B', 'C'])
        self.assertEqual(load_history(self.project), EditHistory())
        self.assertEqual(json.loads((run.directory / 'failure.json').read_text())['error'], 'Provider A failed')
        trail = self.trail(run)
        self.assertEqual([(e['section_id'], e['status']) for e in trail if e['type'] == 'session_end'],
                         [('A', 'failed'), ('B', 'failed'), ('C', 'failed')])
        self.assertEqual((trail[-1]['type'], trail[-1]['status'], trail[-1]['error']),
                         ('run_end', 'failed', 'RuntimeError: Provider A failed'))

    def test_last_valid_draft_survives_an_invalid_redraft_and_a_provider_error_as_stopped_early(self):
        run, stopped = self.run_object(), 'PermissionError: [Errno 1] Operation not permitted'
        def provider(name, prompt, tools, call, **kwargs):
            if self.emphasis(prompt, call):
                return {}
            self.assertTrue(self.draft(run)['valid'])
            self.assertFalse(json.loads(call('section_draft', {'matches': [], 'unmatched': [], 'excluded': []})[
                'content'][0]['text'])['valid'])
            raise PermissionError(1, 'Operation not permitted')
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            result = run.execute('fake', model='fake')
        self.assertEqual([[(r['section_id'], r.get('stopped_early')) for r in result['results']], result['failed']],
                         [[('A', stopped)], []])
        self.assertEqual(load_history(self.project).ops[-1]['results'][0]['stopped_early'], stopped)
        self.assertEqual([c.owner_section_id for c in self.state().overlays], ['A'])
        end = next(e for e in self.trail(run) if e['type'] == 'session_end')
        self.assertEqual((end['status'], end['error']), ('stopped_early', stopped))
        self.assertIn('PermissionError', end['traceback'])

    def test_a_session_that_ends_on_a_stretch_or_speed_refusal_keeps_its_last_valid_draft(self):
        def match(hi, out):
            return {'asset_id': 'screen', 'source_in_s': 0, 'source_out_s': out, 'start_frame': 0, 'end_frame': hi,
                    'reason': 'Shows it'}
        rest = [{'start_frame': 600, 'end_frame': 930, 'reason': 'A reaction'}]
        for last, refusal in ((dict(matches=[match(930, 31)], unmatched=[]), 'Screencast runs 31.0 s without the face'),
                              (dict(matches=[match(600, 30)], unmatched=rest), 'matches 0 0-600: Speed 1.500x is over')):
            with self.subTest(refusal):
                run = self.run_object(slots=[SectionSlot('A', 0, 930, 'One long section.')])
                def provider(name, prompt, tools, call, **kwargs):
                    if self.emphasis(prompt, call):
                        return {}
                    for start in (0, 12, 24):
                        call('screencast_frames', {'asset_id': 'screen', 'start': start, 'end': start + 12})
                    for draft, valid in ((dict(matches=[match(600, 20)], unmatched=rest), True), (last, False)):
                        reply = json.loads(call('section_draft', {**draft, 'excluded': []})['content'][0]['text'])
                        self.assertEqual(reply['valid'], valid, reply)
                    return {}
                with patch('graycut.broll_run.run_provider', side_effect=provider):
                    [result] = run.execute('fake', model='fake')['results']
                self.assertTrue(result['stopped_early'].startswith(refusal), result['stopped_early'])
                self.assertEqual([(c['start_frame'], c['duration_frames']) for c in result['clips']], [(0, 600)])
                end = next(e for e in self.trail(run) if e['type'] == 'session_end')
                self.assertEqual((end['status'], end['error']), ('stopped_early', result['stopped_early']))

    def test_only_a_run_whose_stretches_are_checked_reads_the_stretch_rule(self):
        from graycut.broll_run import BrollRun, STRETCH_INSTRUCTIONS
        for options, told in (({}, True), ({'plan': True}, False), ({'sequence_id': 'a' * 12}, False)):
            with self.subTest(options):
                run = BrollRun(self.project, self.sections[:1], self.slots, self.media, [], load_history(self.project), '',
                               CancelToken(), lambda e: None, sequence=(32, 32), **options)
                with patch('graycut.broll_run.run_provider', side_effect=RuntimeError('Stop')), self.assertRaises(RuntimeError):
                    run.execute('fake', model='fake')
                self.assertEqual(STRETCH_INSTRUCTIONS in self.trail(run)[0]['instructions'], told)

    def test_an_unfinished_draft_never_replaces_earlier_clips_or_saves_no_clips(self):
        placeholder = {'matches': [], 'unmatched': [{'start_frame': 0, 'end_frame': 120, 'reason': 'Not checked yet'},
                                                    {'start_frame': 150, 'end_frame': 210, 'reason': 'Not checked yet'}],
                       'excluded': []}
        too_fast = {'asset_id': 'screen', 'source_in_s': 20, 'source_out_s': 30, 'start_frame': 0, 'end_frame': 120,
                    'reason': 'Shows settings'}
        endings = {'crash': (RuntimeError, '5-hour limit'), 'refusal': (ValueError, 'without a validated section draft')}
        for case, end in product(('no clips', 'earlier clips'), endings):
            with self.subTest(case=case, end=end):
                if case == 'earlier clips' and not self.state().overlays:
                    self.execute(self.run_object())
                original, before = load_history(self.project), self.state().overlays
                run = self.run_object(before)
                def provider(name, prompt, tools, call, **kwargs):
                    if self.emphasis(prompt, call):
                        return {}
                    if case == 'earlier clips':
                        self.assertTrue(self.draft(run)['valid'])
                    else:
                        self.assertTrue(run.call_tool(run.sessions['A'], 'section_draft', placeholder)['valid'])
                    if end == 'crash':
                        raise RuntimeError("You've hit your 5-hour limit")
                    run.call_tool(run.sessions['A'], 'screencast_frames', {'asset_id': 'screen', 'start': 24, 'end': 30})
                    self.assertIn('Speed 2.500x is over', self.draft(run, [too_fast])['errors'][0]['error'])
                    return {}
                with patch('graycut.broll_run.run_provider', side_effect=provider):
                    with self.assertRaisesRegex(*endings[end]):
                        run.execute('fake', model='fake')
                self.assertEqual((load_history(self.project), self.state().overlays), (original, before))

    def test_user_cancel_and_timeout_stop_every_section_and_keep_history(self):
        for mode, expected in (('cancel', Cancelled), ('timeout', TimeoutError)):
            with self.subTest(mode=mode):
                run, stopped, inside = self.three(), [], threading.Barrier(4, timeout=5)
                def provider(name, prompt, tools, call, cancel, **kwargs):
                    inside.wait()
                    try:
                        for _ in range(500):
                            cancel.check()
                            time.sleep(0.01)
                    except Cancelled:
                        stopped.append(self.section_of(prompt))
                        raise
                    return {}
                def stop():
                    inside.wait()
                    if mode == 'cancel':
                        run.cancel.cancel()
                threading.Thread(target=stop, daemon=True).start()
                with patch('graycut.broll_run.run_provider', side_effect=provider):
                    with self.assertRaises(expected):
                        run.execute('fake', model='fake', timeout=0.5 if mode == 'timeout' else 60)
                self.assertEqual(sorted(stopped), ['A', 'B', 'C'])
                self.assertEqual(load_history(self.project), EditHistory())
                trail = self.trail(run)
                self.assertEqual({e['status'] for e in trail if e['type'] == 'session_end'}, {'cancelled'})
                self.assertEqual((trail[-1]['type'], trail[-1]['status']), ('run_end', 'cancelled' if mode == 'cancel' else 'timeout'))

    def test_frames_inspected_by_another_section_are_not_evidence(self):
        run = self.three()
        a, b = run.sessions['A'], run.sessions['B']
        draft = {'matches': [{'asset_id': 'screen', 'source_in_s': 10, 'source_out_s': 11,
                 'start_frame': 30, 'end_frame': 60, 'reason': 'Matches'}], 'unmatched': [], 'excluded': []}
        run.call_tool(a, 'screencast_frames', {'asset_id': 'screen', 'start': 10, 'end': 11})
        self.assertEqual(run.call_tool(b, 'section_draft', draft)['errors'],
                         [{'section_id': 'B', 'error': 'Inspect frames covering every match before submitting. '
                           'Missing: match 0 screen 10.0-11.0 s'}])
        run.call_tool(b, 'screencast_frames', {'asset_id': 'screen', 'start': 10, 'end': 11})
        self.assertTrue(run.call_tool(b, 'section_draft', draft)['valid'])

    def test_missing_evidence_names_every_uncovered_match_interval(self):
        run = self.run_object(slots=[SectionSlot('A', 0, 60, 'Open settings'), SectionSlot('A', 60, 120, 'Save')])
        session = run.sessions['A']
        run.call_tool(session, 'screencast_frames', {'asset_id': 'screen', 'start': 20, 'end': 22})
        run.call_tool(session, 'screencast_frames', {'asset_id': 'screen', 'start': 31, 'end': 32})
        verdict = run.call_tool(session, 'section_draft', {'matches': [
            {'asset_id': 'screen', 'source_in_s': 20, 'source_out_s': 24, 'start_frame': 0, 'end_frame': 60, 'reason': 'Settings'},
            {'asset_id': 'screen', 'source_in_s': 30, 'source_out_s': 33, 'start_frame': 60, 'end_frame': 120, 'reason': 'Save'}],
            'unmatched': [], 'excluded': []})
        self.assertEqual(verdict['errors'], [{'section_id': 'A', 'error': 'Inspect frames covering every match before '
                         'submitting. Missing: match 0 screen 22.0-24.0 s; match 1 screen 30.0-31.0 s; match 1 screen 32.0-33.0 s'}])

    def test_frame_snapping_never_opens_a_sub_frame_gap(self):
        run = self.run_object(slots=[SectionSlot('A', 0, 120, 'Open settings'), SectionSlot('A', 150, 210, 'Save')])
        session = run.sessions['A']
        run.call_tool(session, 'screencast_frames', {'asset_id': 'screen', 'start': 20.05, 'end': 24.05})
        verdict = run.call_tool(session, 'section_draft', {'matches': [
            {'asset_id': 'screen', 'source_in_s': 20.05, 'source_out_s': 24.05, 'start_frame': 0, 'end_frame': 120,
             'reason': 'Settings'}], 'unmatched': [{'start_frame': 150, 'end_frame': 210, 'reason': 'No match'}],
            'excluded': []})
        self.assertEqual(verdict['errors'], [])
        run.call_tool(session, 'screencast_frames', {'asset_id': 'screen', 'start': 30.06, 'end': 31})
        verdict = run.call_tool(session, 'section_draft', {'matches': [
            {'asset_id': 'screen', 'source_in_s': 30.06, 'source_out_s': 33.44, 'start_frame': 0, 'end_frame': 120,
             'reason': 'Settings'}], 'unmatched': [{'start_frame': 150, 'end_frame': 210, 'reason': 'No match'}],
            'excluded': []})
        self.assertEqual(verdict['errors'], [{'section_id': 'A', 'error': 'Inspect frames covering every match before '
                         'submitting. Missing: match 0 screen 31.0-33.5 s'}])

    def test_sparse_or_cropped_frames_do_not_cover_a_match(self):
        match = {'asset_id': 'screen', 'source_in_s': 20, 'source_out_s': 30, 'start_frame': 0, 'end_frame': 120,
                 'reason': 'Settings', 'waiting': True}
        rest = {'unmatched': [{'start_frame': 150, 'end_frame': 210, 'reason': 'No match'}], 'excluded': []}
        run = self.run_object()
        session = run.sessions['A']
        run.call_tool(session, 'screencast_frames', {'asset_id': 'screen', 'start': 20, 'end': 30, 'fps': 0.1})
        run.call_tool(session, 'screencast_frames', {'asset_id': 'screen', 'start': 20, 'end': 30, 'crop': [0, 0, 0.2, 0.2]})
        self.assertEqual(run.call_tool(session, 'section_draft', {'matches': [match], **rest})['errors'], [
            {'section_id': 'A', 'error': 'Inspect frames covering every match before submitting. '
             'Missing: match 0 screen 22.0-30.0 s'}])
        run.call_tool(session, 'screencast_frames', {'asset_id': 'screen', 'start': 22, 'end': 30, 'fps': 0.5})
        self.assertTrue(run.call_tool(session, 'section_draft', {'matches': [match], **rest})['valid'])

    @staticmethod
    def pick(source_in, source_out, lo=0, hi=120, **extra):
        return {'asset_id': 'screen', 'source_in_s': source_in, 'source_out_s': source_out, 'start_frame': lo,
                'end_frame': hi, 'reason': 'Shows settings', **extra}

    def edges(self, run):
        fake = self.frames
        self.enterContext(patch('graycut.broll_run.inspect_frames', side_effect=lambda asset, start, *rest, **more: {
            **fake(asset, start, *rest, **more), 'content': [{'type': 'image', 'data': round(start, 2)}]}))
        session = run.sessions['A']
        run.call_tool(session, 'screencast_frames', {'asset_id': 'screen', 'start': 20, 'end': 24})
        def shown(*matches, **rest):
            reply = run.call_tool(session, 'section_draft', {'matches': list(matches), 'unmatched': [], 'excluded': [],
                                                             **rest})
            return reply['valid'], [item.get('text', item.get('data')) for item in reply['content']]
        return shown

    REST = {'unmatched': [{'start_frame': 150, 'end_frame': 210, 'reason': 'No match'}]}

    def test_a_valid_draft_shows_the_first_and_last_frame_of_each_new_match_once(self):
        shown, pick = self.edges(self.run_object()), self.pick
        self.assertEqual(shown(pick(20, 24), **self.REST), (True, ['Match 0 opens on', 20, 'Match 0 ends on', 23.97]))
        self.assertEqual(shown(pick(20, 24), **self.REST), (True, []))
        self.assertEqual(shown(pick(20, 23), **self.REST), (True, ['Match 0 ends on', 22.97]))
        self.assertEqual(shown(pick(21, 23), **self.REST), (True, ['Match 0 opens on', 21]))
        self.assertEqual(shown(pick(21, 23), pick(21.5, 23.5, 150, 240)), (False, []))
        self.assertEqual(shown(pick(21, 23), pick(20.5, 23.5, 150, 210)), (False, []))
        self.assertEqual(shown(pick(21, 23), pick(21.5, 23.5, 150, 210)),
                         (True, ['Match 1 opens on', 21.5, 'Match 1 ends on', 23.47]))

    def test_only_matches_that_this_draft_places_get_their_edges_shown(self):
        seeded, pick = self.run_object(), self.pick
        seeded.seeds['A'] = {'matches': [pick(21.5, 23.5, 150, 210)], 'unmatched': [], 'excluded': []}, []
        self.assertEqual(self.edges(seeded)(pick(20, 24)), (True, ['Match 0 opens on', 20, 'Match 0 ends on', 23.97]))
        shown = self.edges(self.run_object(plan=True, on_cut=True))
        self.assertEqual(shown(pick(20, 24, confidence='weak'), graphics=[], **self.REST), (True, []))
        self.assertEqual(shown(pick(20, 24), graphics=[], **self.REST),
                         (True, ['Match 0 opens on', 20, 'Match 0 ends on', 23.97]))

    def test_draft_errors_name_the_broken_interval(self):
        report = self.draft(self.run_object(), [{'asset_id': 'screen', 'source_in_s': 20, 'source_out_s': 24,
                                                 'start_frame': 100, 'end_frame': 160, 'reason': 'Settings'}])
        self.assertEqual(report['errors'], [{'section_id': 'A',
                                             'error': 'matches 0 100-160: Draft interval must stay within spoken slots'}])

    def test_transcript_times_never_pass_the_end_of_the_source(self):
        from graycut.broll_run import transcript_text
        asset = replace(self.asset, duration_s=39.97)
        words = [{'start': 36.04, 'end': 39.97, 'text': 'done.'}]
        self.assertEqual(transcript_text({'screen': {'words': words}}, {'screen': asset}),
                         '## screen (39.9 s)\n36.0-39.9 done.')

    def test_section_draft_replies_with_the_verdict_and_the_latest_draft_decides(self):
        replies = []
        def provider(name, prompt, tools, call, **kwargs):
            self.assertEqual([t['name'] for t in tools], ['context_files', 'context_read', 'context_search',
                                                        'screencast_frames', 'section_draft'])
            def reply(name, args):
                replies.append(json.loads(call(name, args)['content'][0]['text']))
            reply('screencast_frames', {'asset_id': 'screen', 'start': 20, 'end': 24})
            match = {'asset_id': 'screen', 'source_in_s': 20, 'source_out_s': 23, 'start_frame': 0, 'end_frame': 90,
                     'reason': 'Shows settings'}
            rest = [{'start_frame': 90, 'end_frame': 120, 'reason': 'No match'},
                    {'start_frame': 150, 'end_frame': 210, 'reason': 'No match'}]
            reply('section_draft', {'matches': [match], 'unmatched': rest, 'excluded': []})
            reply('section_draft', {'matches': [match], 'unmatched': rest[:1], 'excluded': []})
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            with self.assertRaisesRegex(ValueError, 'Provider ended without a validated section draft'):
                self.run_object().execute('fake', model='fake')
        self.assertEqual(replies, [
            {'next_start': None},
            {'valid': True, 'errors': [], 'warnings': [], 'clips': [[0, 1.0]]},
            {'valid': False, 'errors': [{'section_id': 'A', 'error': 'Draft must completely account for eligible slots exactly once: '
                                                                 'frames 150-210 are covered 0 times'}],
             'warnings': [], 'clips': []}])
        self.assertEqual(load_history(self.project), EditHistory())

    def test_reuse_warns_about_other_sections_and_timeline_clips_without_blocking(self):
        run = self.three([OverlayClip('manual', 'screen', 30, 33, 900, 90, 1)], frames=240)
        for session in run.sessions.values():
            run.call_tool(session, 'screencast_frames', {'asset_id': 'screen', 'start': 20, 'end': 36, 'fps': 0.5})
        def draft(sid, *sources, frames=240):
            start = 240 * 'ABC'.index(sid)
            verdict = run.call_tool(run.sessions[sid], 'section_draft', {'matches': [{'asset_id': 'screen',
                'source_in_s': source_in, 'source_out_s': source_in + 4, 'start_frame': start + i * frames,
                'end_frame': start + (i + 1) * frames, 'reason': 'Matches'} for i, source_in in enumerate(sources)],
                'unmatched': [], 'excluded': []})
            self.assertEqual(verdict['valid'], frames * len(sources) == 240)
            return [(w['start_frame'], w['used_by'], w['source_in_s'], w['source_out_s'], w['overlap_s']) for w in verdict['warnings']]
        self.assertEqual(draft('A', 20), [])
        self.assertEqual(draft('B', 22), [(240, 'A', 20, 24, 2.0)])
        self.assertEqual(draft('B', 23.5), [])
        self.assertEqual(draft('C', 31), [(480, 'timeline', 30, 33, 2.0)])
        self.assertEqual(draft('A', 26.5), [(0, 'B', 23.5, 27.5, 1.0)])
        self.assertEqual(draft('C', 32, frames=120), [])
        self.assertEqual(draft('B', 31.5), [(240, 'timeline', 30, 33, 1.5), (240, 'C', 32, 36, 3.5)])
        self.assertEqual(draft('B', 20, 21, frames=120), [(360, 'B', 20, 24, 3.0)])
        run.call_tool(run.sessions['C'], 'section_draft', {'matches': [{'source_in_s': 20, 'source_out_s': 24}],
                                                            'unmatched': [], 'excluded': []})
        self.assertEqual(draft('A', 21), [(0, 'B', 20, 24, 3.0), (0, 'B', 21, 25, 4.0)])

    def test_never_show_warns_only_for_a_pick_overlapping_a_tagged_line_without_blocking(self):
        maps = {'screen': [{'start_s': 0, 'end_s': 20, 'text': 'Editor'},
                           {'start_s': 20, 'end_s': 24, 'text': 'PR 413 in acme/ai', 'never_show': ['acme']},
                           {'start_s': 24, 'end_s': 40, 'text': 'Editor'}]}
        with patch('graycut.broll_run.load_maps', return_value=maps):
            run = self.three(frames=120)
            for session in run.sessions.values():
                run.call_tool(session, 'screencast_frames', {'asset_id': 'screen', 'start': 18, 'end': 36, 'fps': 0.5})
            def draft(sid, source_in):
                start = 120 * 'ABC'.index(sid)
                verdict = run.call_tool(run.sessions[sid], 'section_draft', {'matches': [{'asset_id': 'screen',
                    'source_in_s': source_in, 'source_out_s': source_in + 4, 'start_frame': start,
                    'end_frame': start + 120, 'reason': 'Matches'}], 'unmatched': [], 'excluded': []})
                self.assertTrue(verdict['valid'])
                return verdict['warnings']
            self.assertEqual(draft('A', 18), [{'start_frame': 0, 'asset_id': 'screen', 'source_in_s': 20,
                                               'source_out_s': 24, 'never_show': ['acme']}])
            self.assertEqual(draft('B', 24), [])
            self.assertEqual(draft('C', 30), [])

    def test_final_reuse_pairs_reach_the_evidence_once_and_the_op_keeps_its_shape(self):
        sources, contexts = {'A': [20], 'B': [22], 'C': [31, 32]}, []
        def provider(name, prompt, tools, call, **kwargs):
            sid = self.section_of(prompt)
            if self.emphasis(prompt, call):
                return {}
            contexts.append(json.loads(prompt.split('Context:\n')[1]))
            start, frames = 240 * 'ABC'.index(sid), 240 // len(sources[sid])
            call('screencast_frames', {'asset_id': 'screen', 'start': 20, 'end': 36, 'fps': 0.5})
            verdict = call('section_draft', {'matches': [{'asset_id': 'screen', 'source_in_s': source_in,
                'source_out_s': source_in + 4, 'start_frame': start + i * frames, 'end_frame': start + (i + 1) * frames,
                'reason': 'Matches'} for i, source_in in enumerate(sources[sid])], 'unmatched': [], 'excluded': []})
            self.assertTrue(json.loads(verdict['content'][0]['text'])['valid'])
            return {}
        run = self.three([OverlayClip('manual', 'screen', 30, 33, 900, 90, 1)], frames=240)
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            run.execute('fake', model='fake')
        self.assertEqual(json.loads((run.directory / 'evidence.json').read_text())['reuse'], [
            {'section_id': 'A', 'start_frame': 0, 'used_by': 'B', 'asset_id': 'screen',
             'source_in_s': 22, 'source_out_s': 26, 'overlap_s': 2.0},
            {'section_id': 'C', 'start_frame': 480, 'used_by': 'timeline', 'asset_id': 'screen',
             'source_in_s': 30, 'source_out_s': 33, 'overlap_s': 2.0},
            {'section_id': 'C', 'start_frame': 600, 'used_by': 'timeline', 'asset_id': 'screen',
             'source_in_s': 30, 'source_out_s': 33, 'overlap_s': 1.0},
            {'section_id': 'C', 'start_frame': 600, 'used_by': 'C', 'asset_id': 'screen',
             'source_in_s': 31, 'source_out_s': 35, 'overlap_s': 3.0}])
        self.assertEqual([c['footage_in_use'] for c in contexts], [[{'asset_id': 'screen', 'source_in_s': 30, 'source_out_s': 33}]] * 3)
        self.assertEqual(sorted(load_history(self.project).ops[0]),
                         ['clips', 'elapsed_s', 'id', 'kind', 'results', 'run_id', 'section_ids'])
        self.assertEqual(self.trail(run)[-1]['reuse'], json.loads((run.directory / 'evidence.json').read_text())['reuse'])

    def test_trail_records_the_run_each_session_its_tools_and_outcomes(self):
        from graycut.broll_run import INSET_INSTRUCTIONS, INSTRUCTIONS, STRETCH_INSTRUCTIONS
        run, prompts, app = self.run_object(sections=self.sections, slots=[SectionSlot('A', 0, 30, 'Settings'),
                                                                           SectionSlot('B', 30, 60, 'Save')]), [], []
        run.progress = app.append
        stats = {'model': 'fake-model', 'text': 'Done', 'usage': {'output_tokens': 7}, 'num_turns': 3, 'duration_ms': 1200,
                 'duration_api_ms': 900, 'total_cost_usd': 0.25, 'provider': 'fake', 'version': '1.0.0', 'effort': 'high'}
        def provider(name, prompt, tools, call, event, **kwargs):
            prompts.append(prompt)
            event({'type': 'ready', 'model': 'fake-model'})
            event({'type': 'tool', 'name': 'screencast_frames', 'arguments': {'asset_id': 'missing', 'start': 0, 'end': 1}})
            with self.assertRaises(ValueError):
                call('screencast_frames', {'asset_id': 'missing', 'start': 0, 'end': 1})
            event({'type': 'message', 'text': 'Looking'})
            self.assertTrue(self.fill(call, self.section_of(prompt))['valid'])
            return stats
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            run.execute('fake', model='fake-model', effort='high', timeout=60)
        trail = self.trail(run)
        self.assertEqual([e['t'] for e in trail], sorted(e['t'] for e in trail))
        first, last = trail[0], trail[-1]
        self.assertEqual({k: v for k, v in first.items() if k != 't'}, {
            'type': 'run', 'provider': 'fake', 'model': 'fake-model', 'effort': 'high', 'timeout': 60,
            'max_parallel_sections': 6, 'section_ids': ['A', 'B'],
            'instructions': f'{INSTRUCTIONS} {INSET_INSTRUCTIONS} {STRETCH_INSTRUCTIONS}',
            'transcript': '## screen (40.0 s)\n20.0-21.0 settings', 'footage_map': '',
            'coverage_plan': {'used': False, 'sha256': None, 'reason': 'No coverage.json'}})
        self.assertEqual({k: v for k, v in last.items() if k not in ('t', 'elapsed_s')},
                         {'type': 'run_end', 'status': 'committed', 'error': None, 'revision': 1, 'reuse': []})
        sessions = {e['section_id']: e for e in trail if e['type'] == 'session'}
        self.assertEqual(sorted(prompts), sorted(f"{first['instructions']}\n\nScreencast transcripts:\n{first['transcript']}"
                                                 f"\n\nContext:\n{json.dumps(sessions[sid]['context'])}" for sid in 'AB'))
        for index, sid in enumerate('AB'):
            lines = [{k: v for k, v in e.items() if k not in ('t', 'ms', 'section_id', 'context')}
                     for e in trail if e.get('section_id') == sid]
            self.assertEqual(lines, [
                {'type': 'session'}, {'type': 'phase', 'phase': 'matching'}, {'type': 'ready', 'model': 'fake-model'},
                {'type': 'tool', 'name': 'screencast_frames', 'arguments': {'asset_id': 'missing', 'start': 0, 'end': 1}},
                {'type': 'tool_result', 'name': 'screencast_frames', 'error': 'ValueError: Inspect a ready screencast source'},
                {'type': 'message', 'text': 'Looking'},
                {'type': 'tool_result', 'name': 'screencast_frames', 'reply': {'next_start': None}, 'images': [f'screen@{10*index:.1f}']},
                {'type': 'tool_result', 'name': 'section_draft',
                 'images': [f'screen@{10*index:.1f}', f'screen@{10*index + 1 - 1/30}'],
                 'reply': {'valid': True, 'errors': [], 'warnings': [], 'clips': [[30*index, 1.0]]}},
                {'type': 'emphasis_end', 'status': 'skipped', 'provider': {},
                 'warning': 'Emphasis skipped: 0 s left before the run cutoff', 'traceback': None},
                {'type': 'phase', 'phase': 'validated', 'clip_count': 1, 'effect_count': 0},
                {'type': 'session_end', 'status': 'validated', 'error': None, 'traceback': None,
                 'provider': {k: v for k, v in stats.items() if k != 'text'}}])
            self.assertTrue(all(type(e['ms']) is int for e in trail if e.get('section_id') == sid and e['type'] == 'tool_result'))
            self.assertTrue(all(e['total_sections'] == 2 for e in app if e['section_id'] == sid))
            self.assertEqual([{k: v for k, v in e.items() if k not in {'section_id', 'clips', 'total_sections'}} for e in app if e['section_id'] == sid], [
                {'phase': 'matching'}, {'type': 'ready', 'model': 'fake-model'},
                {'type': 'tool', 'name': 'screencast_frames', 'arguments': {'asset_id': 'missing', 'start': 0, 'end': 1}},
                {'type': 'message', 'text': 'Looking'}, {'phase': 'validated', 'clip_count': 1, 'effect_count': 0}])
        self.assertEqual(json.loads((run.directory / 'evidence.json').read_text())['providers'], [stats, stats])

    ZOOM = {'kind': 'zoom', 'in_s': 20, 'out_s': 24, 'rect': [.3, .3, .4, .4]}
    HIGHLIGHT = {'kind': 'highlight', 'in_s': 21, 'out_s': 23, 'rect': [.3, .3, .1, .1]}
    CROP = {'asset_id': 'screen', 'start': 21, 'end': 22, 'crop': [.2, .2, .6, .6]}
    WIDE = {'asset_id': 'screen', 'start': 15, 'end': 16, 'crop': [0, 0, 1, 1]}
    LONG = [SectionSlot('A', 0, 600, 'Long')]

    def emphasis_session(self, run, sid='A'):
        from graycut.broll_run import EmphasisSession
        from graycut.broll_timeline import _decode_clip
        session = run.sessions[sid]
        if not session.validated:
            self.draft(run)
        return EmphasisSession(session.section, [_decode_clip(c) for c in session.validated['clips']])

    def verdict(self, run, effects, crops=(CROP,), emphasis=None, tight=True):
        emphasis = emphasis or self.emphasis_session(run)
        for crop in [*crops, *({**self.CROP, 'start': e['in_s'], 'end': e['in_s'] + 1, 'crop': e['rect']}
                               for e in effects if tight and e['kind'] == 'highlight')]:
            run.call_tool(emphasis, 'screencast_frames', crop)
        effects = [{'clip_id': emphasis.clips[0].clip_id, **effect} for effect in effects]
        return run.call_tool(emphasis, 'emphasis_draft', {'effects': effects}), emphasis

    def long_run(self, frames=600, source=(10, 30), **kwargs):
        run = self.run_object(slots=[SectionSlot('A', 0, frames, 'Long')], **kwargs)
        session = run.sessions['A']
        run.call_tool(session, 'screencast_frames', {'asset_id': 'screen', 'start': 10, 'end': 30, 'fps': .5})
        self.assertTrue(run.call_tool(session, 'section_draft', {'matches': [
            {'asset_id': 'screen', 'source_in_s': source[0], 'source_out_s': source[1], 'start_frame': 0,
             'end_frame': frames, 'reason': 'Long', 'waiting': True}], 'unmatched': [], 'excluded': []})['valid'])
        return run

    @staticmethod
    def is_emphasis(prompt):
        from graycut.broll_run import EMPHASIS_INSTRUCTIONS
        return prompt.startswith(EMPHASIS_INSTRUCTIONS)

    @staticmethod
    def bare(*clip_ids):
        return ('Long enough for a zoom and without one: ' + ', '.join(clip_ids) + '. Give each a zoom unless nothing on '
                'it deserves a closer look.')

    @staticmethod
    def short(*clip_ids):
        return ('Too short to open wide and without a zoom: ' + ', '.join(clip_ids) + '. Open each already zoomed (start '
                'its zoom at the clip\'s first frame, with stays_in true) when what the narration names is small on screen, '
                'and leave it wide when the whole page is the point.')

    def test_an_effect_under_the_talking_head_turns_it_off_for_its_clip(self):
        from graycut.broll_run import save_settings
        for effect, hide, talking_head in (({**self.HIGHLIGHT, 'rect': [.85, .85, .08, .08]}, False, False),
                                           ({**self.HIGHLIGHT, 'rect': [.1, .1, .1, .1]}, False, True),
                                           ({**self.HIGHLIGHT, 'rect': [.1, .1, .1, .1]}, True, True),
                                           ({**self.ZOOM, 'rect': [.5, .5, .5, .5]}, False, False),
                                           ({**self.ZOOM, 'rect': [.1, .1, .3, .1]}, False, True),
                                           ({**self.ZOOM, 'rect': [.1, .1, .3, .1]}, True, False)):
            with self.subTest(effect=effect, hide=hide):
                save_settings(self.project, {'notes': '', 'selected_section_ids': [], 'hide_head_on_zooms': hide})
                run = self.run_object()
                def provider(name, prompt, tools, call, **kwargs):
                    if not self.is_emphasis(prompt):
                        self.assertTrue(self.draft(run)['valid'])
                        return {}
                    clip_id = json.loads(prompt.split('Context:\n')[1])['clips'][0]['clip_id']
                    call('screencast_frames', {**self.CROP, 'crop': effect['rect']})
                    reply = call('emphasis_draft', {'effects': [{**effect, 'clip_id': clip_id}]})
                    self.assertTrue(json.loads(reply['content'][0]['text'])['valid'])
                    return {}
                with patch('graycut.broll_run.run_provider', side_effect=provider):
                    result = run.execute('fake', model='fake')
                self.assertEqual([c['talking_head'] for c in result['results'][0]['clips']], [talking_head])
                self.assertEqual([(c.talking_head, len(c.effects)) for c in self.state().overlays], [(talking_head, 1)])

    def attach(self, run, drafts):
        from graycut.broll_run import EmphasisSession
        results = []
        for sid, (start_frame, effects) in drafts.items():
            clip = OverlayClip(f'broll:{run.run_id}:{sid}:0:0', 'screen', 10, 30, start_frame, 600, 1, sid, run.run_id)
            effects = [{'id': f'{run.run_id}:{sid}:{i}', 'enabled': True, **e} for i, e in enumerate(effects)]
            run.sessions[sid].emphasis = EmphasisSession(run.sessions[sid].section, [clip], effects={clip.clip_id: effects},
                                                         placed=run._placed(replace(clip, effects=effects), sid),
                                                         targets={e['id']: [*e['rect'][:2], .1, .1] for e in effects})
            results.append({'section_id': sid, 'draft': {}, 'clips': [asdict(clip)]})
        run._attach_effects(results)
        return results

    def test_a_dropped_zoom_takes_its_highlight_and_a_lone_highlight_is_checked_against_the_card(self):
        run = self.run_object(sections=self.sections, slots=[SectionSlot('A', 600, 1200, 'A'), SectionSlot('B', 0, 600, 'B')])
        results = self.attach(run, {
            'A': (600, [{'kind': 'zoom', 'in_s': 10.6, 'out_s': 14, 'rect': [.5, .5, .5, .5], 'stays_in': False},
                        {'kind': 'highlight', 'in_s': 12, 'out_s': 13, 'rect': [.6, .6, .1, .1]},
                        {'kind': 'highlight', 'in_s': 22, 'out_s': 24, 'rect': [.78, .78, .1, .1]}]),
            'B': (0, [{'kind': 'zoom', 'in_s': 28.8, 'out_s': 30, 'rect': [.25, .25, .5, .5], 'stays_in': False}])})
        self.assertEqual([(r['section_id'], r.get('dropped_effects'), [(c['talking_head'], [e['in_s'] for e in c['effects']])
                           for c in r['clips']]) for r in results],
                         [('A', 2, [(False, [22])]), ('B', None, [(True, [28.8])])])

    def test_hiding_the_head_on_zooms_leaves_clips_without_a_new_zoom_alone(self):
        from graycut.broll_run import save_settings
        save_settings(self.project, {'notes': '', 'selected_section_ids': [], 'hide_head_on_zooms': True})
        old = OverlayClip('old', 'screen', 0, 20, 1200, 600, 1, 'C', 'before', effects=[
            {'id': 'old-zoom', 'enabled': True, 'stays_in': False, **self.ZOOM, 'in_s': 5, 'out_s': 10}])
        run = self.run_object(overlays=[old], sections=self.sections,
                              slots=[SectionSlot('A', 0, 600, 'A'), SectionSlot('B', 600, 1200, 'B')])
        results = self.attach(run, {'A': (0, [{**self.ZOOM, 'stays_in': False}]), 'B': (600, [])})
        self.assertEqual([c['talking_head'] for r in results for c in r['clips']], [False, True])
        self.assertEqual([(c.clip_id, c.talking_head) for c in run.protected], [('old', True)])

    def test_a_section_without_clips_skips_the_emphasis_session(self):
        run = self.run_object()
        prompts = []
        def provider(name, prompt, tools, call, **kwargs):
            prompts.append(self.is_emphasis(prompt))
            reply = run.call_tool(run.sessions['A'], 'section_draft', {'matches': [], 'excluded': [], 'unmatched': [
                {'start_frame': 0, 'end_frame': 120, 'reason': 'Nothing'}, {'start_frame': 150, 'end_frame': 210, 'reason': 'Nothing'}]})
            self.assertTrue(reply['valid'], reply)
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            result = run.execute('fake', model='fake')
        self.assertEqual(prompts, [False])
        self.assertNotIn('emphasis_warning', result['results'][0])
        self.assertEqual([(e['status'], e['warning']) for e in self.trail(run) if e['type'] == 'emphasis_end'], [('skipped', None)])

    def test_emphasis_sees_the_saved_notes_and_the_redo_feedback(self):
        self.execute(self.run_object())
        run = self.run_object(redo=self.redo())
        run.notes = 'Use zooms and highlights actively.'
        seen = []
        def provider(name, prompt, tools, call, **kwargs):
            if not self.is_emphasis(prompt):
                self.assertTrue(self.draft(run)['valid'])
                return {}
            seen.append(json.loads(prompt.split('Context:\n')[1]))
            call('emphasis_draft', {'effects': []})
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            run.execute('fake', model='fake')
        self.assertEqual([(c['notes'], c['feedback']) for c in seen],
                         [('Use zooms and highlights actively.', self.redo()['feedback'])])

    def test_emphasis_draft_accepts_no_effects_and_a_zoom_with_a_highlight_in_its_hold(self):
        run = self.run_object()
        reply, emphasis = self.verdict(run, [])
        self.assertEqual((reply, emphasis.effects, emphasis.placed),
                         ({'valid': True, 'errors': [], 'warnings': [self.bare(emphasis.clips[0].clip_id)],
                           'effect_count': 0, 'content': []}, {}, []))
        reply, emphasis = self.verdict(run, [self.ZOOM, self.HIGHLIGHT])
        self.assertEqual({k: v for k, v in reply.items() if k != 'content'},
                         {'valid': True, 'errors': [], 'warnings': [], 'effect_count': 2})
        self.assertEqual([item['text'] if item['type'] == 'text' else
                          [round(item['data'][0], 6), [round(v, 6) for v in item['data'][1]], item['data'][2]]
                          for item in reply['content']],
                         ['Preview of effect 0, zoom', [23.966667, [.25, .25, .5, .5], []],
                          'Preview of effect 1, highlight', [22, [.2, .2, .3, .3], [[.3, .3, .1, .1]]]])
        self.assertEqual(emphasis.effects, {emphasis.clips[0].clip_id: [
            {'id': f'{run.run_id}:A:0', 'kind': 'zoom', 'in_s': 20, 'out_s': 24, 'rect': [.25, .25, .5, .5],
             'enabled': True, 'stays_in': False},
            {'id': f'{run.run_id}:A:1', 'kind': 'highlight', 'in_s': 21, 'out_s': 23, 'rect': [.3, .3, .1, .1],
             'enabled': True}]})
        self.assertEqual([(p.kind, p.start_s, p.hold_start_s, p.hold_end_s, p.end_s, round(p.amount, 2)) for p in emphasis.placed],
                         [('zoom', 0, 0, 4, 4, 2.0), ('highlight', 1, 1, 3, 3, 1.0)])
        at_the_cut = self.verdict(run, [self.ZOOM, {**self.HIGHLIGHT, 'out_s': 24}])[0]['content'][1]['data']
        self.assertEqual((round(at_the_cut[0], 6), at_the_cut[2]), (23.966667, [[.3, .3, .1, .1]]))
        reply, emphasis = self.verdict(run, [{**self.ZOOM, 'rect': [.45, .25, .05, .05]}])
        [[effect]], [placed] = emphasis.effects.values(), emphasis.placed
        self.assertEqual((reply['valid'], round(placed.amount, 6)), (True, 2))
        self.assertEqual([round(v, 6) for v in effect['rect']], [.225, .025, .5, .5])

    def test_a_highlight_on_a_text_line_is_stored_fitted_to_the_line_inside_its_zoom(self):
        page = Path(self.project) / 'page.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'gray', '-s', '1600x900', '-r', '1/40', '-i', 'pipe:0',
                        '-vf', 'fps=1', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(page)], input=text_page(230, 30).tobytes(), check=True)
        self.media['screen'] = replace(self.media['screen'], asset=replace(self.asset, path=str(page), width=1600, height=900))
        run = self.run_object()
        run.sequence = (3840, 2160)
        x0, y0, x1, y1 = WORD
        target = [(x0 + 20) / 1600, y0 / 900, (x1 - x0 - 20) / 1600, (y1 - y0) / 900]
        for effects in ([{**self.HIGHLIGHT, 'rect': target}], [{**self.ZOOM, 'rect': target}, {**self.HIGHLIGHT, 'rect': target}]):
            reply, emphasis = self.verdict(run, effects)
            self.assertTrue(reply['valid'], reply)
            stored = next(iter(emphasis.effects.values()))[-1]
            for value, edge in zip(stored['rect'], (x0 / 1600, y0 / 900, (x1 - x0) / 1600, (y1 - y0) / 900)):
                self.assertAlmostEqual(value, edge, delta=2 / 900)
            self.assertAlmostEqual(stored['pad'][1], 16.8, delta=2.4)
            self.assertEqual(emphasis.placed[-1].rect, tuple(stored['rect']))

    def test_a_clip_just_long_enough_takes_an_open_wide_zoom_and_is_named_while_it_has_none(self):
        from graycut.effect_rules import ZOOM_CLIP_S, ZOOM_WIDE_S
        enough = int(ZOOM_CLIP_S * 30 - 1e-6) + 1
        run = self.run_object(slots=[SectionSlot('A', 0, enough, 'Long'), SectionSlot('A', 100, 99 + enough, 'Short')])
        run.call_tool(run.sessions['A'], 'screencast_frames', {'asset_id': 'screen', 'start': 10, 'end': 30, 'fps': .5})
        self.assertTrue(run.call_tool(run.sessions['A'], 'section_draft', {'matches': [
            {'asset_id': 'screen', 'source_in_s': at, 'source_out_s': at + (end - start) / 30, 'start_frame': start,
             'end_frame': end, 'reason': 'Shows it'} for at, start, end in ((10, 0, enough), (20, 100, 99 + enough))],
            'unmatched': [], 'excluded': []})['valid'])
        emphasis = self.emphasis_session(run)
        open_wide = [{'kind': 'zoom', 'clip_id': c.clip_id, 'in_s': c.source_in_s + ZOOM_WIDE_S, 'rect': [.25, .25, .5, .5],
                      'stays_in': True} for c in emphasis.clips]
        reply, _ = self.verdict(run, [], [{**self.WIDE, 'start': at, 'end': at + 1} for at in (11, 21)], emphasis)
        self.assertEqual(reply['warnings'], [self.bare(emphasis.clips[0].clip_id), self.short(emphasis.clips[1].clip_id)])
        reply, _ = self.verdict(run, open_wide[:1], (), emphasis)
        self.assertEqual((reply['valid'], reply['warnings']), (True, [self.short(emphasis.clips[1].clip_id)]))
        reply, _ = self.verdict(run, open_wide[1:], (), emphasis)
        self.assertEqual((reply['valid'], 'zoom hold' in reply['errors'][0]), (False, True))

    def test_a_short_clip_is_named_while_it_has_no_zoom_unless_it_is_fast_or_cannot_hold_one(self):
        from graycut.effect_rules import LIMITS
        least = int(LIMITS['zoom']['hold_s'][0] * 30 - 1e-6) + 1
        run = self.run_object(slots=[SectionSlot('A', 0, 3 * least - 1, 'Holds a zoom, a frame too short, fast')])
        run.call_tool(run.sessions['A'], 'screencast_frames', {'asset_id': 'screen', 'start': 10, 'end': 30, 'fps': .5})
        self.assertTrue(run.call_tool(run.sessions['A'], 'section_draft', {'matches': [
            {'asset_id': 'screen', 'source_in_s': at, 'source_out_s': at + frames / 30 * speed, 'start_frame': start,
             'end_frame': start + frames, 'reason': 'Shows it', 'waiting': speed > 1}
            for at, start, frames, speed in ((10, 0, least, 1), (12, least, least - 1, 1), (14, 2 * least - 1, least, 2))],
            'unmatched': [], 'excluded': []})['valid'])
        emphasis = self.emphasis_session(run)
        opens_zoomed = [{'kind': 'zoom', 'clip_id': c.clip_id, 'in_s': c.source_in_s, 'rect': [.25, .25, .5, .5],
                         'stays_in': True} for c in emphasis.clips]
        reply, _ = self.verdict(run, [], [{**self.WIDE, 'start': at, 'end': at + 1} for at in (10, 12)], emphasis)
        self.assertEqual(reply['warnings'], [self.short(emphasis.clips[0].clip_id)])
        reply, _ = self.verdict(run, opens_zoomed[:1], (), emphasis)
        self.assertEqual((reply['valid'], reply['warnings']), (True, []))
        reply, _ = self.verdict(run, opens_zoomed[1:2], (), emphasis)
        self.assertEqual((reply['valid'], 'zoom hold' in reply['errors'][0]), (False, True))

    def test_emphasis_draft_rejects_each_bad_effect(self):
        zoom, highlight, wide = self.ZOOM, self.HIGHLIGHT, {**self.WIDE, 'start': 21, 'end': 22}
        cases = [
            ('box nobody looked at', [zoom], (),
             'Look at a frame that shows the whole box, cropped or not, at a time inside the effect before submitting'),
            ('look at a time outside the effect', [zoom], ({**self.CROP, 'start': 30, 'end': 31},), 'Look at a frame'),
            ('crop that does not contain the box', [zoom], ({**self.CROP, 'crop': [0, 0, .3, .3]},), 'Look at a frame'),
            ('rect outside the frame', [{**zoom, 'rect': [.7, .7, .5, .5]}], (wide,), 'rect must be [x, y, w, h] inside the frame'),
            ('rect a hair past the right edge', [{**highlight, 'rect': [.8, .3, .2000005, .1]}], (wide,), 'inside the frame'),
            ('rect a hair left of the frame', [{**highlight, 'rect': [-5e-7, .3, .1, .1]}], (wide,), 'inside the frame'),
            ('interval before the clip', [{**zoom, 'in_s': 19}], (wide,),
             'Interval must lie inside the clip source range 20.00-24.00 s'),
            ('interval after the clip', [{**highlight, 'out_s': 25}], (wide,), 'Interval must lie inside'),
            ('zoom target too big for 1.2x', [{**zoom, 'rect': [.1, .1, .8, .6]}], (wide,),
             'zoom target fits at 1.00x, under 1.2x; pick a smaller target or skip the zoom'),
            ('hold under 1.5 s', [{**zoom, 'in_s': 22, 'out_s': 23.8}], ({**wide, 'start': 22, 'end': 23},),
             'zoom hold 1.40 s is outside 1.5-8 s'),
            ('highlights under 10 s apart', [highlight, {**highlight, 'in_s': 22, 'out_s': 24}], ({**wide, 'start': 22, 'end': 23},),
             'effect 0: highlight starts within 10 s of another highlight'),
            ('highlight under 1 s', [{**highlight, 'out_s': 21.5}], (wide,), 'highlight length 0.50 s is outside 1-6 s'),
            ('highlight across a zoom move', [{**zoom, 'in_s': 21}, highlight], (wide,),
             'effect 1: highlight overlaps a zoom outside its hold or its rect'),
            ('highlight in the hold outside the zoom rect', [zoom, {**highlight, 'rect': [.8, .8, .1, .1]}], (wide,),
             'effect 1: highlight overlaps a zoom outside its hold or its rect'),
            ('highlight with stays_in', [{**highlight, 'stays_in': True}], (wide,), 'stays_in is a zoom-only boolean'),
            ('effect on an unknown clip', [{**zoom, 'clip_id': 'other'}], (wide,), 'clip_id of a placed clip'),
        ]
        for name, effects, crops, error in cases:
            with self.subTest(name):
                reply, _ = self.verdict(self.run_object(), effects, crops)
                self.assertEqual((reply['valid'], len(reply['errors'])), (False, 1))
                self.assertIn(error, reply['errors'][0])
        long_cases = [
            ('mid-clip hold over 8 s', [{**zoom, 'in_s': 12, 'out_s': 23}], self.WIDE, 'zoom hold 9.00 s is outside 1.5-8 s'),
            ('stays_in zoom holding under 1.5 s', [{'kind': 'zoom', 'in_s': 29, 'rect': [.25, .25, .5, .5], 'stays_in': True}],
             {**self.WIDE, 'start': 29, 'end': 30}, 'zoom hold 0.67 s is outside 1.5-8 s'),
            ('zooms that move in under 2 s apart', [{**zoom, 'in_s': 12, 'out_s': 16}, {**zoom, 'in_s': 13, 'out_s': 17}],
             self.WIDE, 'effect 0: zoom starts within 2 s of another zoom'),
            ('zooms overlapping on one clip', [{**zoom, 'in_s': 12, 'out_s': 18}, {**zoom, 'in_s': 15, 'out_s': 19}], self.WIDE,
             'a clip shows one zoom at a time'),
            ('highlight over 6 s', [{**highlight, 'in_s': 10, 'out_s': 17}], self.WIDE, 'highlight length 7.00 s is outside 1-6 s'),
        ]
        for name, effects, crop, error in long_cases:
            with self.subTest(name):
                reply, _ = self.verdict(self.long_run(), effects, (crop,))
                self.assertIn(error, reply['errors'][0])
        run = self.run_object()
        run.call_tool(run.sessions['A'], 'screencast_frames', self.CROP)
        self.assertIn('Look at a frame', self.verdict(run, [zoom], ())[0]['errors'][0])
        widescreen = self.run_object()
        widescreen.sequence = (64, 36)
        reply, _ = self.verdict(widescreen, [{**zoom, 'rect': [.1, .1, .8, .8]}], (wide,))
        self.assertEqual(reply['errors'], ['effect 0: zoom target does not fit a sequence-shaped view inside the '
                                           'frame; pick a smaller target or skip the zoom'])

    def test_a_short_zoom_hold_comes_first_and_names_the_source_seconds_that_fix_it(self):
        crops, fast = ({**self.WIDE, 'start': 14, 'end': 15}, {**self.WIDE, 'start': 27, 'end': 28}), self.long_run(frames=300)
        for effects, error, fixed in (
                ([{**self.ZOOM, 'in_s': 14, 'out_s': 18.4}, {**self.HIGHLIGHT, 'in_s': 14.6, 'out_s': 17.6}],
                 'effect 0: zoom hold 0.73 s is outside 1.5-8 s; this clip plays at 2.00x, so set out_s to at least 21.00 '
                 'for a 1.5 s hold', [{**self.ZOOM, 'in_s': 14, 'out_s': 21}, {**self.HIGHLIGHT, 'in_s': 16, 'out_s': 19}]),
                ([{**self.ZOOM, 'in_s': 26.4, 'out_s': 30}],
                 'effect 0: zoom hold 1.20 s is outside 1.5-8 s; this clip plays at 2.00x, so set in_s to at most 25.50 '
                 'for a 1.5 s hold', [{**self.ZOOM, 'in_s': 25.5, 'out_s': 30}])):
            with self.subTest(error):
                self.assertEqual(self.verdict(fast, effects, crops)[0]['errors'], [error])
                reply, emphasis = self.verdict(fast, fixed, crops)
                self.assertTrue(reply['valid'], reply)
                self.assertEqual(round(emphasis.placed[0].hold_end_s - emphasis.placed[0].hold_start_s, 6), 1.5)
        short = self.long_run(frames=87, source=(10, 12.9))
        late = {'kind': 'zoom', 'in_s': 10.8, 'rect': [.25, .25, .5, .5], 'stays_in': True}
        reply, emphasis = self.verdict(short, [late], ({**self.WIDE, 'start': 11, 'end': 12},))
        self.assertIn('zoom hold 1.40 s is outside 1.5-8 s', reply['errors'][0])
        advised = float(reply['errors'][0].split('set in_s to at most ')[1].split()[0])
        reply, emphasis = self.verdict(short, [{**late, 'in_s': advised}], (), emphasis)
        [placed] = emphasis.placed
        self.assertGreater(placed.hold_start_s, placed.start_s, 'the advised start opens already zoomed')
        self.assertAlmostEqual(placed.hold_end_s - placed.hold_start_s, 1.5, delta=.01)
        with patch('graycut.broll_run.MAX_WAITING_SPEED', 20):
            flash = self.long_run(frames=36)
        reply, _ = self.verdict(flash, [{**self.ZOOM, 'in_s': 10, 'out_s': 30}], crops[:1])
        self.assertEqual(reply['errors'], ['effect 0: zoom hold 1.20 s is outside 1.5-8 s; this clip plays at 16.67x, '
                                           'so a zoom on it holds at most 1.20 s, from in_s 10.00 to out_s 30.00; leave '
                                           'the clip wide'])
        slow, crop, at = self.long_run(frames=120, source=(301 / 30, 302 / 30)), {**self.WIDE, 'start': 10.05, 'end': 10.052}, 301 / 30
        for effect, hold, error, fixed in (({'in_s': at + .6 / 120, 'out_s': at + .9 / 120}, '0.10',
                                            f'out_s to at least {302 / 30!r}', {'in_s': at + .6 / 120, 'out_s': 302 / 30}),
                                           ({'in_s': at + 1.9 / 120, 'out_s': at + 3.9 / 120}, '1.43', 'in_s to at most 10.04',
                                            {'in_s': 10.04, 'out_s': at + 3.9 / 120})):
            with self.subTest(error):
                reply, _ = self.verdict(slow, [{**self.ZOOM, **effect}], [crop, {**crop, 'start': 10.04, 'end': 10.041}])
                self.assertEqual(reply['errors'], [f'effect 0: zoom hold {hold} s is outside 1.5-8 s; this clip plays at '
                                                   f'0.01x, so set {error} for a 1.5 s hold'])
                reply, emphasis = self.verdict(slow, [{**self.ZOOM, **fixed}], [crop])
                self.assertTrue(reply['valid'], reply)
                self.assertGreaterEqual(emphasis.placed[0].hold_end_s - emphasis.placed[0].hold_start_s, 1.5 - 1e-6)

    def test_highlight_needs_a_crop_at_most_four_times_its_box_but_a_zoom_does_not(self):
        loose = 'Inspect a crop containing the box, at most 4 times its width and height, at a time inside the effect'
        for name, effects, crop, valid in (
                ('six times wider and taller', [self.HIGHLIGHT], [.2, .2, .6, .6], False),
                ('tight width but ten times taller', [self.HIGHLIGHT], [.3, 0, .1, 1], False),
                ('four times its box', [self.HIGHLIGHT], [.25, .25, .4, .4], True),
                ('zoom seen through the whole frame', [self.ZOOM], [0, 0, 1, 1], True)):
            with self.subTest(name):
                reply, _ = self.verdict(self.run_object(), effects, ({**self.CROP, 'crop': crop},), tight=False)
                self.assertEqual(reply['valid'], valid, reply['errors'])
                if not valid:
                    self.assertIn(loose, reply['errors'][0])
        reply, _ = self.verdict(self.run_object(), [{**self.ZOOM, 'rect': [.4, .4, .1, .1]}], (self.WIDE, self.CROP), tight=False)
        self.assertTrue(reply['valid'], reply['errors'])
        whole_frame = {k: v for k, v in self.CROP.items() if k != 'crop'}
        for effect, valid in ((self.ZOOM, True), (self.HIGHLIGHT, False)):
            with self.subTest('look without a crop', kind=effect['kind']):
                reply, _ = self.verdict(self.run_object(), [effect], (whole_frame,), tight=False)
                self.assertEqual(reply['valid'], valid, reply['errors'])

    def test_box_content_must_stay_still_over_the_drawn_window(self):
        self.still.side_effect = lambda asset, rect, start, end, cancel: 22.449 if rect == self.HIGHLIGHT['rect'] else None
        reply, emphasis = self.verdict(self.run_object(), [self.ZOOM, self.HIGHLIGHT])
        self.assertEqual(reply, {'valid': False, 'errors': [
            'effect 1: Content inside the box changes at 22.44 s; end the effect before then or pick a still moment']})
        self.assertEqual(emphasis.effects, None)
        self.assertEqual([(c.args[0].id, *c.args[1:4]) for c in self.still.call_args_list],
                         [('screen', [.3, .3, .1, .1], 21, 23)])
        self.still.side_effect = lambda asset, rect, start, end, cancel: 23 if start <= 23 <= end else None
        held = {'kind': 'zoom', 'in_s': 20, 'rect': [.25, .25, .5, .5], 'stays_in': True}
        for effect, errors in ((held, []), ({**held, 'stays_in': False, 'out_s': 26}, [
                'effect 0: Content inside the box changes at 23.00 s; end the effect before then or pick a still moment'])):
            with self.subTest(stays_in=effect['stays_in']):
                reply, _ = self.verdict(self.long_run(), [effect], ({**self.WIDE, 'start': 20, 'end': 21},))
                self.assertEqual(reply['errors'], errors)

    def test_a_zoom_that_holds_to_the_cut_may_sit_on_content_that_changes_and_the_prompt_says_so(self):
        from graycut.broll_run import EMPHASIS_INSTRUCTIONS
        self.still.return_value = 22.241
        held = {'kind': 'zoom', 'in_s': 20.6, 'rect': [.25, .25, .5, .5], 'stays_in': True}
        for effect in (held, {**held, 'stays_in': False, 'out_s': 22.1}):
            with self.subTest(effect=effect):
                reply, _ = self.verdict(self.run_object(), [effect], ({**self.WIDE, 'start': 21, 'end': 22},))
                self.assertEqual((reply['valid'], reply['errors']), (True, []))
        self.assertIn('A zoom that holds to the cut has no such rule', EMPHASIS_INSTRUCTIONS)
        self.assertNotIn('keeps moving', EMPHASIS_INSTRUCTIONS)

    def test_a_zoom_that_holds_to_the_cut_is_previewed_at_its_last_frame_and_another_mid_hold(self):
        for name, effect, at in (('holds to the cut', {'in_s': 12, 'stays_in': True}, 30 - 1 / 30),
                                 ('moves back out', {'in_s': 12, 'out_s': 16}, 14)):
            with self.subTest(name):
                reply, emphasis = self.verdict(self.long_run(), [{'kind': 'zoom', 'rect': [.25, .25, .5, .5], **effect}],
                                               (self.WIDE,))
                self.assertEqual((reply['valid'], round(emphasis.inspected[-1]['time'], 6)), (True, round(at, 6)))

    def test_a_clip_that_continues_a_short_zoomed_clip_may_open_zoomed_too(self):
        run = self.run_object(slots=[SectionSlot('A', 0, 177, 'Short, then the same recording goes on')])
        run.call_tool(run.sessions['A'], 'screencast_frames', {'asset_id': 'screen', 'start': 10, 'end': 30, 'fps': .5})
        self.assertTrue(run.call_tool(run.sessions['A'], 'section_draft', {'matches': [
            {'asset_id': 'screen', 'source_in_s': at, 'source_out_s': until, 'start_frame': start, 'end_frame': end,
             'reason': 'Shows it'} for at, until, start, end in ((10, 11.9, 0, 57), (11.9, 15.9, 57, 177))],
            'unmatched': [], 'excluded': []})['valid'])
        emphasis = self.emphasis_session(run)
        opens_zoomed = [{'kind': 'zoom', 'clip_id': c.clip_id, 'in_s': c.source_in_s, 'rect': [.25, .25, .5, .5],
                         'stays_in': True} for c in emphasis.clips]
        reply, _ = self.verdict(run, opens_zoomed, [{**self.WIDE, 'start': at, 'end': at + 1} for at in (10, 12)], emphasis)
        self.assertEqual((reply['valid'], reply['errors']), (True, []))
        self.assertEqual([p.hold_start_s for p in emphasis.placed], [0, 1.9])

    def test_the_zoom_warning_skips_fast_clips_and_does_not_count_a_highlight_as_a_zoom(self):
        self.assertEqual(self.verdict(self.long_run(frames=300), [], ())[0]['warnings'], [])
        reply, emphasis = self.verdict(self.run_object(), [self.HIGHLIGHT])
        self.assertEqual((reply['valid'], reply['warnings']), (True, [self.bare(emphasis.clips[0].clip_id)]))

    def talking_heads_emphasis_sees(self):
        run, seen = self.run_object(), []
        match = {'asset_id': 'screen', 'source_in_s': 20, 'source_out_s': 22, 'start_frame': 0, 'end_frame': 60,
                 'reason': 'Shows settings'}
        hidden = {**match, 'source_in_s': 22, 'source_out_s': 24, 'start_frame': 60, 'end_frame': 120,
                  'talking_head': False, 'talking_head_off_reason': 'The read-out code fills that corner'}
        def provider(name, prompt, tools, call, **kwargs):
            if not self.is_emphasis(prompt):
                self.assertTrue(self.draft(run, [match, hidden])['valid'])
                return {}
            seen.extend(c['talking_head'] for c in json.loads(prompt.split('Context:\n')[1])['clips'])
            call('emphasis_draft', {'effects': []})
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            run.execute('fake', model='fake')
        return seen

    def test_emphasis_sees_which_clips_show_the_talking_head(self):
        self.assertEqual(self.talking_heads_emphasis_sees(), [True, False])

    def test_emphasis_sees_no_talking_head_when_the_project_leaves_it_out(self):
        from graycut.broll_run import save_settings
        save_settings(self.project, {'notes': '', 'selected_section_ids': [], 'include_talking_head': False})
        self.assertEqual(self.talking_heads_emphasis_sees(), [False, False])

    def test_stillness_samples_the_window_the_zoom_is_drawn_over(self):
        retimed = self.run_object(slots=self.LONG)
        session = retimed.sessions['A']
        retimed.call_tool(session, 'screencast_frames', {'asset_id': 'screen', 'start': 10, 'end': 26, 'fps': .5})
        self.assertTrue(retimed.call_tool(session, 'section_draft', {'matches': [
            {'asset_id': 'screen', 'source_in_s': 10, 'source_out_s': 25, 'start_frame': 150, 'end_frame': 450,
             'reason': 'Long', 'waiting': True}], 'unmatched': [{'start_frame': 0, 'end_frame': 150, 'reason': 'Intro'},
                                               {'start_frame': 450, 'end_frame': 600, 'reason': 'Outro'}],
            'excluded': []})['valid'])
        for name, run, zoom, window in (
                ('in 0.3 s after the clip start', self.long_run(), (10.3, 14), (10, 14)),
                ('mid-clip', self.long_run(), (15, 19), (15, 19)),
                ('retimed, in 0.3 s after the clip start', retimed, (10.45, 14.5), (10, 14.5))):
            with self.subTest(name):
                self.still.reset_mock()
                reply, _ = self.verdict(run, [{'kind': 'zoom', 'in_s': zoom[0], 'out_s': zoom[1], 'rect': [.3, .3, .4, .4]}],
                                        ({**self.WIDE, 'start': zoom[0], 'end': zoom[0] + 1},))
                self.assertTrue(reply['valid'], reply)
                [call] = self.still.call_args_list
                self.assertEqual((call.args[1], *(round(t, 6) for t in call.args[2:4])), ([.3, .3, .4, .4], *window))

    def test_a_rejected_revision_keeps_the_last_valid_draft(self):
        run, replies = self.run_object(), []
        def provider(name, prompt, tools, call, **kwargs):
            if not self.is_emphasis(prompt):
                self.assertTrue(self.draft(run)['valid'])
                return {}
            clip_id = json.loads(prompt.split('Context:\n')[1])['clips'][0]['clip_id']
            call('screencast_frames', {**self.CROP, 'crop': self.HIGHLIGHT['rect']})
            for effect in (self.HIGHLIGHT, {**self.HIGHLIGHT, 'out_s': 21.5}):
                reply = call('emphasis_draft', {'effects': [{**effect, 'clip_id': clip_id}]})
                replies.append((json.loads(reply['content'][0]['text'])['valid'], [i['type'] for i in reply['content'][1:]]))
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            result = run.execute('fake', model='fake')
        self.assertEqual(replies, [(True, ['text', 'image']), (False, [])])
        self.assertNotIn('emphasis_warning', result['results'][0])
        self.assertEqual([[(e['id'], e['out_s']) for e in c['effects']] for c in result['results'][0]['clips']],
                         [[(f'{run.run_id}:A:0', 23)]])

    def test_stays_in_zoom_holds_to_the_clip_end_without_a_maximum(self):
        reply, emphasis = self.verdict(self.long_run(), [{'kind': 'zoom', 'in_s': 10, 'rect': [.25, .25, .5, .5],
                                                          'stays_in': True}], (self.WIDE,))
        self.assertTrue(reply['valid'])
        effect, placed = next(iter(emphasis.effects.values()))[0], emphasis.placed[0]
        self.assertEqual((effect['out_s'], effect['stays_in']), (30, True))
        self.assertEqual((placed.hold_start_s, placed.hold_end_s, placed.end_s), (0, 20, 20))

    def test_zoom_snapped_to_both_cuts_holds_the_whole_clip_without_a_maximum(self):
        reply, emphasis = self.verdict(self.long_run(), [{'kind': 'zoom', 'in_s': 10.1, 'out_s': 29.8,
                                                          'rect': [.3, .3, .4, .4]}], (self.WIDE,))
        self.assertTrue(reply['valid'], reply)
        effect, placed = next(iter(emphasis.effects.values()))[0], emphasis.placed[0]
        self.assertEqual((effect['out_s'], effect['stays_in']), (29.8, False))
        self.assertEqual((placed.start_s, placed.hold_start_s, placed.hold_end_s, placed.end_s), (0, 0, 20, 20))

    def test_new_highlight_must_fit_a_protected_zoom_hold_and_rect(self):
        run = self.run_object()
        protected = OverlayClip('protected', 'screen', 20, 24, 0, 120, 1, effects=[
            {'id': 'pz', 'kind': 'zoom', 'in_s': 20.8, 'out_s': 24, 'rect': [.25, .25, .5, .5], 'enabled': True,
             'stays_in': False}])
        run.placed_protected = run._placed(protected)
        wide, inside = {**self.WIDE, 'start': 22, 'end': 23}, {**self.HIGHLIGHT, 'in_s': 22}
        for name, highlight, valid in (('across the move', {**self.HIGHLIGHT, 'in_s': 20, 'out_s': 22}, False),
                                       ('outside the rect', {**inside, 'rect': [.8, .8, .1, .1]}, False),
                                       ('inside the hold and rect', inside, True)):
            with self.subTest(name):
                reply, _ = self.verdict(run, [highlight], (wide,))
                self.assertEqual(reply['valid'], valid)
                if not valid:
                    self.assertIn('highlight overlaps a zoom outside its hold or its rect', reply['errors'][0])
        run.placed_protected = run._placed(replace(protected, effects=[{**protected.effects[0], 'enabled': False}]))
        self.assertEqual(run.placed_protected, [])

    def test_each_validated_section_runs_one_emphasis_session_with_the_whole_script(self):
        run, prompts = self.three(), []
        def provider(name, prompt, tools, call, **kwargs):
            sid = self.section_of(prompt)
            if not self.is_emphasis(prompt):
                self.assertTrue(self.fill(call, sid)['valid'])
                return {}
            self.assertEqual([t['name'] for t in tools], ['screencast_frames', 'emphasis_draft'])
            context = json.loads(prompt.split('Context:\n')[1])
            prompts.append((sid, prompt.split('Script:\n')[1].split('\n\nContext:\n')[0],
                            [(c['clip_id'], c['start_frame'], c['end_frame'], c['speed'], c['talking_head'])
                             for c in context['clips']],
                            context['existing_effects'], context['narration_words'], context['sequence']))
            self.assertEqual(json.loads(call('emphasis_draft', {'effects': []})['content'][0]['text']),
                             {'valid': True, 'errors': [], 'warnings': [], 'effect_count': 0})
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            result = run.execute('fake', model='fake')
        self.assertEqual(sorted(prompts), [(sid, '# Demo\nOpen settings and save.',
                                            [(f'broll:{run.run_id}:{sid}:0:0', 30 * i, 30 * i + 30, 1.0, True)], [], '',
                                            [32, 32])
                                           for i, sid in enumerate('ABC')])
        self.assertEqual([(r['section_id'], 'emphasis_warning' in r, [c['effects'] for c in r['clips']]) for r in result['results']],
                         [(sid, False, [[]]) for sid in 'ABC'])

    def test_emphasis_gets_the_clicks_of_each_clip_only_when_there_are_some(self):
        from graycut.broll_run import EMPHASIS_INSTRUCTIONS
        from graycut.focusee import CLICK_INSTRUCTIONS
        text = '\n\nScript:\n# Demo\nOpen settings and save.\n\nContext:\n{'
        saved = Path(self.project) / 'cache' / 'clicks' / f'{self.asset.sha256}.json'
        def emphasize():
            run, prompts = self.three(), {}
            def provider(name, prompt, tools, call, **kwargs):
                sid = self.section_of(prompt)
                if self.emphasis(prompt, call):
                    prompts[sid] = prompt
                else:
                    self.assertTrue(self.fill(call, sid)['valid'])
                return {}
            with patch('graycut.broll_run.run_provider', side_effect=provider):
                run.execute('fake', model='fake')
            sent = {sid: json.loads(prompt.split('Context:\n')[1])['clips'][0] for sid, prompt in prompts.items()}
            self.assertEqual(sent, {e['section_id']: e['context']['clips'][0] for e in self.trail(run)
                                    if e['type'] == 'emphasis'})
            return prompts, sent
        prompts, clips = emphasize()
        for sid in 'ABC':
            self.assertTrue(prompts[sid].startswith(EMPHASIS_INSTRUCTIONS + text))
            self.assertEqual(set(clips[sid]), {'clip_id', 'asset_id', 'source_in_s', 'source_out_s', 'start_frame',
                                               'end_frame', 'speed', 'talking_head'})
        saved.parent.mkdir(parents=True)
        saved.write_text(json.dumps([[5, .1, .1], [10.2, .5, .5], [10.6, .51, .5], [20.5, .7, .2]]))
        prompts, clips = emphasize()
        self.assertTrue(all(p.startswith(EMPHASIS_INSTRUCTIONS + CLICK_INSTRUCTIONS + text) for p in prompts.values()))
        self.assertEqual({sid: clip.get('clicks') for sid, clip in clips.items()},
                         {'A': None, 'B': [[10.2, .5, .5]], 'C': [[20.5, .7, .2]]})

    def test_emphasis_error_and_timeout_keep_the_section_clips_with_a_warning(self):
        run, budgets = self.three(), {}
        def provider(name, prompt, tools, call, cancel, timeout, **kwargs):
            sid = self.section_of(prompt)
            if not self.is_emphasis(prompt):
                self.assertTrue(self.fill(call, sid)['valid'])
                return {}
            budgets[sid] = (timeout, cancel is run.cancel)
            if sid == 'B':
                raise RuntimeError('Emphasis B failed')
            if sid == 'C':
                raise TimeoutError('AI provider deadline exceeded')
            clip_id = json.loads(prompt.split('Context:\n')[1])['clips'][0]['clip_id']
            call('screencast_frames', {'asset_id': 'screen', 'start': 0, 'end': 1, 'crop': [.25, .25, .2, .2]})
            reply = call('emphasis_draft', {'effects': [{'clip_id': clip_id, 'kind': 'highlight', 'in_s': 0, 'out_s': 1,
                                                         'rect': [.3, .3, .1, .1]}]})
            self.assertTrue(json.loads(reply['content'][0]['text'])['valid'])
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            result = run.execute('fake', model='fake')
        self.assertFalse(run.cancel.cancelled())
        self.assertEqual(set(budgets), set('ABC'))
        self.assertTrue(all(3500 < budget <= 3540 and not shared for budget, shared in budgets.values()), budgets)
        op = load_history(self.project).ops[0]
        self.assertEqual([(r['section_id'], r.get('emphasis_warning'), [[e['id'] for e in c['effects']] for c in r['clips']])
                          for r in op['results']],
                         [('A', None, [[f'{run.run_id}:A:0']]), ('B', 'RuntimeError: Emphasis B failed', [[]]),
                          ('C', 'TimeoutError: AI provider deadline exceeded', [[]])])
        self.assertEqual(result['results'], op['results'])
        self.assertEqual({e['section_id']: e['status'] for e in self.trail(run) if e['type'] == 'emphasis_end'},
                         {'A': 'validated', 'B': 'failed', 'C': 'failed'})
        self.assertEqual([c.effects for c in self.state().overlays], [[{
            'id': f'{run.run_id}:A:0', 'kind': 'highlight', 'in_s': 0, 'out_s': 1, 'rect': [.3, .3, .1, .1],
            'enabled': True}], [], []])

    def test_validated_effects_survive_a_later_provider_error(self):
        for error in (PermissionError(1, 'Operation not permitted'), TimeoutError('Provider deadline exceeded')):
            with self.subTest(error=error):
                run = self.long_run()
                def provider(name, prompt, tools, call, **kwargs):
                    if not self.is_emphasis(prompt):
                        return {}
                    clip_id = json.loads(prompt.split('Context:\n')[1])['clips'][0]['clip_id']
                    call('screencast_frames', {'asset_id': 'screen', 'start': 10, 'end': 11, 'crop': [0, 0, 1, 1]})
                    effect = {'clip_id': clip_id, 'kind': 'zoom', 'in_s': 10, 'out_s': 14, 'rect': [.25, .25, .5, .5]}
                    self.assertTrue(json.loads(call('emphasis_draft', {'effects': [effect]})['content'][0]['text'])['valid'])
                    self.assertFalse(json.loads(call('emphasis_draft', {'effects': [{**effect, 'out_s': 50}]})[
                        'content'][0]['text'])['valid'])
                    raise error
                with patch('graycut.broll_run.run_provider', side_effect=provider):
                    result = run.execute('fake', model='fake')
                self.assertEqual([e['kind'] for c in result['results'][0]['clips'] for e in c['effects']], ['zoom'])
                self.assertIn(type(error).__name__, result['results'][0]['emphasis_warning'])
                self.assertEqual([e['kind'] for c in self.state().overlays for e in c.effects], ['zoom'])
                end = next(e for e in self.trail(run) if e['type'] == 'emphasis_end')
                self.assertEqual(end['status'], 'partial')
                self.assertIn(type(error).__name__, end['traceback'])

    def test_gentle_zooms_can_start_ten_seconds_apart(self):
        run = self.long_run()
        effects = [{'kind': 'zoom', 'in_s': t, 'out_s': t + 4, 'rect': [.18, .18, .64, .64]} for t in (10, 20)]
        reply, emphasis = self.verdict(run, effects, ({**self.WIDE, 'start': 10, 'end': 21},))
        self.assertTrue(reply['valid'], reply)
        self.assertEqual([round(p.amount, 2) for p in emphasis.placed], [1.25, 1.25])

    def test_user_cancel_during_emphasis_cancels_the_run_and_keeps_the_timeline(self):
        run, stopped, inside = self.three(), [], threading.Barrier(3, timeout=5)
        def provider(name, prompt, tools, call, cancel, **kwargs):
            sid = self.section_of(prompt)
            if not self.is_emphasis(prompt):
                self.assertTrue(self.fill(call, sid)['valid'])
                return {}
            inside.wait()
            if sid == 'A':
                run.cancel.cancel()
            try:
                for _ in range(500):
                    cancel.check()
                    time.sleep(0.01)
            except Cancelled:
                stopped.append(sid)
                raise
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            with self.assertRaises(Cancelled):
                run.execute('fake', model='fake')
        self.assertEqual(sorted(stopped), ['A', 'B', 'C'])
        self.assertEqual(load_history(self.project), EditHistory())
        trail = self.trail(run)
        self.assertEqual((trail[-1]['type'], trail[-1]['status']), ('run_end', 'cancelled'))
        self.assertEqual({e['status'] for e in trail if e['type'] == 'session_end'}, {'cancelled'})

    def test_short_deadline_skips_emphasis_with_a_warning_and_still_commits(self):
        for timeout, skipped in ((85, True), (100, False)):
            with self.subTest(timeout=timeout):
                run, budgets = self.three(), []
                def provider(name, prompt, tools, call, **kwargs):
                    if self.is_emphasis(prompt):
                        budgets.append(kwargs['timeout'])
                        call('emphasis_draft', {'effects': []})
                        return {}
                    self.assertTrue(self.fill(call, self.section_of(prompt))['valid'])
                    return {}
                with patch('graycut.broll_run.run_provider', side_effect=provider):
                    result = run.execute('fake', model='fake', timeout=timeout)
                warnings = [r.get('emphasis_warning') for r in result['results']]
                if skipped:
                    self.assertEqual(budgets, [])
                    for warning in warnings:
                        self.assertRegex(warning, r'^Emphasis skipped: 2\d s left before the run cutoff$')
                else:
                    self.assertEqual(warnings, [None] * 3)
                    self.assertTrue(all(35 < budget <= 40 for budget in budgets), budgets)
                self.assertEqual(load_history(self.project).ops[-1]['section_ids'], ['A', 'B', 'C'])

    def long_provider(self, starts):
        def provider(name, prompt, tools, call, **kwargs):
            sid = self.section_of(prompt)
            context = json.loads(prompt.split('Context:\n')[1])
            if not self.is_emphasis(prompt):
                slot = context['slots'][0]
                call('screencast_frames', {'asset_id': 'screen', 'start': 10, 'end': 30, 'fps': .5})
                reply = call('section_draft', {'matches': [{'asset_id': 'screen', 'source_in_s': 10, 'source_out_s': 30,
                    'start_frame': slot['start_frame'], 'end_frame': slot['end_frame'], 'reason': 'Long'}],
                    'unmatched': [], 'excluded': []})
                self.assertTrue(json.loads(reply['content'][0]['text'])['valid'])
                return {}
            call('screencast_frames', {'asset_id': 'screen', 'start': 10, 'end': 30, 'fps': .5, 'crop': [0, 0, 1, 1]})
            for in_s in starts[sid]:
                reply = call('emphasis_draft', {'effects': [{'clip_id': context['clips'][0]['clip_id'], 'kind': 'highlight',
                                                             'in_s': in_s, 'out_s': in_s + 4, 'rect': [.25, .25, .5, .5]}]})
                self.replies.append((sid, in_s, json.loads(reply['content'][0]['text'])))
            return {}
        self.replies = []
        return provider

    def test_cross_section_pass_drops_only_the_later_new_effect(self):
        run = self.run_object(sections=self.sections, slots=[SectionSlot('A', 0, 600, 'A'), SectionSlot('B', 600, 1200, 'B')])
        highlight = {'kind': 'highlight', 'rect': [.25, .25, .5, .5]}
        results = self.attach(run, {'A': (0, [{**highlight, 'in_s': 24, 'out_s': 28}]),
                                    'B': (600, [{**highlight, 'in_s': 10, 'out_s': 14}])})
        self.assertEqual([(r['section_id'], r.get('dropped_effects'), [[e['id'] for e in c['effects']] for c in r['clips']])
                          for r in results], [('A', None, [[f'{run.run_id}:A:0']]), ('B', 1, [[]])])

    @patch('graycut.broll_run.MAX_SCREENCAST_RUN_S', 60)
    def test_a_draft_hears_about_a_clash_with_another_sections_effect_and_can_move_its_own(self):
        run = self.run_object(sections=self.sections, slots=[SectionSlot('A', 0, 600, 'A'), SectionSlot('B', 600, 1200, 'B')])
        provider, placed = self.long_provider({'A': [24], 'B': [10, 16]}), threading.Event()
        def ordered(name, prompt, tools, call, **kwargs):
            second = self.is_emphasis(prompt) and self.section_of(prompt) == 'B'
            if second:
                self.assertTrue(placed.wait(5))
            result = provider(name, prompt, tools, call, **kwargs)
            if self.is_emphasis(prompt) and not second:
                placed.set()
            return result
        with patch('graycut.broll_run.run_provider', side_effect=ordered):
            result = run.execute('fake', model='fake')
        self.assertEqual([(sid, in_s, reply['errors']) for sid, in_s, reply in self.replies], [
            ('A', 24, []),
            ('B', 10, ['effect 0: highlight starts within 10 s of another highlight, which another section placed at '
                       '14.00 s output time']),
            ('B', 16, [])])
        self.assertEqual([(r['section_id'], r.get('dropped_effects'), len(r['clips'][0]['effects'])) for r in result['results']],
                         [('A', None, 1), ('B', None, 1)])

    def test_cross_section_pass_lets_protected_effects_win_regardless_of_order(self):
        from graycut.broll_run import EmphasisSession
        protected = OverlayClip('protected', 'screen', 10, 14, 1800, 120, 1, effects=[
            {'id': 'ph', 'kind': 'highlight', 'in_s': 10, 'out_s': 14, 'rect': [.25, .25, .5, .5], 'enabled': True}])
        run = self.run_object([protected], slots=[SectionSlot('A', 1650, 1770, 'A')])
        clip = OverlayClip(f'broll:{run.run_id}:A:0:0', 'screen', 10, 14, 1650, 120, 1, 'A', run.run_id)
        effect = {'id': f'{run.run_id}:A:0', 'kind': 'highlight', 'in_s': 10, 'out_s': 14, 'rect': [.25, .25, .5, .5],
                  'enabled': True}
        run.sessions['A'].emphasis = EmphasisSession(run.sessions['A'].section, [clip], effects={clip.clip_id: [effect]},
                                                     placed=run._placed(replace(clip, effects=[effect]), 'A'))
        results = [{'section_id': 'A', 'draft': {}, 'clips': [asdict(clip)]}]
        run._attach_effects(results)
        self.assertEqual((results[0]['dropped_effects'], results[0]['clips'][0]['effects']), (1, []))
        self.assertEqual(run.placed_protected[0].start_s, 60)

    @patch('graycut.broll_run.MAX_SCREENCAST_RUN_S', 60)
    def test_redo_keeps_the_neighbour_effects_and_drops_only_its_own_conflict(self):
        self.slots = [SectionSlot('A', 0, 600, 'A'), SectionSlot('B', 600, 1200, 'B')]
        run = self.run_object(sections=self.sections)
        with patch('graycut.broll_run.run_provider', side_effect=self.long_provider({'A': [10], 'B': [10]})):
            run.execute('fake', model='fake')
        before = self.state().overlays
        self.assertEqual([[e['id'] for e in c.effects] for c in before], [[f'{run.run_id}:A:0'], [f'{run.run_id}:B:0']])
        redo = self.run_object(before, sections=self.sections[:1], slots=self.slots[:1], redo=self.redo())
        with patch('graycut.broll_run.run_provider', side_effect=self.long_provider({'A': [24, 10]})):
            redo.execute('fake', model='fake')
        self.assertEqual([(in_s, reply['valid'], reply['errors']) for _, in_s, reply in self.replies],
                         [(24, False, ['effect 0: highlight starts within 10 s of another highlight']), (10, True, [])])
        after = self.state().overlays
        self.assertEqual(after[1], before[1])
        self.assertEqual((after[0].owner_section_id, after[0].run_id, [e['id'] for e in after[0].effects]),
                         ('A', redo.run_id, [f'{redo.run_id}:A:0']))


if __name__ == '__main__':
    unittest.main()
