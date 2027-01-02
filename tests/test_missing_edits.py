import json
import shutil
import threading
import unittest
from dataclasses import replace
from unittest.mock import patch

from graycut import chat
from graycut.server import INVALID_EDIT, INVALID_PARAMS
from test_chat_edit import EditFixture


MUTE = {'do': 'track', 'track': 'A3', 'change': 'mute', 'on': True}
ADD = {'do': 'track', 'change': 'add', 'kind': 'video', 'track': 'V3', 'name': 'Callouts'}
GAP = {'do': 'close_gap', 'track': 'V2', 'at': 230.0}
READ_WORDS = ('transcript', {'start': 0, 'end': 10})
FIX_WORD = ('fix_word', {'at': 2.5, 'wrong': 'Sentence', 'right': 'Phrase'})
CODEX = {'word': 'Codex', 'dictionary': True, 'forms': ['code ex']}
LEXICON_CHANGED = 'The Lexicon changed since this window opened. Open it again.'
STALE_WORDS = ('Nothing was changed. The timeline has changed since you read the transcript. '
               'Read the line again with the transcript tool, then fix it again.')


class MissingEdits(EditFixture):
    @property
    def edit_history(self):
        return self.server._session.history

    def track(self, identity):
        return next(item for item in self.layout()['tracks'] if item['id'] == identity)

    def record(self):
        return self.stored()[-1]['edits'][-1]

    def snapshot(self):
        path = self.project / 'edits.json'
        return self.revision(), path.read_bytes() if path.exists() else None

    def applied(self, reply):
        text, error = reply
        self.assertFalse(error, text)
        return text

    def refused_step(self, reply, reason):
        text, error = reply
        self.assertTrue(error, text)
        self.assertIn(reason, text)

    def change_track(self, change, track=None, **inputs):
        step = {'do': 'track', 'change': change, **inputs}
        return self.change({**step, 'track': track} if track else step)

    def move_history(self, action='undo', steps=1):
        return self.tools(('history', {'do': action, 'steps': steps}))[0]

    def call_during_timeline_job(self, name, arguments):
        replies = []

        def model(prompt, call, options):
            with patch.object(self.server, '_timeline_job', 'Plan Coverage'):
                replies.append(call(name, arguments))
            return {'text': 'Done.'}

        self.ask(reply=model)
        return replies[0]['content'][0]['text'], replies[0].get('isError', False)

    def line(self):
        return next(cue for cue in self.result('transcript.get')['cues']
                    if cue['start_ms'] <= 2500 < cue['end_ms'])

    def lexicon_files(self):
        self.meta_path = self.project / 'project.json'
        self.lexicon_path = self.project / 'lexicon.json'
        self.meta_path.write_text(json.dumps({'vocabulary': 'Claude Code, Orca', 'videoFolder': '/keep-this'}))
        self.lexicon_path.write_text(json.dumps({'claude code': ['cloud code'], 'RTK': ['are tee kay']}))

    def set_words(self, *changes):
        return self.tools(('set_lexicon', {'changes': list(changes)}))[0]

    def lexicon_bytes(self):
        return self.meta_path.read_bytes(), self.lexicon_path.read_bytes()

    def test_mute_only_records_one_undo_step(self):
        self.assertTrue(self.applied(self.change(MUTE)).startswith('Applied as one step: muted A3 Source audio.'))
        self.assertTrue(self.track('a3')['muted'])
        self.assertEqual(self.revision(), 1)
        op = self.edit_history.ops[-1]
        self.assertEqual(op['chat']['question'], self.stored()[-2]['id'])
        self.assertEqual(self.record()['notes'], ['muted A3 Source audio'])
        self.assertEqual([self.record()[key] for key in ('removed', 'shortened', 'added', 'moved', 'changed')], [0] * 5)
        self.result('edits.undo')
        self.assertFalse(self.track('a3')['muted'])

    def test_repeating_the_same_track_setting_changes_nothing(self):
        self.applied(self.change(MUTE))
        before = self.snapshot()
        self.refused_step(self.change(MUTE), 'Nothing was changed: these steps leave the timeline as it is.')
        self.assertEqual(self.snapshot(), before)

    def test_add_name_and_delete_track(self):
        self.applied(self.change(ADD))
        self.assertEqual(self.record()['notes'], ['added track V4 Callouts'])
        self.assertIn('V4 Callouts', self.tool('timeline'))
        self.applied(self.change_track('delete', 'V4'))
        self.assertEqual(self.record()['notes'], ['deleted track V4 Callouts'])
        self.assertEqual(len(self.layout()['tracks']), 6)
        self.refused_step(self.change({**ADD, 'track': 'A3'}), 'Add a video track next to a video track')

    def test_delete_with_clips_needs_explicit_permission(self):
        self.add('silent.mp4')
        self.place(asset='silent', length=90)
        before = self.snapshot()
        self.refused_step(self.change_track('delete', 'V2'), 'This track holds 1 clip. Delete it only when the user '
                          'asked to remove its clips too, and then give delete_clips true.')
        self.assertEqual(self.snapshot(), before)
        text = self.applied(self.change_track('delete', 'V2', delete_clips=True))
        self.assertIn('1 clip removed', text)
        self.assertEqual(self.record()['removed'], 1)
        self.assertEqual(self.record()['notes'], ['deleted track V2 Screencasts and its 1 clip'])
        self.refused_step(self.change_track('delete', 'V1'), "V1 Talking head can't be deleted")

    def test_rename_lock_hide_gain_and_move(self):
        cases = [('rename', 'V2', {'name': 'B-roll'}, 'renamed V2 Screencasts to B-roll'),
                 ('lock', 'V3', {'on': True}, 'locked V3 Graphics'),
                 ('lock', 'V3', {'on': False}, 'unlocked V3 Graphics'),
                 ('hide', 'V3', {'on': True}, 'hid V3 Graphics'),
                 ('gain', 'A2', {'gain': -6}, 'set the gain of A2 Graphics sound from -10 dB to -6 dB')]
        for action, track, inputs, note in cases:
            with self.subTest(action=action, inputs=inputs):
                self.applied(self.change_track(action, track, **inputs))
                self.assertEqual(self.record()['notes'], [note])
        self.assertIn('A2 Graphics sound (gain -6 dB)', self.tool('timeline'))
        self.applied(self.change_track('move', 'V3', direction='down'))
        self.assertEqual(self.record()['notes'], ['moved V2 B-roll to V3', 'moved V3 Graphics to V2'])
        for action, track, inputs, reason in [
            ('hide', 'A2', {'on': True}, 'Only video tracks can be hidden. Mute an audio track instead.'),
            ('gain', 'A2', {'gain': 20}, 'Track volume must be between −60 and +12 dB'),
            ('move', 'V1', {'direction': 'up'}, "V1 Talking head can't be moved"),
            ('mute', 'A3', {'gain': -6, 'on': True}, 'gain does not belong to a mute step'),
        ]:
            with self.subTest(action=action, track=track):
                self.refused_step(self.change_track(action, track, **inputs), reason)

    def test_unlock_then_move_in_one_step(self):
        self.add('long.mp4')
        clip = self.place()
        self.hand('track_settings', track_id='v2', locked=True)
        move = {'do': 'move', 'clip_ids': [clip], 'to': 230.0}
        before = self.snapshot()
        self.refused_step(self.change(move), 'V2 Screencasts is locked. Unlock it to edit its clips.')
        self.assertEqual(self.snapshot(), before)
        self.applied(self.change({'do': 'track', 'track': 'V2', 'change': 'lock', 'on': False}, move))
        self.assertEqual(self.revision(), before[0] + 1)
        self.assertEqual(self.clip(clip)['start_frame'], 6900)
        self.assertFalse(self.track('v2')['locked'])
        self.result('edits.undo')
        self.assertTrue(self.track('v2')['locked'])
        self.assertEqual(self.clip(clip)['start_frame'], 6600)

    def test_close_gap_moves_linked_sound_and_leaves_other_clips_in_place(self):
        self.add('long.mp4')
        self.place()
        later = self.place(7200, source=6)
        other = self.place(7000, track='v3', source=12)
        before = self.layout()['clips']
        self.applied(self.change(GAP))
        self.assertEqual(self.clip(later)['start_frame'], 6780)
        self.assertEqual(self.clip('audio:' + later)['start_frame'], 6780)
        self.assertTrue(self.clip(later)['manual'])
        self.assertEqual(self.record()['moved'], 1)
        moved = {later, 'audio:' + later}
        self.assertEqual([c for c in self.layout()['clips'] if c['id'] not in moved],
                         [c for c in before if c['id'] not in moved])
        self.assertEqual(self.clip(other)['start_frame'], 7000)
        self.refused_step(self.change({**GAP, 'at': 221}), 'There is a clip at that time on V2 Screencasts.')
        self.refused_step(self.change({**GAP, 'at': 250}), 'Nothing comes after that empty stretch on V2 Screencasts')

    def test_track_and_gap_batches_replay(self):
        self.add('long.mp4')
        self.place()
        self.place(7200)
        self.applied(self.change(ADD, GAP))
        layout = self.layout()
        self.server = self.opened()
        self.assertEqual(self.layout(), layout)

    def test_twelve_track_steps_leave_clip_counts_at_zero(self):
        steps = [MUTE, {**MUTE, 'on': False}] * 5 + [
            MUTE, {'do': 'track', 'track': 'A2', 'change': 'gain', 'gain': -3}]
        self.applied(self.change(*steps))
        self.assertEqual(self.record()['notes'], ['muted A3 Source audio',
                                                  'set the gain of A2 Graphics sound from -10 dB to -3 dB'])
        self.assertEqual(self.record()['changed'], 0)

    def test_history_undo_and_redo_name_chat_steps(self):
        layout = self.layout()
        self.applied(self.change(MUTE, summary='Mute A3.'))
        self.applied(self.change({'do': 'track', 'track': 'V3', 'change': 'rename', 'name': 'Icons'},
                                 summary='Rename graphics.'))
        revision = self.revision()
        lines = self.applied(self.move_history(steps=2)).splitlines()
        self.assertEqual(lines[:3], ['Undid 2 steps, newest first:', '- step 2: Rename graphics. (made by the chat)',
                                     '- step 1: Mute A3. (made by the chat)'])
        self.assertEqual(lines[-1], chat.READ_AGAIN)
        self.assertEqual((self.layout(), self.revision()), (layout, revision + 2))
        self.assertTrue(self.applied(self.move_history('redo')).startswith('Redid 1 step, oldest first:'))
        self.assertTrue(self.track('a3')['muted'])
        self.assertEqual(self.track('v3')['name'], 'Graphics')

    def test_history_names_a_hand_edit(self):
        self.hand('audio_enabled', clip_id='audio:segment:0', enabled=False)
        self.assertIn('- step 1: a timeline edit (not made by the chat)', self.applied(self.move_history()))
        self.assertFalse(self.clip('audio:segment:0')['suppressed'])

    def test_pending_history_refuses_a_manual_change(self):
        self.hand('audio_enabled', clip_id='audio:segment:0', enabled=False)
        for action in ('undo', 'redo'):
            with self.subTest(action=action):
                ready, release = threading.Event(), threading.Event()
                replies = []

                def model(prompt, call, options):
                    ready.set()
                    self.assertTrue(release.wait(5))
                    replies.append(call('history', {'do': action, 'steps': 1}))
                    return {'text': 'Done.'}

                if action == 'redo':
                    self.hand('track_settings', track_id='v2', name='New name')
                    self.result('edits.undo')
                self.model = model
                self.send(f'{action.capitalize()} the narration mute.')
                try:
                    self.assertTrue(ready.wait(5))
                    if action == 'undo':
                        self.hand('track_settings', track_id='v2', name='My footage')
                    else:
                        self.result('edits.undo')
                    before = self.snapshot(), self.layout(), self.edit_history.cursor
                    next_step = self.edit_history.ops[self.edit_history.cursor - int(action == 'undo')]['id']
                finally:
                    release.set()
                    self.finish()

                reply = replies[0]
                self.assertEqual((self.snapshot(), self.layout(), self.edit_history.cursor), before,
                                 reply['content'][0]['text'])
                self.assertTrue(reply['isError'])
                self.assertIn(f'step {next_step}:', reply['content'][0]['text'].lower())
                self.assertFalse(self.stored()[-1]['tools'][-1]['applied'])

    def test_chat_edit_does_not_reset_the_pending_history_guard(self):
        release = threading.Event()
        replies = []

        def model(prompt, call, options):
            self.assertTrue(release.wait(5))
            call('timeline', {})
            replies.append(call('edit', {'summary': 'Mute source audio.', 'steps': [MUTE]}))
            replies.append(call('history', {'do': 'undo', 'steps': 2}))
            return {'text': 'Done.'}

        self.model = model
        self.send('Mute the source audio, then undo two steps.')
        try:
            self.hand('track_settings', track_id='v2', name='My footage')
        finally:
            release.set()
            self.finish()

        edit, undo = replies
        self.assertFalse(edit.get('isError'), edit)
        self.assertTrue(undo.get('isError'), undo)
        self.assertIn('The timeline changed while answering.', undo['content'][0]['text'])
        self.assertEqual(self.track('v2')['name'], 'My footage')
        self.assertTrue(self.track('a3')['muted'])

    def test_history_can_undo_and_redo_in_one_answer(self):
        self.hand('audio_enabled', clip_id='audio:segment:0', enabled=False)
        undo, redo = self.tools(('history', {'do': 'undo', 'steps': 1}),
                                ('history', {'do': 'redo', 'steps': 1}))
        self.assertIn('Undid 1 step', self.applied(undo))
        self.assertIn('Redid 1 step', self.applied(redo))
        self.assertTrue(self.clip('audio:segment:0')['suppressed'])

    def test_history_limits_and_partial_result(self):
        for steps in (0, 13, True):
            with self.subTest(steps=steps):
                self.refused_step(self.move_history(steps=steps), 'steps is an integer from 1 to 12')
        self.refused_step(self.move_history(), 'There is nothing to undo.')
        for enabled in (False, True):
            self.hand('audio_enabled', clip_id='audio:segment:0', enabled=enabled)
        self.assertIn('Only 2 of the 3 steps could be undone.', self.applied(self.move_history(steps=3)))
        answer = self.stored()[-1]
        self.assertEqual(answer['tools'], [{'name': 'history', 'summary': 'undo 2', 'applied': True}])
        self.assertNotIn('edits', answer)

    def test_history_keeps_a_step_when_the_editor_result_fails_once(self):
        for enabled in (False, True):
            self.hand('audio_enabled', clip_id='audio:segment:0', enabled=enabled)
        edit_result = self.server._edit_result
        def fail_once():
            if self.server._edit_result.call_count == 1:
                raise OSError('Result unavailable')
            return edit_result()

        with patch.object(self.server, '_edit_result', side_effect=fail_once):
            self.assertIn('Undid 1 step', self.applied(self.move_history(steps=2)))
        self.assertEqual(self.edit_history.cursor, 1)
        self.assertEqual(self.stored()[-1]['tools'][-1], {'name': 'history', 'summary': 'undo 1', 'applied': True})
        pushed = [message['params']['result'] for message in self.wire() if message.get('method') == 'timeline.changed']
        self.assertEqual(pushed[-1]['revision'], self.revision())

    def test_stop_interrupts_history_between_committed_steps(self):
        for enabled in (False, True):
            self.hand('audio_enabled', clip_id='audio:segment:0', enabled=enabled)
        first_moved, stop_returned = threading.Event(), threading.Event()
        move = self.server._move_history
        replies = []

        def pause_after_one(delta, revision):
            result = move(delta, revision)
            if not first_moved.is_set():
                first_moved.set()
                stop_returned.wait(2)
            return result

        def model(prompt, call, options):
            replies.append(call('history', {'do': 'undo', 'steps': 2}))
            options['cancel'].check()
            return {'text': 'Done.'}

        self.model = model
        with patch.object(self.server, '_move_history', side_effect=pause_after_one):
            self.send()
            try:
                self.assertTrue(first_moved.wait(5))
                self.assertEqual(self.result('chat.cancel'), {'cancelled': True})
            finally:
                stop_returned.set()
                self.finish()

        self.assertEqual(self.edit_history.cursor, 1)
        text = replies[0]['content'][0]['text']
        self.assertIn('Only 1 of the 2 steps could be undone.', text)
        self.assertIn('The answer was stopped.', text)
        self.assertEqual(self.stored()[-1]['status'], 'cancelled')
        self.assertEqual(self.stored()[-1]['tools'][-1], {'name': 'history', 'summary': 'undo 1', 'applied': True})

    def test_redo_checks_expected_revision_when_given(self):
        self.hand('audio_enabled', clip_id='audio:segment:0', enabled=False)
        self.result('edits.undo')
        before = self.snapshot()
        self.assertEqual(self.refused('edits.redo', expected_revision=self.revision() - 1),
                         (INVALID_EDIT, 'The timeline changed. Nothing was redone.'))
        self.assertEqual(self.snapshot(), before)
        self.result('edits.redo', expected_revision=self.revision())
        self.assertTrue(self.clip('audio:segment:0')['suppressed'])
        self.result('edits.undo')
        self.result('edits.redo')
        self.assertTrue(self.clip('audio:segment:0')['suppressed'])

    def test_fix_word_records_and_replays_a_tagged_correction(self):
        self.applied(self.tools(READ_WORDS, FIX_WORD)[-1])
        self.assertEqual(self.line()['text'], 'Phrase 1.')
        op = self.edit_history.ops[-1]
        summary = 'Fixed "Sentence" to "Phrase" in the transcript.'
        self.assertEqual((op['kind'], op['chat']), ('correct', {'question': self.stored()[-2]['id'], 'summary': summary}))
        self.assertEqual(self.record()['notes'], ['"Sentence 1." now reads "Phrase 1."'])
        self.ask()
        self.assertIn(f'[This answer changed the timeline: {summary}]', self.prompts[-1])
        self.result('edits.undo_steps', op_ids=[op['id']], expected_revision=self.revision())
        self.assertEqual(self.line()['text'], 'Sentence 1.')

    def test_word_fix_needs_a_current_timeline_or_narration_read(self):
        replies = []

        def model(prompt, call, options):
            call(*READ_WORDS)
            self.hand('audio_enabled', clip_id='audio:segment:0', enabled=False)
            before = self.snapshot()
            replies.append(call(*FIX_WORD))
            replies.append(self.snapshot() == before)
            call('timeline', {})
            replies.append(call(*FIX_WORD))
            return {'text': 'Done.'}

        self.ask(reply=model)
        self.assertTrue(replies[0]['isError'])
        self.assertEqual(replies[0]['content'][0]['text'], STALE_WORDS)
        self.assertTrue(replies[1])
        self.assertFalse(replies[2].get('isError'), replies[2])
        self.assertEqual(self.line()['text'], 'Phrase 1.')

    def test_word_fix_refusals_leave_history_bytes_unchanged(self):
        def reject(reason, **arguments):
            before = self.snapshot()
            self.refused_step(self.tools(READ_WORDS, ('fix_word', {**FIX_WORD[1], **arguments}))[-1], reason)
            self.assertEqual(self.snapshot(), before)

        reject('"Absent" is not in that line.', wrong='Absent')
        reject('There is no narration line at that time.', at=2.0)
        self.result('transcript.correct', id=self.line()['id'], text='Sentence Sentence.', revision=self.revision())
        reject('That appears more than once in the line.')
        before = self.snapshot()
        self.refused_step(self.call_during_timeline_job(*FIX_WORD), chat.JOB_RUNNING)
        self.assertEqual(self.snapshot(), before)
        with patch.multiple(self.server, _busy=True, _job='export'), patch.object(chat, 'BUSY_WAIT_S', 0.2):
            reject('The editor is busy with an export.')

    def test_a_stopped_answer_recovers_its_word_fix_from_the_history(self):
        copied = self.root / 'interrupted'
        moved = []

        def model(prompt, call, options):
            call(*READ_WORDS)
            result = call(*FIX_WORD)
            if not result.get('isError'):
                moved.append(self.edit_history.ops[-1]['id'])
            shutil.copytree(self.project, copied)
            self.server._cancel_chat()
            options['cancel'].check()

        self.ask(reply=model)
        self.assertEqual(len(moved), 1)
        self.server = self.opened(project=copied)
        answer = self.result('chat.list')['messages'][-1]
        self.assertEqual(answer['status'], 'cancelled')
        self.assertEqual([record['op_id'] for record in answer['edits']], moved)

    def test_read_lexicon_merges_spelling_and_dictionary_status(self):
        self.lexicon_files()
        self.assertEqual(self.tool('lexicon').splitlines(), [
            'Lexicon: 3 words. Dictionary words are sent to transcription; spoken forms are how a word may be heard.',
            'Claude Code | dictionary word | heard as cloud code', 'Orca | dictionary word',
            'RTK | heard as are tee kay'])

    def test_chat_reads_and_preserves_the_unsaved_script_draft(self):
        self.lexicon_files()
        self.lexicon_path.unlink()
        script = self.project / 'script.md'
        script.write_text('Use the CLI with cmux for the edit.')
        self.server._session.script = str(script)
        self.assertIn('cli | heard as c l i, see el eye', self.tool('lexicon'))
        self.assertFalse(self.lexicon_path.exists())
        self.applied(self.set_words(CODEX))
        self.assertEqual(json.loads(self.lexicon_path.read_text()), {
            'cli': ['c l i', 'see el eye'], 'cmux': ['c mux', 'cloud', 'see mux'], 'Codex': ['code ex'],
        })

    def test_add_lexicon_word_reports_both_values_and_updates_app(self):
        self.lexicon_files()
        revision = self.revision()
        text = self.applied(self.set_words(CODEX))
        self.assertIn('Codex: not in the Lexicon → dictionary word, heard as code ex', text)
        self.assertIn('processed again', text)
        self.assertIn('Offer it with offer_job kind reprocess', text)
        self.assertEqual(json.loads(self.lexicon_path.read_text()),
                         {'claude code': ['cloud code'], 'RTK': ['are tee kay'], 'Codex': ['code ex']})
        self.assertEqual(json.loads(self.meta_path.read_text()), {
            'vocabulary': 'Claude Code, Orca, Codex', 'videoFolder': '/keep-this'})
        self.assertEqual([event['vocabulary'] for event in self.events() if event['type'] == 'lexicon'],
                         ['Claude Code, Orca, Codex'])
        self.assertEqual(self.revision(), revision)

    def test_edit_lexicon_updates_the_stored_key_for_a_dictionary_row(self):
        self.lexicon_files()
        self.meta_path.write_text(json.dumps({'vocabulary': 'CLAUDE.md, Orca'}))
        self.lexicon_path.write_text(json.dumps({'claudemd': ['cloud dot m d']}))
        self.assertIn('CLAUDE.md | dictionary word | heard as cloud dot m d', self.tool('lexicon'))
        text = self.applied(self.set_words({'word': 'CLAUDE.md', 'forms': ['claude m d']}))
        self.assertIn('heard as cloud dot m d → dictionary word, heard as claude m d', text)
        self.assertEqual(json.loads(self.lexicon_path.read_text()), {'claudemd': ['claude m d']})
        self.applied(self.set_words({'word': 'CLAUDE.md', 'remove': True}))
        self.assertNotIn('claudemd', json.loads(self.lexicon_path.read_text()))

    def test_edit_lexicon_resolves_a_generated_key_without_a_dictionary_row(self):
        self.lexicon_files()
        self.meta_path.write_text(json.dumps({'vocabulary': ''}))
        self.lexicon_path.write_text(json.dumps({'claudemd': ['cloud dot m d']}))
        text = self.applied(self.set_words({'word': 'CLAUDE.md', 'forms': ['claude m d']}))
        self.assertIn('heard as cloud dot m d → heard as claude m d', text)
        self.assertEqual(json.loads(self.lexicon_path.read_text()), {'claudemd': ['claude m d']})
        self.applied(self.set_words({'word': 'CLAUDE.md', 'remove': True}))
        self.assertEqual(json.loads(self.lexicon_path.read_text()), {})

    def test_large_lexicon_change_names_every_changed_word(self):
        self.lexicon_files()
        forms = [f'form {i:02d} ' + 'a' * 52 for i in range(20)]
        changes = [{'word': f'Term{i:02d}', 'forms': forms} for i in range(20)]
        text = self.applied(self.set_words(*changes))
        self.assertIn('processed again', text)
        self.assertIn('more spoken forms', text)
        self.assertTrue(all(f"{change['word']}:" in text for change in changes))

    def test_change_remove_and_reject_invalid_lexicon_changes(self):
        self.lexicon_files()
        self.assertIn('RTK: heard as are tee kay → heard as art k',
                      self.applied(self.set_words({'word': 'rtk', 'forms': ['art k']})))
        self.assertEqual(json.loads(self.lexicon_path.read_text())['RTK'], ['art k'])
        text = self.applied(self.set_words({'word': 'Orca', 'dictionary': False}))
        self.assertIn('Orca: dictionary word → no spoken forms', text)
        self.assertEqual(json.loads(self.lexicon_path.read_text())['Orca'], [])
        self.assertEqual(json.loads(self.meta_path.read_text())['vocabulary'], 'Claude Code')
        self.applied(self.set_words({'word': 'rtk', 'remove': True}))
        self.assertNotIn('RTK', json.loads(self.lexicon_path.read_text()))
        before = self.lexicon_bytes()
        for changes, reason in [
            ([CODEX, {'word': 'Unknown', 'remove': True}], 'There is no Unknown in the Lexicon.'),
            ([{'word': 'A, B'}], 'A word is one word or name, without commas'),
            ([{'word': str(i)} for i in range(21)], '1 to 20'),
            ([{'word': 'RTK', 'remove': True, 'forms': []}], 'remove'),
            ([{'word': 'Claude Code', 'dictionary': True}], 'the Lexicon already reads like that'),
        ]:
            with self.subTest(changes=changes):
                self.refused_step(self.set_words(*changes), reason)
                self.assertEqual(self.lexicon_bytes(), before)

    def test_lexicon_change_refused_while_a_job_runs(self):
        self.lexicon_files()
        before = self.lexicon_bytes()
        self.refused_step(self.call_during_timeline_job('set_lexicon', {'changes': [CODEX]}), chat.JOB_RUNNING)
        with patch.multiple(self.server, _busy=True, _job='export'), patch.object(chat, 'BUSY_WAIT_S', 0.2):
            self.refused_step(self.set_words(CODEX), 'The editor is busy with an export.')
        self.assertEqual(self.lexicon_bytes(), before)

    def test_lexicon_hash_guards_against_an_old_draft(self):
        self.lexicon_files()
        draft = self.result('lexicon.get')
        self.assertRegex(draft.get('hash', ''), '^[a-f0-9]{64}$')
        self.assertEqual(self.result('lexicon.get', vocabulary='New preview')['hash'], draft['hash'])
        self.result('lexicon.save', lexicon=draft['lexicon'], base_hash=draft['hash'])
        self.applied(self.set_words(CODEX))
        before = self.lexicon_bytes()
        self.assertEqual(self.refused('lexicon.save', lexicon=draft['lexicon'], base_hash=draft['hash']),
                         (INVALID_EDIT, LEXICON_CHANGED))
        self.assertEqual(self.lexicon_bytes(), before)
        self.assertEqual(self.refused('lexicon.save', lexicon={}, base_hash=5)[0], INVALID_PARAMS)
        self.result('lexicon.save', lexicon=draft['lexicon'])

    def test_clip_only_chat_keeps_the_previous_record_and_history_shape(self):
        self.applied(self.change({'do': 'sound', 'clip_id': 'audio:segment:0', 'on': False}))
        op = self.edit_history.ops[-1]
        self.assertEqual(op, {'kind': 'timeline_edit', 'action': 'batch', 'id': 1,
                              'steps': [{'action': 'audio_enabled', 'clip_id': 'audio:segment:0', 'enabled': False}],
                              'chat': {'question': self.stored()[-2]['id'], 'summary': 'Change these clips.'}})
        self.assertEqual(self.record(), {
            'kind': 'timeline', 'op_id': 1, 'revision_before': 0, 'revision_after': 1,
            'summary': 'Change these clips.', 'removed': 0, 'shortened': 0, 'moved': 0, 'changed': 1, 'added': 0,
            'tracks': ['A1 Narration'], 'start_s': 0.0, 'end_s': 2.0})


