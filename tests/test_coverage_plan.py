import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from broll_fixtures import tiny_media
from graycut import broll_media
from graycut.broll_run import (EMPHASIS_INSTRUCTIONS, INSET_INSTRUCTIONS, PLAN_INSTRUCTIONS, RECORD_INSTRUCTIONS,
                               BrollRun, plan_coverage, plan_inputs, plan_project)
from graycut.broll_sections import ScriptSection
from graycut.broll_timeline import OverlayClip
from graycut.cancel import CancelToken, Cancelled
from graycut.edits import EditHistory, load_history, save_history
from graycut.visual_brief import RECORD_SHAPE
from test_plan_coverage_cli import bundle, scripted

SHA = 'f' * 64
SCRIPT = '# Hook\nOpen settings. Save it.\n\n# Demo\nHere is the schema. Thanks for watching.'
RECORD = {'kind': 'page', 'where': 'https://github.com/rtk-ai/rtk/releases/tag/v1.0.0',
          'what': 'Show the release notes for the rules file.'}
RECORD_PLACE = 'Only an unmatched interval or a weak match may carry record'
RECORD_URL = ('record of kind page needs a full URL in where, such as https://github.com/owner/repo; '
              'drop the record if you cannot name the page')


class CoveragePlanTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = temp.name
        self.entry = broll_media.register_media([tiny_media(self.project)], 'screencast', {}, 30)[0]
        self.aid = self.entry.asset.id
        status = {'readiness': 'ready', 'cache_key': 'ready', 'words': [
            {'idx': 0, 'asset_id': self.aid, 'start': 0.5, 'end': 1, 'text': 'settings', 'confidence': 1}]}
        self.enterContext(patch('graycut.broll_run.screencast_status', side_effect=lambda *a: dict(status)))
        self.sections = [ScriptSection('hook', 'Hook', 0, [0, 1], {0: 'Open settings.', 1: 'Save it.'}),
                         ScriptSection('demo', 'Demo', 1, [2, 3], {2: 'Here is the schema.', 3: 'Thanks for watching.'})]
        self.slots, self.words = plan_inputs(self.sections, {0: (0, 1), 1: (1, 2), 2: (2, 3), 3: (3, 4)})

    def run_object(self, cancel=None, replaces=None):
        return BrollRun(self.project, self.sections, self.slots, {self.aid: self.entry}, [], load_history(self.project),
                        '', cancel or CancelToken(), lambda event: None, sequence=(32, 32), words=self.words,
                        script=SCRIPT, plan=True, replaces=replaces)

    def plan(self, provider, cancel=None, replaces=None):
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            return plan_coverage(self.run_object(cancel, replaces), SHA, 'fake', model='fake')

    @staticmethod
    def section_of(prompt):
        return json.loads(prompt.split('Context:\n')[1])['section']['id']

    @staticmethod
    def submit(call, **draft):
        reply = call('section_draft', {'matches': [], 'unmatched': [], 'excluded': [], 'graphics': [], **draft})
        return json.loads(reply['content'][0]['text'])

    def match(self, lo, hi, source_in, source_out, reason, **extra):
        return {'asset_id': self.aid, 'source_in_s': source_in, 'source_out_s': source_out,
                'start_frame': lo, 'end_frame': hi, 'reason': reason, **extra}

    def face(self, call, lo, hi):
        self.assertTrue(self.submit(call, unmatched=[{'start_frame': lo, 'end_frame': hi, 'reason': 'Face'}])['valid'])

    def coverage_file(self):
        return Path(self.project) / 'coverage.json'

    def test_plan_inputs_make_one_slot_and_one_word_per_sentence(self):
        self.assertEqual([(s.section_id, s.start_frame, s.end_frame, s.text) for s in self.slots], [
            ('hook', 0, 30, 'Open settings.'), ('hook', 30, 60, 'Save it.'),
            ('demo', 60, 90, 'Here is the schema.'), ('demo', 90, 120, 'Thanks for watching.')])
        self.assertEqual([(round(w['start_ms'] * 30 / 1000), round(w['end_ms'] * 30 / 1000), w['text'], w['span_id'])
                          for w in self.words], [(s.start_frame, s.end_frame, s.text, i) for i, s in enumerate(self.slots)])
        with self.assertRaisesRegex(ValueError, 'Span 1 needs a positive time range'):
            plan_inputs(self.sections[:1], {0: (0, 1.5), 1: (1, 2)})

    def mixed(self, name, prompt, tools, call, **kwargs):
        if self.section_of(prompt) == 'hook':
            verdict = self.submit(call, graphics=[{'start_frame': 0, 'end_frame': 30, 'reason': 'Hook promise',
                                                   'mode': 'overlay', 'under': 'talking_head',
                                                   'idea': 'Title card beside the face'}],
                                  unmatched=[{'start_frame': 30, 'end_frame': 60, 'reason': 'Speaks to the viewer'}])
        else:
            call('screencast_frames', {'asset_id': self.aid, 'start': 0, 'end': 2})
            verdict = self.submit(call, matches=[
                self.match(60, 90, 0, 1, 'Shows the schema'),
                self.match(90, 120, 1, 2, 'Roughly fits', confidence='weak')])
        self.assertTrue(verdict['valid'], verdict)
        return {}

    def test_a_plan_without_the_commit_opt_in_writes_coverage_per_span_and_leaves_the_edit_alone(self):
        manual = OverlayClip('manual', self.aid, 0, 1, 30, 30, 1)
        save_history(self.project, EditHistory().append({'kind': 'overlay_place', 'clip': asdict(manual)}), 0)
        before = (Path(self.project) / 'edits.json').read_bytes()
        coverage = self.plan(self.mixed)
        self.assertRegex(coverage['run_id'], r'^[a-f0-9]{32}$')
        self.assertEqual(coverage, {'schema_version': 1, 'script_sha256': SHA, 'run_id': coverage['run_id'],
                                    'section_runs': dict.fromkeys(['hook', 'demo'], coverage['run_id']), 'passages': [
            {'span_id': 0, 'verdict': 'motion_graphics', 'reason': 'Hook promise', 'mode': 'overlay',
             'idea': 'Title card beside the face', 'under': 'talking_head'},
            {'span_id': 1, 'verdict': 'talking_head', 'reason': 'Speaks to the viewer'},
            {'span_id': 2, 'verdict': 'screencast', 'reason': 'Shows the schema', 'asset': self.aid,
             'source_in_s': 0, 'source_out_s': 1},
            {'span_id': 3, 'verdict': 'weak', 'reason': 'Roughly fits', 'asset': self.aid,
             'source_in_s': 1, 'source_out_s': 2}]})
        self.assertEqual(json.loads(self.coverage_file().read_text()), coverage)
        self.assertEqual((Path(self.project) / 'edits.json').read_bytes(), before)
        self.assertFalse(list(Path(self.project, 'broll', 'runs').glob('*/result.json')))

    def test_a_committed_plan_also_clears_listed_owners_without_feeding_them_to_coverage(self):
        file_only = self.plan(self.mixed)
        coverage = self.plan(self.mixed, replaces=['demo', 'gone'])
        self.assertNotEqual(coverage['run_id'], file_only['run_id'])
        self.assertEqual(coverage['section_runs'], dict.fromkeys(['hook', 'demo'], coverage['run_id']))
        self.assertEqual({**coverage, 'run_id': file_only['run_id'], 'section_runs': file_only['section_runs']}, file_only)
        history = load_history(self.project)
        self.assertEqual(len(history.ops), 1)
        op = history.ops[0]
        self.assertEqual((op['kind'], op['section_ids']), ('broll_replace', ['hook', 'demo', 'gone']))
        self.assertEqual([r['section_id'] for r in op['results']], ['hook', 'demo', 'gone'])
        self.assertEqual(op['results'][-1], {'section_id': 'gone', 'clips': []})
        self.assertEqual([(c['owner_section_id'], c['start_frame'], c['duration_frames']) for c in op['clips']],
                         [('demo', 60, 30), ('demo', 90, 30)])
        [result] = Path(self.project, 'broll', 'runs').glob('*/result.json')
        self.assertEqual(json.loads(result.read_text()), {k: v for k, v in op.items() if k != 'id'})

    def test_graphics_need_a_mode_and_an_idea_and_the_provider_can_resubmit(self):
        replies = []
        def provider(name, prompt, tools, call, **kwargs):
            if self.section_of(prompt) == 'demo':
                self.face(call, 60, 120)
                return {}
            graphic = {'start_frame': 0, 'end_frame': 60, 'reason': 'Explain the idea'}
            for bad in ({}, {'mode': 'overlay'}, {'idea': 'Chart'}, {'mode': 'sideways', 'idea': 'Chart'},
                        {'mode': 'full', 'idea': '  '}):
                replies.append(self.submit(call, graphics=[{**graphic, **bad}]))
            replies.append(self.submit(call, graphics=[{**graphic, 'mode': 'full', 'idea': 'Animated chart'}]))
            return {}
        coverage = self.plan(provider)
        for reply in replies[:-1]:
            self.assertFalse(reply['valid'])
            self.assertEqual(reply['errors'][0]['error'],
                             'graphics 0 0-60: Graphics need a mode of full or overlay and an idea')
        self.assertTrue(replies[-1]['valid'])
        self.assertEqual([(p['verdict'], p.get('mode'), p.get('idea')) for p in coverage['passages']][:2],
                         [('motion_graphics', 'full', 'Animated chart')] * 2)

    def test_an_overlay_graphic_must_say_what_is_under_it(self):
        replies = []
        def provider(name, prompt, tools, call, **kwargs):
            if self.section_of(prompt) == 'hook':
                self.face(call, 0, 60)
                return {}
            graphic = {'start_frame': 60, 'end_frame': 120, 'reason': 'Explain the idea', 'idea': 'Badge'}
            for bad in ({'mode': 'overlay'}, {'mode': 'overlay', 'under': 'desk'}):
                replies.append(self.submit(call, graphics=[{**graphic, **bad}]))
            replies.append(self.submit(call, graphics=[{**graphic, 'mode': 'overlay', 'under': 'screencast'}]))
            return {}
        passages = self.plan(provider)['passages']
        for reply in replies[:-1]:
            self.assertEqual((reply['valid'], reply['errors'][0]['error']), (False, (
                'graphics 0 60-120: Overlay graphics need under: talking_head for a card beside the big talking '
                'head, or screencast for a card over footage that stays visible')))
        self.assertTrue(replies[-1]['valid'], replies[-1])
        self.assertEqual([(p['verdict'], p.get('mode'), p.get('under')) for p in passages[2:]],
                         [('motion_graphics', 'overlay', 'screencast')] * 2)

    def test_a_full_screen_graphic_drops_an_under(self):
        def provider(name, prompt, tools, call, **kwargs):
            if self.section_of(prompt) == 'hook':
                self.assertTrue(self.submit(call, graphics=[{'start_frame': 0, 'end_frame': 60, 'reason': 'Chart',
                                                             'mode': 'full', 'under': 'talking_head',
                                                             'idea': 'Chart'}])['valid'])
            else:
                self.face(call, 60, 120)
            return {}
        passages = self.plan(provider)['passages']
        self.assertFalse(any('under' in p for p in passages), passages)

    def test_refs_must_name_an_inspected_uncropped_frame_of_a_ready_screencast(self):
        replies = []
        graphic = {'start_frame': 0, 'end_frame': 60, 'reason': 'Mascot', 'mode': 'full', 'idea': 'Cloud mascot'}
        def provider(name, prompt, tools, call, **kwargs):
            if self.section_of(prompt) == 'demo':
                self.face(call, 60, 120)
                return {}
            call('screencast_frames', {'asset_id': self.aid, 'start': 2, 'end': 3, 'crop': [0, 0, 0.5, 0.5]})
            call('screencast_frames', {'asset_id': self.aid, 'start': 0, 'end': 1})
            for refs in ([{'asset_id': self.aid, 'source_s': 2.5}], [{'asset_id': 'other', 'source_s': 0.5}],
                         [{'asset_id': self.aid, 'source_s': 9}], [{'asset_id': self.aid}],
                         [{'asset_id': self.aid, 'source_s': 0.5}] * 5):
                replies.append(self.submit(call, graphics=[{**graphic, 'refs': refs}]))
            replies.append(self.submit(call, graphics=[{**graphic, 'refs': [{'asset_id': self.aid, 'source_s': 0.456}]}]))
            return {}
        passages = self.plan(provider)['passages']
        self.assertEqual([reply['errors'][0]['error'] for reply in replies[:-1]], [
            f'graphics 0 0-60: Inspect the whole frame at {self.aid} 2.50 s with screencast_frames, without a crop, '
            'before naming it in refs',
            'graphics 0 0-60: A ref needs the asset_id of a ready screencast and a source_s inside it',
            'graphics 0 0-60: A ref needs the asset_id of a ready screencast and a source_s inside it',
            'graphics 0 0-60: A ref needs the asset_id of a ready screencast and a source_s inside it',
            'graphics 0 0-60: A graphic takes at most 4 refs'])
        self.assertTrue(replies[-1]['valid'], replies[-1])
        self.assertEqual(passages[0], {'span_id': 0, 'verdict': 'motion_graphics', 'reason': 'Mascot', 'mode': 'full',
                                       'idea': 'Cloud mascot', 'refs': [{'asset_id': self.aid, 'source_s': 0.46}],
                                       'end_span_id': 1})
        self.assertNotIn('refs', passages[1])
        self.assertEqual(json.loads(self.coverage_file().read_text())['passages'][0], passages[0])

    def test_plan_prompt_states_the_owner_rules_without_inset_or_emphasis(self):
        prompts, tools_seen = [], []
        def provider(name, prompt, tools, call, **kwargs):
            prompts.append(prompt)
            tools_seen.append(tools)
            if self.section_of(prompt) == 'hook':
                self.face(call, 0, 60)
            else:
                call('screencast_frames', {'asset_id': self.aid, 'start': 0, 'end': 2})
                self.assertTrue(self.submit(call, matches=[self.match(60, 120, 0, 2, 'Shows the schema')])['valid'])
            return {}
        self.plan(provider)
        self.assertEqual(len(prompts), 2)
        self.assertFalse(any(prompt.startswith(EMPHASIS_INSTRUCTIONS) for prompt in prompts))
        for prompt in prompts:
            self.assertIn(f'{PLAN_INSTRUCTIONS} {RECORD_INSTRUCTIONS}\n\nScript:\n{SCRIPT}', prompt)
            self.assertNotIn(INSET_INSTRUCTIONS, prompt)
            self.assertNotIn('zoom', prompt)
        for rule in ('The first section (the hook) and the last section are normally the big talking head',
                     'overlay beside the talking head or full screen', 'Middle sections are screencast first',
                     'only for a concept, schema, diagram, or number', 'is not by itself a reason for graphics',
                     'under talking_head for a card beside the big talking head in the hook, the last section, or '
                     'where notes ask for graphics on the talking head',
                     'under screencast for a card over footage in a middle section',
                     'add refs with the asset_id and source_s of an inspected whole frame that shows it'):
            self.assertIn(rule, PLAN_INSTRUCTIONS)
        draft = next(tool for tool in tools_seen[0] if tool['name'] == 'section_draft')['inputSchema']['properties']
        graphic = draft['graphics']['items']
        self.assertEqual((graphic['properties']['under']['enum'], graphic['properties']['refs']['maxItems'],
                          graphic['required']), (['talking_head', 'screencast'], 4,
                                                 ['start_frame', 'end_frame', 'reason', 'mode', 'idea']))
        self.assertEqual(set(draft), {'matches', 'unmatched', 'excluded', 'graphics'})
        self.assertEqual(set(draft['matches']['items']['properties']) & {'confidence', 'talking_head'}, {'confidence'})
        self.assertEqual([kind for kind, item in draft.items() if 'record' in item['items']['properties']],
                         ['matches', 'unmatched'])
        record = draft['unmatched']['items']['properties']['record']
        self.assertEqual((record['properties']['kind']['enum'], record['required']),
                         (['page', 'terminal', 'app'], ['kind', 'where', 'what']))
        for words in ('for page a full URL', 'if you cannot name the exact place, add no record',
                      'Never write a general wish'):
            self.assertIn(words, RECORD_INSTRUCTIONS)

    def test_a_record_request_lands_on_the_weak_and_talking_head_sentences_it_was_asked_for(self):
        app = {'kind': 'app', 'where': ' The Gray Cut, timeline ', 'what': 'Drag a clip by its body.\n'}

        def provider(name, prompt, tools, call, **kwargs):
            if self.section_of(prompt) == 'hook':
                verdict = self.submit(call, unmatched=[
                    {'start_frame': 0, 'end_frame': 30, 'reason': 'No footage', 'record': RECORD},
                    {'start_frame': 30, 'end_frame': 40, 'reason': 'A small part', 'record': RECORD},
                    {'start_frame': 40, 'end_frame': 60, 'reason': 'Speaks to the viewer', 'record': None}])
            else:
                call('screencast_frames', {'asset_id': self.aid, 'start': 0, 'end': 2})
                verdict = self.submit(call, matches=[
                    self.match(60, 90, 0, 1, 'Roughly fits', confidence='weak', record=app),
                    self.match(90, 120, 1, 2, 'Shows the end')])
            self.assertTrue(verdict['valid'], verdict)
            return {}
        passages = self.plan(provider)['passages']
        self.assertEqual(passages, [
            {'span_id': 0, 'verdict': 'talking_head', 'reason': 'No footage', 'record': RECORD},
            {'span_id': 1, 'verdict': 'talking_head', 'reason': 'Speaks to the viewer'},
            {'span_id': 2, 'verdict': 'weak', 'reason': 'Roughly fits', 'asset': self.aid, 'source_in_s': 0,
             'source_out_s': 1, 'record': {'kind': 'app', 'where': 'The Gray Cut, timeline',
                                           'what': 'Drag a clip by its body.'}},
            {'span_id': 3, 'verdict': 'screencast', 'reason': 'Shows the end', 'asset': self.aid, 'source_in_s': 1,
             'source_out_s': 2}])
        self.assertEqual(json.loads(self.coverage_file().read_text())['passages'], passages)

    def test_a_record_in_the_wrong_place_or_shape_is_refused_with_its_message(self):
        whole = {'start_frame': 0, 'end_frame': 60, 'reason': 'No footage'}
        cases = [
            ('graphics', {**whole, 'mode': 'full', 'idea': 'Chart', 'record': RECORD}, RECORD_PLACE),
            ('excluded', {**whole, 'record': RECORD}, RECORD_PLACE),
            ('matches', self.match(0, 60, 0, 2, 'Shows it', record=RECORD), RECORD_PLACE),
            ('matches', self.match(0, 60, 0, 2, 'Shows it', confidence='confident', record=RECORD), RECORD_PLACE),
            *(('unmatched', {**whole, 'record': record}, RECORD_SHAPE) for record in (
                'the RTK release page', {'kind': 'page', 'where': RECORD['where']}, {**RECORD, 'kind': 'website'},
                {**RECORD, 'note': 'Extra'}, {**RECORD, 'what': 'Open the page.\nThen scroll.'},
                {**RECORD, 'what': '  '}, {**RECORD, 'what': 7}, {**RECORD, 'what': '\ud800'},
                {**RECORD, 'where': RECORD['where'] + 'x' * 300})),
            ('unmatched', {**whole, 'record': {**RECORD, 'where': 'github.com/rtk-ai/rtk'}}, RECORD_URL),
            ('unmatched', {**whole, 'record': {**RECORD, 'where': 'the RTK website'}}, RECORD_URL),
            *(('unmatched', {**whole, 'record': {**RECORD, 'where': url}}, RECORD_URL)
              for url in ('https:///missing-host', 'https://#fragment', 'https://[broken', 'https://host:bad')),
            ('matches', self.match(0, 60, 0, 2, 'Roughly', confidence='weak', record={**RECORD, 'where': 'RTK'}),
             RECORD_URL)]
        replies = []

        def provider(name, prompt, tools, call, **kwargs):
            if self.section_of(prompt) == 'demo':
                self.face(call, 60, 120)
                return {}
            call('screencast_frames', {'asset_id': self.aid, 'start': 0, 'end': 2})
            for kind, item, _ in cases:
                replies.append(self.submit(call, **{kind: [item]}))
            terminal = {'kind': 'terminal', 'where': 'rtk gain --history', 'what': 'Run it and show the savings.'}
            replies.append(self.submit(call, unmatched=[{**whole, 'record': terminal}]))
            return {}
        passages = self.plan(provider)['passages']
        self.assertEqual(RECORD_SHAPE, 'record needs kind (page, terminal or app), where and what; where and what '
                                       'are one line each, not empty and at most 300 characters')
        for (kind, _, message), reply in zip(cases, replies):
            self.assertEqual((reply['valid'], reply['errors']), (
                False, [{'section_id': 'hook', 'error': f'{kind} 0 0-60: {message}'}]), (kind, message))
        self.assertTrue(replies[-1]['valid'], replies[-1])
        self.assertEqual([p.get('record', {}).get('where') for p in passages], ['rtk gain --history'] * 2 + [None] * 2)

    def test_a_sentence_split_between_two_intervals_takes_the_majority_verdict(self):
        def provider(name, prompt, tools, call, **kwargs):
            if self.section_of(prompt) == 'hook':
                verdict = self.submit(call, graphics=[{'start_frame': 0, 'end_frame': 40, 'reason': 'Diagram',
                                                       'mode': 'full', 'idea': 'Flow diagram'}],
                                      unmatched=[{'start_frame': 40, 'end_frame': 60, 'reason': 'Face'}])
            else:
                call('screencast_frames', {'asset_id': self.aid, 'start': 0, 'end': 3})
                verdict = self.submit(call, unmatched=[{'start_frame': 60, 'end_frame': 70, 'reason': 'Face'}],
                                      matches=[{**self.match(70, 120, 0, 2.5, 'Shows the schema'), 'waiting': True}])
            self.assertTrue(verdict['valid'], verdict)
            return {}
        passages = self.plan(provider)['passages']
        self.assertEqual([(p['verdict'], p['reason']) for p in passages], [
            ('motion_graphics', 'Diagram'), ('talking_head', 'Face'),
            ('screencast', 'Shows the schema'), ('screencast', 'Shows the schema')])
        self.assertEqual([(p['source_in_s'], p['source_out_s']) for p in passages[2:]], [(0, 1), (1, 2.5)])

    def test_a_late_provider_error_keeps_a_valid_draft_without_matches(self):
        def provider(name, prompt, tools, call, **kwargs):
            if self.section_of(prompt) == 'hook':
                self.assertTrue(self.submit(call, graphics=[{'start_frame': 0, 'end_frame': 60, 'reason': 'Promise',
                                                             'mode': 'overlay', 'under': 'talking_head',
                                                             'idea': 'Title card'}])['valid'])
            else:
                self.face(call, 60, 120)
            raise RuntimeError('Connection reset')
        passages = self.plan(provider)['passages']
        self.assertEqual([p['verdict'] for p in passages],
                         ['motion_graphics', 'motion_graphics', 'talking_head', 'talking_head'])

    def test_a_failed_or_cancelled_section_writes_no_coverage(self):
        for failure in ('failed', 'cancelled'):
            cancel = CancelToken()
            def provider(name, prompt, tools, call, **kwargs):
                if self.section_of(prompt) == 'hook':
                    self.face(call, 0, 60)
                    return {}
                if failure == 'cancelled':
                    cancel.cancel()
                    return {}
                raise RuntimeError('Provider failed')
            with self.assertRaises(RuntimeError if failure == 'failed' else Cancelled):
                self.plan(provider, cancel)
            self.assertFalse(self.coverage_file().exists())


class PlanProjectTests(unittest.TestCase):
    def test_plan_project_without_the_opt_in_writes_no_history(self):
        with tempfile.TemporaryDirectory() as directory:
            aid = bundle(directory)
            before = (Path(directory) / 'edits.json').read_bytes()
            with patch('graycut.broll_run.run_provider', side_effect=scripted(aid, [])):
                plan_project(directory, 'fake', 'fake')
            self.assertTrue((Path(directory) / 'coverage.json').is_file())
            self.assertEqual((Path(directory) / 'edits.json').read_bytes(), before)
            self.assertFalse(list(Path(directory, 'broll', 'runs').glob('*/result.json')))


if __name__ == '__main__':
    unittest.main()
