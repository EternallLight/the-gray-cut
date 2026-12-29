import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from graycut.edits import load_history
from graycut.visual_brief import render_brief, render_record_list, write_plan_files
from test_plan_coverage_cli import SCRIPT as PLANNED_SCRIPT, bundle, cli, scripted
from test_plan_coverage_rpc import PARAMS, opened, placed

SCRIPT = ('# Hook\n\nHello and welcome back.\n\n'
          '# Demo\n\nVersion one brings rules for every tool we use today. In Claude Code those rules route models '
          'and compress output. Here is the terminal. The release notes list the fixes. Run the gain command now.\n\n'
          '# End\n\nThe command prints the savings. Dragging a clip trimmed it.\n')
PAGE = {'kind': 'page', 'where': 'https://github.com/rtk-ai/rtk/releases/tag/v1.0.0',
        'what': 'Show the release notes for the rules file.'}
FIXES = {**PAGE, 'what': 'Scroll to the list of fixes.'}
TERMINAL = {'kind': 'terminal', 'where': 'rtk gain --history', 'what': 'Run it and show the savings table.'}
APP = {'kind': 'app', 'where': 'The Gray Cut, timeline', 'what': 'Drag a clip by its body and show it being trimmed.'}
JUMP = {'kind': 'app', 'where': 'The Gray Cut, timeline', 'what': 'Jump between cuts, then copy the time.'}
EDIT = {'kind': 'app', 'where': 'The Gray Cut, agent panel', 'what': 'Show one agent edit.'}
SHOT = {'asset': 'demo.mov', 'source_in_s': 1.0, 'source_out_s': 2.0}
PASSAGES = [
    {'span_id': 0, 'verdict': 'talking_head', 'reason': 'Greeting'},
    {'span_id': 1, 'verdict': 'talking_head', 'reason': 'No footage', 'record': PAGE},
    {'span_id': 2, 'verdict': 'talking_head', 'reason': 'No footage', 'record': PAGE},
    {'span_id': 3, 'verdict': 'screencast', 'reason': 'Shown', **SHOT},
    {'span_id': 4, 'verdict': 'weak', 'reason': 'Roughly fits', **SHOT, 'record': FIXES},
    {'span_id': 5, 'verdict': 'talking_head', 'reason': 'No footage', 'record': TERMINAL},
    {'span_id': 6, 'verdict': 'talking_head', 'reason': 'No footage', 'record': TERMINAL},
    {'span_id': 7, 'verdict': 'weak', 'reason': 'Roughly fits', **SHOT, 'record': APP}]
LIST = '''# Record this

4 recordings in 3 places, for about 14 s of narration that has no good footage yet.
Record each a little longer than its narration, and say what you show while you record.
Then add the files to the project as screencasts, open Plan Coverage and choose Keep what is placed, add from new footage.

## Page: https://github.com/rtk-ai/rtk/releases/tag/v1.0.0

- [ ] Show the release notes for the rules file.
  For "Version one brings rules for…" … "In Claude Code those rules…" (Demo, 0:09), about 10 s.
- [ ] Scroll to the list of fixes.
  For "The release notes list the…" (Demo, 0:18), about 5 s.

## Terminal: rtk gain --history

- [ ] Run it and show the savings table.
  For "Run the gain command now." (Demo, 0:20), about 5 s.
  For "The command prints the savings." (End, 0:24), about 5 s.
  One recording, about 10 s in all.

## App: The Gray Cut, timeline

- [ ] Drag a clip by its body and show it being trimmed.
  For "Dragging a clip trimmed it." (End, 0:26), about 5 s.
'''
UNREPEATED = '''# Record this

4 recordings in 3 places, for about 12 s of narration that has no good footage yet.
Record each a little longer than its narration, and say what you show while you record.
Then add the files to the project as screencasts, open Plan Coverage and choose Keep what is placed, add from new footage.

## Page: https://github.com/rtk-ai/rtk/releases/tag/v1.0.0

- [ ] Show the release notes for the rules file.
  For "Version one brings rules for…" … "In Claude Code those rules…" (Demo, 0:09), about 10 s.
- [ ] Scroll to the list of fixes.
  For "The release notes list the…" (Demo, 0:18), about 5 s.

## Terminal: rtk gain --history

- [ ] Run it and show the savings table.
  For "Run the gain command now." (Demo, 0:20), about 5 s.

## App: The Gray Cut, timeline

- [ ] Drag a clip by its body and show it being trimmed.
  For "Dragging a clip trimmed it." (End, 0:26), about 5 s.
'''
NOTHING = '# Record this\n\nNothing to record.\n'
ASK = {'kind': 'app', 'where': 'The Gray Cut, schema panel', 'what': 'Open the schema and scroll through every field.'}
ASKED = '''# Record this

1 recording in 1 place, for about 4 s of narration that has no good footage yet.
Record each a little longer than its narration, and say what you show while you record.
Then add the files to the project as screencasts, open Plan Coverage and choose Keep what is placed, add from new footage.

## App: The Gray Cut, schema panel

- [ ] Open the schema and scroll through every field.
  For "Here is the schema in…" (Demo, 0:09), about 5 s.
'''


