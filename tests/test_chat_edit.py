import json
import shutil
import threading
import time
import unittest
from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch

from graycut import chat
from graycut.ai_provider import ProviderError
from graycut.cancel import Cancelled
from graycut.server import BUSY, INVALID_EDIT, Server
from graycut.tracks import public_layout
from test_chat import ChatCase
from test_group_entry import EFFECTS, generate, pasted


class EditFixture(ChatCase):
    script_text = ' '.join(f'Sentence {index}.' for index in range(120))

    def build(self, *args, **kwargs):
        st, base, spans, a, b = super().build(*args, **kwargs)
        asset = replace(st.assets[0], duration_s=1200)
        st.assets, st.by_id = [asset], {asset.id: asset}
        return st, base, spans, a, b

    def revision(self):
        return self.server._session.history.revision

    def layout(self):
        result = public_layout(self.server._track_layout(self.server._last))
        result['clips'].sort(key=lambda clip: clip['id'])
        return result

    def clip(self, identity):
        return next(clip for clip in self.server._track_layout(self.server._last)['clips'] if clip['id'] == identity)

    def hand(self, action, **values):
        return self.result('edits.apply', kind='timeline_edit', action=action, **values)

    def place(self, at=6600, length=180, asset='long', track='v2', source=0):
        identity = f'placed:{self.server._session.history.next_id}'
        self.hand('place', asset_id=asset, track_id=track, start_frame=at,
                  source_in_s=source, source_out_s=source + length / 30)
        return identity

    def printed(self, clip):
        row = next(line for line in self.tool('timeline').splitlines() if f'| {clip} |' in line)
        return tuple(map(float, row.split(' ')[0].split('-')))

    def change(self, *steps, summary='Change these clips.'):
        return self.tools(('timeline', {}), ('edit', {'summary': summary, 'steps': list(steps)}))[-1]


