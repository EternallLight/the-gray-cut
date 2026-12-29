import json
import unittest
from unittest.mock import patch

from graycut import chat, references
from graycut.ai_provider import ProviderError
from graycut.server import BUSY, INVALID_PARAMS
from test_chat import ChatCase


def question(identity, text):
    return {'id': identity, 'role': 'user', 'at': '2026-11-16T10:00:00Z', 'parts': [{'text': text}]}


class ChatsTests(ChatCase):
    def compact(self, **params):
        self.result('chat.compact', **params)
        self.finish()
        listed = self.result('chat.list', **params)
        done = self.events()[-1]
        return {**listed, **({'warning': done['warning']} if 'warning' in done else {})}

    def test_migration_preserves_each_stretch_and_the_original(self):
        messages = [question('q1', 'First conversation'),
                    {'id': 'b', 'role': 'break', 'at': '2026-11-16T11:00:00Z'},
                    question('q2', 'Second conversation')]
        original = json.dumps({'schema_version': 1, 'messages': messages})
        self.history.write_text(original)
        listed = self.result('chat.list')
        self.assertEqual([item['title'] for item in listed['chats']], ['Second conversation', 'First conversation'])
        self.assertEqual(listed['messages'], [messages[-1]])
        old = self.result('chat.list', chat_id=listed['chats'][-1]['id'])
        self.assertEqual(old['messages'], [messages[0]])
        self.assertFalse((self.project / 'chat.json').exists())
        self.assertEqual([p.read_text() for p in self.project.glob('chat.json.migrated-*')], [original])
        self.assertEqual(len(self.result('chat.list')['chats']), 2)

    def test_migration_retries_without_duplicates_after_a_partial_write(self):
        self.history.write_text(json.dumps({'schema_version': 1, 'messages': [question('a', 'One'),
            {'id': 'b', 'role': 'break', 'at': 'now'}, question('c', 'Two')]}))
        original = chat.atomic_write
        calls = []
        def fail_second(path, data):
            calls.append(path)
            if len(calls) == 2:
                raise OSError('Disk full')
            return original(path, data)
        with patch('graycut.chat.atomic_write', side_effect=fail_second), patch('traceback.print_exc'):
            self.assertIn('error', self.request('chat.list'))
        self.assertTrue(self.history.exists())
        self.assertEqual(len(self.result('chat.list')['chats']), 2)
        self.assertEqual(len(list((self.project / 'chats').glob('*.json'))), 2)

    def test_migration_keeps_dates_and_never_rewrites_a_migrated_chat(self):
        original = json.dumps({'schema_version': 1, 'messages': [
            {'id': 'b0', 'role': 'break', 'at': '2026-01-01T09:00:00Z'}, question('q1', 'Old question')]})
        self.history.write_text(original)
        listed = self.result('chat.list')
        self.assertEqual([item['created_at'] for item in listed['chats']], ['2026-01-01T09:00:00.000000Z'])
        path = self.project / 'chats' / f"{listed['chat_id']}.json"
        data = json.loads(path.read_text())
        data['messages'].append(question('q2', 'Newer question'))
        path.write_text(json.dumps(data))
        (self.project / 'chat.json').write_text(original)
        self.assertEqual([m['id'] for m in self.result('chat.list')['messages']], ['q1', 'q2'])

    def test_full_memory_and_per_chat_isolation(self):
        messages = [question(str(i), f'Question {i}: ' + 'x' * 1000) for i in range(520)]
        self.history.write_text(json.dumps({'schema_version': 1, 'messages': messages}))
        first = self.result('chat.list')['chat_id']
        self.ask('Remember everything', chat_id=first)
        self.assertIn('Question 0:', self.prompts[-1])
        self.assertIn('Question 519:', self.prompts[-1])
        self.assertEqual(len(self.result('chat.list', chat_id=first)['messages']), 522)
        second = self.result('chat.clear')['chat_id']
        self.ask('Other chat', chat_id=second)
        self.assertNotIn('Question 0:', self.prompts[-1])
        self.ask('Back again', chat_id=first)
        self.assertIn('Remember everything', self.prompts[-1])
        self.assertNotIn('Other chat', self.prompts[-1])

    def test_new_chat_while_answering_keeps_the_answer_in_its_chat(self):
        first = self.result('chat.list')['chat_id']
        sent, gate = self.waiting()
        second = self.result('chat.clear')['chat_id']
        self.assertNotEqual(first, second)
        listed = self.result('chat.list', chat_id=second)
        self.assertEqual((listed['messages'], listed['running_chat_id']), ([], first))
        self.assertEqual(self.refused('chat.send', chat_id=second, parts=[{'text': 'Other'}],
                                     provider='claude', model='m')[0], BUSY)
        self.assertEqual(self.refused('chat.compact', chat_id=first)[0], BUSY)
        self.result('chat.cancel')
        gate.set()
        self.finish()
        self.assertEqual(self.events(sent['turn_id'])[-1]['chat_id'], first)
        self.assertEqual(self.result('chat.list', chat_id=second)['messages'], [])
        self.assertEqual([m['role'] for m in self.result('chat.list', chat_id=first)['messages']], ['user', 'assistant'])

    def test_two_windows_cannot_answer_at_once_but_can_make_chats(self):
        sent, gate = self.waiting()
        old, old_out = self.server, self.out
        self.server = self.opened()
        self.result('chat.clear')
        self.assertEqual(self.refused('chat.send', parts=[{'text': 'Other window'}], provider='claude', model='m')[0], BUSY)
        self.assertEqual(self.refused('chat.compact')[0], BUSY)
        self.server = old
        self.out = old_out
        self.result('chat.cancel')
        gate.set()
        self.finish()

    def test_bad_file_and_unknown_id_do_not_hide_other_chats(self):
        first = self.result('chat.list')['chat_id']
        self.ask('Still here')
        second = self.result('chat.clear')['chat_id']
        (self.project / 'chats' / f'{second}.json').write_text('{broken')
        listed = self.result('chat.list', chat_id=first)
        self.assertEqual(listed['messages'][0]['parts'], [{'text': 'Still here'}])
        self.assertEqual(len(listed['chats']), 1)
        self.assertIn('warning', listed)
        self.assertTrue(list((self.project / 'chats').glob('*.corrupt-*')))
        self.assertEqual(self.refused('chat.list', chat_id='../project.json')[0], INVALID_PARAMS)
        self.assertEqual(self.refused('chat.list', chat_id='f' * 32)[0], INVALID_PARAMS)

    def test_newer_chat_json_does_not_hide_other_chats(self):
        self.ask('Still here')
        healthy = self.result('chat.list')['chat_id']
        text = json.dumps({'schema_version': 99, 'messages': 'something new'})
        (self.project / 'chat.json').write_text(text)
        listed = self.result('chat.list', chat_id=healthy)
        self.assertEqual(listed['messages'][0]['parts'], [{'text': 'Still here'}])
        self.assertEqual([item['title'] for item in listed['chats']], ['Still here', 'Chat from a newer build'])
        self.assertNotEqual(self.result('chat.clear')['chat_id'], healthy)
        self.assertEqual((self.project / 'chat.json').read_text(), text)

    def test_compaction_replaces_prompt_memory_but_keeps_disk_history(self):
        self.ask('Please fix the intro')
        before = self.result('chat.list')
        self.model = lambda *args: {'text': 'Asked: fix intro. Changed: nothing. Open: choose a shot.', 'model': 'claude-haiku-5-5'}
        compacted = self.compact(chat_id=before['chat_id'])
        summary = compacted['messages'][-1]
        self.assertEqual(compacted['messages'][:-1], before['messages'])
        self.assertEqual((summary['role'], summary['message_count'], summary['model']), ('summary', 2, 'claude-haiku-5-5'))
        self.assertEqual((self.options[-1]['provider'], self.options[-1]['model'], self.options[-1]['tools']),
                         ('claude', 'claude-haiku-5-5', []))
        self.ask('Continue')
        self.assertIn('Asked: fix intro.', self.prompts[-1])
        self.assertNotIn('User: Please fix the intro', self.prompts[-1])
        self.assertEqual(len(self.result('chat.list')['messages']), 5)
        self.compact()
        self.assertIn('Continue', self.prompts[-1])
        self.assertNotIn('User: Please fix the intro', self.prompts[-1])

    def test_failed_or_empty_compaction_changes_nothing(self):
        self.ask('Keep this')
        before = self.result('chat.list')
        for error in (ProviderError('Not logged in', 'signed_out'), ProviderError('Usage limit reached', 'usage_limit'),
                      ProviderError('claude is not installed', 'not_installed')):
            def failing(*args):
                raise error
            self.model = failing
            response = self.compact()
            self.assertIn(str(error), response['warning'])
            self.assertEqual(self.result('chat.list'), before)
        self.model = lambda *args: {'text': ''}
        self.assertIn('warning', self.compact())
        self.assertEqual(self.result('chat.list'), before)

    def test_compacted_edits_keep_live_status_and_references(self):
        self.furnished()
        self.tools(('timeline', {}), ('edit', {'summary': 'Muted the first clip.',
                   'steps': [{'do': 'sound', 'clip_id': 'segment:0', 'on': False}]}))
        op_id = self.server._session.history.active[-1]['id']
        messages = self.result('chat.list')['messages']
        layout = self.server._track_layout(self.server._last)
        reference = references.capture(layout, {'kind': 'point', 'at': 1.5,
                                               'clip_id': 'overlay:overlay'}, 30)
        messages[-1]['parts'].append({'ref': reference, 'label': '0:01.5'})
        chat._save(self.project, messages, self.server._session.chat_id)
        for _ in range(2):
            self.model = lambda *args: {'text': 'The first clip was muted as requested.'}
            self.compact()
        self.result('edits.undo')
        self.ask('What changed?')
        self.assertIn('Muted the first clip. The user has undone that change since.', self.prompts[-1])
        self.result('edits.redo')
        self.result('edits.apply', kind='timeline_edit', action='move', clip_id='overlay:overlay', start_frame=90)
        self.ask('And now?')
        self.assertIn('This answer changed the timeline: Muted the first clip.', self.prompts[-1])
        self.assertNotIn('The user has undone', self.prompts[-1])
        self.assertIn('[[3.5]]', self.prompts[-1])
        self.assertNotIn('[[1.5]]', self.prompts[-1])
        for state in ('rejected', 'orphaned'):
            next(entry for entry in self.server._last.edit_log if entry['id'] == op_id)['status'] = state
            self.ask('And after rebuilding?')
            self.assertIn('Muted the first clip. A rebuild of the cut has dropped that change since.', self.prompts[-1])

    def test_legacy_summary_keeps_every_edit_but_respects_a_chat_break(self):
        messages = [question('q', 'Mute clips.'), *[
            {'id': f'a{i}', 'role': 'assistant', 'at': 'now', 'status': status, 'reply_to': 'q',
             'parts': [{'text': 'A long old answer.'}],
             'edit': {'kind': 'group', 'op_id': i, 'summary': f'Muted clip {i}.'}}
            for i, status in enumerate(('done', 'cancelled', 'failed'), 1)]]
        summary = {'id': 's', 'role': 'summary', 'at': 'now', 'parts': [{'text': 'Clips muted.'}],
                   'model': 'fake', 'message_count': len(messages)}
        replay = '\n'.join(chat._replay([*messages, summary], None, {2, 3}, {3}))
        for expected in ('Muted clip 1. The user has undone that change since.',
                         'This answer changed the timeline: Muted clip 2.',
                         'Muted clip 3. A rebuild of the cut has dropped that change since.'):
            self.assertIn(expected, replay)
        self.assertNotIn('A long old answer.', replay)
        self.assertNotIn('Mute clips.', replay)
        self.assertNotIn('Muted clip', '\n'.join(chat._replay(
            [*messages, {'id': 'b', 'role': 'break', 'at': 'now'}, summary], None, set(), set())))

    def test_partial_answers_are_also_part_of_memory(self):
        def failing(prompt, call, options):
            options['event']({'type': 'delta', 'text': 'I checked the intro title.'})
            raise ProviderError('Connection lost')
        self.ask('Check the intro', reply=failing)
        self.ask('Continue')
        self.assertIn('I checked the intro title.', self.prompts[-1])
        self.assertIn('this answer stopped before it was finished', self.prompts[-1])

    def test_context_overflow_names_compact(self):
        for message in ('Prompt is too long', 'The input exceeds the context window of this model',
                        'Codex ran out of room in the model’s context window', 'maximum context length exceeded'):
            with self.subTest(message=message):
                def overflow(*args):
                    raise ProviderError(message)
                answer = self.ask(reply=overflow)
                self.assertIn('/compact', answer['error']['message'])

    def test_slash_text_never_reaches_the_provider(self):
        for command in ('/clear', '/compact', '/unknown'):
            self.assertEqual(self.refused('chat.send', parts=[{'text': command}], provider='claude', model='m')[0], INVALID_PARAMS)
        self.assertEqual(self.prompts, [])


if __name__ == '__main__':
    unittest.main()
