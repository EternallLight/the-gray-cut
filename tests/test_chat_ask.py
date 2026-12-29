import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from graycut import chat
from graycut.broll_run import load_settings, save_settings
from graycut.cancel import Cancelled
from graycut.server import INVALID_PARAMS
from test_chat import ChatCase


class AskCase(ChatCase):
    def setUp(self):
        super().setUp()
        _, self.silent = self.furnished()
        self.choices = [{'label': 'The terminal', 'asset_id': 'screen', 'seconds': 1},
                        {'label': 'The settings page', 'asset_id': 'silent', 'seconds': 2.5}]

    def asset(self, path, timebase=30):
        asset = super().asset(path, timebase)
        return replace(asset, width=0, height=0) if asset.id == 'voice' else asset

    def asking(self, *after, question='Which screencast?', choices=None, stop=False):
        def model(prompt, call, options):
            self.results = [call('ask', {'question': question, 'choices': self.choices if choices is None else choices})]
            self.results.extend(call(name, arguments) for name, arguments in after)
            if stop:
                raise Cancelled()
            return {'text': 'Both could work.'}
        return model

    def test_question_is_stored_on_a_done_answer(self):
        answer = self.ask(reply=self.asking())
        self.assertEqual(answer['status'], 'done')
        self.assertEqual(answer['ask'], {'question': 'Which screencast?', 'choices': self.choices})
        self.assertIs(type(answer['ask']['choices'][0]['seconds']), float)
        self.assertEqual(self.results, [{'content': [{'type': 'text', 'text': chat.ASKED}]}])
        self.assertEqual(answer['tools'][-1], {'name': 'ask', 'summary': 'a question'})
        self.assertEqual([event['name'] for event in self.events() if event['type'] == 'tool'], ['ask'])
        self.assertEqual(self.stored()[-1], answer)

    def test_question_closes_every_tool_without_changing_the_timeline(self):
        def state():
            return self.server._track_layout(self.server._last), self.server._session.history.revision

        before = state()
        answer = self.ask(reply=self.asking(
            ('timeline', {}), ('media', {}),
            ('look', {'times': [1]}),
            ('picture', {'id': 'unknown'}),
            ('play', {'start': 1, 'end': 2}),
            ('history', {'do': 'undo', 'steps': 1}),
            ('edit', {'summary': 'Delete it.', 'steps': [{'do': 'delete', 'clip_ids': ['overlay:overlay']}]}),
            ('ask', {'question': 'Other?', 'choices': [{'label': 'A'}, {'label': 'B'}]}),
            *(('timeline', {}) for _ in range(chat.TOOL_BUDGET))))
        self.assertEqual(self.results[1:], [{'content': [{'type': 'text', 'text': 'Finish your answer now.'}]}]
                         * (8 + chat.TOOL_BUDGET))
        self.assertEqual(state(), before)
        self.assertFalse(any(event['type'] == 'action' for event in self.events()))
        self.assertEqual(answer['status'], 'done')
        self.assertEqual(answer['ask']['question'], 'Which screencast?')
        self.assertEqual([tool['name'] for tool in answer['tools']], ['ask'])
        self.assertTrue({'edit', 'edits'}.isdisjoint(answer))

    def test_refused_questions_keep_the_tools_open(self):
        self.add('voice.mp4')
        choice_count = 'choices is a list of 2 to 4 choices.'
        choice_shape = 'A choice is {"label"}'
        label = 'Each choice needs a label of 1 to 80 characters.'
        source_time = 'seconds is a source second between 0 and 4.0'
        cases = [
            ({'choices': [self.choices[0]]}, choice_count),
            ({'choices': self.choices * 2 + self.choices[:1]}, choice_count),
            ({'choices': 'not choices'}, choice_count),
            ({}, 'question is one line'),
            ({'question': 'q' * 301}, 'question is one line'),
        ]
        bad_choices = [
            ('a choice', choice_shape), ({'label': 'A', 'color': 'blue'}, choice_shape),
            ({'label': ''}, label), ({'label': '   '}, label), ({'label': 'a' * 81}, label),
            ({'label': 'A', 'asset_id': 'screen'}, choice_shape), ({'label': 'A', 'seconds': 1}, choice_shape),
            ({**self.choices[0], 'at': 1}, choice_shape),
            ({**self.choices[0], 'asset_id': '/etc/passwd'}, chat.UNKNOWN_FILE),
            ({**self.choices[0], 'asset_id': 'voice'}, chat.NO_PICTURE),
            *[({**self.choices[0], 'seconds': seconds}, source_time)
              for seconds in (-1, 5, True, '1', float('nan'), float('inf'))],
            ({'label': 'A', 'at': 7}, 'at is a timeline second between 0 and'),
        ]
        cases.extend(({'choices': [value, self.choices[1]]}, error) for value, error in bad_choices)
        for arguments, error in cases:
            with self.subTest(arguments=arguments):
                if arguments:
                    arguments = {'question': 'Which?', 'choices': self.choices, **arguments}
                else:
                    arguments = {'choices': self.choices}
                results = []

                def model(prompt, call, options):
                    results.extend([call('ask', arguments), call('timeline', {})])
                    return {'text': 'The timeline is six seconds.'}

                answer = self.ask(reply=model)
                self.assertNotIn('ask', answer)
                self.assertTrue(results[0]['isError'])
                self.assertIn(error, results[0]['content'][0]['text'])
                self.assertNotIn('isError', results[1])
                self.assertTrue(results[1]['content'][0]['text'].startswith('Timeline length'))

    def test_cleaned_timeline_and_text_choices_and_switched_off_source(self):
        answer = self.ask(reply=self.asking(question='Which\n one?', choices=[{'label': '  The   cut  ', 'at': 1},
                                                                             {'label': 'Neither'}]))
        self.assertEqual(answer['ask'], {'question': 'Which one?', 'choices': [{'label': 'The cut', 'at': 1.0},
                                                                              {'label': 'Neither'}]})
        self.assertIs(type(answer['ask']['choices'][0]['at']), float)
        project = str(self.project)
        save_settings(project, {**load_settings(project), 'screencasts_off': [self.silent.id]})
        answer = self.ask(reply=self.asking())
        self.assertEqual(answer['ask']['choices'], self.choices)
        self.assertIn('Option 1: The cut (timeline second 1.0). Option 2: Neither.', self.prompts[-1])

    def test_stop_keeps_the_question(self):
        answer = self.ask(reply=self.asking(stop=True))
        self.assertEqual(answer['status'], 'cancelled')
        self.assertEqual(answer['ask']['question'], 'Which screencast?')

    def test_next_prompt_replays_the_question_before_the_pick(self):
        self.ask(reply=self.asking())
        self.ask('Option 2: The settings page')
        prompt = self.prompts[-1]
        bracket = ('[You asked the user: Which screencast? Option 1: The terminal (asset screen at source second 1.0). '
                   'Option 2: The settings page (asset silent at source second 2.5). The user answers with a new message.]')
        self.assertLess(prompt.index(bracket), prompt.index('New message from the user:\nOption 2: The settings page'))

    def test_automatic_compaction_preserves_the_choices_for_the_immediate_reply(self):
        def full_context(prompt, call, options):
            options['event']({'type': 'usage', 'input': 180000, 'window': 200000})
            return self.asking()(prompt, call, options)

        def summarized_reply(prompt, call, options):
            return {'text': 'We discussed the footage.'}

        self.ask(reply=full_context)
        self.ask('Option 2: The settings page', summarized_reply)
        self.assertEqual(self.stored()[-3]['role'], 'summary')
        prompt = self.prompts[-1]
        self.assertIn('Summary of earlier conversation: We discussed the footage.', prompt)
        self.assertLess(prompt.index('Option 2: The settings page (asset silent at source second 2.5)'),
                        prompt.index('New message from the user:\nOption 2: The settings page'))

    def test_summary_hides_the_question_bracket(self):
        self.ask(reply=self.asking())
        summary = {'id': 's1', 'role': 'summary', 'at': chat._now(), 'parts': [{'text': 'Earlier talk.'}],
                   'model': 'claude-haiku-5-5', 'message_count': 2}
        chat._save(self.project, [*self.stored(), summary], self.history.stem)
        self.ask()
        self.assertIn('Earlier talk.', self.prompts[-1])
        self.assertNotIn('You asked the user', self.prompts[-1])

    def test_older_chats_open_and_save_at_the_current_version(self):
        self.assertEqual(chat.VERSION, 6)
        self.ask()
        path = self.history
        for version in range(2, chat.VERSION):
            with self.subTest(version=version):
                data = json.loads(path.read_text())
                path.write_text(json.dumps({**data, 'schema_version': version}))
                listed = self.result('chat.list')
                self.assertNotIn('warning', listed)
                self.assertFalse(listed.get('unsupported'))
                self.ask()
                saved = json.loads(path.read_text())
                self.assertEqual(saved['schema_version'], chat.VERSION)
                self.assertNotIn('ask', saved['messages'][1])

    def test_older_reader_leaves_newer_chat_untouched(self):
        self.ask(reply=self.asking())
        path = self.history
        before = path.read_bytes(), set(path.parent.iterdir())
        with patch.object(chat, 'VERSION', chat.VERSION - 1):
            listed = self.result('chat.list')
            self.assertTrue(listed['unsupported'])
            self.assertNotIn('warning', listed)
            self.assertEqual(self.refused('chat.send', parts=[{'text': 'Hello'}], provider='claude', model='m'),
                             (INVALID_PARAMS, chat.NEWER))
        self.assertEqual((path.read_bytes(), set(path.parent.iterdir())), before)

    def test_reader_sets_aside_non_object_questions_and_skips_damaged_objects_in_replay(self):
        self.ask()
        path = self.history
        data = json.loads(path.read_text())
        data['messages'][-1]['ask'] = 'wrong'
        path.write_text(json.dumps(data))
        self.assertEqual(self.result('chat.list')['warning'], chat.SET_ASIDE)
        self.assertTrue(list(path.parent.glob(path.name + '.corrupt-*')))
        self.ask()
        path = self.history
        data = json.loads(path.read_text())
        data['messages'][-1]['ask'] = {'question': 'Q', 'choices': [{'label': 'only one'}]}
        path.write_text(json.dumps(data))
        self.assertNotIn('warning', self.result('chat.list'))
        self.ask()
        self.assertNotIn('You asked the user', self.prompts[-1])

    def test_question_instructions_and_tool_are_available(self):
        self.ask()
        self.assertIn(chat.ASKING, self.options[-1]['instructions'])
        self.assertIn('Do not ask the user to confirm a change they asked for.', self.options[-1]['instructions'])
        self.assertEqual(self.options[-1]['tools'][-2]['name'], 'ask')
        self.assertNotIn('ask', chat.CHANGING)

    def test_plain_answers_do_not_store_a_question(self):
        answer = self.ask()
        self.assertNotIn('ask', answer)
        self.assertNotIn('You asked the user', self.prompts[-1])


if __name__ == '__main__':
    unittest.main()