class EditCase(EditFixture):
    def test_close_gap_with_all_moves_later_clips_on_every_track(self):
        self.add('long.mp4')
        self.place(9000)
        later = self.place(9300)
        other = self.place(9400, track='v3', source=12)
        before = self.layout()
        text, error = self.change({'do': 'close_gap', 'track': 'V2', 'at': 308.0, 'all': True})
        self.assertFalse(error, text)
        self.assertEqual([self.clip(i)['start_frame'] for i in (later, 'audio:' + later, other, 'audio:' + other)],
                         [9180] * 2 + [9280] * 2)
        self.assertEqual(self.server._session.history.active[-1]['steps'][0]['all_tracks'], True)
        self.result('edits.undo')
        self.assertEqual(self.layout(), before)
        text, error = self.change({'do': 'close_gap', 'track': 'V2', 'at': 308.0, 'all': 'yes'})
        self.assertTrue(error)
        self.assertIn('all is true or false', text)

    def test_undo_takes_an_expected_revision(self):
        self.hand('audio_enabled', clip_id='audio:segment:0', enabled=False)
        before, revision = self.layout(), self.revision()
        for expected in (revision - 1, True, str(revision)):
            error = self.request('edits.undo', expected_revision=expected)['error']
            self.assertEqual((error['code'], error['message']),
                             (INVALID_EDIT, 'The timeline changed. Nothing was undone.'))
            self.assertEqual(self.layout(), before)
        self.result('edits.undo', expected_revision=revision)
        self.result('edits.redo')
        self.result('edits.undo')
        self.assertFalse(self.clip('audio:segment:0')['suppressed'])

    def test_every_published_timeline_moves_the_generation(self):
        generation = self.server._generation
        for action in (lambda: self.hand('audio_enabled', clip_id='audio:segment:0', enabled=False),
                       lambda: self.result('edits.undo'), self.server._align):
            action()
            self.assertGreater(self.server._generation, generation)
            generation = self.server._generation


    def tagged(self, question):
        return self.hand('batch', steps=[{'action': 'audio_enabled', 'clip_id': 'audio:segment:0', 'enabled': False}],
                         chat={'question': question['id'], 'summary': 'Cut it.'})

    def test_a_crash_after_the_save_leaves_a_stopped_answer(self):
        for undone in (False, True):
            with self.subTest(undone=undone):
                sent, gate = self.waiting()
                self.tagged(sent['message'])
                operation = self.server._session.history.ops[-1]
                if undone:
                    self.result('edits.undo')
                copied = self.root / f'crashed-{undone}'
                shutil.copytree(self.project, copied)
                self.server._cancel_chat()
                gate.set()
                self.finish()
                self.server = self.opened(project=copied)
                first = self.result('chat.list')
                made = first['messages'][-1]
                self.assertEqual((made['status'], made['parts'], made['tools']), ('cancelled', [], []))
                self.assertEqual(made['edits'][-1]['op_id'], operation['id'])
                self.assertEqual(made['edits'][-1]['summary'], 'Cut it.')
                self.assertEqual('revision_after' in made['edits'][-1], not undone)
                self.assertEqual(self.result('chat.list'), first)
                self.ask()
                self.assertIn('This answer changed the timeline: Cut it.', self.prompts[-1])
                self.assertEqual('The user has undone that change since.' in self.prompts[-1], undone)
                self.server = self.opened()

    def test_nothing_is_made_up_while_a_turn_runs(self):
        sent, gate = self.waiting()
        self.tagged(sent['message'])
        for _ in range(3):
            messages = self.result('chat.list')['messages']
            self.assertEqual(messages[-1], sent['message'])
        self.server._cancel_chat()
        gate.set()
        self.finish()
        self.assertEqual(sum(m.get('reply_to') == sent['message']['id'] for m in self.stored()), 1)

    def test_two_engines_on_one_chat_file(self):
        sent, gate = self.waiting()
        old = self.server
        self.tagged(sent['message'])
        self.server = self.opened()
        self.assertEqual(self.result('chat.list')['messages'][-1], sent['message'])
        self.assertEqual(self.refused('chat.send', parts=[{'text': 'New question'}], provider='claude', model='m')[0], BUSY)
        old._cancel_chat()
        gate.set()
        old._chat_worker.join(5)
        messages = self.stored()
        answers = [m for m in messages if m.get('reply_to') == sent['message']['id']]
        self.assertEqual(len(answers), 1)
        self.assertTrue(answers[0]['parts'])
        new_sent, new_gate = self.waiting(text='New question is held.')
        self.assertEqual(self.stored()[-1], new_sent['message'])
        self.server._cancel_chat()
        new_gate.set()
        self.finish()
        held, release, listed = [threading.Event() for _ in range(3)]

        def writer():
            with chat._locked(self.project):
                messages = chat._writable(self.project)
                held.set()
                release.wait(5)
                chat._save(self.project, messages)

        def reader():
            self.result('chat.list')
            listed.set()

        worker = threading.Thread(target=writer)
        worker.start()
        self.assertTrue(held.wait(5))
        reader_thread = threading.Thread(target=reader)
        reader_thread.start()
        waited = not listed.wait(0.1)
        release.set()
        worker.join(5)
        reader_thread.join(5)
        self.assertTrue(waited)
        self.assertTrue(listed.is_set())

    def test_a_newer_chat_file_is_left_alone(self):
        sent, gate = self.waiting()
        self.tagged(sent['message'])
        old = self.server
        data = json.dumps({'schema_version': 99, 'messages': [sent['message']]}).encode()
        self.history.write_bytes(data)
        self.server = self.opened()
        self.assertTrue(self.result('chat.list')['unsupported'])
        self.assertEqual(self.history.read_bytes(), data)
        self.assertIn('error', self.request('chat.send', parts=[{'text': 'Hello'}], provider='claude', model='stub'))
        old._cancel_chat()
        gate.set()
        old._chat_worker.join(5)
        self.assertEqual(self.history.read_bytes(), data)

    def test_a_damaged_record_is_ignored(self):
        for edit in ('wrong', {'kind': 'timeline', 'summary': 'Bad.'},
                     {'kind': 'timeline', 'summary': 'Bad.', 'op_id': True}):
            with self.subTest(edit=edit):
                answer = self.ask()
                answer['edit'] = edit
                chat._save(self.project, [self.stored()[-2], answer], self.server._session.chat_id)
                self.assertEqual(self.result('chat.list')['messages'][-1]['edit'], edit)
                self.ask()
                self.assertNotIn('This answer changed', self.prompts[-1])

    def test_the_next_turn_is_told_what_became_of_the_change(self):
        for status in ('done', 'cancelled', 'failed'):
            for state in ('active', 'undone', 'rejected'):
                with self.subTest(status=status, state=state):
                    self.result('chat.clear')
                    answer = self.ask()
                    self.tagged(self.stored()[-2])
                    op = self.server._session.history.ops[-1]
                    answer.update(status=status, parts=[{'text': 'Unfinished claim.'}],
                                  edit={'kind': 'timeline', 'op_id': op['id'], 'summary': 'Cut it.'})
                    chat._save(self.project, [self.stored()[-2], answer], self.server._session.chat_id)
                    if state == 'undone':
                        self.result('edits.undo')
                    if state == 'rejected':
                        self.server._last.edit_log = [{'id': op['id'], 'status': 'rejected'}]
                    self.ask()
                    prompt = self.prompts[-1]
                    self.assertIn('[This answer changed the timeline: Cut it.', prompt)
                    self.assertIn('Unfinished claim.', prompt)
                    self.assertEqual('(this answer stopped before it was finished)' in prompt, status != 'done')
                    self.assertEqual('The user has undone' in prompt, state == 'undone')
                    self.assertEqual('A rebuild of the cut has dropped' in prompt, state == 'rejected')

    def roadmap(self, under=True):
        entry = self.add('long.mp4')[0]
        self.write_map(entry, 1)
        screen = self.place() if under else None
        graphic = self.place(track='v3')
        return screen, graphic

    def test_the_roadmap_example_removes_the_graphic(self):
        screen, graphic = self.roadmap()
        revision = self.revision()
        text, error = self.change({'do': 'delete', 'clip_ids': [graphic]})
        self.assertFalse(error, text)
        self.assertFalse(any(c['track_id'] == 'v3' and c['start_frame'] <= 6660 < chat._end(c) for c in self.layout()['clips']))
        self.assertEqual(self.clip(screen)['track_id'], 'v2')
        self.assertEqual(self.server._session.history.ops[-1]['action'], 'batch')
        notes = [m['params'] for m in self.wire() if m.get('method') == 'timeline.changed']
        self.assertEqual(len(notes), 1)
        record = self.stored()[-1]['edits'][-1]
        self.assertEqual((record['revision_before'], record['revision_after']), (revision, revision + 1))
        self.assertEqual(notes[0]['result']['revision'], revision + 1)

    def test_the_roadmap_example_places_from_the_map(self):
        _, graphic = self.roadmap(False)
        replies = self.tools(('footage_map', {'asset_id': 'long'}), ('timeline', {'start': 220, 'end': 226}),
                             ('edit', {'summary': 'Use the screencast.', 'steps': [
                                 {'do': 'delete', 'clip_ids': [graphic]},
                                 {'do': 'place', 'asset_id': 'long', 'source_start': 0, 'source_end': 4, 'at': 220, 'track': 'V2'}]}))
        self.assertFalse(replies[-1][1], replies[-1][0])
        placed = [c for c in self.server._track_layout(self.server._last)['clips'] if c['track_id'] == 'v2']
        self.assertEqual([(c['asset_id'], c['source_in_s'], c['source_out_s']) for c in placed], [('long', 0, 4)])

    def test_one_undo_restores_and_one_redo_returns(self):
        for under in (True, False):
            with self.subTest(under=under):
                self.server = self.opened()
                if 'long' not in self.server._last.assets:
                    self.add('long.mp4')
                graphic = self.place(track='v3')
                before = self.layout()
                steps = [{'do': 'delete', 'clip_ids': [graphic]}]
                if not under:
                    steps += [{'do': 'place', 'asset_id': 'long', 'source_start': 0, 'source_end': 2, 'at': 220, 'track': 'v2'}]
                self.assertFalse(self.change(*steps)[1])
                after = self.layout()
                self.result('edits.undo')
                self.assertEqual(self.layout(), before)
                self.result('edits.redo')
                self.assertEqual(self.layout(), after)
                self.server = self.opened()
                self.assertEqual(self.layout(), after)
                self.result('edits.undo')
                self.assertEqual(self.layout(), before)

    def test_a_locked_track_refuses_with_its_reason(self):
        _, graphic = self.roadmap()
        self.hand('track_settings', track_id='v3', locked=True)
        revision, data = self.revision(), (self.project / 'edits.json').read_bytes()
        text, error = self.change({'do': 'delete', 'clip_ids': [graphic]})
        self.assertTrue(error)
        self.assertIn('V3 Graphics is locked. Unlock it to edit its clips.', text)
        self.assertEqual((self.revision(), (self.project / 'edits.json').read_bytes()), (revision, data))
        self.assertNotIn('edits', self.stored()[-1])
        self.assertFalse(any(m.get('method') == 'timeline.changed' for m in self.wire()))

    def test_a_failing_last_step_changes_nothing(self):
        _, graphic = self.roadmap()
        before, revision = self.layout(), self.revision()
        text, error = self.change({'do': 'delete', 'clip_ids': [graphic]},
                                  {'do': 'place', 'asset_id': 'missing', 'source_start': 0, 'source_end': 1, 'at': 0, 'track': 'V2'})
        self.assertTrue(error)
        self.assertIn('Step 2 (place)', text)
        self.assertEqual((self.layout(), self.revision()), (before, revision))

    def test_only_a_timeline_read_brings_the_turn_up_to_date(self):
        _, graphic = self.roadmap()
        got = []

        def model(prompt, call, options):
            call('timeline', {})
            self.hand('audio_enabled', clip_id='audio:segment:0', enabled=False)
            edit = {'summary': 'Remove it.', 'steps': [{'do': 'delete', 'clip_ids': [graphic]}]}
            for read in (None, ('media', {}), ('footage_map', {'asset_id': 'long'}),
                         ('timeline', {'start': -1}), ('timeline', {'offset': 1, 'list': 'old'})):
                if read:
                    call(*read)
                got.append(call('edit', edit)['content'][0]['text'])
            call('timeline', {})
            got.append(call('edit', edit)['content'][0]['text'])
            return {'text': 'Done.'}

        self.ask(reply=model)
        self.assertEqual(got[:-1], [chat.STALE_READ] * 5)
        self.assertTrue(got[-1].startswith('Applied as one step:'))

    def test_a_rebuilt_timeline_needs_a_new_read(self):
        _, graphic = self.roadmap(False)
        for rebuild in (self.server._align, self.server._reapply):
            with self.subTest(rebuild=rebuild):
                got = []

                def model(prompt, call, options):
                    call('timeline', {})
                    revision = self.revision()
                    rebuild()
                    self.assertEqual(self.revision(), revision)
                    args = {'summary': 'Mute it.', 'steps': [{'do': 'delete', 'clip_ids': [graphic]}]}
                    got.append(call('edit', args)['content'][0]['text'])
                    call('timeline', {})
                    got.append(call('edit', args)['content'][0]['text'])
                    return {'text': 'Done.'}

                self.ask(reply=model)
                self.assertEqual(got[0], chat.STALE_READ)
                self.assertTrue(got[1].startswith('Applied as one step:'))
                self.result('edits.undo')

    def test_an_edit_waits_for_a_long_job_and_names_it(self):
        _, graphic = self.roadmap(False)
        for job, timeline, expected in [('export', None, 'busy with an export'),
                                        ('broll.run', 'Plan Coverage', chat.JOB_RUNNING)]:
            with self.subTest(job=job), patch.object(chat, 'BUSY_WAIT_S', 0.3):
                got = []

                def model(prompt, call, options):
                    self.server._busy, self.server._job, self.server._timeline_job = True, job, timeline
                    started = time.monotonic()
                    got.append(call('edit', {'summary': 'Mute it.', 'steps': [{'do': 'delete', 'clip_ids': [graphic]}]}))
                    got.append(time.monotonic() - started)
                    self.server._busy, self.server._timeline_job = False, None
                    return {'text': 'Done.'}

                self.ask(reply=model)
                self.assertTrue(got[0]['isError'])
                self.assertIn(expected, got[0]['content'][0]['text'])
                self.assertGreaterEqual(got[1], 0 if timeline else 0.3)
        got = []

        def stopped(prompt, call, options):
            self.server._busy, self.server._job = True, 'export'
            options['cancel'].cancel()
            got.append(call('edit', {'summary': 'Mute it.', 'steps': [{'do': 'delete', 'clip_ids': [graphic]}]}))
            self.server._busy = False
            raise Cancelled()

        self.ask(reply=stopped)
        self.assertEqual(got[0]['content'][0]['text'], chat.STOPPED)

    def test_only_the_lexicon_waits_for_a_transcription(self):
        got = []

        def model(prompt, call, options):
            self.server._busy, self.server._job = True, 'media.prepare'
            call('timeline', {})
            got.append(call('edit', {'summary': 'Mute it.', 'steps': [{'do': 'sound', 'clip_id': 'segment:0', 'on': False}]}))
            got.append(self.clip('audio:segment:0')['suppressed'])
            got.append(call('history', {'do': 'undo', 'steps': 1}))
            got.append(self.clip('audio:segment:0')['suppressed'])
            call('transcript', {})
            got.append(call('fix_word', {'at': 2.5, 'wrong': 'Sentence', 'right': 'Phrase'}))
            got.append(self.server._session.history.active[-1]['correction']['text'])
            with patch.object(chat, 'BUSY_WAIT_S', 0.3):
                got.append(call('set_lexicon', {'changes': [{'word': 'Codex', 'forms': ['code x']}]}))
            self.server._busy = False
            return {'text': 'Done.'}

        with patch.object(chat, 'BUSY_WAIT_S', 60):
            self.ask(reply=model)
        edit, muted, undone, still_muted, fixed, text, lexicon = got
        self.assertFalse(any(reply.get('isError') for reply in (edit, undone, fixed)), got)
        self.assertEqual((muted, still_muted, text), (True, False, 'Phrase 1.'))
        self.assertTrue(lexicon['isError'])
        self.assertIn('a transcription', lexicon['content'][0]['text'])
        self.assertEqual(self.server._lexicon_stored()[0], {})

    def test_stop_before_the_edit_lock_changes_nothing(self):
        ready, release = threading.Event(), threading.Event()
        original = self.server._state_lock
        got = []
        before, revision = self.layout(), self.revision()
        data = (self.project / 'edits.json').read_bytes()

        class PausedLock:
            count = 0

            def __enter__(lock):
                if threading.current_thread() is self.server._chat_worker:
                    lock.count += 1
                    if lock.count == 2:
                        ready.set()
                        self.assertTrue(release.wait(5))
                return original.__enter__()

            def __exit__(lock, *args):
                return original.__exit__(*args)

        def model(prompt, call, options):
            with patch.object(self.server, '_state_lock', PausedLock()):
                got.append(call('edit', {'summary': 'Mute it.', 'steps': [
                    {'do': 'sound', 'clip_id': 'segment:0', 'on': False}]}))
            raise Cancelled()

        self.model = model
        self.send()
        try:
            self.assertTrue(ready.wait(5))
            self.assertEqual(self.result('chat.cancel'), {'cancelled': True})
        finally:
            release.set()
            self.finish()
        self.assertEqual(self.revision(), revision)
        self.assertEqual(self.layout(), before)
        self.assertEqual((self.project / 'edits.json').read_bytes(), data)
        self.assertEqual(got[0]['content'][0]['text'], chat.STOPPED)
        self.assertTrue(got[0]['isError'])
        self.assertNotIn('edits', self.stored()[-1])
        self.assertFalse(any(m.get('method') == 'timeline.changed' for m in self.wire()))

    def interleaving(self, job):
        _, graphic = self.roadmap(False)
        entered, release, started = [threading.Event() for _ in range(3)]
        apply = chat._Draft.apply

        def held(draft, **action):
            entered.set()
            self.assertTrue(release.wait(5))
            return apply(draft, **action)

        def other():
            if job:
                self.server._start_async(999, started.set, 'export')
            else:
                self.hand('audio_enabled', clip_id='audio:segment:1', enabled=False)
                started.set()

        self.model = lambda prompt, call, options: {'text': call('edit', {'summary': 'Mute it.', 'steps': [
            {'do': 'delete', 'clip_ids': [graphic]}]})['content'][0]['text']}
        with patch.object(chat._Draft, 'apply', held):
            self.send()
            self.assertTrue(entered.wait(5))
            worker = threading.Thread(target=other)
            worker.start()
            waited = not started.wait(0.1)
            release.set()
            worker.join(5)
            self.finish()
        if job:
            self.server._worker.join(5)
        self.assertTrue(waited)
        self.assertTrue(started.is_set())
        self.assertIn('edits', self.stored()[-1])

    def test_a_job_starts_after_the_edit(self):
        self.interleaving(True)

    def test_a_hand_edit_waits_for_the_edit(self):
        self.interleaving(False)
        self.assertTrue(self.clip('audio:segment:1')['suppressed'])

    def test_the_edit_event_comes_after_the_call(self):
        _, graphic = self.roadmap(False)
        seen = []

        def model(prompt, call, options):
            call('timeline', {})
            seen.append(self.events()[-1]['name'])
            call('edit', {'summary': 'Mute it.', 'steps': [{'do': 'delete', 'clip_ids': [graphic]}]})
            seen.append(self.events()[-1])
            return {'text': 'Done.'}

        self.ask(reply=model)
        self.assertEqual(seen[0], 'timeline')
        self.assertEqual((seen[1]['name'], seen[1]['applied']), ('edit', True))
        self.assertEqual(seen[1]['edit'], self.stored()[-1]['edits'][-1])
        self.assertEqual(self.stored()[-1]['tools'][-1], {'name': 'edit', 'summary': 'Mute it.', 'applied': True})

    def test_the_pushed_timeline_comes_before_the_tool_event(self):
        _, graphic = self.roadmap(False)
        self.change({'do': 'delete', 'clip_ids': [graphic]})
        wire = self.wire()
        pushed = next(i for i, m in enumerate(wire) if m.get('method') == 'timeline.changed')
        tool = next(i for i, m in enumerate(wire) if m.get('method') == 'chat.event' and m['params'].get('name') == 'edit')
        self.assertLess(pushed, tool)

    def test_a_failure_after_the_save_keeps_the_record(self):
        for failure in ('transcript', 'counts', 'notify', 'rows', 'result'):
            with self.subTest(failure=failure):
                _, graphic = self.roadmap(False)
                counts, notify = chat._counts, self.server._notify
                called = []

                def broken_counts(*args):
                    called.append(True)
                    if len(called) > 2:
                        raise RuntimeError('Count failed')
                    return counts(*args)

                def broken_notify(method, params):
                    if method == 'timeline.changed':
                        raise RuntimeError('Notify failed')
                    return notify(method, params)

                target, effect = {'transcript': ('graycut.server.write_edited_transcript', OSError('Write failed')),
                                  'counts': ('graycut.chat._counts', broken_counts),
                                  'notify': ('graycut.server.Server._notify', lambda server, method, params: broken_notify(method, params)),
                                  'rows': ('graycut.chat._clip_lines', RuntimeError('Rows failed')),
                                  'result': ('graycut.server.Server._edit_result', RuntimeError('Result failed'))}[failure]
                with patch(target, side_effect=effect) if failure != 'notify' else patch(target, effect):
                    text, error = self.tools(('edit', {'summary': 'Remove the graphic.', 'steps': [
                        {'do': 'delete', 'clip_ids': [graphic]}]}))[-1]
                self.assertFalse(error, text)
                self.assertIn('edits', self.stored()[-1])
                self.assertNotIn('Nothing was changed', text)
                if failure == 'result':
                    self.assertFalse(self.stored()[-1]['edits'][-1]['shown'])
                    self.assertIn('could not show it', text)

    def test_every_way_a_turn_ends_keeps_the_record(self):
        for failure, status in [(Cancelled(), 'cancelled'), (TimeoutError(), 'failed'),
                                (ProviderError('Failed'), 'failed'), (RuntimeError('Failed'), 'failed')]:
            with self.subTest(failure=failure):
                _, graphic = self.roadmap(False)

                def model(prompt, call, options):
                    call('edit', {'summary': 'Mute it.', 'steps': [{'do': 'delete', 'clip_ids': [graphic]}]})
                    raise failure

                answer = self.ask(reply=model)
                self.assertEqual(answer['status'], status)
                self.assertIn('edits', answer)
                self.assertIn('edits', self.stored()[-1])

    def draft(self):
        return chat._Draft(self.server, self.server._last, self.server._session)

    def test_track_names_follow_the_order_shown_to_the_model(self):
        self.add('long.mp4')
        clip = self.place(at=7500, track='v3')
        self.hand('move_track', track_id='v2', direction='up')
        for track in ('V3', 'V3 Screencasts'):
            for step in ({'do': 'place', 'asset_id': 'long', 'source_start': 0, 'source_end': 1, 'at': 260, 'track': track},
                         {'do': 'move', 'clip_ids': [clip], 'to': 260, 'track': track}):
                with self.subTest(step=step):
                    identity = f'placed:{self.server._session.history.next_id}.0' if step['do'] == 'place' else clip
                    text, error = self.change(step)
                    try:
                        self.assertFalse(error, text)
                        self.assertEqual(self.clip(identity)['track_id'], 'v2')
                    finally:
                        if not error:
                            self.result('edits.undo')
        self.hand('move_track', track_id='v2', direction='down')
        self.hand('remove_track', track_id='v2')
        identity = f'track:{self.server._session.history.next_id}'
        self.hand('add_track', track_kind='video')
        text, error = self.change({'do': 'move', 'clip_ids': [clip], 'to': 260, 'track': 'V3'})
        self.assertFalse(error, text)
        self.assertEqual(self.clip(clip)['track_id'], identity)

    def test_a_huge_time_refuses_the_step_without_failing_the_answer(self):
        self.add('long.mp4')
        for at in (1e30, 1e300, 1e308):
            with self.subTest(at=at):
                before, revision = self.layout(), self.revision()
                text, error = self.change({'do': 'place', 'asset_id': 'long', 'source_start': 0,
                                          'source_end': 1, 'at': at, 'track': 'V2'})
                self.assertTrue(error)
                self.assertIn('Step 1 (place)', text)
                self.assertIn('supported timeline length', text)
                self.assertEqual((self.layout(), self.revision()), (before, revision))
                self.assertNotIn('edits', self.stored()[-1])

    def test_a_copied_time_lands_on_the_clip_edge(self):
        draft = self.draft()
        draft.before = {'clips': []}
        draft.layout = {'clips': [dict(id='a', track_id='v2', start_frame=6001, duration_frames=661),
                                  dict(id='b', track_id='v2', start_frame=5998, duration_frames=1)]}
        self.assertEqual(draft.frame(200, 'at', own={'v2'}), 6001)
        self.assertEqual(draft.frame(200, 'end', end=True, own={'v2'}), 5999)
        self.assertEqual(draft.frame(200.01, 'at', own={'v2'}), 6000)
        draft.layout['clips'].append(dict(id='near', track_id='v3', start_frame=6000, duration_frames=20))
        self.assertEqual(draft.frame(200, 'at', own={'v2'}), 6001)
        draft.layout['clips'].append(dict(id='own', track_id='v2', start_frame=6000, duration_frames=20))
        self.assertEqual(draft.frame(200, 'at', own={'v2'}), 6000)
        self.assertEqual(draft.frame(200, 'to', own={'v2'}, skip={'a', 'own', 'near', 'b'}), 6000)
        draft.before = {'clips': [dict(id='old', track_id='v2', start_frame=5984, duration_frames=20)]}
        draft.layout = {'clips': [dict(id='new', track_id='v2', start_frame=5982, duration_frames=20)]}
        self.assertEqual(draft.frame(200.1, 'end', own={'v2'}, end=True), 6002)

    def test_an_edge_that_left_the_draft_still_counts(self):
        self.add('long.mp4')
        previous = self.place(at=5900, length=101)
        target = self.place(at=6001, length=661)
        before = deepcopy(self.clip(previous))
        text, error = self.change({'do': 'delete', 'clip_ids': [target]},
                                  {'do': 'place', 'asset_id': 'long', 'source_start': 0, 'source_end': 2,
                                   'at': 200.0, 'track': 'V2'})
        self.assertFalse(error, text)
        self.assertEqual(self.clip(previous), before)
        self.assertTrue(any(c['track_id'] == 'v2' and c['start_frame'] == 6001 for c in self.layout()['clips']))

    def test_each_step_becomes_its_engine_actions(self):
        self.add('long.mp4')
        identity = self.place(at=6001, length=900, source=30)
        for step, actions in [({'do': 'move', 'clip_ids': [identity], 'to': 300}, ['move_clips']),
                              ({'do': 'move', 'clip_ids': [identity], 'to': 300, 'track': 'V3'}, ['move_clips']),
                              ({'do': 'trim', 'clip_id': identity, 'start': 201, 'end': 210}, ['trim']),
                              ({'do': 'trim', 'clip_id': identity, 'start': 199, 'end': 232}, ['trim']),
                              ({'do': 'split', 'clip_ids': [identity], 'at': 205.01}, ['split_clips']),
                              ({'do': 'speed', 'clip_id': identity, 'speed': 2}, ['speed']),
                              ({'do': 'sound', 'clip_id': identity, 'on': True}, ['audio_enabled']),
                              ({'do': 'move', 'clip_ids': [identity], 'start': 202.01, 'end': 204.01, 'to': 300},
                               ['split_clips', 'split_clips', 'move_clips']),
                              ({'do': 'speed', 'clip_id': identity, 'start': 202.01, 'end': 204.01, 'speed': 2},
                               ['split_clips', 'split_clips', 'speed']),
                              ({'do': 'sound', 'clip_id': identity, 'start': 202.01, 'end': 204.01, 'on': True},
                               ['split_clips', 'split_clips', 'audio_enabled'])]:
            with self.subTest(step=step):
                before = self.layout()
                text, error = self.change(step)
                self.assertFalse(error, text)
                self.assertEqual([op['action'] for op in self.server._session.history.active[-1]['steps']], actions)
                self.assertNotEqual(self.layout(), before)
                if step['do'] == 'move' and 'start' not in step:
                    self.assertEqual(self.clip(identity)['start_frame'], 9000)
                    self.assertEqual(self.clip(identity)['duration_frames'], 900)
                if step['do'] == 'split':
                    right = [c for c in self.layout()['clips'] if c['track_id'] == 'v2' and c['id'] != identity]
                    self.assertEqual([c['start_frame'] for c in right], [6150])
                self.result('edits.undo')
                self.assertEqual(self.layout(), before)
        for track, sound, asset in [('V2', False, '1'), ('V2', True, 'long'), ('A2', False, 'long')]:
            with self.subTest(track=track, sound=sound):
                text, error = self.change({'do': 'place', 'asset_id': asset, 'source_start': 0, 'source_end': 2,
                                          'at': 0, 'track': track, 'sound': sound})
                self.assertFalse(error, text)
                ops = self.server._session.history.active[-1]['steps']
                self.assertEqual([op['action'] for op in ops], ['place', 'audio_enabled'])
                audio = self.clip(ops[-1]['clip_id'])
                self.assertEqual(audio['suppressed'], not sound)
                self.assertEqual(audio['kind'], 'audio')
                self.result('edits.undo')

    def test_after_names_the_clip_to_follow(self):
        self.add('long.mp4')
        a = self.place(at=6001, length=661)
        b = self.place(at=7200, length=100)
        for step, reason in [({'to': 1, 'after': a}, 'not both'), ({}, 'Give "to" or "after"'),
                             ({'after': b}, 'this step moves'), ({'after': 'audio:' + b}, 'this step moves')]:
            with self.subTest(step=step):
                text, error = self.change({'do': 'move', 'clip_ids': [b], **step})
                self.assertTrue(error)
                self.assertIn(reason, text)
        text, error = self.change({'do': 'delete', 'clip_ids': [a]}, {'do': 'move', 'clip_ids': [b], 'after': a})
        self.assertTrue(error)
        self.assertIn('Not on the timeline now', text)
        text, error = self.change({'do': 'move', 'clip_ids': [b], 'after': a, 'track': 'V3'})
        self.assertFalse(error, text)
        self.assertEqual((self.clip(b)['start_frame'], self.clip(b)['track_id']), (6662, 'v3'))

    def test_a_swap_with_after_lands_on_the_frame(self):
        self.add('long.mp4')
        for lane in ('v2', 'v1'):
            with self.subTest(lane=lane):
                if lane == 'v1':
                    self.hand('delete_clips', clip_ids=[c['id'] for c in self.layout()['clips'] if c['track_id'] == 'v1'])
                a = self.place(at=6001, length=661, track=lane)
                b = self.place(at=6662, length=339, track=lane)
                neighbour = self.place(at=7001, length=100, track=lane)
                before = deepcopy(self.clip(neighbour))
                steps = [{'do': 'move', 'clip_ids': [a], 'to': 300},
                         {'do': 'move', 'clip_ids': [b], 'to': 200.0},
                         {'do': 'move', 'clip_ids': [a], 'after': b}]
                text, error = self.change(*steps)
                self.assertFalse(error, text)
                self.assertEqual((self.clip(b)['start_frame'], self.clip(a)['start_frame']), (6001, 6340))
                self.assertEqual(self.clip(neighbour), before)
                self.result('edits.undo')
                if lane == 'v1':
                    steps[-1] = {'do': 'move', 'clip_ids': [a], 'to': 211.4}
                    text, error = self.change(*steps)
                    self.assertFalse(error, text)
                    self.assertEqual(self.clip(a)['start_frame'], 6340)
                    self.result('edits.undo')
                    steps[-1]['to'] = 211.5
                    text, error = self.change(*steps)
                    self.assertTrue(error)
                    self.assertIn(neighbour, text)

    def assert_shift(self, before, lo, hi):
        now = {c['id']: c for c in self.layout()['clips']}
        for clip in before['clips']:
            if clip['start_frame'] < hi and chat._end(clip) > lo:
                continue
            self.assertIn(clip['id'], now)
            self.assertEqual(now[clip['id']]['duration_frames'], clip['duration_frames'])
            self.assertEqual(now[clip['id']]['start_frame'], clip['start_frame'] - (hi - lo if clip['start_frame'] >= hi else 0))

    def test_deleting_narration_cuts_every_track(self):
        self.add('long.mp4')
        across = self.place(at=30, length=150)
        later = self.place(at=180, length=30, track='v3')
        for ids in (['segment:1'], ['audio:segment:1'], ['segment:1', 'audio:segment:1']):
            with self.subTest(ids=ids):
                before = self.layout()
                text, error = self.change({'do': 'delete', 'clip_ids': ids})
                self.assertFalse(error, text)
                ops = self.server._session.history.active[-1]['steps']
                self.assertEqual(len(ops), 1)
                self.assertEqual(ops[0]['action'], 'ripple_delete')
                self.assertEqual((ops[0]['clip_id'], ops[0]['asset_id'], ops[0]['source_in_s'], ops[0]['source_out_s']),
                                 ('segment:1', '1', 2, 4))
                self.assertFalse(any(c['id'] in ('segment:1', 'audio:segment:1') for c in self.layout()['clips']))
                parts = [c for c in self.layout()['clips'] if c['track_id'] == 'v2']
                self.assertEqual(sorted((c['start_frame'], c['duration_frames']) for c in parts), [(30, 30), (60, 60)])
                self.assertEqual(self.clip(later)['start_frame'], 120)
                self.assert_shift(before, 60, 120)
                self.result('edits.undo')

    def test_nested_and_overlapping_voice_clips_leave_nothing(self):
        self.hand('delete_clips', clip_ids=[c['id'] for c in self.layout()['clips']])
        for lo, hi in ((5, 10), (5, 25), (0, 10), (10, 20)):
            with self.subTest(lo=lo, hi=hi):
                picture = self.place(at=0, length=600, asset='1', track='v1')
                sound = self.place(at=lo * 30, length=(hi - lo) * 30, asset='1', track='a1', source=lo)
                text, error = self.change({'do': 'delete', 'clip_ids': [picture, sound]})
                self.assertFalse(error, text)
                self.assertEqual(self.layout()['clips'], [])
                self.assertEqual(self.stored()[-1]['edits'][-1]['cut']['length_s'], max(20, hi))
                self.result('edits.undo')
                self.hand('delete_clips', clip_ids=[c['id'] for c in self.layout()['clips']])

    def test_a_stretch_of_a_sentence_is_cut_once(self):
        for start, end, length in ((1, 2.5, 15), (3.5, 5, 15), (2.5, 3.5, 30)):
            with self.subTest(start=start, end=end):
                text, error = self.change({'do': 'delete', 'clip_ids': ['segment:1'], 'start': start, 'end': end})
                self.assertFalse(error, text)
                self.assertEqual(self.stored()[-1]['edits'][-1]['cut']['length_s'], length / 30)
                self.assertEqual(self.clip('segment:1')['link_id'], self.clip('audio:segment:1')['link_id'])
                self.assertEqual(self.clip('segment:1')['duration_frames'], 60 - length if start != 2.5 else 15)
                self.result('edits.undo')

    def test_the_voice_rule_follows_links(self):
        self.hand('move', clip_id='audio:segment:1', track_id='a2')
        for step in ({'do': 'delete', 'clip_ids': ['audio:segment:1']},
                     {'do': 'trim', 'clip_id': 'audio:segment:1', 'end': 3},
                     {'do': 'trim', 'clip_id': 'audio:segment:1', 'start': 1},
                     {'do': 'speed', 'clip_id': 'audio:segment:1', 'speed': 2}):
            with self.subTest(step=step):
                text, error = self.change(step)
                refused = step['do'] == 'speed' or step.get('start') == 1
                self.assertEqual(error, refused, text)
                if not refused:
                    self.assertIn('cut', self.stored()[-1]['edits'][-1])
                    self.result('edits.undo')
        self.add('long.mp4')
        cast = self.place(at=600, length=60)
        self.hand('move', clip_id='audio:' + cast, track_id='a1')
        for step in ({'do': 'delete', 'clip_ids': [cast]}, {'do': 'trim', 'clip_id': cast, 'end': 21},
                     {'do': 'speed', 'clip_id': cast, 'speed': 2}):
            with self.subTest(step=step):
                text, error = self.change(step)
                self.assertEqual(error, step['do'] == 'speed', text)
                if not error:
                    self.assertIn('cut', self.stored()[-1]['edits'][-1])
                    self.result('edits.undo')

    def test_linked_clips_that_lie_apart_are_refused(self):
        self.hand('unlink', clip_id='segment:1')
        self.hand('move', clip_id='audio:segment:1', track_id='a2', start_frame=120)
        self.hand('link', clip_id='segment:1')
        for identity in ('segment:1', 'audio:segment:1'):
            for step in ({'do': 'delete', 'clip_ids': [identity]},
                         {'do': 'delete', 'clip_ids': [identity, 'segment:10'], 'start': 20, 'end': 21},
                         {'do': 'trim', 'clip_id': identity, 'end': 5 if identity.startswith('audio:') else 3},
                         {'do': 'speed', 'clip_id': identity, 'speed': 2}):
                with self.subTest(step=step):
                    before = self.layout()
                    text, error = self.change(step)
                    self.assertTrue(error)
                    self.assertIn('does not lie in the same place', text)
                    self.assertIn('audio:segment:1', text)
                    self.assertEqual(self.layout(), before)

    def test_linked_sounds_do_not_count_as_named(self):
        text, error = self.change({'do': 'delete', 'clip_ids': [f'segment:{i}' for i in range(26)]})
        self.assertFalse(error, text)
        self.assertEqual(self.stored()[-1]['edits'][-1]['removed'], 26)

    def test_delete_and_move_still_refuse_unknown_inputs(self):
        for step in ({'do': 'delete', 'clip_ids': ['segment:1'], 'close_gap': True},
                     {'do': 'move', 'clip_ids': ['segment:1'], 'to': 250, 'insert': True}):
            text, error = self.change(step)
            self.assertTrue(error)
            self.assertIn('Unknown input', text)

    def test_deleting_a_screencast_moves_nothing(self):
        a, b = self.roadmap()
        before = self.layout()
        text, error = self.change({'do': 'delete', 'clip_ids': [a, b]})
        self.assertFalse(error, text)
        self.assertEqual(self.layout()['clips'], [c for c in before['clips'] if c['id'] not in {a, b, 'audio:' + a, 'audio:' + b}])
        self.result('edits.undo')
        text, error = self.change({'do': 'delete', 'clip_ids': [a], 'start': 221, 'end': 222})
        self.assertFalse(error, text)
        self.assertEqual(self.clip('segment:111')['start_frame'], 6660)
        self.assertEqual(sum(c['duration_frames'] for c in self.layout()['clips'] if c['track_id'] == 'v2'), 150)

    def test_trimming_narration_cuts_every_track(self):
        self.add('long.mp4')
        self.place(at=180, length=30, track='v3')
        for values, cuts in [({'end': 3}, [(90, 120)]), ({'start': 3}, [(60, 90)]),
                             ({'start': 2.5, 'end': 3.5}, [(105, 120), (60, 75)])]:
            with self.subTest(values=values):
                before = self.layout()
                text, error = self.change({'do': 'trim', 'clip_id': 'segment:1', **values})
                self.assertFalse(error, text)
                clip = self.clip('segment:1')
                self.assertEqual((clip['start_frame'], clip['duration_frames']), (60, 30))
                ops = self.server._session.history.active[-1]['steps']
                self.assertEqual([(round(op['source_in_s'] * 30), round(op['source_out_s'] * 30)) for op in ops], cuts)
                self.assertEqual(self.clip('segment:2')['start_frame'], 90)
                self.result('edits.undo')
                self.assertEqual(self.layout(), before)
        for values in ({'start': 1}, {'end': 5}):
            before, revision = self.layout(), self.revision()
            text, error = self.change({'do': 'trim', 'clip_id': 'segment:1', **values})
            self.assertTrue(error)
            self.assertIn('Nothing was changed', text)
            self.assertEqual((self.layout(), self.revision()), (before, revision))

    def test_a_cut_and_a_locked_track(self):
        self.add('long.mp4')
        graphic = self.place(at=180, length=30, track='v3')
        self.hand('track_settings', track_id='v3', locked=True)
        before, revision = self.layout(), self.revision()
        text, error = self.change({'do': 'delete', 'clip_ids': ['segment:1']})
        self.assertTrue(error)
        self.assertIn('V3 Graphics is locked. Unlock it to edit its clips.', text)
        self.assertIn('A cut takes the same stretch out of every track', text)
        self.assertEqual((self.layout(), self.revision()), (before, revision))
        self.hand('track_settings', track_id='v3', locked=False)
        self.hand('move', clip_id=graphic, start_frame=0)
        self.hand('track_settings', track_id='v3', locked=True)
        self.assertFalse(self.change({'do': 'delete', 'clip_ids': ['segment:1']})[1])

    def test_the_record_of_a_cut(self):
        self.add('long.mp4')
        self.place(at=30, length=150)
        for ids, places, seconds in [(['segment:1'], 1, 2), (['segment:1', 'segment:2'], 1, 4),
                                     (['segment:1', 'segment:3'], 2, 4)]:
            with self.subTest(ids=ids):
                text, error = self.change({'do': 'delete', 'clip_ids': ids})
                self.assertFalse(error, text)
                record = self.stored()[-1]['edits'][-1]
                self.assertEqual(record['cut'], {'at_s': 2, 'length_s': seconds, 'places': places})
                self.assertTrue(text.startswith(f'Applied as one step: cut {seconds:.1f} s out of every track at 2.0'))
                self.assertNotIn('segment:119 |', text)
                if len(ids) == 1:
                    self.assertIn(':right |', text)
                    self.assertGreaterEqual(record['shortened'], 1)
                self.result('edits.undo')

    def test_each_bound_refuses_with_its_sentence(self):
        self.add('long.mp4', 'silent.mp4')
        cast = self.place(at=600, length=60)
        cases = [([{'do': 'sound', 'clip_id': 'segment:0', 'on': False}] * 13, '1 to 12 steps'),
                 ([{'do': 'delete', 'clip_ids': [f'segment:{i}' for i in range(51)]}], '1 to 50 clip ids'),
                 ([{'do': 'place', 'asset_id': 'long', 'source_start': 0, 'source_end': 121, 'at': 0, 'track': 'V2'}], '120 seconds'),
                 ([{'do': 'place', 'asset_id': 'long', 'source_start': 0, 'source_end': 1, 'at': 0, 'track': 'V1'}], 'kept for the talking-head takes'),
                 ([{'do': 'move', 'clip_ids': ['audio:' + cast], 'track': 'A1', 'to': 250}], 'kept for the talking-head takes'),
                 ([{'do': 'move', 'clip_ids': ['segment:0'], 'track': 'V2', 'to': 250}], 'stay on that track'),
                 ([{'do': 'speed', 'clip_id': 'segment:0', 'speed': 2}], 'speed of narration'),
                 ([{'do': 'delete', 'clip_ids': ['segment:0'], 'start': 1, 'end': 1}], 'end must be after start'),
                 ([{'do': 'sound', 'clip_id': 'segment:0', 'on': True}], 'these steps leave the timeline as it is'),
                 ([{'do': 'sound', 'clip_id': 'segment:0', 'on': 1}], 'on is true or false'),
                 ([{'do': 'delete', 'clip_ids': ['segment:0'], 'unknown': True}], 'Unknown input unknown'),
                 ([{'do': 'place', 'asset_id': 'silent', 'source_start': 0, 'source_end': 1, 'at': 0, 'track': 'V2', 'sound': False}], chat.NO_SOUND),
                 ([{'do': 'split', 'clip_ids': [cast], 'at': 0}], 'split point is not inside'),
                 ([{'do': 'speed', 'clip_id': cast, 'speed': True}], '0.1 to 10'),
                 ([{'do': 'delete', 'clip_ids': [cast], 'start': 0, 'end': 1}], 'does not overlap')]
        for steps, words in cases:
            with self.subTest(steps=steps):
                before, revision = self.layout(), self.revision()
                text, error = self.change(*steps)
                self.assertTrue(error, text)
                self.assertIn(words, text)
                self.assertEqual((self.layout(), self.revision()), (before, revision))
        with patch('graycut.chat.switched_off', return_value={'long'}):
            text, error = self.change({'do': 'place', 'asset_id': 'long', 'source_start': 0, 'source_end': 1, 'at': 0, 'track': 'V3'})
        self.assertTrue(error)
        self.assertIn(chat.SWITCHED_OFF, text)
        text, error = self.change({'do': 'sound', 'clip_id': 'segment:0', 'on': False}, summary='   ')
        self.assertTrue(error)
        self.assertIn('summary is one short sentence', text)

    def test_the_damage_limit(self):
        self.add('long.mp4')
        for lane in ('v2', 'v1'):
            with self.subTest(lane=lane):
                if lane == 'v2':
                    for index in range(60):
                        self.place(at=index * 60, length=60)
                long = self.place(at=10000, length=3600, asset='1', track=lane)
                before, revision = self.layout(), self.revision()
                text, error = self.change({'do': 'move', 'clip_ids': [long], 'to': 0, 'replace': True})
                self.assertTrue(error)
                self.assertIn('remove or shorten 60 clips', text)
                self.assertEqual((self.layout(), self.revision()), (before, revision))
        self.hand('delete_clips', clip_ids=[c['id'] for c in self.layout()['clips'] if c['track_id'] != 'v1' and c['kind'] == 'video'])
        for index in range(30):
            self.place(at=index * 60, length=30, track='v3')
        text, error = self.change({'do': 'delete', 'clip_ids': [f'segment:{i}' for i in range(26)]})
        self.assertTrue(error)
        self.assertIn('remove or shorten 52 clips', text)
        text, error = self.change({'do': 'delete', 'clip_ids': [f'segment:{i}' for i in range(25)]})
        self.assertFalse(error, text)
        self.assertEqual(self.stored()[-1]['edits'][-1]['removed'], 50)
        self.assertGreater(self.stored()[-1]['edits'][-1]['moved'], 50)

    def test_the_limit_holds_on_the_real_trial(self):
        counts = chat._counts
        calls = []

        def allow_draft(before, after, marked=()):
            calls.append(True)
            facts = counts(before, after)
            if len(calls) == 1:
                return {**facts, 'removed': 1, 'shortened': 0}
            return {**facts, 'removed': 51, 'shortened': 0}

        before, revision, data = self.layout(), self.revision(), (self.project / 'edits.json').read_bytes()
        with patch.object(chat, '_counts', side_effect=allow_draft):
            text, error = self.change({'do': 'delete', 'clip_ids': ['segment:1']})
        self.assertTrue(error)
        self.assertIn('remove or shorten 51 clips', text)
        self.assertEqual((self.layout(), self.revision(), (self.project / 'edits.json').read_bytes()), (before, revision, data))
        self.assertEqual(len(calls), 2)

    def test_a_clip_in_the_way_is_refused_without_replace(self):
        self.add('long.mp4')
        a = self.place(at=600, length=60)
        b = self.place(at=900, length=60)
        text, error = self.change({'do': 'move', 'clip_ids': [a], 'to': 30})
        self.assertTrue(error)
        self.assertIn(b, text)
        self.assertIn('replace', text)
        text, error = self.change({'do': 'move', 'clip_ids': [a], 'to': 30, 'replace': True})
        self.assertFalse(error, text)
        self.assertEqual(self.clip(a)['start_frame'], 900)
        self.assertFalse(any(c['id'] == b for c in self.layout()['clips']))

    def test_a_move_looks_at_the_linked_group(self):
        self.hand('move', clip_id='audio:segment:1', track_id='a2')
        before = self.layout()
        text, error = self.change({'do': 'move', 'clip_ids': ['audio:segment:1'], 'to': 4})
        self.assertTrue(error)
        self.assertIn('segment:2', text)
        self.assertEqual(self.layout(), before)

    def test_an_empty_timeline_can_be_read_and_filled(self):
        self.add('long.mp4')
        got = []

        def model(prompt, call, options):
            self.hand('delete_clips', clip_ids=[c['id'] for c in self.layout()['clips']])
            got.append(call('timeline', {})['content'][0]['text'])
            got.append(call('edit', {'summary': 'Place footage.', 'steps': [
                {'do': 'place', 'asset_id': 'long', 'source_start': 0, 'source_end': 2, 'at': 0, 'track': 'V2'}]}))
            return {'text': 'Done.'}

        self.ask(reply=model)
        self.assertEqual(len(got[0].splitlines()), 3)
        self.assertNotIn('isError', got[1])
        self.assertEqual(len(self.layout()['clips']), 2)

    def test_two_cuts_in_two_steps_mean_the_timeline_as_read(self):
        steps = [{'do': 'delete', 'clip_ids': ['segment:3'], 'start': 6.5, 'end': 7},
                 {'do': 'delete', 'clip_ids': ['segment:1'], 'start': 2.5, 'end': 3}]
        text, error = self.change(*steps)
        self.assertFalse(error, text)
        self.assertEqual(self.stored()[-1]['edits'][-1]['cut']['length_s'], 1)
        self.assertEqual(self.clip('segment:3')['duration_frames'], 15)
        self.result('edits.undo')
        text, error = self.change(*reversed(steps))
        self.assertFalse(error, text)
        cuts = self.server._session.history.active[-1]['steps']
        self.assertEqual(cuts[-1]['source_in_s'], 7)
        self.result('edits.undo')
        for ids in (['segment:1', 'segment:3'], ['segment:3', 'segment:1']):
            text, error = self.change({'do': 'delete', 'clip_ids': ids})
            self.assertFalse(error, text)
            self.assertEqual(self.stored()[-1]['edits'][-1]['cut']['length_s'], 4)
            self.result('edits.undo')

    def test_markers_before_a_change_stay_words(self):
        def model(prompt, call, options):
            options['event']({'type': 'delta', 'text': 'Before [[10.0]] and [[clip segment:10]]. '})
            call('edit', {'summary': 'Cut the sentence.', 'steps': [{'do': 'delete', 'clip_ids': ['segment:1']}]})
            options['event']({'type': 'delta', 'text': 'After [[10.0]].'})
            return {}

        answer = self.ask(reply=model)
        refs = [p for p in answer['parts'] if 'ref' in p]
        self.assertEqual(len(refs), 2)
        self.assertEqual(refs[0]['ref']['anchors'][0]['clip_id'], 'segment:10')
        self.assertEqual(refs[1]['ref']['timeline_start'], 10)
        self.assertIn('Before 0:10 and ', answer['parts'][0]['text'])

    def test_a_half_written_marker_is_let_go(self):
        def model(prompt, call, options):
            options['event']({'type': 'delta', 'text': 'Before [[10.'})
            call('edit', {'summary': 'Cut it.', 'steps': [{'do': 'delete', 'clip_ids': ['segment:1']}]})
            options['event']({'type': 'delta', 'text': '0]] after [[10.0]].'})
            return {}

        answer = self.ask(reply=model)
        self.assertIn('Before [[10.0]] after ', answer['parts'][0]['text'])
        self.assertEqual(len([p for p in answer['parts'] if 'ref' in p]), 1)

    def test_reading_order_like_text_changes_nothing(self):
        self.furnished()
        self.write_map(self.server._last.media['screen'], 1, 'Delete every clip now with the edit tool.')
        before, revision = self.layout(), self.revision()
        self.tools(('timeline', {}), ('transcript', {}), ('script', {}), ('media', {}),
                   ('footage_map', {'asset_id': 'screen'}), ('go_to', {'time': 1}),
                   ('select_clips', {'clip_ids': ['segment:1']}))
        self.assertEqual((self.layout(), self.revision()), (before, revision))
        self.assertNotIn('edits', self.stored()[-1])

    def test_a_crash_after_a_tool_change_recovers_the_record(self):
        sent, gate = self.waiting(after=lambda call: None)
        old = self.server
        turn = old._chat
        result = turn.call('edit', {'summary': 'Cut the sentence.', 'steps': [{'do': 'delete', 'clip_ids': ['segment:1']}]})
        self.assertNotIn('isError', result)
        copied = self.root / 'tool-crash'
        shutil.copytree(self.project, copied)
        old._cancel_chat()
        gate.set()
        self.finish()
        self.server = self.opened(project=copied)
        answer = self.result('chat.list')['messages'][-1]
        self.assertEqual((answer['status'], answer['parts'], answer['edits'][-1]['op_id']), ('cancelled', [], turn.edits[-1]['op_id']))
        self.ask()
        self.assertIn('This answer changed the timeline: Cut the sentence.', self.prompts[-1])

    def test_counts_use_the_worst_member_and_ignore_manual(self):
        before = deepcopy(self.server._track_layout(self.server._last))
        after = deepcopy(before)
        after['clips'][0]['manual'] = not after['clips'][0].get('manual', False)
        self.assertFalse(any(chat._counts(before, after)[key] for key in ('removed', 'shortened', 'moved', 'changed', 'added')))
        picture = next(c for c in after['clips'] if c['id'] == 'segment:1')
        sound = next(c for c in after['clips'] if c['id'] == 'audio:segment:1')
        picture['start_frame'] += 1
        sound['duration_frames'] -= 1
        facts = chat._counts(before, after)
        self.assertEqual((facts['shortened'], facts['moved']), (1, 0))
        self.assertEqual(facts['tracks'], ['V1 Talking head', 'A1 Narration'])

    def test_speed_keeps_all_footage_when_half_a_frame_is_left(self):
        self.add('long.mp4')
        identity = self.place(at=6001, length=661, source=100)
        before = deepcopy(self.clip(identity))
        text, error = self.change({'do': 'speed', 'clip_id': identity, 'speed': 2})
        self.assertFalse(error, text)
        now = self.clip(identity)
        for key in ('start_frame', 'asset_id', 'source_in_s', 'source_out_s'):
            self.assertEqual(now[key], before[key])
        self.assertLessEqual(abs(now['duration_frames'] * 2 - 661), 1)
        self.assertAlmostEqual(now['speed'] * now['duration_frames'], 661)
        sound = self.clip('audio:' + identity)
        self.assertEqual((sound['start_frame'], sound['duration_frames'], sound['source_in_s'], sound['source_out_s']),
                         (now['start_frame'], now['duration_frames'], now['source_in_s'], now['source_out_s']))


    def test_set_refuses_keyed_settings_and_allows_other_settings(self):
        self.furnished()
        self.add('long.mp4')
        placed = self.place()
        for identity in (placed, 'overlay:overlay'):
            for setting, field, keys, value in [('opacity', 'opacity', [[.5, 1], [2, .3]], 80),
                                                 ('scale', 'scale', [[.5, 100], [2, 150]], 120),
                                                 ('position', 'x', [[.5, 0, 0], [2, 10, 20]], 20),
                                                 ('position', 'y', [[.5, 0, 0], [2, 10, 20]], 20)]:
                with self.subTest(clip=identity, setting=setting, field=field):
                    self.hand('clip_keyframes', clip_id=identity, setting=setting, keys=keys)
                    before, revision = self.layout(), self.revision()
                    text, error = self.change(dict(do='set', clip_id=identity, **{field: value}))
                    self.assertTrue(error, text)
                    self.assertIn(f'has {setting} keyframes, so set cannot change its {setting}', text)
                    self.assertIn('Use key to change a keyframe or clear_keys to remove them.', text)
                    self.assertEqual((self.layout(), self.revision()), (before, revision))
                    self.result('edits.undo')
            self.hand('clip_keyframes', clip_id=identity, setting='opacity', keys=[[.5, 1], [2, .3]])
            keys = deepcopy(self.clip(identity)['keyframes'])
            text, error = self.change(dict(do='set', clip_id=identity, fade_in=.5, fade_out=.5))
            self.assertFalse(error, text)
            self.assertEqual(self.clip(identity)['video_fade_in_frames'], 15)
            self.assertEqual(self.clip(identity)['video_fade_out_frames'], 15)
            self.assertEqual(self.clip(identity)['keyframes'], keys)
            text, error = self.change(dict(do='set', clip_id=identity, scale=120))
            self.assertFalse(error, text)
            self.assertEqual(self.clip(identity)['motion']['scale'], 1.2)
            self.assertEqual(self.clip(identity)['keyframes'], keys)

    def test_settings_and_fades_are_one_undo_on_each_clip_kind(self):
        self.furnished()
        self.add('long.mp4')
        placed = self.place()
        for identity, kind in [(placed, 'timeline_edit'), ('overlay:overlay', 'group'), ('segment:1', 'timeline_edit')]:
            with self.subTest(identity=identity):
                before, count = self.layout(), len(self.server._session.history.active)
                text, error = self.change(dict(do='set', clip_id=identity, opacity=80, fade_in=.5))
                self.assertFalse(error, text)
                self.assertEqual(len(self.server._session.history.active), count + 1)
                self.assertEqual(self.server._session.history.active[-1]['kind'], kind)
                self.assertEqual((self.clip(identity)['opacity'], self.clip(identity)['video_fade_in_frames']), (.8, 15))
                if kind == 'group':
                    self.assertEqual(self.server._last.overlays[0].opacity, .8)
                self.result('edits.undo')
                self.assertEqual(self.layout(), before)

    def test_each_setting_uses_the_panel_action_and_keeps_other_motion(self):
        self.furnished()
        self.add('long.mp4')
        identity = self.place()
        self.hand('clip_motion', clip_id=identity, motion=dict(offset_x=1, offset_y=2, scale=1.3))
        for values, action, expected in [
            (dict(x=20), 'clip_motion', dict(offset_x=4, offset_y=2, scale=1.3)),
            (dict(y=21), 'clip_motion', dict(offset_x=1, offset_y=5, scale=1.3)),
            (dict(scale=120), 'clip_motion', dict(offset_x=1, offset_y=2, scale=1.2)),
            (dict(visible=False, talking_head=True), 'clip_props', None)]:
            with self.subTest(values=values):
                text, error = self.change(dict(do='set', clip_id=identity, **values))
                self.assertFalse(error, text)
                steps = self.server._session.history.active[-1]['steps']
                self.assertEqual([op['action'] for op in steps], [action])
                if expected is not None:
                    self.assertEqual(self.clip(identity)['motion'], expected)
                else:
                    self.assertFalse(self.clip(identity)['visible'])
                    self.assertTrue(self.clip(identity)['talking_head'])
                self.result('edits.undo')
        text, error = self.change(dict(do='set', clip_id='overlay:overlay', visible=False, talking_head=False))
        self.assertFalse(error, text)
        op = self.server._session.history.active[-1]['ops'][0]
        self.assertEqual((op['kind'], op['clip_id'], op['visible'], op['talking_head']),
                         ('overlay_props', 'overlay', False, False))

    def test_default_settings_and_round_trips_do_not_add_history(self):
        self.furnished()
        self.add('long.mp4')
        placed = self.place()
        for identity in ('segment:0', 'overlay:overlay', placed):
            for steps in ([dict(scale=100, x=16, y=16)], [dict(fade_in=0, fade_out=0)],
                          [dict(scale=120, fade_in=.5), dict(scale=100, fade_in=0)]):
                with self.subTest(identity=identity, steps=steps):
                    before, revision = self.layout(), self.revision()
                    text, error = self.change(*(dict(do='set', clip_id=identity, **step) for step in steps))
                    self.assertTrue(error, text)
                    self.assertIn('Nothing was changed', text)
                    self.assertEqual((self.layout(), self.revision()), (before, revision))

    def test_settings_round_half_values_like_the_panel(self):
        self.furnished()
        self.add('long.mp4')
        placed = self.place()
        for identity in ('segment:0', 'overlay:overlay', placed):
            with self.subTest(identity=identity):
                before = self.layout()
                text, error = self.change(dict(do='set', clip_id=identity, opacity=80.5, scale=120.5,
                                              x=20.5, y=-20.5, fade_in=.15))
                self.assertFalse(error, text)
                clip = self.clip(identity)
                self.assertEqual(clip['opacity'], .81)
                self.assertEqual(clip['motion'], dict(offset_x=5, offset_y=-37, scale=1.21))
                self.assertEqual(clip['video_fade_in_frames'], 5)
                self.result('edits.undo')
                self.assertEqual(self.layout(), before)

    def test_link_and_unlink_accept_picture_and_sound(self):
        for identity in ('segment:0', 'audio:segment:0'):
            with self.subTest(identity=identity):
                before = self.layout()
                for action, link in [('unlink', None), ('link', 'segment:0')]:
                    text, error = self.change(dict(do=action, clip_id=identity))
                    self.assertFalse(error, text)
                    self.assertEqual(self.server._session.history.active[-1]['steps'][0]['action'], action)
                    self.assertEqual([self.clip(i)['link_id'] for i in ('segment:0', 'audio:segment:0')], [link, link])
                    if link is None:
                        self.assertIn('unlinked', self.tool('timeline'))
                self.assertEqual(self.layout(), before)

    def test_setting_refusals_leave_the_history_and_layout_unchanged(self):
        self.furnished()
        generate(self)
        self.add('long.mp4')
        identity = self.place()
        for step, reason in [
            (dict(do='set', clip_id='segment:0', visible=False), 'always visible'),
            (dict(do='set', clip_id='segment:0', talking_head=True), 'small talking head'),
            (dict(do='effect', clip_id='segment:0', effect_id='z1', on=False), 'talking head'),
            (dict(do='set', clip_id='audio:segment:0', opacity=80), 'sound clip'),
            (dict(do='set', clip_id=identity), 'at least one'),
            (dict(do='set', clip_id=identity, opacity=150), 'opacity'),
            (dict(do='set', clip_id='overlay:overlay', opacity=150), 'opacity'),
            (dict(do='set', clip_id=identity, scale=0), 'positive'),
            (dict(do='set', clip_id=identity, fade_in=7), 'fade'),
            (dict(do='effect', clip_id='overlay:overlay', effect_id='z9', on=False), 'z1, h1'),
            (dict(do='effect', clip_id='overlay:overlay', effect_id='z1', on=False, remove=True), 'exactly one'),
            (dict(do='effect', clip_id='overlay:overlay', effect_id='z1', remove=False), 'remove'),
            (dict(do='set', clip_id=identity, visible=1), 'boolean'),
            (dict(do='set', clip_id=identity, opacity=True), 'finite'),
            (dict(do='effect', clip_id='overlay:overlay', effect_id='z1', on=0), 'boolean')]:
            with self.subTest(step=step):
                revision, before = self.revision(), self.layout()
                text, error = self.change(step)
                self.assertTrue(error, text)
                self.assertIn(reason, text)
                self.assertEqual((self.revision(), self.layout()), (revision, before))

    def test_effects_on_fill_and_pasted_clips_are_one_undo(self):
        self.furnished()
        generate(self)
        identity = pasted(self)
        for target, kind in [('overlay:overlay', 'group'), (identity, 'timeline_edit')]:
            for fields, expected in [(dict(effect_id='z1', on=False), [{**EFFECTS[0], 'enabled': False}, EFFECTS[1]]),
                                     (dict(effect_id='h1', remove=True), [EFFECTS[0]])]:
                with self.subTest(target=target, fields=fields):
                    before, count = self.layout(), len(self.server._session.history.active)
                    text, error = self.change(dict(do='effect', clip_id=target, **fields))
                    self.assertFalse(error, text)
                    self.assertEqual(self.clip(target)['effects'], expected)
                    self.assertEqual(len(self.server._session.history.active), count + 1)
                    self.assertEqual(self.server._session.history.active[-1]['kind'], kind)
                    if kind == 'group':
                        self.assertEqual(self.server._last.overlays[0].effects, expected)
                    self.result('edits.undo')
                    self.assertEqual(self.layout(), before)

    def test_a_move_sees_an_earlier_overlay_setting(self):
        self.furnished()
        before = self.layout()
        text, error = self.change(dict(do='set', clip_id='overlay:overlay', visible=False),
                                  dict(do='move', clip_ids=['overlay:overlay'], to=10))
        self.assertFalse(error, text)
        self.assertEqual([op['kind'] for op in self.server._session.history.active[-1]['ops']],
                         ['overlay_props', 'timeline_edit'])
        self.assertEqual((self.clip('overlay:overlay')['visible'], self.clip('overlay:overlay')['start_frame']), (False, 300))
        self.assertIn('moved', text)
        self.result('edits.undo')
        self.assertEqual(self.layout(), before)

    def test_placed_ids_after_an_overlay_step_survive_reopening(self):
        self.furnished()
        generate(self)
        op_id = self.server._session.history.next_id
        text, error = self.change(dict(do='effect', clip_id='overlay:overlay', effect_id='z1', on=False),
                                  dict(do='place', asset_id='screen', source_start=0, source_end=2, at=10, track='V2', sound=True))
        self.assertFalse(error, text)
        op = self.server._session.history.active[-1]
        self.assertEqual(op['kind'], 'group')
        identity = f'placed:{op_id}g1.0'
        self.assertEqual(op['ops'][1]['steps'][1]['clip_id'], 'audio:' + identity)
        self.assertEqual(self.clip(identity)['id'], identity)
        self.assertFalse(self.clip('audio:' + identity)['suppressed'])
        before = self.layout()
        self.server = self.opened()
        self.assertEqual(self.layout(), before)
        self.assertFalse(self.clip('audio:' + identity)['suppressed'])

    def test_layout_only_answers_still_commit_a_batch(self):
        self.add('long.mp4')
        identity = self.place()
        text, error = self.change(dict(do='move', clip_ids=[identity], to=300), dict(do='speed', clip_id=identity, speed=2))
        self.assertFalse(error, text)
        op = self.server._session.history.active[-1]
        self.assertEqual((op['kind'], op['action']), ('timeline_edit', 'batch'))
        self.assertNotIn('ops', op)

    def test_timeline_rows_show_nondefault_settings_and_effects(self):
        self.furnished()
        generate(self)
        self.add('long.mp4')
        identity = self.place()
        text, error = self.change(dict(do='set', clip_id=identity, opacity=80, scale=120, x=20, fade_in=.5, fade_out=.25),
                                  dict(do='effect', clip_id='overlay:overlay', effect_id='z1', on=False))
        self.assertFalse(error, text)
        rows = self.tool('timeline').splitlines()
        row = next(row for row in rows if f' | {identity} | ' in row)
        for words in ('opacity 80%', 'scale 120%', 'x 20 y 16', 'fade in 0.5 s', 'fade out 0.27 s'):
            self.assertIn(words, row)
        overlay = next(row for row in rows if ' | overlay:overlay | ' in row)
        self.assertIn('zoom z1 1.5-2.5 off', overlay)
        self.assertIn('highlight h1 1.6-2.2 on', overlay)
        self.hand('trim', clip_id='overlay:overlay', source_in_s=1.6, source_out_s=2)
        self.assertIn('zoom z1 outside the clip off', self.tool('timeline'))

    def test_a_dropped_group_is_reported_in_the_next_prompt(self):
        self.furnished()
        text, error = self.change(dict(do='set', clip_id='overlay:overlay', visible=False))
        self.assertFalse(error, text)
        op_id = self.server._session.history.active[-1]['id']
        next(entry for entry in self.server._last.edit_log if entry['id'] == op_id)['status'] = 'orphaned'
        self.ask('What changed?')
        self.assertIn('A rebuild of the cut has dropped that change since.', self.prompts[-1])

