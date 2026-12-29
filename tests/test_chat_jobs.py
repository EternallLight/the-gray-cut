import io
import json
import threading
import unittest
from unittest.mock import patch

from graycut import chat
from graycut.broll_run import load_settings, save_settings
from graycut.server import BUSY, INVALID_PARAMS, Server
from test_chat import ChatCase

EXPORT = {'kind': 'export_xml'}
REPROCESS = {'kind': 'reprocess'}
NOTE = 'Use the Ghostty recording, not iTerm.'
REDO = {'kind': 'redo_section', 'section_id': 'section:1', 'note': NOTE}
SECTIONS = {'kind': 'add_zooms', 'section_ids': ['section:0']}
CLIPS = {'kind': 'add_zooms', 'clip_ids': ['overlay:overlay']}
MAP = {'kind': 'footage_map', 'asset_ids': ['screen']}


class JobCase(ChatCase):
    def setUp(self):
        super().setUp()
        self.screen, self.silent = self.furnished()

    def offering(self, arguments, *after):
        def model(prompt, call, options):
            self.results = [call('offer_job', arguments)]
            self.results.extend(call(name, args) for name, args in after)
            return {'text': 'Here is the button.'}
        return model

    def offer(self, arguments=EXPORT, *after):
        return self.ask(reply=self.offering(arguments, *after))

    def params(self, answer, state='started', **overrides):
        return {'chat_id': self.history.stem, 'message_id': answer['id'], 'state': state, **overrides}

    def test_each_kind_stores_a_clean_offer_on_a_done_answer(self):
        for arguments, expected in (
            ({**REDO, 'note': '  Line one.\nLine two.  '}, {**REDO, 'note': 'Line one.\nLine two.'}),
            (SECTIONS, SECTIONS), (CLIPS, CLIPS), (MAP, {**MAP, 'media_ids': [self.screen.id]}),
            (EXPORT, EXPORT), (REPROCESS, REPROCESS),
        ):
            with self.subTest(arguments=arguments):
                answer = self.offer(arguments)
                self.assertEqual(answer['status'], 'done')
                self.assertEqual(answer['job'], {**expected, 'revision': self.server._session.history.revision})
                self.assertEqual(self.results, [chat._result(chat.OFFERED)])
                self.assertEqual(answer['tools'][-1], {'name': 'offer_job', 'summary': chat.JOB_TITLES[arguments['kind']]})
                self.assertEqual(self.stored()[-1], answer)

    def test_offer_closes_all_tools_without_starting_a_job(self):
        def timeline():
            return self.server._track_layout(self.server._last), self.server._session.history.revision
        before = timeline()
        with (patch.object(Server, '_run_broll', side_effect=AssertionError) as redo,
              patch.object(Server, '_emphasize_broll', side_effect=AssertionError) as zoom,
              patch.object(Server, '_map_footage', side_effect=AssertionError) as mapping):
            methods = {'broll.run': (redo, True), 'broll.emphasize': (zoom, True), 'footage.map': (mapping, True)}
            with patch.dict(self.server._methods, methods):
                answer = self.offer(SECTIONS, ('timeline', {}),
                                    ('edit', {'summary': 'Delete it.', 'steps': [{'do': 'delete', 'clip_ids': ['overlay:overlay']}]}),
                                    ('ask', {'question': 'Which?', 'choices': [{'label': 'A'}, {'label': 'B'}]}),
                                    ('offer_job', EXPORT))
        self.assertEqual(self.results[1:], [chat._result('Finish your answer now.')] * 4)
        self.assertEqual(timeline(), before)
        self.assertFalse(self.server._busy)
        self.assertIsNone(self.server._job)
        for handler in (redo, zoom, mapping):
            handler.assert_not_called()
        self.assertEqual(answer['job'], {**SECTIONS, 'revision': before[1]})
        self.assertTrue({'ask', 'edits'}.isdisjoint(answer))

    def test_refused_offer_keeps_tools_open(self):
        project = str(self.project)
        save_settings(project, {**load_settings(project), 'screencasts_off': [self.silent.id]})
        for arguments, error in (
            ({}, 'kind is one of'), ({'kind': 'build_cut'}, 'kind is one of'),
            ({k: v for k, v in REDO.items() if k != 'note'}, 'note is the correction'),
            ({**REDO, 'note': '  '}, 'note is the correction'),
            ({**REDO, 'note': 'a' * 2001}, 'note is the correction'),
            ({**REDO, 'section_id': 'section:9'}, 'Unknown section'),
            ({**REDO, 'clip_ids': []}, 'redo_section takes'),
            ({**SECTIONS, **CLIPS}, 'add_zooms takes section_ids or clip_ids, not both.'),
            ({'kind': 'add_zooms'}, 'add_zooms takes section_ids or clip_ids, not both.'),
            ({**SECTIONS, 'section_ids': []}, 'section_ids is a list'),
            ({**SECTIONS, 'section_ids': ['section:0'] * 2}, 'section_ids is a list'),
            ({**SECTIONS, 'section_ids': [str(i) for i in range(51)]}, 'section_ids is a list'),
            ({**CLIPS, 'clip_ids': ['nope']}, 'Unknown id nope.'),
            ({**MAP, 'asset_ids': ['/etc/passwd']}, chat.UNKNOWN_FILE),
            ({**MAP, 'asset_ids': ['1']}, chat.NOT_A_SCREENCAST),
            ({**MAP, 'asset_ids': ['silent']}, chat.SWITCHED_OFF),
            ({**EXPORT, 'note': 'extra'}, 'export_xml takes no other inputs.'),
        ):
            with self.subTest(arguments=arguments):
                answer = self.offer(arguments, ('timeline', {}))
                self.assertTrue(self.results[0]['isError'])
                self.assertIn(error, self.results[0]['content'][0]['text'])
                self.assertTrue(self.results[1]['content'][0]['text'].startswith('Timeline length'))
                self.assertNotIn('job', answer)

    def test_state_moves_forward_once_and_refusals_leave_file_untouched(self):
        answer = self.offer()
        started = self.result('chat.job', **self.params(answer))['message']['job']
        self.assertEqual(started['state'], 'started')
        self.assertTrue(started['updated_at'])
        done = self.result('chat.job', **self.params(answer, 'done', text='Saved Demo.xml.'))['message']['job']
        self.assertEqual((done['state'], done['text']), ('done', 'Saved Demo.xml.'))
        self.assertEqual(self.stored()[-1]['job'], done)
        fresh = self.offer()
        plain = self.ask()
        user = self.stored()[-2]
        shape = 'chat.job takes chat_id, message_id, state and an optional text of 1 to 300 characters'
        for params, message in (
            (self.params(answer, 'done'), chat.JOB_RAN), (self.params(answer), chat.JOB_RAN),
            (self.params(fresh, 'done'), chat.JOB_RAN), (self.params(fresh, 'running'), shape),
            (self.params(fresh, text=''), shape), (self.params(fresh, text='a' * 301), shape),
            (self.params(fresh, text=5), shape),
            (self.params(fresh, message_id='missing'), chat.JOB_GONE), (self.params(user), chat.JOB_GONE),
            (self.params(plain), chat.JOB_GONE), (self.params(fresh, chat_id='0' * 32), chat.UNKNOWN_CHAT),
        ):
            with self.subTest(params=params):
                before = self.history.read_bytes()
                self.assertEqual(self.refused('chat.job', **params), (INVALID_PARAMS, message))
                self.assertEqual(self.history.read_bytes(), before)

    def test_state_saves_while_export_and_a_later_answer_run(self):
        answer = self.offer()
        release = threading.Event()
        self.server._methods['export'] = (lambda p: release.wait(10), True)
        self.server._dispatch({'id': 500, 'method': 'export', 'params': {}})
        export = self.server._worker
        try:
            self.assertTrue(self.server._busy)
            self.result('chat.job', **self.params(answer))
            sent, gate = self.waiting()
            try:
                self.result('chat.job', **self.params(answer, 'done', text='Saved Demo.xml.'))
            finally:
                self.result('chat.cancel', turn_id=sent['turn_id'])
                gate.set()
                self.finish()
        finally:
            release.set()
            export.join(10)
        self.assertEqual(next(m for m in self.stored() if m['id'] == answer['id'])['job']['state'], 'done')

    def test_newer_chat_refuses_the_state_write(self):
        answer = self.offer()
        before = self.history.read_bytes()
        with patch.object(chat, 'VERSION', chat.VERSION - 1):
            self.assertEqual(self.refused('chat.job', **self.params(answer)), (INVALID_PARAMS, chat.NEWER))
        self.assertEqual(self.history.read_bytes(), before)

    def test_later_prompt_gets_the_offer_and_result(self):
        for arguments, states, bracket in (
            (EXPORT, (), '[You offered the user a job: export the Premiere XML. The user has not run it.]'),
            (EXPORT, ('started', 'done'), 'It ran and finished: Saved Demo.xml.]'),
            (REDO, ('started', 'failed'), 'It ran and failed: This section changed. Cancel and open Redo again.]'),
            (REPROCESS, ('started',), 'The user started it; no result was recorded.]'),
            (REPROCESS, ('started', 'done'), 'It ran and finished: The project was processed again.]'),
            (REPROCESS, ('started', 'failed'), 'It ran and failed: Cancelled.]'),
            (CLIPS, (), 'add zooms and highlights to clips overlay:overlay'),
            (REDO, (), f'redo section section:1 with the note "{NOTE}"'),
        ):
            with self.subTest(arguments=arguments, states=states):
                answer = self.offer(arguments)
                for state in states:
                    text = {'done': 'Saved Demo.xml.', 'failed': 'This section changed. Cancel and open Redo again.'}
                    if arguments == REPROCESS:
                        text = {'done': 'The project was processed again.', 'failed': 'Cancelled.'}
                    self.result('chat.job', **self.params(answer, state, **({'text': text[state]} if state in text else {})))
                self.ask('Did it work?')
                self.assertIn(bracket, self.prompts[-1])

    def test_reprocess_result_can_save_without_an_open_project(self):
        for state, text in (('failed', 'Missing footage.'), ('done', 'The project was processed again.')):
            with self.subTest(state=state):
                answer = self.offer(REPROCESS)
                params = self.params(answer, state, text=text, project=str(self.project))
                fresh = Server(io.StringIO())
                with self.assertRaisesRegex(chat.RpcError, chat.JOB_RAN):
                    fresh.m_chat_job(params)
                self.result('chat.job', **self.params(answer))
                for overrides in ({'state': 'started'}, {'project': '.'}, {'project': str(self.root)}):
                    with self.subTest(overrides=overrides), self.assertRaises(chat.RpcError):
                        fresh.m_chat_job({**params, **overrides})
                result = fresh.m_chat_job(params)
                self.assertEqual(result['message']['job']['text'], text)
                self.assertEqual(self.stored()[-1]['job']['state'], state)
                with self.assertRaisesRegex(chat.RpcError, chat.JOB_RAN):
                    fresh.m_chat_job({**params, 'state': 'failed'})

    def test_reprocess_result_path_cannot_write_for_a_different_job(self):
        answer = self.offer(EXPORT)
        self.result('chat.job', **self.params(answer))
        fresh = Server(io.StringIO())
        with self.assertRaisesRegex(chat.RpcError, 'only allowed for a reprocess result'):
            fresh.m_chat_job(self.params(answer, 'done', project=str(self.project)))
        self.assertEqual(self.stored()[-1]['job']['state'], 'started')

    def test_reprocess_refuses_a_newer_saved_cut(self):
        answer = self.offer(REPROCESS)
        revision = answer['job']['revision']
        self.result('chat.job', **self.params(answer))
        self.result('edits.apply', kind='timeline_edit', action='move', clip_id='overlay:overlay', start_frame=90)
        fresh = Server(io.StringIO())
        params = {'project': str(self.project), 'inputs': [str(self.take)], 'script': str(self.script)}
        with self.assertRaisesRegex(chat.RpcError, 'The timeline changed since this was offered'):
            fresh.m_project_open({**params, 'expected_revision': revision})
        self.assertIsNone(fresh._session)
        fresh.m_project_open({**params, 'expected_revision': revision + 1})

    def test_summary_hides_the_job_bracket(self):
        self.offer()
        summary = {'id': 's1', 'role': 'summary', 'at': chat._now(), 'parts': [{'text': 'Earlier talk.'}],
                   'model': 'claude-haiku-5-5', 'message_count': 2}
        chat._save(self.project, [*self.stored(), summary], self.history.stem)
        self.ask()
        self.assertIn('Earlier talk.', self.prompts[-1])
        self.assertNotIn('You offered the user a job', self.prompts[-1])

    def test_version_and_damaged_records(self):
        self.assertEqual(chat.VERSION, 6)
        self.ask()
        path = self.history
        data = json.loads(path.read_text())
        for version in range(2, chat.VERSION + 1):
            with self.subTest(version=version):
                path.write_text(json.dumps({**data, 'schema_version': version}))
                listed = self.result('chat.list')
                self.assertNotIn('warning', listed)
                self.assertFalse(listed.get('unsupported'))
                self.ask()
                self.assertEqual(json.loads(path.read_text())['schema_version'], chat.VERSION)
        data['messages'][-1]['job'] = 'wrong'
        path.write_text(json.dumps(data))
        self.assertEqual(self.result('chat.list')['warning'], chat.SET_ASIDE)
        data['messages'][-1]['job'] = EXPORT
        path.write_text(json.dumps(data))
        self.assertNotIn('warning', self.result('chat.list'))
        self.ask()
        self.assertNotIn('You offered the user a job', self.prompts[-1])

    def test_busy_job_names(self):
        for method, params, name in (
            ('broll.run', {'redo': {'section': {}, 'revision': 0, 'feedback': ''}}, 'Redo section'),
            ('broll.run', {}, 'Plan Coverage'), ('broll.emphasize', {}, 'Zooms and highlights'),
        ):
            with self.subTest(name=name):
                release = threading.Event()
                self.server._methods[method] = (lambda p: release.wait(10), True)
                self.server._dispatch({'id': 500, 'method': method, 'params': params})
                worker = self.server._worker
                try:
                    self.assertEqual(self.server._timeline_job, name)
                    self.assertEqual(self.refused('chat.send', parts=[{'text': 'Hi'}], provider='claude', model='m'),
                                     (BUSY, f'The chat waits until {name} is done'))
                finally:
                    release.set()
                    worker.join(10)

    def test_instructions_and_tool_order(self):
        self.assertIn(chat.JOBS, chat.INSTRUCTIONS)
        self.assertIn(chat.ASKING, chat.INSTRUCTIONS)
        self.assertEqual(list(chat.TOOLS)[-1], 'offer_job')
        self.assertNotIn('offer_job', chat.CHANGING)
        (self.project / 'project.json').write_text('{}')
        text = self.tool('set_lexicon', changes=[{'word': 'Codex', 'dictionary': True, 'forms': ['code ex']}])
        self.assertIn('offer_job kind reprocess', text)
        self.assertNotIn('the chat cannot start that', text)

    def test_plain_answers_store_no_job(self):
        self.assertNotIn('job', self.ask())
        self.ask()
        self.assertNotIn('You offered the user a job', self.prompts[-1])


if __name__ == '__main__':
    unittest.main()
