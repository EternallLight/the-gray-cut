import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from broll_fixtures import tiny_media
from graycut.broll_media import _screencast_identity
from graycut.broll_sections import section_slots
from graycut.broll_run import COVERAGE_PLAN_INSTRUCTIONS, SEED_INSTRUCTIONS, STRETCH_INSTRUCTIONS, result_path
from graycut.edits import load_history
from graycut.ingest import external_asset, ingest
from graycut.models import EditSegment, SpokenToken
from graycut.script_norm import normalize_script
from graycut.server import Server, _text_sha
from graycut.words import CorrectedWord

SCRIPT = ('# Hook\nOpen settings. Skip this.\n\n<!-- Visual: draw the flow as a diagram. -->\n\n'
          '# Demo\nSave changes.\n# Finish\nClose settings.')
CUT = {0: (0, 2, [(0.2, 0.9), (1.0, 1.8)]), 2: (5, 6.5, [(5.1, 5.6), (5.7, 6.4)]), 3: (8, 9, [(8.0, 8.5), (8.5, 9.0)])}


class PlanSeededFillTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.take = tiny_media(self.root, 'take.mp4')
        self.screen = tiny_media(self.root, 'screen.mp4', color='red')
        self.other = tiny_media(self.root, 'other.mp4', color='green')
        self.script = self.root / 'script.md'
        self.script.write_text(SCRIPT)
        self.asset = ingest([self.take], self.root / 'take-cache')[0]
        self.screen_id = external_asset(self.screen, 30).id
        self.server = Server(io.StringIO())
        self.enterContext(patch('graycut.server.build_segments', side_effect=self.build))
        self.contexts, self.prompts, self.cut, self.weak, self.pace = {}, [], dict(CUT), set(), 1
        self.hold = {'mode': 'full'}
        self.open(self.server, 'project', [self.take])

    def open(self, server, name, inputs):
        (self.root / name).mkdir(exist_ok=True)
        (self.root / name / 'project.json').write_text('{}')
        server.m_project_open({'project': str(self.root / name), 'inputs': inputs, 'script': str(self.script),
                               'media': [{'path': self.screen, 'role': 'screencast'},
                                         {'path': self.other, 'role': 'screencast'}]})
        server._align()
        return server

    def build(self, *args, **kwargs):
        spans, tokens = normalize_script(self.script.read_text())
        base = [EditSegment(self.asset.id, span_id, lo, hi, 0, 0, 1, seg_id=str(span_id))
                for span_id, (lo, hi, _) in self.cut.items()]
        words = [CorrectedWord(token.idx, self.asset.id, span.span_id, start, end,
                               span.text[token.char_lo:token.char_hi], token.char_lo, token.char_hi)
                 for span in spans if span.span_id in self.cut
                 for token, (start, end) in zip(tokens[span.lo:span.hi], self.cut[span.span_id][2])]
        spoken = [SpokenToken(word.idx, self.asset.id, word.start, word.end, word.text, 1) for word in words]
        state = SimpleNamespace(assets=[self.asset], by_id={self.asset.id: self.asset},
                                spoken_by_asset={self.asset.id: spoken}, corrected={self.asset.id: words},
                                regions_by_asset={}, tokens=tokens, script_sha=_text_sha(self.script.read_text()), spans=spans, attempts=[])
        return state, base, {s.span_id: s for s in spans}, {}, {}

    def provider(self, provider, prompt, tools, call, **kwargs):
        context = json.loads(prompt.split('Context:\n', 1)[1])
        self.prompts.append(prompt)
        self.contexts[context['section']['title']] = context
        draft = {'matches': [], 'excluded': [],
                 'unmatched': [{'start_frame': a, 'end_frame': b, 'reason': 'Face', 'record': 'Echoed by mistake'}
                               for a, b in context['eligible']]}
        schema = next(tool for tool in tools if tool['name'] == 'section_draft')['inputSchema']['properties']
        self.assertFalse(any('record' in kind['items']['properties'] for kind in schema.values()), schema)
        self.assertTrue(json.loads(call('section_draft', draft)['content'][0]['text'])['valid'])
        return {}

    def match_in(self, title):
        status = {'readiness': 'ready', 'cache_key': 'ready', 'words': [
            {'idx': 0, 'asset_id': self.screen_id, 'start': 0.5, 'end': 1, 'text': 'settings', 'confidence': 1}]}
        self.enterContext(patch('graycut.broll_run.screencast_status', side_effect=lambda *a: dict(status)))
        replies = []
        def provider(provider, prompt, tools, call, **kwargs):
            context = json.loads(prompt.split('Context:\n', 1)[1])
            eligible = context['eligible']
            if context['section']['title'] == title:
                call('screencast_frames', {'asset_id': self.screen_id, 'start': 0, 'end': 3})
                draft = {'matches': [{'start_frame': a, 'end_frame': b, 'reason': 'Shows it', 'asset_id': self.screen_id,
                                      'source_in_s': 0, 'source_out_s': (b - a) / 30} for a, b in eligible],
                         'unmatched': [], 'excluded': []}
                replies.append(json.loads(call('section_draft', draft)['content'][0]['text']))
                if replies[-1]['valid']:
                    return {}
            draft = {'matches': [], 'excluded': [],
                     'unmatched': [{'start_frame': a, 'end_frame': b, 'reason': 'Face'} for a, b in eligible]}
            self.assertTrue(json.loads(call('section_draft', draft)['content'][0]['text'])['valid'])
            return {}
        return provider, replies

    def test_a_hook_overlay_beside_the_talking_head_refuses_a_match_under_it(self):
        self.write_plan(under={0: 'talking_head'})
        provider, replies = self.match_in('Hook')
        self.provider = provider
        self.fill()
        [reply] = replies
        self.assertFalse(reply['valid'])
        self.assertEqual(reply['errors'], [{'section_id': self.contexts_ids()['Hook'], 'error': (
            'matches 0 0-60: Frames 6-54 lie under span 0, an overlay graphic planned beside the big talking head; '
            'leave those frames unmatched')}])

    @patch('graycut.broll_run.limits_stretches', return_value=False)
    def test_a_middle_overlay_over_a_screencast_and_an_old_overlay_still_take_a_match(self, _):
        for under in ({0: None, 2: 'screencast'}, {0: None}):
            with self.subTest(under=under):
                self.write_plan(under=under)
                for title in ('Hook', 'Demo'):
                    provider, replies = self.match_in(title)
                    self.provider = provider
                    self.fill()
                    self.assertEqual([reply['valid'] for reply in replies], [True], replies)

    def contexts_ids(self):
        return {section['title']: section['id'] for section in self.server.m_broll_sections({})['sections']}

    def write_plan(self, sha=None, under=None):
        graphic = {'verdict': 'motion_graphics', 'reason': 'Card', 'mode': 'overlay', 'idea': 'Card'}
        plan = {'schema_version': 1, 'script_sha256': sha or hashlib.sha256(SCRIPT.encode()).hexdigest(), 'passages': [
            {'span_id': 0, 'verdict': 'motion_graphics', 'reason': 'Hook promise', 'mode': 'overlay',
             'idea': 'Title card beside the face'},
            {'span_id': 1, 'verdict': 'screencast', 'reason': 'Shows skipping', 'asset': self.screen_id,
             'source_in_s': 0, 'source_out_s': 1},
            {'span_id': 2, 'verdict': 'screencast', 'reason': 'Shows saving', 'asset': self.screen_id,
             'source_in_s': 1, 'source_out_s': 2.5},
            {'span_id': 3, 'verdict': 'talking_head', 'reason': 'Sign-off',
             'record': {'kind': 'terminal', 'where': 'rtk gain', 'what': 'Run it and show the savings.'}}]}
        for span_id, kind in (under or {}).items():
            passage = plan['passages'][span_id]
            passage.update({**({} if passage['verdict'] == 'motion_graphics' else graphic),
                            **({'under': kind} if kind else {})})
            passage.pop('asset', None), passage.pop('source_in_s', None), passage.pop('source_out_s', None)
        path = self.root / 'project' / 'coverage.json'
        path.write_text(json.dumps(plan))
        return plan, hashlib.sha256(path.read_bytes()).hexdigest()

    def fill(self):
        ids = [section['id'] for section in self.server.m_broll_sections({})['sections']]
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            run_id = self.server._run_broll({'section_ids': ids, 'provider': 'fake', 'model': 'fake'})['broll']['run_id']
        directory = result_path(self.root / 'project', run_id).parent
        events = [json.loads(line) for line in (directory / 'events.jsonl').read_text().splitlines()]
        run = next(event for event in events if event['type'] == 'run')
        return json.loads((directory / 'capture.json').read_text())['coverage_plan'], run

    def test_each_section_gets_its_plan_on_the_real_cut_frames(self):
        plan, sha = self.write_plan()
        capture, run = self.fill()
        mg, cut, saving, sign_off = plan['passages']
        self.assertEqual({title: context['coverage_plan'] for title, context in self.contexts.items()}, {
            'Hook': [{**mg, 'start_frame': 6, 'end_frame': 54}],
            'Demo': [{**saving, 'start_frame': 63, 'end_frame': 102}],
            'Finish': [{**sign_off, 'start_frame': 105, 'end_frame': 135}]})
        self.assertEqual(capture, {'used': True, 'sha256': sha, 'reason': None})
        self.assertEqual(run['coverage_plan'], capture)
        self.assertTrue(all(COVERAGE_PLAN_INSTRUCTIONS in prompt for prompt in self.prompts))
        self.assertTrue(all(STRETCH_INSTRUCTIONS in prompt for prompt in self.prompts))
        self.assertIn('A passage with record asked the creator to record that footage; look for it among the '
                      'screencasts.', COVERAGE_PLAN_INSTRUCTIONS)
        self.assertEqual(self.contexts['Finish']['coverage_plan'][0]['record']['where'], 'rtk gain')
        self.assertIn('Find screencasts beneath motion_graphics passages with mode overlay and under screencast, '
                      'beneath overlay passages that do not say what is under them, and beneath imported '
                      'overlay_graphics, even when the plan says full. Leave overlay passages with under talking_head '
                      'unmatched: the big talking head stays beside those cards.', COVERAGE_PLAN_INSTRUCTIONS)
        self.assertNotIn('draw the flow as a diagram', ''.join(self.prompts))

    def test_a_passage_about_a_switched_off_screencast_stays_out_of_the_session(self):
        plan, sha = self.write_plan()
        self.server.m_media_enable({'media_id': self.screen_id, 'enabled': False})
        capture, _ = self.fill()
        mg, cut, saving, sign_off = plan['passages']
        self.assertEqual({title: context['coverage_plan'] for title, context in self.contexts.items()}, {
            'Hook': [{**mg, 'start_frame': 6, 'end_frame': 54}], 'Demo': [],
            'Finish': [{**sign_off, 'start_frame': 105, 'end_frame': 135}]})
        self.assertNotIn('Shows saving', ''.join(self.prompts))
        self.assertEqual(capture, {'used': True, 'sha256': sha, 'reason': None})
        self.assertEqual(json.loads((self.root / 'project' / 'coverage.json').read_text()), plan)

    def test_a_plan_for_another_script_runs_as_before_and_says_why(self):
        _, sha = self.write_plan('0' * 64)
        capture, run = self.fill()
        self.assertEqual(len(self.contexts), 3)
        self.assertFalse(any('coverage_plan' in context for context in self.contexts.values()))
        self.assertFalse(any(COVERAGE_PLAN_INSTRUCTIONS in prompt for prompt in self.prompts))
        self.assertEqual(run['coverage_plan'], {'used': False, 'sha256': sha, 'reason':
                         'coverage plan: script_sha256 does not match this script; rerun the coverage plan'})
        self.assertEqual(capture, run['coverage_plan'])

    def test_a_replaced_section_script_skips_the_plan(self):
        self.write_plan()
        self.server.m_script_replace({'path': str(self.script)})
        capture, run = self.fill()
        self.assertEqual(len(self.contexts), 3)
        self.assertFalse(any('coverage_plan' in context for context in self.contexts.values()))
        self.assertEqual((run['coverage_plan']['used'], run['coverage_plan']['reason']),
                         (False, 'No script file whose span ids match this cut'))

    def ready(self, server):
        for entry in server._last.media.values():
            if entry.role == 'screencast':
                cache, identity, _ = _screencast_identity(server._session.project, entry, server._engine,
                                                          server._session.model, tuple(server._session.vocabulary))
                cache.mkdir(parents=True, exist_ok=True)
                (cache / 'transcript.json').write_text(json.dumps({'identity': identity, 'readiness': 'ready', 'regions': [],
                    'words': [{'text': 'settings', 'start': 0.5, 'end': 1.0, 'confidence': 1}]}))

    def pick(self, provider, prompt, tools, call, **kwargs):
        names, context = {tool['name'] for tool in tools}, json.loads(prompt.split('Context:\n', 1)[1])
        title = context['section']['title']
        if 'emphasis_draft' in names:
            self.sessions.append(('emphasis', title))
            self.assertTrue(json.loads(call('emphasis_draft', {'effects': []})['content'][0]['text'])['valid'])
            return {}
        self.sessions.append(('matching', title))
        self.contexts[title], self.prompts = context, [*self.prompts, prompt]
        kinds = next(tool for tool in tools if tool['name'] == 'section_draft')['inputSchema']['properties']
        plan, matches = 'confidence' in kinds['matches']['items']['properties'], []
        for a, b in context['eligible']:
            pieces = [(a, (a + b) // 2), ((a + b) // 2, b)] if plan and title in self.weak else [(a, b)]
            for index, (lo, hi) in enumerate(pieces):
                start, end = (lo % 60) / 30, (lo % 60 + (hi - lo) * self.pace) / 30
                self.frames += 1
                call('screencast_frames', {'asset_id': self.screen_id, 'start': start, 'end': end})
                matches.append({'start_frame': lo, 'end_frame': hi, 'reason': 'Shows it', 'asset_id': self.screen_id,
                                'source_in_s': start, 'source_out_s': end,
                                **({'confidence': 'weak' if index else 'confident'} if plan else {})})
        reply = call('section_draft', {**{kind: [] for kind in kinds}, 'matches': matches})
        self.assertTrue(json.loads(reply['content'][0]['text'])['valid'], reply)
        return {}

    def rpc(self, server, method, **params):
        self.sessions, self.contexts, self.frames, self.prompts = [], {}, 0, []
        with patch('graycut.broll_run.run_provider', side_effect=self.pick):
            return getattr(server, method)({'provider': 'fake', 'model': 'fake', **params})

    def refill(self, server=None):
        server = server or self.server
        ids = [section['id'] for section in server.m_broll_sections({})['sections']]
        return self.rpc(server, '_run_broll', section_ids=ids)['broll']

    def matching(self):
        return sorted(title for kind, title in self.sessions if kind == 'matching')

    def clips(self, server=None):
        return sorted((c.owner_section_id, c.asset_id, c.start_frame, c.duration_frames, round(c.source_in_s, 3),
                       round(c.source_out_s, 3), c.talking_head) for c in (server or self.server)._last.overlays)

    def test_a_plan_on_the_cut_places_confident_picks_and_fill_places_them_again_without_the_model(self):
        self.ready(self.server)
        earlier, _ = self.write_plan()
        self.rpc(self.server, '_plan_coverage')
        self.assertEqual(self.matching(), ['Demo', 'Finish', 'Hook'])
        coverage = json.loads((self.root / 'project' / 'coverage.json').read_text())
        self.assertEqual([p['span_id'] for p in coverage['passages']], [0, 1, 2, 3])
        self.assertEqual(coverage['passages'][1], earlier['passages'][1])
        planned = self.clips()
        self.assertEqual([clip[:4] for clip in planned], [('section:0', self.screen_id, 0, 60),
                         ('section:1', self.screen_id, 60, 45), ('section:2', self.screen_id, 105, 30)])
        plan_run = json.loads((self.root / 'project' / 'coverage.json').read_text())['run_id']
        self.assertEqual([op.get('run_id') for op in load_history(self.root / 'project').active
                          if op['kind'] == 'broll_replace'], [plan_run])
        fill = self.refill()
        self.assertEqual((self.matching(), self.frames), ([], 0))
        self.assertEqual(sorted(title for kind, title in self.sessions if kind == 'emphasis'), ['Demo', 'Finish', 'Hook'])
        self.assertEqual(self.clips(), planned)
        self.assertEqual({c.run_id for c in self.server._last.overlays}, {fill['run_id']})

    def test_planning_again_from_fill_plans_on_the_cut_and_fill_reuses_the_picks(self):
        self.ready(self.server)
        ids = [section['id'] for section in self.server.m_broll_sections({})['sections']]
        steps = len(load_history(self.root / 'project').active)
        self.rpc(self.server, '_run_broll', section_ids=ids, replan_graphics=True)
        self.assertEqual((self.matching(), self.frames), (['Demo', 'Finish', 'Hook'], 3))
        coverage = json.loads((self.root / 'project' / 'coverage.json').read_text())
        self.assertEqual([p['span_id'] for p in coverage['passages']], [0, 2, 3])
        self.assertEqual([clip[:4] for clip in self.clips()], [('section:0', self.screen_id, 0, 60),
                         ('section:1', self.screen_id, 60, 45), ('section:2', self.screen_id, 105, 30)])
        self.assertEqual(len(load_history(self.root / 'project').active), steps + 1)

    def test_fill_after_planning_one_section_again_reuses_every_section_plan(self):
        for retimed, legacy in ((False, False), (True, False), (False, True)):
            with self.subTest(retimed=retimed, legacy=legacy):
                self.server = self.open(Server(io.StringIO()), f'partial-{retimed}-{legacy}', [self.take])
                self.ready(self.server)
                self.rpc(self.server, '_plan_coverage')
                if legacy:
                    path = self.root / f'partial-{retimed}-{legacy}' / 'coverage.json'
                    path.write_text(json.dumps({k: v for k, v in json.loads(path.read_text()).items() if k != 'section_runs'}))
                self.rpc(self.server, '_plan_coverage', section_ids=['section:0'])
                self.assertEqual(self.matching(), ['Hook'])
                planned = self.clips()
                if retimed:
                    self.cut[3] = (8, 9.5, [(8.0, 8.6), (8.6, 9.4)])
                    self.server._align()
                self.refill()
                self.assertEqual(self.matching(), ['Finish'] if retimed else [])
                if retimed:
                    self.assertEqual(self.contexts['Finish']['eligible'], [[105, 150]])
                else:
                    self.assertEqual((self.frames, self.clips()), (0, planned))

    def test_malformed_plan_runs_fall_back_without_crashing(self):
        self.ready(self.server)
        self.rpc(self.server, '_plan_coverage')
        path = self.root / 'project' / 'coverage.json'
        plan = {k: v for k, v in json.loads(path.read_text()).items() if k != 'section_runs'}
        for change, matching in (({'run_id': []}, ['Demo', 'Finish', 'Hook']), ({'section_runs': ['section:0']}, []),
                                 ({'section_runs': {'section:0': {}}}, [])):
            with self.subTest(change=change):
                path.write_text(json.dumps({**plan, **change}))
                self.refill()
                self.assertEqual(self.matching(), matching)
                self.rpc(self.server, '_plan_coverage', section_ids=['section:0'])
                runs = json.loads(path.read_text())['section_runs']
                self.assertTrue(all(isinstance(run, str) for run in runs.values()), runs)

    def test_fill_keeps_a_fast_clip_from_an_older_plan(self):
        self.ready(self.server)
        self.weak, self.pace = {'Hook'}, 2
        with patch('graycut.broll_run.MAX_SPEED', 2):
            self.rpc(self.server, '_plan_coverage', section_ids=['section:0'])
        self.pace = 1
        self.refill()
        self.assertEqual(self.contexts['Hook']['eligible'], [[30, 60]])
        self.assertEqual([c.speed for c in self.server._last.overlays if c.owner_section_id == 'section:0'], [2, 1])

    def test_a_weak_pick_opens_one_session_for_its_frames_only(self):
        self.ready(self.server)
        self.weak = {'Hook'}
        self.rpc(self.server, '_plan_coverage')
        planned = self.clips()
        self.assertEqual([clip[:4] for clip in planned], [('section:0', self.screen_id, 0, 30),
                         ('section:1', self.screen_id, 60, 45), ('section:2', self.screen_id, 105, 30)])
        fill = self.refill()
        self.assertEqual(self.matching(), ['Hook'])
        self.assertEqual(self.contexts['Hook']['eligible'], [[30, 60]])
        self.assertIn(SEED_INSTRUCTIONS, self.prompts[0])
        events = (result_path(self.root / 'project', fill['run_id']).parent / 'events.jsonl').read_text().splitlines()
        self.assertEqual([(e['section_id'], e['matches'], e['open']) for e in map(json.loads, events) if e['type'] == 'seed'],
                         [('section:0', 1, [[30, 60]]), ('section:1', 1, []), ('section:2', 1, [])])
        self.assertEqual(self.clips(), sorted([*planned, ('section:0', self.screen_id, 30, 30, 1.0, 2.0, True)]))

    def held(self, provider, prompt, tools, call, **kwargs):
        context = json.loads(prompt.split('Context:\n', 1)[1])
        if 'emphasis_draft' in {tool['name'] for tool in tools}:
            call('emphasis_draft', {'effects': []})
            return {}
        self.sessions.append(('matching', context['section']['title']))
        draft = {'matches': [], 'excluded': [], 'graphics': [],
                 'unmatched': [{'start_frame': a, 'end_frame': b, 'reason': 'Face'} for a, b in context['eligible']]}
        if context['section']['title'] == 'Hook':
            call('screencast_frames', {'asset_id': self.screen_id, 'start': 0, 'end': 1})
            draft.update(unmatched=[], graphics=[{'start_frame': 0, 'end_frame': 30, 'reason': 'Concept', 'idea': 'Draw the flow',
                                                  **self.hold}],
                         matches=[{'start_frame': 30, 'end_frame': 60, 'reason': 'Shows skipping', 'asset_id': self.screen_id,
                                   'source_in_s': 0, 'source_out_s': 1,
                                   'confidence': 'weak' if 'Hook' in self.weak else 'confident'}])
        reply = call('section_draft', draft)
        self.assertTrue(json.loads(reply['content'][0]['text'])['valid'], reply)
        return {}

    def test_a_confident_pick_inside_a_graphic_hold_stays_out_in_fill(self):
        self.cut = {0: (0, 1, [(0.0, 0.5), (0.5, 1.0)]), 1: (1, 2, [(1.0, 1.4), (1.4, 1.7)]),
                    2: (2, 5, [(2.0, 3.5), (3.5, 5.0)]), 3: (5, 8, [(5.0, 6.5), (6.5, 8.0)])}
        self.server._align()
        self.ready(self.server)
        self.pick = self.held
        self.rpc(self.server, '_plan_coverage')
        hook = [clip for clip in self.clips() if clip[0] == 'section:0']
        self.assertEqual(hook, [('section:0', self.screen_id, 51, 9, 0.7, 1.0, True)])
        self.refill()
        self.assertEqual(self.matching(), ['Demo', 'Finish'])
        self.assertEqual([clip for clip in self.clips() if clip[0] == 'section:0'], hook)

    def test_weak_frames_inside_a_graphic_hold_stay_closed_in_fill(self):
        self.cut = {0: (0, 1, [(0.0, 0.5), (0.5, 1.0)]), 1: (1, 2, [(1.0, 1.4), (1.4, 1.7)]),
                    2: (2, 5, [(2.0, 3.5), (3.5, 5.0)]), 3: (5, 8, [(5.0, 6.5), (6.5, 8.0)])}
        self.server._align()
        self.ready(self.server)
        self.weak, self.pick = {'Hook'}, self.held
        self.rpc(self.server, '_plan_coverage')
        self.assertEqual([clip for clip in self.clips() if clip[0] == 'section:0'], [])
        del self.pick
        self.refill()
        self.assertEqual(self.contexts['Hook']['eligible'], [[51, 60]])
        self.assertEqual([clip for clip in self.clips() if clip[0] == 'section:0'],
                         [('section:0', self.screen_id, 51, 9, 1.7, 2.0, True)])

    def test_weak_frames_inside_the_hold_of_a_card_beside_the_talking_head_stay_closed_in_fill(self):
        self.hold = {'mode': 'overlay', 'under': 'talking_head'}
        self.test_weak_frames_inside_a_graphic_hold_stay_closed_in_fill()

    def overlaid(self, provider, prompt, tools, call, **kwargs):
        context = json.loads(prompt.split('Context:\n', 1)[1])
        if 'emphasis_draft' in {tool['name'] for tool in tools}:
            call('emphasis_draft', {'effects': []})
            return {}
        under = {'Hook': 'talking_head', 'Demo': 'screencast'}.get(context['section']['title'])
        draft = {'matches': [], 'excluded': [], 'unmatched': [], 'graphics': []}
        for a, b in context['eligible']:
            if under:
                draft['graphics'].append({'start_frame': a, 'end_frame': b, 'reason': 'Card', 'mode': 'overlay',
                                          'under': under, 'idea': 'A card'})
            else:
                draft['unmatched'].append({'start_frame': a, 'end_frame': b, 'reason': 'Face'})
        reply = call('section_draft', draft)
        self.assertTrue(json.loads(reply['content'][0]['text'])['valid'], reply)
        return {}

    def test_an_overlay_beside_the_talking_head_stays_closed_in_fill_and_one_over_a_screencast_opens(self):
        self.ready(self.server)
        self.pick = self.overlaid
        with patch('graycut.broll_run.GRAPHICS_CAP', 1):
            self.rpc(self.server, '_plan_coverage')
        del self.pick
        fill = self.refill()
        self.assertEqual(self.matching(), ['Demo', 'Finish'])
        self.assertEqual(self.contexts['Demo']['eligible'], [[60, 105]])
        directory = result_path(self.root / 'project', fill['run_id']).parent
        events = [json.loads(line) for line in (directory / 'events.jsonl').read_text().splitlines()]
        self.assertEqual([(e['section_id'], e['open']) for e in events if e['type'] == 'seed'],
                         [('section:0', []), ('section:1', [[60, 105]]), ('section:2', [[105, 135]])])
        hook = next(r for r in json.loads((directory / 'result.json').read_text())['results']
                    if r['section_id'] == 'section:0')
        self.assertEqual((hook['draft']['matches'], hook['draft']['unmatched']),
                         ([], [{'start_frame': 0, 'end_frame': 60, 'reason': 'Card'}]))
        self.assertEqual([clip for clip in self.clips() if clip[0] == 'section:0'], [])

    def test_a_retimed_section_is_picked_again_in_full(self):
        self.ready(self.server)
        self.rpc(self.server, '_plan_coverage')
        self.cut[3] = (8, 9.5, [(8.0, 8.6), (8.6, 9.4)])
        self.server._align()
        self.refill()
        self.assertEqual(self.matching(), ['Finish'])
        self.assertEqual(self.contexts['Finish']['eligible'], [[105, 150]])

    def test_a_changed_screencast_set_picks_every_section_again(self):
        self.ready(self.server)
        self.rpc(self.server, '_plan_coverage')
        other = next(e.id for e in self.server._last.media.values() if e.asset.filename == 'other.mp4')
        self.server.m_media_enable({'media_id': other, 'enabled': False})
        self.refill()
        self.assertEqual(self.matching(), ['Demo', 'Finish', 'Hook'])
        self.assertEqual(self.contexts['Hook']['eligible'], [[0, 60]])

    def test_a_section_follows_its_voice_when_the_sound_moves_or_loses_its_picture(self):
        self.take = tiny_media(self.root, 'long-take.mp4', seconds=10)
        self.asset = ingest([self.take], self.root / 'long-take-cache')[0]
        self.server = self.open(Server(io.StringIO()), 'long', [self.take])
        self.ready(self.server)
        hook = lambda: self.server.m_broll_sections({})['sections'][0]['slots']
        edit = lambda **op: self.server.m_edits_apply({'kind': 'timeline_edit', **op})
        edit(action='unlink', clip_id='segment:0')
        edit(action='move_clips', clip_ids=['audio:segment:0'], delta_frames=135)
        self.assertEqual([(s['start_frame'], s['end_frame']) for s in hook()], [(135, 195)])
        edit(action='audio_enabled', clip_id='audio:segment:0', enabled=False)
        self.assertEqual(hook(), [])
        edit(action='audio_enabled', clip_id='audio:segment:0', enabled=True)
        self.rpc(self.server, '_run_broll', section_ids=['section:0'])
        self.assertEqual(self.contexts['Hook']['eligible'], [[135, 195]])
        self.assertEqual(self.contexts['Hook']['narration_words'], '141-162 Open\n165-189 settings.')
        edit(action='delete_clips', clip_ids=['segment:0'])
        self.assertEqual([(s['start_frame'], s['end_frame']) for s in hook()], [(135, 195)])

    def test_a_voice_moved_with_its_picture_keeps_the_picture_slot_order(self):
        self.take = tiny_media(self.root, 'long-take.mp4', seconds=10)
        self.asset = ingest([self.take], self.root / 'long-take-cache')[0]
        self.server = self.open(Server(io.StringIO()), 'long', [self.take])
        self.ready(self.server)
        self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'move_clips',
                                   'clip_ids': ['segment:0', 'audio:segment:0'], 'delta_frames': 135})
        last = self.server._last
        self.assertEqual([s.timeline_start_frame for s in last.segments], [135, 60, 105])
        pictures = section_slots(self.server._effective_sections(), last.segments, 30, self.server._broll_words())
        self.assertEqual(self.server._broll_slots(), pictures)

    def test_a_plan_made_before_recording_seeds_nothing(self):
        early = self.open(Server(io.StringIO()), 'early', [])
        self.ready(early)
        self.rpc(early, '_plan_coverage')
        self.assertEqual(self.matching(), ['Demo', 'Finish', 'Hook'])
        early = self.open(Server(io.StringIO()), 'early', [self.take])
        self.refill(early)
        self.assertEqual(self.matching(), ['Demo', 'Finish', 'Hook'])


if __name__ == '__main__':
    unittest.main()
