import threading
import unittest

from graycut import chat
from test_chat import ChatCase
from test_chat_edit import EditFixture


def payload(event):
    return {key: value for key, value in event.items() if key not in ('turn_id', 'chat_id', 'type')}


class HandsTests(ChatCase):
    def snapshot(self):
        files = {str(path.relative_to(self.root)): path.read_bytes() for path in sorted(self.root.rglob('*'))
                 if path.is_file() and path.name not in ('chat.lock', 'chat-answer.lock') and 'chats' not in path.parts}
        history = self.server._session.history
        return files, history.revision, len(history.ops)

    def action(self, name, arguments, summary, output, fields):
        self.furnished()
        before = self.snapshot()
        self.assertEqual(self.tools((name, arguments)), [(output, False)])
        note = {'name': name, 'summary': summary}
        self.assertEqual([(event['type'], payload(event)) for event in self.events()
                          if event['type'] in ('tool', 'action')],
                         [('tool', note), ('action', fields)])
        self.assertEqual(self.snapshot(), before)
        answer = self.stored()[-1]
        self.assertNotIn('edit', answer)
        self.assertEqual(answer['tools'], [note])

    def test_play_to_an_end(self):
        self.action('play', {'start': 1.5, 'end': 4}, '1.5 to 4.0',
                    'Playing from 1.5 to 4.0; playback stops there.', {'play_s': 1.5, 'play_to_s': 4})

    def test_play_to_the_end_of_the_timeline(self):
        self.action('play', {'start': 2}, 'from 2.0',
                    'Playing from 2.0 to the end of the timeline.', {'play_s': 2})

    def test_stop(self):
        self.action('stop', {}, '', 'Playback stopped.', {'stop': True})

    def test_fit_view(self):
        self.action('fit_view', {'start': 2, 'end': 4}, '2.0 to 4.0',
                    'The timeline view now shows 2.0 to 4.0.', {'fit_start_s': 2, 'fit_end_s': 4})

    def test_refusals_send_no_action(self):
        self.furnished()
        before = self.snapshot()
        bad_start = 'start is a timeline second from 0 to less than 6.0'
        bad_end = 'end is a timeline second after start and at most 6.0'
        invalid = [
            ('play', {}, bad_start),
            *[('play', {'start': start}, bad_start) for start in (-1, 6.0, True, float('nan'), '1', 10**400)],
            *[('play', {'start': 2, 'end': end}, bad_end) for end in (2, 6.1, False, float('inf'), None, 10**400)],
            ('fit_view', {'start': 2}, bad_end),
            ('fit_view', {'start': 4, 'end': 2}, bad_end),
            ('fit_view', {'start': 0, 'end': 6.5}, bad_end),
            ('play', None, 'Tool inputs must be an object'),
        ]
        self.assertEqual(self.tools(*[(name, arguments) for name, arguments, _ in invalid]),
                         [(error, True) for _, _, error in invalid])
        self.assertFalse(any(event['type'] in ('tool', 'action') for event in self.events()))
        self.assertEqual(self.stored()[-1]['tools'], [])
        self.assertEqual(self.snapshot(), before)

    def test_a_timeline_job_refuses_actions(self):
        self.furnished()
        started, release, checked = threading.Event(), threading.Event(), threading.Event()
        seen = []

        def job(params):
            started.set()
            release.wait(10)
            return {'ok': True}

        def after(call):
            for name, arguments in (('play', {'start': 1}), ('stop', {}), ('fit_view', {'start': 1, 'end': 2})):
                seen.append(call(name, arguments)['content'][0]['text'])
            checked.set()

        method = 'broll.run'
        self.server._methods[method] = (job, True)
        sent, gate = self.waiting(text='Waiting for the actions', after=after)
        self.server._dispatch({'id': 500, 'method': method})
        try:
            self.assertTrue(started.wait(10))
            gate.set()
            self.assertTrue(checked.wait(2))
            self.assertEqual(seen, [chat.JOB_RUNNING] * 3)
            self.assertFalse(any(event['type'] in ('tool', 'action') for event in self.events(sent['turn_id'])))
        finally:
            self.result('chat.cancel')
            gate.set()
            release.set()
            self.finish()
            self.server._worker.join(10)


class HandsAfterEditTests(EditFixture):
    def test_play_uses_the_edited_timeline(self):
        self.furnished()
        length_before = chat._length(self.server._track_layout(self.server._last))
        revision = self.revision()
        results = []

        def model(prompt, call, options):
            call('timeline', {})
            results.append(call('edit', {'summary': 'Cut the sentence.',
                                         'steps': [{'do': 'delete', 'clip_ids': ['segment:1']}]}))
            results.append(call('play', {'start': 0, 'end': length_before}))
            length = chat._length(self.server._track_layout(self.server._last))
            results.append(call('play', {'start': 0, 'end': length}))
            return {'text': 'Done.'}

        self.assertEqual(self.ask(reply=model)['status'], 'done')
        self.assertEqual(length_before, 240)
        length = chat._length(self.server._track_layout(self.server._last))
        self.assertLess(length, length_before)
        self.assertEqual(self.revision(), revision + 1)
        self.assertEqual([item.get('isError', False) for item in results], [False, True, False])
        self.assertEqual(results[1]['content'][0]['text'],
                         f'end is a timeline second after start and at most {length:.1f}')
        wire = self.wire()
        actions = [(index, payload(line['params'])) for index, line in enumerate(wire)
                   if line.get('method') == 'chat.event' and line['params']['type'] == 'action']
        self.assertEqual([fields for _, fields in actions], [{'play_s': 0, 'play_to_s': length}])
        self.assertLess(next(index for index, line in enumerate(wire) if line.get('method') == 'timeline.changed'),
                        actions[0][0])

    def actions(self, *calls):
        self.tools(('timeline', {}), *calls)
        return [payload(event) for event in self.events() if event['type'] == 'action']

    def two_screencasts(self):
        self.add('long.mp4')
        self.place(at=5900, length=101)
        return self.place(at=6001, length=601)

    def test_printed_clip_edges_seek_and_play_the_top_clip(self):
        self.two_screencasts()
        printed = ('go_to', {'time': 200.0}), ('play', {'start': 200.0, 'end': 220.1})
        self.assertEqual(self.actions(*printed), [{'seek_s': 6001 / 30}, {'play_s': 6001 / 30, 'play_to_s': 6602 / 30}])

    def test_printed_times_stay_literal_after_a_hand_edit_a_tie_or_on_hidden_footage(self):
        clip = self.two_screencasts()
        seen = []

        def model(prompt, call, options):
            call('timeline', {})
            self.hand('audio_enabled', clip_id='audio:segment:0', enabled=False)
            call('go_to', {'time': 200.0})
            return {'text': 'Done.'}

        self.ask(reply=model)
        seen.append([payload(event) for event in self.events() if event['type'] == 'action'][-1])
        self.hand('track_settings', track_id='v2', visible=False)
        seen.append(self.actions(('go_to', {'time': 200.0}))[-1])
        self.hand('track_settings', track_id='v2', visible=True)
        self.hand('clip_props', clip_id=clip, visible=False)
        seen.append(self.actions(('go_to', {'time': 200.0}))[-1])
        self.place(at=7501, length=1)
        self.place(at=7502, length=60)
        seen.append(self.actions(('go_to', {'time': 250.0}))[-1])
        self.assertEqual(seen, [{'seek_s': 200.0}] * 3 + [{'seek_s': 250.0}])


if __name__ == '__main__':
    unittest.main()