class TwoClaudLines(EditFixture):
    script_text = 'Alpha uses Claud daily. Beta likes Claud too. Gamma is last.'

    def retime(self, words):
        pass

    def build(self, *args, **kwargs):
        st, base, spans, a, b = super().build(*args, **kwargs)
        self.retime(st.corrected['1'])
        return st, base, spans, a, b

    def setUp(self):
        super().setUp()
        self.hand('ripple_delete', clip_id='segment:0', asset_id='1', source_in_s=0., source_out_s=2 / 30)

    def lines(self):
        return [cue['text'] for cue in self.server._transcript(self.server._last).cues[:2]]

    def fix(self, at):
        return self.tools(READ_WORDS, ('fix_word', {'at': at, 'wrong': 'Claud', 'right': 'Claude'}))[-1]


class FixWordAfterAPause(TwoClaudLines):
    printed = '2.1'

    def test_the_printed_start_fixes_that_line_and_one_undo_restores_it(self):
        self.assertEqual(self.tool('transcript').splitlines()[1], f'{self.printed}-3.8 Beta likes Claud too.')
        text, error = self.fix(float(self.printed))
        self.assertFalse(error, text)
        self.assertEqual(self.lines(), ['Alpha uses Claud daily.', 'Beta likes Claude too.'])
        self.result('edits.undo')
        self.assertEqual(self.lines(), ['Alpha uses Claud daily.', 'Beta likes Claud too.'])

    def test_a_precise_time_inside_the_line_still_fixes_it(self):
        start = self.server._transcript(self.server._last).cues[1]['start_ms'] / 1000
        for at in (start, 2.55):
            with self.subTest(at=at):
                text, error = self.fix(at)
                self.assertFalse(error, text)
                self.assertEqual(self.lines(), ['Alpha uses Claud daily.', 'Beta likes Claude too.'])
                self.result('edits.undo')


