import json
import shutil
import unittest
from copy import deepcopy
from unittest.mock import patch

from graycut import chat, server
from graycut.ai_provider import ProviderError
from graycut.cancel import Cancelled
from graycut.edits import HistoryError
from graycut.server import INVALID_EDIT, INVALID_PARAMS, RpcError
from test_chat_edit import EditFixture


class LongAnswerCase(EditFixture):
    def roadmap(self, under=True):
        entry = self.add('long.mp4')[0]
        self.write_map(entry, 1)
        screen = self.place() if under else None
        graphic = self.place(track='v3')
        return screen, graphic

    def changes(self):
        screen, graphic = self.roadmap()
        return [
            {'summary': 'Remove the graphic.', 'steps': [{'do': 'delete', 'clip_ids': [graphic]}]},
            {'summary': 'Move the screencast.', 'steps': [{'do': 'move', 'clip_ids': [screen], 'to': 230}]},
            {'summary': 'Split the screencast.', 'steps': [{'do': 'split', 'clip_ids': [screen], 'at': 232}]},
        ]

    @staticmethod
    def edit(call, change):
        call('timeline', {'start': 220, 'end': 236})
        return call('edit', change)

    def answer(self, count=3):
        changes = self.changes()[:count]
        layouts, results = [self.layout()], []

        def model(prompt, call, options):
            for change in changes:
                results.append(self.edit(call, change))
                layouts.append(self.layout())
            return {'text': 'Done.'}

        answer = self.ask(reply=model)
        for result in results:
            self.assertFalse(result.get('isError'), result)
        for result in results:
            self.assertTrue(result['content'][0]['text'].endswith(
                'Read the timeline again with the timeline tool before another edit.'), result)
        return answer, layouts

    @property
    def edit_history(self):
        return self.server._session.history

    def undo_params(self, answer):
        return {'op_ids': [record['op_id'] for record in answer['edits']], 'expected_revision': self.revision()}

    def snapshot(self):
        return self.layout(), self.revision(), self.edit_history.cursor, (self.project / 'edits.json').read_bytes()

    def unchanged_refusal(self, code, sentence=None, **params):
        before = self.snapshot()
        actual_code, message = self.refused('edits.undo_steps', **params)
        self.assertEqual(actual_code, code)
        if sentence is not None:
            self.assertEqual(message, sentence)
        self.assertEqual(self.snapshot(), before)

    def test_three_edits_are_saved_and_emitted_in_order(self):
        answer, layouts = self.answer()
        self.assertEqual(answer['status'], 'done')
        self.assertTrue(all(left != right for left, right in zip(layouts, layouts[1:])))
        stored = self.stored()[-1]
        self.assertNotIn('edit', stored)
        records = stored['edits']
        self.assertEqual(len(records), 3)
        self.assertEqual(records, answer['edits'])
        ops = self.edit_history.ops[-3:]
        self.assertEqual([r['op_id'] for r in records], [op['id'] for op in ops])
        self.assertEqual([op['chat']['question'] for op in ops], [answer['reply_to']] * 3)
        self.assertTrue(all(r['revision_after'] == r['revision_before'] + 1 for r in records))
        self.assertEqual([e['edit'] for e in self.events() if e['type'] == 'tool' and 'edit' in e], records)

    def test_group_undo_restores_exactly_and_normal_undo_moves_one_step(self):
        answer, layouts = self.answer()
        self.result('edits.undo')
        self.assertEqual(self.layout(), layouts[2])
        self.result('edits.redo')
        self.assertEqual(self.layout(), layouts[3])
        before = self.edit_history
        self.result('edits.undo_steps', **self.undo_params(answer))
        self.assertEqual(self.layout(), layouts[0])
        self.assertEqual((self.edit_history.cursor, self.revision()), (before.cursor - 3, before.revision + 3))
        self.assertEqual(json.loads((self.project / 'edits.json').read_text())['ops'], before.ops)

    def test_an_edit_requires_a_new_read_after_the_chats_own_edit(self):
        first, second, _ = self.changes()
        replies = self.tools(('timeline', {}), ('edit', first), ('edit', second),
                             ('timeline', {}), ('edit', second))
        self.assertEqual([error for _, error in replies], [False, False, True, False, False])
        self.assertEqual(replies[2][0], chat.STALE_READ)
        self.assertEqual(len(self.stored()[-1]['edits']), 2)

    def test_group_undo_refuses_a_hand_edit_between_chat_edits(self):
        first, second, _ = self.changes()
        stale = []

        def model(prompt, call, options):
            self.edit(call, first)
            self.hand('audio_enabled', clip_id='audio:segment:0', enabled=False)
            stale.append(call('edit', second)['content'][0]['text'])
            self.edit(call, second)
            return {'text': 'Done.'}

        answer = self.ask(reply=model)
        self.assertEqual(stale, [chat.STALE_READ])
        self.assertEqual(len(answer['edits']), 2)
        self.unchanged_refusal(INVALID_EDIT, 'The timeline was also changed by hand. Use Undo in the Edit menu.',
                               **self.undo_params(answer))
        params = self.undo_params(answer)
        params['op_ids'].insert(1, self.edit_history.ops[self.edit_history.cursor - 2]['id'])
        self.unchanged_refusal(INVALID_EDIT, 'The timeline was also changed by hand. Use Undo in the Edit menu.',
                               **params)
        self.assertTrue(self.clip('audio:segment:0')['suppressed'])

    def test_group_undo_refuses_a_hand_edit_above_chat_edits(self):
        answer, _ = self.answer(2)
        self.hand('audio_enabled', clip_id='audio:segment:0', enabled=False)
        self.unchanged_refusal(INVALID_EDIT, 'The timeline was also changed by hand. Use Undo in the Edit menu.',
                               **self.undo_params(answer))
        self.unchanged_refusal(INVALID_EDIT, 'The timeline was also changed by hand. Use Undo in the Edit menu.',
                               op_ids=[self.edit_history.ops[self.edit_history.cursor - 1]['id']],
                               expected_revision=self.revision())
        self.assertTrue(self.clip('audio:segment:0')['suppressed'])

    def test_group_undo_refuses_when_the_first_answer_record_is_missing(self):
        answer, _ = self.answer()
        params = self.undo_params(answer)
        params['op_ids'] = params['op_ids'][1:]
        self.unchanged_refusal(INVALID_EDIT, 'Some changes from this answer are missing. Use Undo in the Edit menu.',
                               **params)

    def test_group_undo_refuses_steps_from_two_answers(self):
        first, second, _ = self.changes()
        ids = []
        for change in (first, second):
            results = self.tools(('timeline', {}), ('edit', change))
            self.assertFalse(results[-1][1])
            ids.append(self.stored()[-1]['edits'][0]['op_id'])
        self.unchanged_refusal(INVALID_EDIT, 'The timeline was also changed by hand. Use Undo in the Edit menu.',
                               op_ids=ids, expected_revision=self.revision())

    def test_invalid_group_undo_requests_change_nothing(self):
        answer, _ = self.answer(2)
        params = self.undo_params(answer)
        self.unchanged_refusal(INVALID_EDIT, 'The timeline changed. Nothing was undone.',
                               **{**params, 'expected_revision': self.revision() - 1})
        self.unchanged_refusal(INVALID_EDIT, 'The timeline changed. Nothing was undone.', op_ids=params['op_ids'])
        self.unchanged_refusal(INVALID_EDIT, 'The timeline was also changed by hand. Use Undo in the Edit menu.',
                               **{**params, 'op_ids': list(reversed(params['op_ids']))})
        self.result('edits.undo')
        self.unchanged_refusal(INVALID_EDIT, 'Part of this answer was already undone. Use Undo in the Edit menu.',
                               **self.undo_params(answer))
        self.unchanged_refusal(INVALID_PARAMS, expected_revision=self.revision())
        for ids in ([], [True], ['41'], [41, 41]):
            with self.subTest(ids=ids):
                self.unchanged_refusal(INVALID_PARAMS, op_ids=ids, expected_revision=self.revision())

    def test_failed_transcript_check_does_not_write_history(self):
        answer, _ = self.answer()
        validate = self.server._validate_transcript
        sentence = 'This clip is too short for its spoken words. Choose a longer duration.'
        calls = 0

        def fail_second(state):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RpcError(INVALID_EDIT, sentence)
            return validate(state)

        with patch.object(self.server, '_validate_transcript', side_effect=fail_second):
            self.unchanged_refusal(INVALID_EDIT, 'Nothing was undone. ' + sentence, **self.undo_params(answer))
        self.assertEqual(calls, 2)

    def test_failed_history_save_puts_saved_steps_back_and_pushes_revision(self):
        answer, layouts = self.answer()
        before = self.edit_history
        notes = len(self.wire())
        save = server.save_history
        calls = 0

        def fail_second(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise HistoryError('disk full')
            return save(*args)

        with patch.object(server, 'save_history', side_effect=fail_second):
            self.assertEqual(self.refused('edits.undo_steps', **self.undo_params(answer)),
                             (INVALID_EDIT, 'Nothing was undone. The history could not be saved: disk full'))
        self.assertEqual(self.layout(), layouts[-1])
        self.assertEqual((self.edit_history.cursor, self.edit_history.ops), (before.cursor, before.ops))
        disk = json.loads((self.project / 'edits.json').read_text())
        self.assertEqual((disk['cursor'], disk['ops'], disk['revision']), (before.cursor, before.ops, before.revision + 2))
        pushed = [m['params']['result']['revision'] for m in self.wire()[notes:] if m.get('method') == 'timeline.changed']
        self.assertEqual(pushed, [self.revision()])
        self.assertEqual(self.revision(), before.revision + 2)

    def test_failed_timeline_update_puts_all_steps_back_and_pushes_revision(self):
        answer, layouts = self.answer()
        before = self.edit_history
        notes = len(self.wire())
        write = server.write_edited_transcript
        calls = 0

        def fail_first(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError('disk full')
            return write(*args, **kwargs)

        with patch.object(server, 'write_edited_transcript', side_effect=fail_first):
            self.assertEqual(self.refused('edits.undo_steps', **self.undo_params(answer)),
                             (INVALID_EDIT, 'Nothing was undone. The timeline could not be updated: disk full'))
        self.assertEqual(self.layout(), layouts[-1])
        disk = json.loads((self.project / 'edits.json').read_text())
        self.assertEqual((disk['cursor'], disk['ops'], disk['revision']), (before.cursor, before.ops, before.revision + 6))
        pushed = [m['params']['result']['revision'] for m in self.wire()[notes:] if m.get('method') == 'timeline.changed']
        self.assertEqual(pushed, [disk['revision']])

    def test_stop_failure_and_timeout_keep_every_edit(self):
        changes = self.changes()[:2]
        before = self.layout()

        for exc, status in ((Cancelled(), 'cancelled'), (TimeoutError(), 'failed'), (ProviderError('Failed'), 'failed')):
            with self.subTest(failure=type(exc).__name__):
                def model(prompt, call, options):
                    for change in changes:
                        self.edit(call, change)
                    raise exc

                self.ask(reply=model)
                stored = self.stored()[-1]
                self.assertEqual(stored['status'], status)
                self.assertEqual(len(stored['edits']), 2)
                self.assertEqual(stored['edits'][-1]['revision_after'], self.revision())
                self.result('edits.undo_steps', **self.undo_params(stored))
                self.assertEqual(self.layout(), before)

    def test_recovery_rebuilds_both_records_even_if_one_was_undone(self):
        changes = self.changes()[:2]
        for undone in (False, True):
            with self.subTest(undone=undone):
                original = self.server
                _, gate = self.waiting()
                try:
                    for change in changes:
                        result = self.edit(original._chat.call, change)
                        self.assertFalse(result.get('isError'), result)
                    ids = [op['id'] for op in self.edit_history.ops[-2:]]
                    if undone:
                        self.result('edits.undo')
                    copied = self.root / f'crashed-{undone}'
                    shutil.copytree(self.project, copied)
                finally:
                    original._cancel_chat()
                    gate.set()
                    self.finish()
                self.server = self.opened(project=copied)
                made = self.result('chat.list')['messages'][-1]
                self.assertEqual((made['status'], made['parts']), ('cancelled', []))
                self.assertEqual([r['op_id'] for r in made['edits']], ids)
                self.assertEqual([r.get('revision_after') for r in made['edits']],
                                 [None, None if undone else self.revision()])
                self.ask()
                for change in changes:
                    self.assertIn('This answer changed the timeline: ' + change['summary'], self.prompts[-1])
                self.server = self.opened()
                if not undone:
                    self.result('edits.undo_steps', op_ids=ids, expected_revision=self.revision())

    def test_replay_names_all_edits_and_reports_each_undo(self):
        answer, _ = self.answer()
        for undone in (False, True):
            if undone:
                self.result('edits.undo_steps', **self.undo_params(answer))
            self.ask()
            tail = ' The user has undone that change since.' if undone else ''
            brackets = ' '.join(f"[This answer changed the timeline: {r['summary']}{tail}]" for r in answer['edits'])
            self.assertIn(brackets, self.prompts[-1])

    def test_replay_keeps_only_the_latest_thirty_earlier_edits(self):
        self.ask()
        for count in (40, 30):
            with self.subTest(count=count):
                messages = []
                for first in range(1, count + 1, 10):
                    question = {'id': str(first), 'at': 'now', 'role': 'user', 'parts': [{'text': 'Edit.'}]}
                    records = [{'kind': 'timeline', 'op_id': i, 'summary': f'Edit {i}.'} for i in range(first, first + 10)]
                    messages.extend((question, {'id': f'answer-{first}', 'at': 'now', 'role': 'assistant',
                                                'reply_to': question['id'], 'status': 'done', 'parts': [], 'edits': records}))
                messages.append({'id': 'summary', 'at': 'now', 'role': 'summary', 'model': 'stub',
                                 'message_count': len(messages), 'parts': [{'text': 'Summary.'}]})
                chat._save(self.project, messages, self.server._session.chat_id)
                self.ask()
                block = self.prompts[-1].split('Current state of earlier timeline edits:\n')[1]
                lines = [line for line in block.splitlines() if 'timeline' in line and
                         ('changed the timeline:' in line or 'older timeline edits' in line)]
                dropped = count - 30
                expected = [f'{dropped} older timeline edits are not listed.'] if dropped else []
                expected.extend(f'[This answer changed the timeline: Edit {i}. The user has undone that change since.]'
                                for i in range(dropped + 1, count + 1))
                self.assertEqual(lines, expected)

    def test_version_two_opens_replays_legacy_edit_and_upgrades_on_save(self):
        _, graphic = self.roadmap()
        self.change({'do': 'delete', 'clip_ids': [graphic]})
        data = json.loads(self.history.read_bytes())
        data['schema_version'] = 2
        answer = data['messages'][-1]
        answer['edit'] = answer.pop('edits')[0]
        self.history.write_text(json.dumps(data))
        listed = self.result('chat.list')
        self.assertNotIn('warning', listed)
        self.assertFalse(listed.get('unsupported'))
        self.assertEqual(listed['messages'][-1], answer)
        self.assertEqual(json.loads(self.history.read_bytes())['schema_version'], 2)
        self.ask()
        self.assertIn('[This answer changed the timeline: Change these clips.]', self.prompts[-1])
        saved = json.loads(self.history.read_bytes())
        self.assertEqual(saved['schema_version'], chat.VERSION)
        self.assertEqual(saved['messages'][-3], answer)

    def test_older_reader_refuses_a_newer_file_and_leaves_it_untouched(self):
        self.ask()
        path = self.history
        before, files = path.read_bytes(), set(path.parent.iterdir())
        with patch.object(chat, 'VERSION', 2):
            listed = self.result('chat.list')
            self.assertTrue(listed['unsupported'])
            self.assertNotIn('warning', listed)
            self.assertEqual(self.refused('chat.send', parts=[{'text': 'Hello'}], provider='claude', model='m'),
                             (INVALID_PARAMS, chat.NEWER))
        self.assertEqual((path.read_bytes(), set(path.parent.iterdir())), (before, files))

    def test_chat_reader_validates_list_shape_and_ignores_damaged_records(self):
        self.ask()
        valid = json.loads(self.history.read_bytes())
        for version, edits in ((3, 'wrong'), (1, [])):
            with self.subTest(version=version):
                path = self.history
                data = deepcopy(valid)
                data.update(schema_version=version, id=path.stem)
                data['messages'][-1]['edits'] = edits
                path.write_text(json.dumps(data))
                self.assertEqual(self.result('chat.list')['warning'], chat.SET_ASIDE)
                self.assertTrue(list(path.parent.glob(path.name + '.corrupt-*')))
        self.ask()
        data = json.loads(self.history.read_bytes())
        data['messages'][-1]['edits'] = [{'kind': 'timeline', 'op_id': True, 'summary': 'Damaged.'},
                                        {'kind': 'timeline', 'op_id': 100, 'summary': 'Good.'}]
        self.history.write_text(json.dumps(data))
        self.assertNotIn('warning', self.result('chat.list'))
        self.ask()
        self.assertIn('This answer changed the timeline: Good.', self.prompts[-1])
        self.assertNotIn('Damaged.', self.prompts[-1])

    def test_a_single_edit_writes_the_same_history_operation(self):
        _, graphic = self.roadmap()
        text, error = self.change({'do': 'delete', 'clip_ids': [graphic]})
        self.assertFalse(error, text)
        op = deepcopy(self.edit_history.ops[-1])
        del op['id'], op['chat']['question']
        self.assertEqual(op, {'kind': 'timeline_edit', 'action': 'batch',
                              'steps': [{'action': 'delete_clips', 'clip_ids': ['placed:2', 'audio:placed:2']}],
                              'chat': {'summary': 'Change these clips.'}})


if __name__ == '__main__':
    unittest.main()
