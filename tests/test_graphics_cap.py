import hashlib
import json
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from graycut.broll_run import RECORD_INSTRUCTIONS, plan_project
from graycut.broll_sections import parse_sections
from graycut.edits import load_history
from graycut.script_norm import normalize_script
from graycut.visual_brief import (GRAPHICS_CAP, estimate_times, graphics_seconds, narration_seconds, over_cap,
                                  parse_plan, render_brief)
from test_plan_coverage_cli import bundle, cli
from test_plan_coverage_rpc import PARAMS, opened

LINE = 'Alpha beta gamma delta alpha beta gamma delta alpha beta gamma delta alpha beta gamma delta.'
SCRIPT = f'# One\n\n{LINE} {LINE} {LINE} {LINE} {LINE}\n\n# Two\n\n{LINE} {LINE} {LINE} {LINE} {LINE}\n'
ADVICE = ('Keep the graphics that explain a concept, schema, diagram or number best, turn the others into unmatched '
          'intervals or weak matches (with a record request where real footage could be recorded), and submit again.')
BUDGET = {'cap_percent': 30.0, 'allowed_s': 16.1}


class GraphicsCapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = temp.name
        bundle(self.project)
        self.script, self.coverage = Path(self.project) / 'script.md', Path(self.project) / 'coverage.json'
        self.script.write_text(SCRIPT)
        self.replies, self.prompts = {'One': [], 'Two': []}, []

    def submit(self, call, context, graphics=0, **changed):
        spans = [{'start_frame': s['start_frame'], 'end_frame': s['end_frame']} for s in context['slots']]
        draft = {'matches': [], 'excluded': [], 'unmatched': [{**s, 'reason': 'Face'} for s in spans[graphics:]],
                 'graphics': [{**s, 'reason': 'Concept', 'mode': 'full', 'idea': 'Diagram', **changed}
                              for s in spans[:graphics]]}
        reply = json.loads(call('section_draft', draft)['content'][0]['text'])
        self.replies[context['section']['title']].append(reply)
        return reply

    def face(self, call, context):
        self.assertTrue(self.submit(call, context)['valid'])

    @contextmanager
    def stubbed(self, stubs, parallel=1):
        def provider(name, prompt, tools, call, **options):
            self.prompts.append(prompt)
            context = json.loads(prompt.split('Context:\n')[1])
            stubs[context['section']['title']](call, context)
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=provider), \
                patch('graycut.broll_run.MAX_PARALLEL_SECTIONS', parallel):
            yield

    def plan(self, stubs, parallel=1, **options):
        with self.stubbed(stubs, parallel):
            return plan_project(self.project, 'fake', 'fake', **options)

    def command(self, stubs, *extra):
        with self.stubbed(stubs):
            return cli('plan-coverage', '--project', self.project, '--provider', 'fake', '--model', 'fake', *extra)

    def saved(self):
        script = self.script.read_bytes()
        spans = normalize_script(script.decode())[0]
        times = estimate_times(parse_sections(script.decode(), spans), spans)
        plan = parse_plan(json.loads(self.coverage.read_text()), script, set(times))
        return graphics_seconds(plan, times), GRAPHICS_CAP * narration_seconds(times)

    def verdicts(self):
        return ''.join('G' if passage['verdict'] == 'motion_graphics' else '.'
                       for passage in json.loads(self.coverage.read_text())['passages'])

    def test_a_draft_over_the_cap_is_refused_with_the_share_and_the_corrected_draft_is_accepted(self):
        def one(call, context):
            self.submit(call, context, 4)
            self.submit(call, context, 2)

        def two(call, context):
            self.submit(call, context, 2)
            self.submit(call, context)

        plan = self.plan({'One': one, 'Two': two})
        over, fits = self.replies['One']
        self.assertEqual((over['valid'], over['errors']), (False, [{'section_id': 'section:0', 'error': (
            'Graphics would cover 40.0% of the narration (21.4 s of 53.6 s); the cap is 30.0% (16.1 s). Other sections '
            f'hold 0.0 s, so this section may hold at most 16.1 s and this draft has 21.4 s. {ADVICE}')}]))
        self.assertEqual(over['graphics'], {**BUDGET, 'other_sections_s': 0.0, 'this_section_s': 21.4, 'room_s': 16.1,
                                            'percent': 40.0})
        self.assertEqual((fits['valid'], fits['errors'], fits['graphics']), (True, [], {
            **BUDGET, 'other_sections_s': 0.0, 'this_section_s': 10.7, 'room_s': 16.1, 'percent': 20.0}))
        beside, none = self.replies['Two']
        self.assertEqual((beside['valid'], beside['errors'][0]['error']), (False, (
            'Graphics would cover 40.0% of the narration (21.4 s of 53.6 s); the cap is 30.0% (16.1 s). Other sections '
            f'hold 10.7 s, so this section may hold at most 5.4 s and this draft has 10.7 s. {ADVICE}')))
        self.assertEqual((none['valid'], none['graphics']), (True, {
            **BUDGET, 'other_sections_s': 10.7, 'this_section_s': 0.0, 'room_s': 5.4, 'percent': 20.0}))
        seconds, allowed = self.saved()
        self.assertAlmostEqual(seconds, 10.72)
        self.assertFalse(over_cap(seconds, allowed))
        self.assertEqual(self.verdicts(), 'GG........')
        self.assertEqual((plan['graphics'], plan['cut_short']), ({'seconds': 10.72, 'narration_s': 53.6, 'cap': 0.3}, 0))
        self.assertEqual(set(json.loads(self.coverage.read_text())), {'schema_version', 'script_sha256', 'passages', 'run_id', 'section_runs'})

    def test_a_graphic_counts_by_whole_sentences_the_way_the_plan_file_gives_verdicts(self):
        def split(call, context, graphic_frames):
            draft = {'matches': [], 'excluded': [], 'unmatched': [], 'graphics': []}
            for slot in context['slots']:
                lo, hi = slot['start_frame'], slot['end_frame']
                draft['graphics'].append({'start_frame': lo, 'end_frame': lo + graphic_frames * 4, 'reason': 'Concept',
                                          'mode': 'overlay', 'under': 'talking_head', 'idea': 'Badge'})
                draft['unmatched'].append({'start_frame': lo + graphic_frames * 4, 'end_frame': hi, 'reason': 'Face'})
            return json.loads(call('section_draft', draft)['content'][0]['text'])

        seen = []

        def one(call, context):
            seen.append(split(call, context, 30))
            seen.append(split(call, context, 10))

        plan = self.plan({'One': one, 'Two': self.face})
        most, least = seen
        self.assertEqual((most['valid'], most['graphics']['this_section_s']), (False, 26.8))
        self.assertEqual((least['valid'], least['graphics']['this_section_s']), (True, 0.0))
        self.assertEqual((self.verdicts(), plan['graphics']['seconds']), ('..........', 0.0))

    def test_two_sessions_side_by_side_never_hold_more_than_the_cap_together(self):
        start, last = threading.Barrier(2, timeout=30), threading.Barrier(2, timeout=30)

        def stub(call, context):
            self.face(call, context)
            start.wait()
            for _ in range(40):
                self.submit(call, context, 2)
                self.submit(call, context)
            last.wait()
            if not self.submit(call, context, 2)['valid']:
                self.face(call, context)

        plan = self.plan({'One': stub, 'Two': stub}, parallel=6)
        for reply in [*self.replies['One'], *self.replies['Two']]:
            numbers = reply['graphics']
            held = numbers['other_sections_s'] + numbers['this_section_s']
            self.assertEqual(reply['valid'], held <= numbers['allowed_s'] + 0.05, reply)
        self.assertEqual(sorted(replies[-1]['graphics']['this_section_s'] for replies in self.replies.values()),
                         [0.0, 10.7])
        self.assertEqual(plan['graphics']['seconds'], 10.72)
        self.assertIn(self.verdicts(), ('GG........', '.....GG...'))

    def test_a_session_that_ends_on_a_cap_refusal_keeps_its_accepted_draft_and_its_seconds_stay_held(self):
        def one(call, context):
            self.submit(call, context, 2)
            self.submit(call, context, 4)
            call('context_files', {})

        def two(call, context):
            self.submit(call, context)
            self.submit(call, context, 2)
            self.submit(call, context, 1)

        code, out, err = self.command({'One': one, 'Two': two})
        self.assertEqual(code, 0, err)
        self.assertEqual([reply['valid'] for reply in self.replies['One']], [True, False])
        first, over, at_the_cap = self.replies['Two']
        self.assertEqual(first['graphics'], {**BUDGET, 'other_sections_s': 10.7, 'this_section_s': 0.0, 'room_s': 5.4,
                                             'percent': 20.0})
        self.assertEqual((over['valid'], at_the_cap['valid'], at_the_cap['graphics']['percent']), (False, True, 30.0))
        self.assertEqual(out, f'{self.coverage}\nGraphics: 16.1 s of 53.6 s narration, 30.0% (cap 30%)\n'
                              'Cut short: 1 section kept an earlier draft\n'
                              'Record list: 0 recordings for 0.0 s of narration\n')
        self.assertEqual(self.verdicts(), 'GG...G....')
        seconds, allowed = self.saved()
        self.assertFalse(over_cap(seconds, allowed))
        [log] = Path(self.project, 'broll', 'runs').glob('*/events.jsonl')
        ends = {event['section_id']: event for event in map(json.loads, log.read_text().splitlines())
                if event['type'] == 'session_end'}
        self.assertEqual((ends['section:0']['status'], ends['section:1']['status']), ('stopped_early', 'validated'))
        self.assertTrue(ends['section:0']['error'].startswith('Graphics would cover 40.0% of the narration'))

    def test_the_plan_request_reports_the_share_and_the_cut_short_section(self):
        def one(call, context):
            self.submit(call, context, 2)
            self.submit(call, context, 4)

        server, _ = opened(self.project)
        with self.stubbed({'One': one, 'Two': self.face}):
            result = server._plan_coverage(PARAMS)
        self.assertEqual((result['graphics'], result['cut_short']),
                         ({'seconds': 10.72, 'narration_s': 53.6, 'cap': 0.3}, 1))
        stopped = load_history(self.project).ops[-1]['results'][0]['stopped_early']
        self.assertTrue(stopped.startswith('Graphics would cover 40.0% of the narration'), stopped)
        self.assertIn('- BUILD runs below: 11 s, 20.0%.', Path(result['brief_path']).read_text())

    def test_a_session_that_ends_on_another_refusal_or_with_no_accepted_draft_fails_the_run(self):
        def first_draft_over(call, context):
            self.submit(call, context, 4)

        def another_reason(call, context):
            self.submit(call, context, 2)
            self.assertFalse(self.submit(call, context, 4)['valid'])
            broken = self.submit(call, context, 1, mode='sideways')
            self.assertFalse(broken['valid'])
            self.assertNotIn('graphics', broken)

        def malformed(call, context):
            self.submit(call, context, 2)
            self.assertFalse(self.submit(call, context, 4)['valid'])
            with self.assertRaisesRegex(ValueError, 'Draft requires'):
                call('section_draft', {'matches': []})

        for one in (first_draft_over, another_reason, malformed):
            with self.assertRaisesRegex(ValueError, 'Provider ended without a validated section draft'):
                self.plan({'One': one, 'Two': self.face})
            self.assertFalse(self.coverage.exists())

    def test_a_model_call_that_breaks_after_a_cap_refusal_keeps_the_accepted_draft(self):
        def one(call, context):
            self.submit(call, context, 2)
            self.assertFalse(self.submit(call, context, 4)['valid'])
            raise RuntimeError('Connection reset')

        plan = self.plan({'One': one, 'Two': self.face})
        self.assertEqual((plan['cut_short'], plan['graphics']['seconds'], self.verdicts()), (1, 10.72, 'GG........'))

    def test_planning_one_section_counts_the_graphics_kept_in_the_others(self):
        self.plan({'One': lambda call, context: self.submit(call, context, 2), 'Two': self.face})
        kept = json.loads(self.coverage.read_text())['passages'][:5]
        self.replies['Two'].clear()

        def two(call, context):
            self.submit(call, context)
            self.submit(call, context, 2)
            self.submit(call, context, 1)

        plan = self.plan({'Two': two}, section_ids=['section:1'])
        first, over, fits = self.replies['Two']
        self.assertEqual(first['graphics'], {**BUDGET, 'other_sections_s': 10.7, 'this_section_s': 0.0, 'room_s': 5.4,
                                             'percent': 20.0})
        self.assertEqual([first['valid'], over['valid'], fits['valid']], [True, False, True])
        self.assertEqual(plan['passages'][:5], kept)
        self.assertEqual((self.verdicts(), plan['graphics']['seconds']), ('GG...G....', 16.08))
        seconds, allowed = self.saved()
        self.assertFalse(over_cap(seconds, allowed))

    def test_kept_passages_over_the_cap_let_only_drafts_without_graphics_pass_and_the_brief_refuses(self):
        self.plan({'One': self.face, 'Two': self.face})
        data = json.loads(self.coverage.read_text())
        for passage in data['passages'][:4]:
            passage.update(verdict='motion_graphics', mode='full', idea='Diagram')
        self.coverage.write_text(json.dumps(data))
        self.replies['Two'].clear()

        def two(call, context):
            self.submit(call, context, 1)
            self.submit(call, context)

        code, out, err = self.command({'Two': two}, '--sections', 'section:1')
        self.assertEqual((code, err.splitlines()[-1]), (2, (
            'coverage.json was written, but the brief and the record list were not: coverage plan: graphics are 40.0% '
            'of the narration, over the 30% cap; plan coverage again. Plan every section again, without --sections.')))
        self.assertEqual([path.name for path in Path(self.project).glob('*.md')], ['script.md'])
        over, none = self.replies['Two']
        self.assertEqual((over['valid'], none['valid'], none['graphics']), (False, True, {
            **BUDGET, 'other_sections_s': 21.4, 'this_section_s': 0.0, 'room_s': 0.0, 'percent': 40.0}))
        self.assertEqual(out.splitlines()[1:], ['Graphics: 21.4 s of 53.6 s narration, 40.0% (cap 30%)'])
        with self.assertRaisesRegex(ValueError, 'graphics are 40.0% of the narration, over the 30% cap'):
            render_brief(self.script.read_bytes(), json.loads(self.coverage.read_text()))

    def test_an_older_plan_with_a_sentence_outside_every_section_is_dropped_instead_of_counted(self):
        script = 'Before any heading.\n\n' + SCRIPT
        self.script.write_text(script)
        self.coverage.write_text(json.dumps({
            'schema_version': 1, 'script_sha256': hashlib.sha256(script.encode()).hexdigest(),
            'passages': [{'span_id': 0, 'verdict': 'motion_graphics', 'reason': 'Changed by hand'}]}))
        plan = self.plan({'Two': self.face}, section_ids=['section:1'])
        self.assertEqual([passage['span_id'] for passage in plan['passages']], [6, 7, 8, 9, 10])
        self.assertEqual(self.replies['Two'][0]['graphics']['other_sections_s'], 0.0)

    def test_the_plan_prompt_states_the_budget_and_shows_the_script_with_its_hints_in_place(self):
        hinted = SCRIPT.replace('\n\n# Two', '\n\n<!-- Visual: draw the flow as a diagram. -->\n\n# Two')
        self.script.write_text(hinted)
        self.plan({'One': self.face, 'Two': self.face})
        self.assertEqual(len(self.prompts), 2)
        for prompt in self.prompts:
            self.assertIn('Graphics may cover at most 30% of the narration of the whole video, counted over all '
                          'sections together: 16 s of 54 s. Every reply to a valid draft reports graphics', prompt)
            self.assertIn('HTML comments in the script are the creator\'s production notes. When a note asks for a '
                          'graphic, plan a graphics interval over the sentences it describes; those come first under '
                          f'the cap. {RECORD_INSTRUCTIONS}\n\nScript:\n{hinted}\n\nScreencast transcripts:\n', prompt)


if __name__ == '__main__':
    unittest.main()