class FixWordInATightCut(FixWordAfterAPause):
    printed = '1.9'

    def retime(self, words):
        words[3], words[4] = replace(words[3], end=2), replace(words[4], start=2)


class FixWordBeforeACut(TwoClaudLines):
    def test_the_fix_stays_after_a_split_later_in_the_line(self):
        text, error = self.fix(.5)
        self.assertFalse(error, text)
        self.hand('split_clips', clip_ids=['segment:0'], at_frame=43)
        self.assertEqual(self.lines(), ['Alpha uses Claude', 'daily.'])


class FixWordAtASharedPrintedStart(TwoClaudLines):
    def retime(self, words):
        for index in range(4):
            words[index] = replace(words[index], start=1.97 + .0075 * index, end=1.97 + .0075 * (index + 1))
        words[4] = replace(words[4], start=2)

    def test_a_shared_printed_start_asks_for_a_precise_time_and_saves_nothing(self):
        self.assertEqual(self.tool('transcript').splitlines()[:2],
                         ['1.9-2.0 Alpha uses Claud daily.', '1.9-3.8 Beta likes Claud too.'])
        before = self.revision(), (self.project / 'edits.json').read_bytes()
        text, error = self.fix(1.9)
        self.assertTrue(error, text)
        self.assertIn('give a more precise time', text)
        self.assertEqual((self.revision(), (self.project / 'edits.json').read_bytes()), before)
        self.assertEqual(self.lines(), ['Alpha uses Claud daily.', 'Beta likes Claud too.'])


if __name__ == '__main__':
    unittest.main()
