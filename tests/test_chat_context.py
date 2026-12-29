import json
import math
import unittest

from graycut import chat
from graycut.ai_provider import ProviderError
from graycut.cancel import Cancelled
from graycut.server import INVALID_PARAMS

from test_chat import ChatCase, EMPTY_CONTEXT


CLAUDE = {'provider': 'claude', 'model': 'claude-haiku-5-5'}
CODEX = {'provider': 'codex', 'model': 'gpt-6.1-sol', 'effort': 'high'}


def post(role, identity, text, **fields):
    return {'id': identity, 'role': role, 'at': 'now', 'parts': [{'text': text}], **fields}


def answer(run=None, **fields):
    return post('assistant', 'answer', 'It is six seconds long.', reply_to='question', status='done',
                run=run or {}, **fields)


def answer_with_usage(prompt, call, options):
    for tokens in (1000, 1800):
        options['event']({'type': 'usage', 'input': tokens, 'window': 200000})
    return {'text': 'Fine.', 'model': 'reported-name'}


def summarize_then_answer(prompt, call, options):
    if options['instructions'].startswith('Summarize'):
        return {'text': 'We discussed the running time.', 'model': 'reported-summary-name'}
    return answer_with_usage(prompt, call, options)


class ChatContextTests(ChatCase):
    def write_history(self, messages):
        self.result('chat.list')
        data = json.loads(self.history.read_text())
        self.history.write_text(json.dumps({**data, 'messages': messages}))

    def history_with_usage(self, tokens, model=CLAUDE['model'], provider='claude', window=200000):
        self.write_history([
            post('user', 'question', 'How long is the cut?'),
            answer({'first_input_tokens': tokens, 'window': window, 'provider': provider, 'model_id': model}),
        ])

    def done(self):
        return [event for event in self.events(self.events()[-1]['turn_id']) if event['type'] == 'done']

    def test_usage_events_reach_the_app_and_the_run_record(self):
        stored = self.ask(reply=answer_with_usage)
        self.assertEqual([(event['input_tokens'], event['window']) for event in self.events() if event['type'] == 'usage'],
                         [(1000, 200000), (1800, 200000)])
        self.assertEqual(stored, self.stored()[-1])
        self.assertEqual({key: stored['run'][key] for key in ('provider', 'model', 'model_id', 'first_input_tokens', 'window')},
                         {'provider': 'claude', 'model': 'reported-name', 'model_id': CLAUDE['model'],
                          'first_input_tokens': 1000, 'window': 200000})

    def test_a_company_without_numbers_leaves_the_record_without_them(self):
        run = self.ask()['run']
        self.assertEqual(run['model_id'], CLAUDE['model'])
        self.assertNotIn('first_input_tokens', run)
        self.assertNotIn('window', run)

    def test_between_answers_value_is_first_input_plus_text_since(self):
        stored = self.ask(reply=answer_with_usage)
        estimate = math.ceil(len('\n'.join(chat._replay([stored], None, set(), set()))) / 3.5)
        self.assertEqual(self.result('chat.list')['context'],
                         {'tokens': 1000 + estimate, 'window': 200000, **CLAUDE})
        self.assertEqual(self.done()[0]['context'], self.result('chat.list')['context'])

    def test_value_skips_answers_without_a_number_and_stops_at_the_newest_summary(self):
        first = answer({'first_input_tokens': 5000, 'window': 10000, 'provider': 'claude', 'model_id': CLAUDE['model']})
        for divider in (post('summary', 'divider', 'We discussed the cut.', model='haiku', message_count=1),
                        {'id': 'divider', 'role': 'break', 'at': 'now'}):
            with self.subTest(role=divider['role']):
                messages = [first, divider, {**answer(), 'id': 'new-answer'}]
                self.write_history(messages)
                estimate = math.ceil(len('\n'.join(chat._replay(messages, None, set(), set()))) / 3.5)
                self.assertEqual(self.result('chat.list')['context'],
                                 {'tokens': estimate, 'window': 10000, **CLAUDE})

    def test_value_includes_earlier_edit_lines(self):
        messages = [{**answer(edit={'kind': 'timeline', 'op_id': i, 'summary': f'Edit {i}'}), 'id': f'answer-{i}'}
                    for i in range(40)]
        messages.append(post('summary', 'summary', 'We edited the cut.', model='haiku', message_count=40))
        self.write_history(messages)
        with self.server._state_lock:
            layout = self.server._track_layout(self.server._last)
        estimate = math.ceil(len('\n'.join(chat._replay(messages, layout, set(), set()))) / 3.5)
        self.assertEqual(self.result('chat.list')['context']['tokens'], estimate)
        self.write_history([{key: value for key, value in message.items() if key != 'edit'} for message in messages])
        self.assertGreater(estimate, self.result('chat.list')['context']['tokens'])

    def test_empty_chat_is_zero(self):
        self.assertEqual(self.result('chat.list')['context'], EMPTY_CONTEXT)

    def test_send_at_85_percent_compacts_first_as_one_turn(self):
        self.history_with_usage(180000)
        self.ask('Continue', summarize_then_answer)
        self.assertEqual(len(self.options), 2)
        self.assertEqual((self.options[0]['tools'], self.options[0]['model']), ([], chat.COMPACT_MODEL))
        self.assertTrue(self.options[1]['tools'])
        events = self.events()
        self.assertEqual([(event['type'], event.get('done')) for event in events[:3]],
                         [('compacting', False), ('compacting', True), ('usage', None)])
        self.assertEqual(len(self.done()), 1)
        self.assertTrue(self.done()[0]['compacted'])
        summary, question, stored = self.stored()[-3:]
        self.assertEqual((summary['role'], question['role'], stored['role']), ('summary', 'user', 'assistant'))
        self.assertEqual((summary['message_count'], summary['model']), (2, 'reported-summary-name'))
        self.assertEqual(stored['reply_to'], question['id'])
        self.assertIn('We discussed the running time.', self.prompts[1])
        self.assertIn('New message from the user:\nContinue', self.prompts[1])
        self.assertNotIn('User: How long is the cut?', self.prompts[1])
        self.assertLess(self.done()[0]['context']['tokens'], 10000)

    def test_codex_compacts_with_the_chosen_model_using_its_summary_mode(self):
        self.history_with_usage(170000, CODEX['model'], provider='codex')
        self.ask('Continue', summarize_then_answer, **CODEX)
        summary, answer = self.options
        self.assertEqual((summary['provider'], summary['model'], summary['action']), ('codex', CODEX['model'], 'compact'))
        self.assertEqual((answer['provider'], answer['model'], answer['effort']), ('codex', CODEX['model'], 'high'))
        self.assertTrue(self.done()[0]['compacted'])

    def test_send_uses_the_published_context_even_if_undo_changes_the_replay(self):
        self.furnished()
        op_id = self.server._session.history.ops[-1]['id']
        edit = {'kind': 'timeline', 'op_id': op_id, 'summary': 'Placed the overlay.'}
        stored = answer({'first_input_tokens': 0, 'window': 200000, 'provider': 'claude',
                         'model_id': CLAUDE['model']}, edit=edit)
        self.write_history([stored])
        initial = self.result('chat.list')['context']['tokens']
        stored['run']['first_input_tokens'] = 169999 - initial
        self.write_history([stored])
        self.assertEqual(self.result('chat.list')['context']['tokens'], 169999)
        self.result('edits.undo')
        with self.server._state_lock:
            inputs = chat._replay_inputs(self.server, self.server._session)
        self.assertGreaterEqual(chat.context_value([stored], *inputs)['tokens'], 170000)
        self.ask('Continue', summarize_then_answer)
        self.assertEqual(len(self.options), 1)
        self.assertIn('The user has undone that change since.', self.prompts[-1])

    def test_no_compaction_below_85_or_after_a_change_of_model(self):
        for tokens, model, window in ((168000, CLAUDE['model'], 200000), (190000, 'sonnet', 200000),
                                      (190000, CLAUDE['model'], None)):
            with self.subTest(tokens=tokens, model=model, window=window):
                self.history_with_usage(tokens, model, window=window)
                self.options.clear()
                self.ask('Continue', summarize_then_answer)
                self.assertEqual(len(self.options), 1)
                self.assertFalse(any(event['type'] == 'compacting' for event in self.events()))

    def test_a_failed_compaction_still_answers_with_one_warning(self):
        self.history_with_usage(180000)

        def failing_summary(prompt, call, options):
            if options['instructions'].startswith('Summarize'):
                raise ProviderError('Not logged in')
            return answer_with_usage(prompt, call, options)

        self.assertEqual(self.ask(reply=failing_summary)['status'], 'done')
        self.assertEqual([message['role'] for message in self.stored()], ['user', 'assistant', 'user', 'assistant'])
        self.assertEqual(len(self.done()), 1)
        self.assertEqual(self.done()[0]['warning'], 'The chat was not compacted: Not logged in')
        self.assertNotIn('compacted', self.done()[0])

    def test_stop_during_compaction_stores_a_stopped_answer(self):
        self.history_with_usage(180000)

        def stopped_summary(prompt, call, options):
            if options['instructions'].startswith('Summarize'):
                self.server._cancel_chat()
                raise Cancelled()
            options['cancel'].check()
            return self.fine(prompt, call, options)

        self.assertEqual(self.ask(reply=stopped_summary)['status'], 'cancelled')
        self.assertEqual([message['role'] for message in self.stored()], ['user', 'assistant', 'user', 'assistant'])
        self.assertEqual(len(self.done()), 1)
        self.assertNotIn('warning', self.done()[0])

    def test_right_after_a_compaction_the_next_send_does_not_compact_again(self):
        self.history_with_usage(180000)
        self.ask('Continue', summarize_then_answer)
        self.assertTrue(self.done()[0]['compacted'])
        self.options.clear()
        self.ask('Thanks', summarize_then_answer)
        self.assertEqual(len(self.options), 1)
        self.assertNotIn('compacted', self.done()[0])

    def test_compact_command_uses_the_chats_company(self):
        self.ask(reply=answer_with_usage)
        self.model = summarize_then_answer
        for params, expected in ((CODEX, ('codex', CODEX['model'], 'compact')), ({}, ('claude', chat.COMPACT_MODEL, 'run'))):
            self.result('chat.compact', **params)
            self.finish()
            call = self.options[-1]
            self.assertEqual((call['provider'], call['model'], call['action']), expected)
            self.assertEqual(self.done()[0]['message']['role'], 'summary')
            self.assertEqual(self.done()[0]['context'], self.result('chat.list')['context'])

    def test_invalid_compaction_effort_is_refused(self):
        self.ask()
        for method in ('chat.send', 'chat.compact'):
            with self.subTest(method=method):
                reply = self.request(method, parts=[{'text': 'Hi'}], **CLAUDE, effort=7)
                if 'result' in reply:
                    self.finish()
                self.assertEqual(reply.get('error'), {'code': INVALID_PARAMS, 'message': 'Choose an AI model in Settings first.'})

    def test_too_slow_follows_the_limit(self):
        def timeout(*args):
            raise TimeoutError()

        expected = f'The AI took longer than {chat.TIMEOUT_S // 60} minutes.'
        self.assertEqual(chat.TOO_SLOW, expected)
        self.assertEqual(self.ask(reply=timeout)['error'], {'kind': 'timeout', 'message': expected})


if __name__ == '__main__':
    unittest.main()