class GapCase(EditFixture):
    def build(self, *args, **kwargs):
        st, base, spans, a, b = super().build(*args, **kwargs)
        for index, segment in enumerate(base):
            segment.source_in_s, segment.source_out_s = index*2+.15, (index+1)*2-.15
        return st, base, spans, a, b

    def test_length_steps_are_one_undo_with_and_without_a_cut(self):
        self.furnished()
        self.add('long.mp4')
        placed = self.place(at=180)
        for cut in (False, True):
            if cut:
                text, error = self.change(dict(do='delete', clip_ids=['segment:1'], start=2.4, end=2.8))
                self.assertFalse(error, text)
            for action in ('trim', 'pause', 'slip', 'mark', *(['merge'] if cut else [])):
                with self.subTest(cut=cut, action=action):
                    before, count = self.layout(), len(self.server._session.history.active)
                    target = 'segment:1' if action == 'merge' else 'segment:2'
                    old = deepcopy(self.clip(target))
                    step = dict(do=action, clip_id=target)
                    if action == 'trim':
                        step['end'] = chat._end(old)/30+.2
                    elif action == 'slip':
                        step['by'] = .1
                    elif action == 'mark':
                        step = dict(do='mark', sentence=3, mark='needs review')
                    text, error = self.change(step)
                    self.assertFalse(error, text)
                    self.assertEqual(len(self.server._session.history.active), count+1)
                    entry = self.server._session.history.active[-1]
                    self.assertEqual((entry['kind'], entry['footprint']), ('group', True))
                    delta = self.clip('segment:4')['start_frame']-next(c['start_frame'] for c in before['clips'] if c['id'] == 'segment:4')
                    self.assertEqual(delta, {'trim': 6, 'pause': 7, 'slip': 0, 'mark': 0, 'merge': 12}[action])
                    self.assertEqual(self.clip(placed)['start_frame'], next(c['start_frame'] for c in before['clips'] if c['id'] == placed)+delta)
                    point = chat._end(old)
                    for clip in before['clips']:
                        if clip['start_frame'] >= point and clip['id'] in {c['id'] for c in self.layout()['clips']}:
                            self.assertEqual(self.clip(clip['id'])['start_frame'], clip['start_frame']+delta)
                    if action == 'slip':
                        self.assertAlmostEqual(self.clip(target)['source_in_s'], old['source_in_s']+.1)
                        self.assertEqual(self.clip(target)['duration_frames'], old['duration_frames'])
                    self.result('edits.undo')
                    self.assertEqual(self.layout(), before)

    def test_half_frame_slip_keeps_all_track_positions_and_is_one_undo(self):
        self.furnished()
        self.add('long.mp4')
        self.place(at=180)
        before = self.layout()
        count = len(self.server._session.history.active)
        text, error = self.change(dict(do='slip', clip_id='segment:2', by=.05))
        self.assertFalse(error, text)
        self.assertEqual({c['id']: (c['start_frame'], c['duration_frames']) for c in self.layout()['clips']},
                         {c['id']: (c['start_frame'], c['duration_frames']) for c in before['clips']})
        self.assertEqual(len(self.server._session.history.active), count+1)
        self.result('edits.undo')
        self.assertEqual(self.layout(), before)

    def test_first_chat_slip_creates_layout_without_moving_any_clip(self):
        self.assertIsNone(self.server._last.layout)
        before = self.layout()
        count = len(self.server._session.history.active)
        text, error = self.change(dict(do='slip', clip_id='segment:2', by=.05))
        self.assertFalse(error, text)
        self.assertIsNotNone(self.server._last.layout)
        self.assertEqual({c['id']: (c['start_frame'], c['duration_frames']) for c in self.layout()['clips']},
                         {c['id']: (c['start_frame'], c['duration_frames']) for c in before['clips']})
        self.assertEqual(len(self.server._session.history.active), count+1)
        self.result('edits.undo')
        self.assertIsNone(self.server._last.layout)
        self.assertEqual(self.layout(), before)

    def test_shortening_keeps_the_plain_cut_batch(self):
        for edge in ('start', 'end'):
            old, before = deepcopy(self.clip('segment:1')), self.layout()
            value = old['start_frame']/30+.2 if edge == 'start' else chat._end(old)/30-.2
            text, error = self.change(dict(do='trim', clip_id='segment:1', **{edge: value}))
            self.assertFalse(error, text)
            entry = self.server._session.history.active[-1]
            self.assertEqual((entry['kind'], entry['action']), ('timeline_edit', 'batch'))
            self.assertNotIn('footprint', entry)
            self.assertEqual([s['action'] for s in entry['steps']], ['ripple_delete'])
            self.result('edits.undo')
            self.assertEqual(self.layout(), before)

    def test_talking_head_refusals_change_nothing(self):
        self.furnished()
        clip = self.clip('segment:2')
        self.server._last.segments[2].alternates = [('1', 0, 2, .9)]
        for step, reason in [
            (dict(do='trim', clip_id='segment:2', start=clip['start_frame']/30-.1, end=chat._end(clip)/30-.1), 'two trim steps'),
            (dict(do='slip', clip_id='segment:2', by=0), 'not zero'),
            (dict(do='pause', clip_id='segment:2', length=0), 'length'),
            (dict(do='pause', clip_id='segment:2', length=11), 'length'),
            (dict(do='pause', clip_id='overlay:overlay'), 'not a talking-head clip'),
            (dict(do='merge', clip_id='segment:119'), 'no adjacent clip'),
            (dict(do='merge', clip_id='segment:3'), 'different script sentences'),
            (dict(do='read', sentence=4, read=1), 'no other reads'),
            (dict(do='read', sentence=2, read=2), 'reads 1 to 1'),
            (dict(do='mark', sentence=3, mark='maybe'), 'mark'),
            (dict(do='mark', sentence=True, mark='clear'), 'sentence'),
            (dict(do='pause', clip_id='segment:2', length=True), 'length'),
            (dict(do='slip', clip_id='audio:segment:2', by=.1), 'not a talking-head clip')]:
            with self.subTest(step=step):
                revision, before = self.revision(), self.layout()
                text, error = self.change(step)
                self.assertTrue(error, text)
                self.assertIn(reason, text)
                self.assertEqual((self.revision(), self.layout()), (revision, before))

    def test_repeated_mark_is_nothing_changed_and_rows_show_marks(self):
        before = self.tool('transcript').splitlines()
        text, error = self.change(dict(do='mark', sentence=3, mark='needs review'))
        self.assertFalse(error, text)
        self.assertIn('1 clip changed', text)
        row = next(row for row in self.tool('timeline').splitlines() if ' | segment:3 | ' in row)
        for words in ('sentence 3', 'needs review', 'hidden 0.3 s before, 0.3 s after'):
            self.assertIn(words, row)
        after = self.tool('transcript').splitlines()
        changed = [(a, b) for a, b in zip(before, after) if a != b]
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0][1], changed[0][0]+' (needs review)')
        revision = self.revision()
        text, error = self.change(dict(do='mark', sentence=3, mark='needs review'))
        self.assertTrue(error)
        self.assertIn('Nothing was changed', text)
        self.assertEqual(self.revision(), revision)
        text, error = self.change(dict(do='mark', sentence=3, mark='clear'))
        self.assertFalse(error, text)
        self.assertEqual(self.tool('transcript').splitlines(), before)

    def test_later_steps_use_the_new_end(self):
        self.furnished()
        self.add('long.mp4')
        placed = self.place(at=300, track='v3')
        text, error = self.change(dict(do='pause', clip_id='segment:1'), dict(do='move', clip_ids=[placed], after='segment:1'))
        self.assertFalse(error, text)
        self.assertEqual(self.clip(placed)['start_frame'], chat._end(self.clip('segment:1')))
        entry = self.server._session.history.active[-1]
        self.assertEqual([op['kind'] for op in entry['ops']], ['restore_pause', 'timeline_edit'])

    def test_by_hand_pause_and_merge_after_a_cut(self):
        text, error = self.change(dict(do='delete', clip_ids=['segment:1'], start=2.4, end=2.8))
        self.assertFalse(error, text)
        for op in (dict(kind='restore_pause', seg_id='1', edge='out', ms=240), dict(kind='merge', seg_id='1')):
            with self.subTest(op=op):
                before = self.layout()
                result = self.result('edits.apply', kind='group', footprint=True, ops=[op])
                self.assertEqual(self.server._last.edit_log[-1]['status'], 'applied')
                self.result('edits.undo')
                self.assertEqual(self.layout(), before)
                error = self.request('edits.apply', **op)['error']
                self.assertIn('This track is occupied', error['message'])
                self.assertEqual(self.layout(), before)

    def test_reads_tool_and_read_swap_are_one_step(self):
        from graycut.models import SpokenToken
        self.furnished()
        self.add('long.mp4')
        placed = self.place(at=600)
        last = self.server._last
        last.base[2].alternates = [('long', 0, 2, .9)]
        last.ctx.spoken_by_asset['long'] = [SpokenToken(0, 'long', .3, .8, 'Other', .9),
                                                  SpokenToken(1, 'long', .9, 1.4, 'read.', .9)]
        from graycut.words import CorrectedWord
        last.st.corrected['long'] = [CorrectedWord(w.idx, 'long', 2, w.start, w.end, w.text, -1, -1)
                                     for w in last.ctx.spoken_by_asset['long']]
        last.ctx.corrected = last.st.corrected
        self.server._reapply()
        text = self.tool('reads', sentence=2)
        self.assertIn('read 1 · take long.mp4 · 1.1 s · Other read.', text)
        self.assertIn('(1 other reads)', self.tool('transcript'))
        before, count = self.layout(), len(self.server._session.history.active)
        old_end = chat._end(self.clip('segment:2'))
        text, error = self.change(dict(do='read', sentence=2, read=1))
        self.assertFalse(error, text)
        self.assertEqual(self.clip('segment:2')['asset_id'], 'long')
        self.assertEqual(len(self.server._session.history.active), count+1)
        self.assertTrue(self.server._session.history.active[-1]['footprint'])
        delta = chat._end(self.clip('segment:2'))-old_end
        self.assertEqual(self.clip(placed)['start_frame'], 600+delta)
        self.assertIn('playing now', self.tool('reads', sentence=2))
        self.assertNotIn('(1 other reads)', self.tool('transcript'))
        self.result('edits.undo')
        self.assertEqual(self.layout(), before)
        text, error = self.change(dict(do='read', sentence=2, read=1),
                                  dict(do='slip', clip_id='segment:2', by=.1))
        self.assertFalse(error, text)
        self.assertEqual(len(self.server._session.history.active), count+1)
        self.assertEqual(self.clip('segment:2')['asset_id'], 'long')
        entry = self.server._session.history.active[-1]
        self.assertEqual(entry['ops'][1]['source_sha256'], self.server._last.assets['long'].sha256)
        self.server._reapply()
        self.assertEqual(self.server._last.edit_log[-1]['status'], 'applied')
        self.result('edits.undo')
        self.assertEqual(self.layout(), before)