def unfilmed(span_id, record=None):
    return {'span_id': span_id, 'verdict': 'talking_head', 'reason': 'No footage', **({'record': record} if record else {})}


def plan_for(passages):
    return {'schema_version': 1, 'script_sha256': hashlib.sha256(SCRIPT.encode()).hexdigest(), 'passages': passages}


def asking(aid, record=ASK):
    def provider(name, prompt, tools, call, **kwargs):
        context = json.loads(prompt.split('Context:\n')[1])
        spans = [{'start_frame': s['start_frame'], 'end_frame': s['end_frame']} for s in context['slots']]
        draft = {'matches': [], 'unmatched': [], 'excluded': [], 'graphics': []}
        if context['section']['title'] == 'Hook':
            draft['unmatched'] = [{**s, 'reason': 'Greeting'} for s in spans]
        else:
            call('screencast_frames', {'asset_id': aid, 'start': 0, 'end': 2})
            draft['matches'] = [{**s, 'reason': 'Roughly fits', 'asset_id': aid, 'source_in_s': 0, 'source_out_s': 2,
                                 'confidence': 'weak', **({'record': record} if record else {})} for s in spans]
        assert json.loads(call('section_draft', draft)['content'][0]['text'])['valid']
        return {}
    return provider


class RecordListTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = temp.name
        self.aid = bundle(self.project)
        self.list, self.brief = Path(self.project) / 'record-this.md', Path(self.project) / 'motion-graphics-brief.md'

    def command(self, provider):
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            code, out, err = cli('plan-coverage', '--project', self.project, '--provider', 'fake', '--model', 'fake')
        self.assertEqual(code, 0, err)
        return out.splitlines()[1:]

    def request(self, server, provider):
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            return server._plan_coverage(PARAMS)

    def test_the_list_joins_neighbours_with_one_request_and_keeps_places_in_script_order(self):
        self.assertEqual(render_record_list(SCRIPT.encode(), plan_for(PASSAGES)), LIST)
        self.assertEqual(render_record_list(SCRIPT.encode(), json.loads(json.dumps(plan_for(PASSAGES)))), LIST)

    def test_a_request_asked_twice_is_one_line_that_names_every_sentence_it_serves(self):
        passages = [unfilmed(0), unfilmed(1, JUMP), unfilmed(2, JUMP), unfilmed(3, EDIT),
                    unfilmed(4), unfilmed(5, JUMP), unfilmed(6), unfilmed(7)]
        self.assertEqual(render_record_list(SCRIPT.encode(), plan_for(passages)), '''# Record this

2 recordings in 2 places, for about 10 s of narration that has no good footage yet.
Record each a little longer than its narration, and say what you show while you record.
Then add the files to the project as screencasts, open Plan Coverage and choose Keep what is placed, add from new footage.

## App: The Gray Cut, timeline

- [ ] Jump between cuts, then copy the time.
  For "Version one brings rules for…" … "In Claude Code those rules…" (Demo, 0:09), about 10 s.
  For "Run the gain command now." (Demo, 0:20), about 5 s.
  One recording, about 15 s in all.

## App: The Gray Cut, agent panel

- [ ] Show one agent edit.
  For "Here is the terminal." (Demo, 0:16), about 5 s.
''')
        record = write_plan_files(self.project, SCRIPT.encode(), plan_for(passages))['record']
        self.assertEqual(record['items'], 2)
        self.assertEqual(record['seconds'], 9.787)
        self.assertEqual(self.list.read_text().count('- [ ]'), record['items'])

    def test_requests_join_only_with_the_same_kind_place_and_words(self):
        passages = [unfilmed(1, JUMP), unfilmed(3, {**JUMP, 'what': '  jump between  cuts, then copy the TIME. '}),
                    unfilmed(5, {**JUMP, 'where': 'The Gray Cut, media bin'}),
                    unfilmed(6, {**JUMP, 'what': 'Jump between cuts, then copy the time'}),
                    unfilmed(7, {**JUMP, 'kind': 'terminal'})]
        self.assertEqual(render_record_list(SCRIPT.encode(), plan_for(passages)), '''# Record this

4 recordings in 3 places, for about 10 s of narration that has no good footage yet.
Record each a little longer than its narration, and say what you show while you record.
Then add the files to the project as screencasts, open Plan Coverage and choose Keep what is placed, add from new footage.

## App: The Gray Cut, timeline

- [ ] Jump between cuts, then copy the time.
  For "Version one brings rules for…" (Demo, 0:09), about 5 s.
  For "Here is the terminal." (Demo, 0:16), about 5 s.
  One recording, about 10 s in all.
- [ ] Jump between cuts, then copy the time
  For "The command prints the savings." (End, 0:24), about 5 s.

## App: The Gray Cut, media bin

- [ ] Jump between cuts, then copy the time.
  For "Run the gain command now." (Demo, 0:20), about 5 s.

## Terminal: The Gray Cut, timeline

- [ ] Jump between cuts, then copy the time.
  For "Dragging a clip trimmed it." (End, 0:26), about 5 s.
''')

    def test_a_list_without_repeats_keeps_every_byte(self):
        passages = [{k: v for k, v in p.items() if k != 'record'} if p['span_id'] == 6 else p for p in PASSAGES]
        self.assertEqual(render_record_list(SCRIPT.encode(), plan_for(passages)), UNREPEATED)

    def test_a_plan_without_requests_has_nothing_to_record_and_a_broken_request_is_refused(self):
        bare = [{key: value for key, value in passage.items() if key != 'record'} for passage in PASSAGES]
        self.assertEqual(render_record_list(SCRIPT.encode(), plan_for(bare)), NOTHING)
        vague = [{**PASSAGES[1], 'record': {**PAGE, 'where': 'the release page'}}]
        with self.assertRaisesRegex(ValueError, 'span 1: record of kind page needs a full URL in where'):
            render_record_list(SCRIPT.encode(), plan_for(vague))

    def test_a_saved_plan_keeps_the_request_after_the_recorded_graphic_releases_its_sentence(self):
        tail = ' '.join(['Here is the schema in action with every field it holds.'] * 5)
        script = f'# Hook\n\nGo now. Show the menu.\n\n# Demo\n\n{tail}\n'
        (Path(self.project) / 'script.md').write_text(script)

        def provider(name, prompt, tools, call, **kwargs):
            context = json.loads(prompt.split('Context:\n')[1])
            slots = [{key: slot[key] for key in ('start_frame', 'end_frame')} for slot in context['slots']]
            draft = {'matches': [], 'unmatched': [], 'excluded': [], 'graphics': []}
            if context['section']['title'] == 'Hook':
                draft['graphics'] = [{**slots[0], 'reason': 'Title', 'mode': 'full', 'idea': 'Title card'}]
                draft['unmatched'] = [{**slots[1], 'reason': 'No footage', 'record': ASK}]
            else:
                draft['unmatched'] = [{**slot, 'reason': 'Narration'} for slot in slots]
            reply = json.loads(call('section_draft', draft)['content'][0]['text'])
            self.assertTrue(reply['valid'], reply)
            return {}

        self.command(provider)
        self.assertEqual(self.list.read_text(), NOTHING)
        plan = json.loads((Path(self.project) / 'coverage.json').read_text())
        words = [
            dict(span_id=0, start_ms=0, end_ms=5000, text='Go now.'),
            dict(span_id=1, start_ms=5000, end_ms=7000, text='Show the menu.'),
            dict(span_id=2, start_ms=8000, end_ms=28000, text=tail),
        ]
        for saved in (plan, {**plan, 'passages': [
                {'span_id': 0, 'verdict': 'motion_graphics', 'reason': 'Title'}, unfilmed(1, ASK)]}):
            with self.subTest(plan=saved):
                result = write_plan_files(self.project, script.encode(), saved, words)
                data = json.loads(Path(result['json_path']).read_text())
                self.assertEqual(data['scenes'][0]['at'], [0, 0])
                self.assertEqual(result['record']['items'], 1, self.list.read_text())
                self.assertIn('For "Show the menu." (Hook, 0:05)', self.list.read_text())
                shorter = [{**words[0], 'end_ms': 2000}, *words[1:]]
                result = write_plan_files(self.project, script.encode(), saved, shorter)
                self.assertEqual(result['record']['items'], 0, self.list.read_text())
                self.assertEqual(json.loads(Path(result['json_path']).read_text())['scenes'][0]['at'], [0, 1])

    def test_a_recording_request_survives_when_a_graphic_covers_only_one_piece(self):
        tail = ('These are all the details that came up when we first opened this tool and looked at every feature, '
                'including the settings and shortcuts we tried while making the first recording.')
        script = f'# Hook\n\nGo now. Start here. Show the menu.\n\n# End\n\n{tail}\n'.encode()
        plan = {'schema_version': 1, 'script_sha256': hashlib.sha256(script).hexdigest(),
                'passages': [{'span_id': 0, 'verdict': 'motion_graphics', 'reason': 'Title'}, unfilmed(2, ASK)]}
        rows = [(0, 0, 900, 'Go now.'), (2, 1000, 1500, 'Show'), (1, 1600, 4100, 'Start here.'),
                (2, 6000, 8000, 'the menu.'), (3, 9000, 28000, tail)]
        words = [dict(span_id=i, start_ms=a, end_ms=b, text=text) for i, a, b, text in rows]
        result = write_plan_files(self.project, script, plan, words)
        data = json.loads(Path(result['json_path']).read_text())
        self.assertEqual(data['scenes'][0]['at'], [0, 2])
        self.assertEqual(result['record']['items'], 1)
        self.assertEqual(result['record']['seconds'], 2)
        self.assertIn('For "Show the menu." (Hook, 0:06)', self.list.read_text())

    def test_request_text_cannot_change_the_markdown_and_stays_intact_in_the_plan(self):
        record = {'kind': 'app', 'where': 'Editor <!-- # [screen] *test* `code` \\',
                  'what': '<!-- [hide](https://example.com) &copy; _text_'}
        passages = [{**PASSAGES[1], 'record': record}, PASSAGES[7]]
        plan = plan_for(passages)
        text = render_record_list(SCRIPT.encode(), plan)
        self.assertIn('## App: Editor &lt;!-- \\# \\[screen\\] \\*test\\* \\`code\\` \\\\', text)
        self.assertIn('- [ ] &lt;!-- \\[hide\\](https://example.com) &amp;copy; \\_text\\_', text)
        self.assertIn('## App: The Gray Cut, timeline', text)
        self.assertEqual(plan['passages'][0]['record'], record)
        self.assertEqual(json.loads(json.dumps(plan)), plan)

    def test_a_plan_from_the_terminal_writes_the_brief_and_a_list_that_follows_the_plan(self):
        self.assertEqual(self.command(asking(self.aid)), [
            'Graphics: 0.0 s of 5.0 s narration, 0.0% (cap 30%)', 'Record list: 1 recording for 3.7 s of narration'])
        self.assertEqual(self.list.read_text(), ASKED)
        plan = json.loads((Path(self.project) / 'coverage.json').read_text())
        self.assertEqual([passage.get('record') for passage in plan['passages']], [None, ASK])
        self.assertEqual(self.brief.read_text(), render_brief(PLANNED_SCRIPT.encode(), plan))
        self.assertIn('- **WEAK**', self.brief.read_text())
        self.assertEqual(self.command(scripted(self.aid, [])), [
            'Graphics: 1.4 s of 5.0 s narration, 27.0% (cap 30%)', 'Record list: 0 recordings for 0.0 s of narration'])
        self.assertEqual(self.list.read_text(), NOTHING)
        self.assertIn('- **SKIP**', self.brief.read_text())

    def test_the_plan_request_reports_the_list_and_a_new_plan_drops_the_sentence_that_got_footage(self):
        server, _ = opened(self.project)
        first = self.request(server, asking(self.aid))
        self.assertEqual(first['record'], {'path': str(self.list), 'items': 1, 'seconds': 3.685})
        self.assertEqual(self.list.read_text(), ASKED)
        second = self.request(server, scripted(self.aid, []))
        self.assertEqual(second['record'], {'path': str(self.list), 'items': 0, 'seconds': 0})
        self.assertEqual(self.list.read_text(), NOTHING)
        self.list.write_text('Ticked by hand')
        self.assertEqual(server.m_motion_graphics_brief({})['record'], second['record'])
        self.assertEqual(self.list.read_text(), NOTHING)

    def test_a_step_whose_drafts_hold_requests_replays_like_one_without(self):
        seen = []
        for record in (ASK, None):
            with tempfile.TemporaryDirectory() as directory:
                aid = bundle(directory)
                server, _ = opened(directory)
                result = self.request(server, asking(aid, record))
                drafts = [match for step in load_history(directory).ops[-1]['results'] for match in step['draft']['matches']]
                self.assertEqual([match.get('record') for match in drafts], [record])
                again, _ = opened(directory)
                seen.append([placed(result['timeline']), placed(again._edit_result()['timeline']),
                             placed(again._move_history(-1)['timeline']), placed(again._move_history(1)['timeline'])])
        clip = [('section:1', 290, 110)]
        self.assertEqual(seen, [[clip, clip, [], clip]] * 2)


if __name__ == '__main__':
    unittest.main()