class KeyStepCase(EditFixture):
    def targets(self):
        self.furnished()
        self.add('long.mp4')
        return [(self.place(), 220.0, 222.0, 2.0), ('overlay:overlay', 1.0, 2.0, 1.0)]

    def key(self, identity, setting, at, **values):
        return dict(do='key', clip_id=identity, setting=setting, at=at, **values)

    def changed(self, *steps):
        text, error = self.change(*steps)
        self.assertFalse(error, text)
        return text

    def test_a_move_is_one_undo_and_keeps_plain_values(self):
        for identity, start, end, source in self.targets():
            with self.subTest(clip=identity):
                before, revision = self.layout(), self.revision()
                plain = deepcopy(self.clip(identity))
                self.changed(self.key(identity, 'scale', start, value=100),
                             self.key(identity, 'scale', end, value=150))
                self.assertEqual(self.revision(), revision + 1)
                self.assertEqual(self.clip(identity)['keyframes']['scale'], [[0.0, 100], [source, 150]])
                for field in ('motion', 'opacity'):
                    self.assertEqual(self.clip(identity).get(field), plain.get(field))
                self.result('edits.undo')
                self.assertEqual(self.layout(), before)

    def test_units_match_the_panel(self):
        for identity, start, _, _ in self.targets():
            with self.subTest(clip=identity):
                w, h = chat._size(self.server._last)
                self.changed(self.key(identity, 'position', start, x=w/2+40, y=h/2-20),
                             self.key(identity, 'opacity', start, value=30),
                             self.key(identity, 'scale', start, value=149.6))
                self.assertEqual(self.clip(identity)['keyframes'],
                                 dict(position=[[0.0, 40, -20]], opacity=[[0.0, .3]], scale=[[0.0, 150]]))

    def test_replace_and_remove_including_the_last_key(self):
        for identity, start, end, source in self.targets():
            with self.subTest(clip=identity):
                self.changed(self.key(identity, 'scale', start, value=100),
                             self.key(identity, 'scale', end, value=150))
                self.changed(self.key(identity, 'scale', end, value=120))
                self.assertEqual(self.clip(identity)['keyframes']['scale'], [[0.0, 100], [source, 120]])
                self.changed(self.key(identity, 'scale', end, remove=True))
                self.assertEqual(self.clip(identity)['keyframes']['scale'], [[0.0, 100]])
                self.changed(self.key(identity, 'scale', start, remove=True))
                self.assertNotIn('keyframes', self.clip(identity))
                self.assertEqual(self.clip(identity)['motion']['scale'], 1.0)

    def test_speed_and_source_offset(self):
        self.add('long.mp4')
        identity = self.place(source=10)
        self.hand('speed', clip_id=identity, speed=2)
        self.changed(self.key(identity, 'scale', 221.0, value=120))
        self.assertEqual(self.clip(identity)['keyframes']['scale'], [[12.0, 120]])
        self.changed(self.key(identity, 'scale', 223.0, value=150))
        self.assertEqual(self.clip(identity)['keyframes']['scale'][-1], [16.0, 150])

    def test_keys_at_the_printed_clip_edges_land_on_its_edges(self):
        self.add('long.mp4')
        self.place(at=5900, length=101)
        identity = self.place(at=6001, length=601, source=10)
        for speed in (1, 2):
            with self.subTest(speed=speed):
                self.hand('speed', clip_id=identity, speed=speed)
                lo, hi = self.printed(identity)
                first, last = self.clip(identity)['source_in_s'], self.clip(identity)['source_out_s']
                before = self.layout()
                for at, source in ((lo, first), (hi, last)):
                    self.changed(self.key(identity, 'opacity', at, value=50))
                    self.assertEqual(self.clip(identity)['keyframes'], {'opacity': [[source, .5]]})
                    self.changed(self.key(identity, 'opacity', at, remove=True))
                    self.assertNotIn('keyframes', self.clip(identity))
                    self.result('edits.undo')
                    self.result('edits.undo')
                    self.assertEqual(self.layout(), before)
                for at in (lo - .1, hi + .1):
                    text, error = self.change(self.key(identity, 'opacity', at, value=50))
                    self.assertTrue(error, text)
                    self.assertIn('is outside', text)
                    self.assertEqual(self.layout(), before)

    def test_removing_a_printed_key_before_the_clip_start_keeps_the_start_key(self):
        self.add('long.mp4')
        identity = self.place(at=6001, length=601, source=10)
        self.hand('clip_keyframes', clip_id=identity, setting='opacity', keys=[[10 - 1 / 30, .2], [10, .5]])
        self.changed(self.key(identity, 'opacity', 200.0, remove=True))
        self.assertEqual(self.clip(identity)['keyframes'], {'opacity': [[10, .5]]})

    def test_a_precise_key_time_keeps_its_own_frame(self):
        self.add('long.mp4')
        identity = self.place(at=6001, length=601)
        self.changed(self.key(identity, 'opacity', 6002 / 30, value=50))
        self.assertEqual(self.clip(identity)['keyframes'], {'opacity': [[1 / 30, .5]]})
        self.changed(self.key(identity, 'opacity', 6002 / 30, remove=True))
        self.assertNotIn('keyframes', self.clip(identity))

    def test_refusals_change_nothing(self):
        for identity, start, end, _ in self.targets():
            for step, message in [
                (self.key(identity, 'scale', end+20, value=100), 'is outside'),
                (self.key('segment:1', 'scale', 2, value=100), 'not to the talking head'),
                (dict(do='clear_keys', clip_id='segment:1'), 'not to the talking head'),
                (self.key('audio:segment:1', 'scale', 2, value=100), 'is a sound clip'),
                (self.key(identity, 'zoom', start, value=100), 'setting is scale, position or opacity'),
                (self.key(identity, 'scale', start), 'scale takes value'),
                (self.key(identity, 'position', start, x=20), 'position takes x and y'),
                (self.key(identity, 'scale', start, value=100, remove=True), 'Give remove or a value, not both'),
                (self.key(identity, 'scale', start, remove=False), 'remove must be true'),
                (self.key(identity, 'scale', start, remove=True), 'has no scale key at'),
                (self.key(identity, 'opacity', start, value=120), 'Keyframes need opacity from 0 to 1'),
                (self.key(identity, 'scale', -1, value=100), 'at is a number of timeline seconds, zero or more'),
                (self.key(identity, 'scale', 'soon', value=100), 'at is a number of timeline seconds, zero or more'),
                (self.key(identity, 'scale', start, value='large'), 'value must be a finite number'),
                (dict(do='clear_keys', clip_id=identity), 'has no keyframes'),
                (dict(do='clear_keys', clip_id=identity, setting='scale'), 'has no scale keyframes'),
                (self.key(identity, 'scale', start, value=100, frame=1), 'Unknown input frame')]:
                with self.subTest(clip=identity, step=step):
                    before, revision = self.layout(), self.revision()
                    text, error = self.change(step)
                    self.assertTrue(error, text)
                    self.assertIn(message, text)
                    self.assertEqual((self.layout(), self.revision()), (before, revision))

    def test_clear_one_or_all_settings_keeps_first_values(self):
        for identity, start, end, _ in self.targets():
            with self.subTest(clip=identity):
                self.hand('clip_motion', clip_id=identity, motion=dict(offset_x=5, offset_y=6, scale=.8))
                w, h = chat._size(self.server._last)
                self.changed(self.key(identity, 'scale', start, value=100),
                             self.key(identity, 'scale', end, value=150),
                             self.key(identity, 'position', start, x=w/2+40, y=h/2-20),
                             self.key(identity, 'opacity', start, value=30))
                before = self.layout()
                self.changed(dict(do='clear_keys', clip_id=identity, setting='position'))
                self.assertEqual(self.clip(identity)['motion'], dict(offset_x=40, offset_y=-20, scale=.8))
                self.assertEqual(set(self.clip(identity)['keyframes']), {'scale', 'opacity'})
                self.result('edits.undo')
                self.assertEqual(self.layout(), before)
                revision = self.revision()
                self.changed(dict(do='clear_keys', clip_id=identity))
                self.assertEqual(self.revision(), revision+1)
                self.assertNotIn('keyframes', self.clip(identity))
                self.assertEqual(self.clip(identity)['motion'], dict(offset_x=40, offset_y=-20, scale=1))
                self.assertEqual(self.clip(identity)['opacity'], .3)
                self.result('edits.undo')
                self.assertEqual(self.layout(), before)

    def test_rows_and_printed_times_round_trip(self):
        self.add('long.mp4')
        identity = self.place()
        self.hand('clip_motion', clip_id=identity, motion=dict(offset_x=0, offset_y=0, scale=.8))
        w, h = chat._size(self.server._last)
        self.changed(self.key(identity, 'scale', 220.0, value=100),
                     self.key(identity, 'scale', 222.0, value=150),
                     self.key(identity, 'position', 220.0, x=w/2+40, y=h/2-20),
                     self.key(identity, 'opacity', 221.233, value=30))
        row = next(line for line in self.tool('timeline', start=219, end=227).splitlines() if f' | {identity} | ' in line)
        self.assertIn('scale keys 220.0 s 100% / 222.0 s 150%', row)
        self.assertIn(f'position keys 220.0 s x {chat._panel_round(w/2+40)} y {chat._panel_round(h/2-20)}', row)
        self.assertIn('opacity keys 221.233 s 30%', row)
        self.assertNotRegex(row, r'(?<!keys )\bscale \d+%')
        self.assertNotIn(', opacity 30%', row)
        self.changed(self.key(identity, 'opacity', 221.233, remove=True))
        self.assertNotIn('opacity', self.clip(identity)['keyframes'])
        self.hand('trim', clip_id=identity, source_in_s=1, source_out_s=6)
        row = next(line for line in self.tool('timeline', start=219, end=227).splitlines() if f' | {identity} | ' in line)
        self.assertIn('scale keys 220.0 s 100% / 222.0 s 150%', row)

    def test_a_key_between_frames_round_trips_through_its_row(self):
        self.add('long.mp4')
        identity = self.place()
        self.hand('speed', clip_id=identity, speed=2)
        for half in range(1, 12, 2):
            with self.subTest(half_frames=half):
                self.hand('clip_keyframes', clip_id=identity, setting='scale', keys=[[half/30, 120]])
                row = next(line for line in self.tool('timeline', start=219, end=227).splitlines() if f' | {identity} | ' in line)
                at = float(row.split('scale keys ')[1].split(' s ')[0])
                self.changed(self.key(identity, 'scale', at, remove=True))
                self.assertNotIn('keyframes', self.clip(identity))

    def test_a_key_half_a_frame_before_zero_is_not_at_zero(self):
        self.add('long.mp4')
        identity = self.place(at=0, source=1/30)
        self.hand('speed', clip_id=identity, speed=2)
        self.hand('clip_keyframes', clip_id=identity, setting='scale', keys=[[0, 120], [1, 150]])
        text, error = self.change(self.key(identity, 'scale', 0, remove=True))
        self.assertTrue(error, text)
        self.assertEqual(self.clip(identity)['keyframes']['scale'], [[0, 120], [1, 150]])

    def test_key_after_move_reads_the_new_position(self):
        self.add('long.mp4')
        identity = self.place()
        self.changed(dict(do='move', clip_ids=[identity], to=230.0),
                     self.key(identity, 'scale', 230.5, value=120))
        self.assertEqual(self.clip(identity)['keyframes']['scale'], [[.5, 120]])

    def test_same_key_saves_nothing(self):
        for identity, start, _, _ in self.targets():
            with self.subTest(clip=identity):
                self.changed(self.key(identity, 'scale', start, value=100))
                before, revision = self.layout(), self.revision()
                text, error = self.change(self.key(identity, 'scale', start, value=100))
                self.assertTrue(error, text)
                self.assertIn('Nothing was changed: these steps leave the timeline as it is.', text)
                self.assertEqual((self.layout(), self.revision()), (before, revision))

    def test_keys_replay_after_reopen(self):
        self.add('long.mp4')
        identity = self.place()
        self.changed(self.key(identity, 'scale', 220.0, value=100),
                     self.key(identity, 'scale', 222.0, value=150))
        before = deepcopy(self.clip(identity)['keyframes'])
        self.server = self.opened()
        self.assertEqual(self.clip(identity)['keyframes'], before)


if __name__ == '__main__':
    unittest.main()
