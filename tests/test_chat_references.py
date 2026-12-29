import io
import json
import threading
import time
import unittest
from dataclasses import asdict
from unittest.mock import patch

from graycut import chat, credentials, references
from graycut.broll_timeline import OverlayClip
from graycut.server import BUSY, INVALID_EDIT, INVALID_PARAMS, NO_PROJECT, NO_TIMELINE, Server
from test_chat import MAP_TEXT, ChatCase

GOOD = {'provider': 'claude', 'model': 'claude-haiku-5-5'}
HEAD = 'segment:1 | 1 | 1.mp4 | source 2.0-4.0 | sound on A1 Narration, sentence 1, hidden 0 s before, 0 s after'
FAST = '3.0-4.0 | V2 Screencasts | overlay:overlay | screen | screen.mp4 | source 0.0-2.0 | speed 2, sound on A3 Source audio, off'


class ReferenceCase(ChatCase):
    def revision(self):
        return self.server._session.history.revision

    def layout(self):
        return self.server._track_layout(self.server._last)

    def clip(self, identity):
        return next(clip for clip in self.layout()['clips'] if clip['id'] == identity)

    def captured(self, **target):
        return self.result('reference.capture', target=target, expected_revision=self.revision())

    def part(self, **target):
        got = self.captured(**target)
        return {'ref': got['reference'], 'label': got['label']}

    def edit(self, action, **values):
        return self.result('edits.apply', kind='timeline_edit', action=action, **values)

    def place(self, identity, source_in, source_out, start_frame, asset='screen'):
        length = round((source_out - source_in) * 30)
        self.result('edits.apply', kind='overlay_place',
                    clip=asdict(OverlayClip(identity, asset, source_in, source_out, start_frame, length, 1)))

    def fast(self):
        self.furnished()
        self.edit('move', clip_id='overlay:overlay', start_frame=90)
        self.edit('speed', clip_id='overlay:overlay', speed=2.0)

    def source_at(self, seconds, identity):
        clip, frame = self.clip(identity), round(seconds * 30)
        self.assertTrue(clip['start_frame'] <= frame < clip['start_frame'] + clip['duration_frames'])
        return clip['source_in_s'] + (frame - clip['start_frame']) / 30 * clip['speed']

    def answered(self, text, **params):
        return self.ask(reply=lambda prompt, call, options: {'text': text}, **params)['parts']


class RequestTests(ReferenceCase):
    def test_a_moved_whole_tenth_point_keeps_its_old_replay_text(self):
        self.furnished()
        self.edit('move', clip_id='overlay:overlay', start_frame=0)
        moment = self.part(kind='point', at=0.1, clip_id='overlay:overlay')
        self.ask(parts=[{'text': 'Check '}, moment])
        self.edit('move', clip_id='overlay:overlay', start_frame=6)
        self.ask('And now?')
        self.assertIn('User: Check [[0.3]]\n', self.prompts[-1])

    def test_a_point_keeps_its_fraction_in_the_prompt_and_chat_history(self):
        for seconds, text in ((130 / 30, '4.333'), (106 / 30, '3.533'), (119 / 30, '3.967'),
                              (3.34, '3.340'), (3.5, '3.5'), (3.1, '3.1'), (6, '6.0')):
            with self.subTest(seconds=seconds):
                moment = self.part(kind='point', at=seconds)
                self.ask(parts=[{'text': 'Split here '}, moment])
                self.assertIn(f'New message from the user:\nSplit here [[{text}]]\n', self.prompts[-1])
                self.ask('And now?')
                self.assertIn(f'User: Split here [[{text}]]\n', self.prompts[-1])

    def test_the_playhead_keeps_its_fraction_in_the_prompt(self):
        for seconds, text in ((130 / 30, '4.333'), (106 / 30, '3.533'), (119 / 30, '3.967'),
                              (3.34, '3.340'), (3.5, '3.5'), (3.1, '3.1'), (0, '0.0')):
            with self.subTest(seconds=seconds):
                self.ask('Split at the playhead.', playhead_s=seconds)
                self.assertIn(f'Playhead at {text} s.', self.prompts[-1])

    def test_a_point_label_keeps_the_same_fraction(self):
        for seconds, text in ((130 / 30, '0:04.333'), (106 / 30, '0:03.533'), (119 / 30, '0:03.967'),
                              (3.34, '0:03.340'), (3.5, '0:03.5'), (3.1, '0:03.1'), (6, '0:06')):
            with self.subTest(seconds=seconds):
                self.assertEqual(self.captured(kind='point', at=seconds)['label'], text)

    def test_a_reference_in_a_message_resolves_to_the_right_frame(self):
        self.fast()
        moment = self.part(kind='point', at=3.5, clip_id='overlay:overlay')
        self.assertEqual(moment, {'label': '0:03.5', 'ref': {
            'kind': 'point', 'timeline_start': 3.5, 'timeline_end': None,
            'anchors': [{'clip_id': 'overlay:overlay', 'media': 'video', 'asset_id': 'screen', 'start': 1.0, 'end': 1.0}]}})
        parts = [{'text': 'What is on screen at '}, moment, {'text': '?'}]
        sent = self.result('chat.send', parts=parts, playhead_s=3.5, selected_clip_ids=[], **GOOD)
        self.finish()
        self.assertEqual((sent['message']['parts'], self.stored()[-2]['parts']), (parts, parts))
        self.assertEqual(self.prompts[-1].split('New message from the user:\n')[1], '\n'.join([
            'What is on screen at [[3.5]]?', '', 'References in this message:', chat.COLUMNS,
            '[[3.5]] is source second 1.0 of clip overlay:overlay. Every clip playing at that moment:',
            '2.0-4.0 | V1 Talking head | ' + HEAD, FAST]))
        self.assertEqual(self.source_at(3.5, 'overlay:overlay'), 1.0)

        self.edit('move', clip_id='overlay:overlay', start_frame=150)
        found = self.result('reference.resolve', reference=moment['ref'])
        self.assertEqual(found, {'timeline_start': 5.5, 'timeline_end': 5.5, 'clips': [
            {'clip_id': 'overlay:overlay', 'track_id': 'v2', 'asset_id': 'screen', 'start': 1.0, 'end': 1.0}]})
        self.assertEqual((round(found['timeline_start'] * 30), self.source_at(found['timeline_start'], 'overlay:overlay')),
                         (165, 1.0))
        self.ask('And now?')
        self.assertIn('User: What is on screen at [[5.5]]?\n', self.prompts[-1])

        self.result('edits.undo')
        found = self.result('reference.resolve', reference=moment['ref'])
        self.assertEqual((found['timeline_start'], round(found['timeline_start'] * 30),
                          self.source_at(found['timeline_start'], 'overlay:overlay')), (3.5, 105, 1.0))
        self.ask('And after Undo?')
        self.assertIn('User: What is on screen at [[3.5]]?\n', self.prompts[-1])

        before = self.result('chat.list')
        self.server = self.opened()
        self.assertEqual(self.result('chat.list'), before)
        stored = before['messages'][0]['parts'][1]
        self.assertEqual((stored, self.result('reference.resolve', reference=stored['ref'])['timeline_start']),
                         (moment, 3.5))

    def test_a_saved_cut_stops_pointing_when_one_side_moves(self):
        self.add('silent.mp4')
        self.place('left', 0, 2, 0, 'silent')
        self.place('right', 2, 4, 60, 'silent')
        cut = self.part(kind='cut', clip_id='overlay:right', edge='in')
        self.ask(parts=[cut])
        self.edit('move', clip_id='overlay:right', start_frame=8060)
        self.ask('Where is that cut now?')
        replay = next(line for line in self.prompts[-1].splitlines() if line.startswith('User:'))
        self.assertEqual(replay, 'User: [This moment is no longer on the timeline. It was "cut at 0:02".]')
        self.assertEqual(self.result('reference.resolve', reference=cut['ref']), {'unresolved': 'gone'})
        self.result('edits.undo')
        found = self.result('reference.resolve', reference=cut['ref'])
        self.assertEqual((found['timeline_start'], found['timeline_end']), (2, 2))

    def test_capture_returns_the_reference_of_each_kind_of_target_with_its_label(self):
        self.fast()
        self.place('late', 0, 1, 130, 'silent')
        targets = [({'kind': 'point', 'at': 3.5}, '0:03.5'), ({'kind': 'point', 'at': 130 / 30}, '0:04.333'),
                   ({'kind': 'clip', 'clip_id': 'overlay:late'}, 'clip on V2 Screencasts at 0:04.3'),
                   ({'kind': 'point', 'at': 3.5, 'clip_id': 'overlay:overlay'}, '0:03.5'),
                   ({'kind': 'point', 'at': 6}, '0:06'),
                   ({'kind': 'clip', 'clip_id': 'overlay:overlay'}, 'clip on V2 Screencasts at 0:03'),
                   ({'kind': 'clip', 'clip_id': 'audio:segment:2'}, 'clip on A1 Narration at 0:04'),
                   ({'kind': 'cut', 'clip_id': 'segment:1', 'edge': 'in'}, 'cut at 0:02'),
                   ({'kind': 'cut', 'clip_id': 'segment:1', 'edge': 'out'}, 'cut at 0:04'),
                   ({'kind': 'range', 'clip_ids': ['segment:2', 'overlay:overlay']}, '2 clips from 0:03 to 0:06'),
                   ({'kind': 'range', 'clip_ids': ['segment:0']}, 'clip on V1 Talking head at 0:00')]
        for target, label in targets:
            with self.subTest(target=target):
                self.assertEqual(self.captured(**target),
                                 {'reference': references.capture(self.layout(), target, 30), 'label': label})
        self.assertEqual(self.part(kind='point', at=3.5)['ref']['anchors'][0]['clip_id'], 'segment:1')
        self.assertFalse(self.history.exists())

    def test_a_capture_that_cannot_be_made_says_why(self):
        self.fast()
        revision = self.revision()
        good = {'kind': 'point', 'at': 3.5}
        for expected in (revision - 1, revision + 1, None, str(revision), float(revision)):
            self.assertEqual(self.refused('reference.capture', target=good, expected_revision=expected),
                             (INVALID_EDIT, chat.STALE))
        self.assertEqual(self.refused('reference.capture', target={'kind': 'clip', 'clip_id': 'gone'},
                                      expected_revision=revision - 1), (INVALID_EDIT, chat.STALE))
        for target, sentence in (
                ({'kind': 'point', 'at': 6.01}, chat.OUTSIDE), ({'kind': 'point', 'at': -0.1}, chat.OUTSIDE),
                ({'kind': 'point', 'at': float('nan')}, chat.OUTSIDE), ({'kind': 'point', 'at': '3:42'}, chat.OUTSIDE),
                ({'kind': 'point', 'at': True}, chat.OUTSIDE), ({'kind': 'point'}, chat.OUTSIDE),
                ({'kind': 'point', 'at': 1.0, 'clip_id': 'overlay:overlay'}, 'The playhead is not on this clip'),
                ({'kind': 'clip', 'clip_id': 'gone'}, 'This clip is no longer on the timeline'),
                ({'kind': 'clip'}, 'This clip is no longer on the timeline'),
                ({'kind': 'cut', 'clip_id': 'segment:0', 'edge': 'in'},
                 'There is no cut here. Nothing touches this edge of the clip.'),
                ({'kind': 'range', 'clip_ids': []}, 'Select one or more clips first')):
            with self.subTest(target=target):
                self.assertEqual(self.refused('reference.capture', target=target, expected_revision=revision),
                                 (INVALID_EDIT, sentence))
        for target in (None, 'point', {}, {'kind': 'frame'}, {'kind': ['point']}, {'kind': 'cut', 'clip_id': 'segment:1'},
                       {'kind': 'cut', 'clip_id': 'segment:1', 'edge': 'left'}):
            with self.subTest(target=target):
                self.assertEqual(self.refused('reference.capture', target=target, expected_revision=revision),
                                 (INVALID_PARAMS, chat.NOT_A_TARGET))
        with patch.object(chat, 'MAX_ANCHORS', 2):
            self.assertEqual(self.refused('reference.capture', expected_revision=revision, target={
                'kind': 'range', 'clip_ids': ['segment:0', 'segment:1', 'segment:2']}),
                (INVALID_EDIT, 'A reference holds at most 500 clips'))
        self.assertEqual((self.revision(), self.history.exists()), (revision, False))
        reference = self.part(**good)['ref']
        self.server = self.opened(align=False)
        self.assertEqual(self.refused('reference.capture', target=good, expected_revision=revision)[0], NO_TIMELINE)
        self.assertEqual(self.refused('reference.resolve', reference=reference)[0], NO_TIMELINE)
        self.server = Server(io.StringIO())
        self.out = self.server._out
        self.assertEqual(self.refused('reference.capture', target=good, expected_revision=revision)[0], NO_PROJECT)
        self.assertEqual(self.refused('reference.resolve', reference=reference)[0], NO_PROJECT)

    def test_resolve_says_when_the_footage_is_gone_or_there_twice(self):
        self.fast()
        moment = self.part(kind='point', at=3.5, clip_id='overlay:overlay')['ref']
        self.edit('delete', clip_id='overlay:overlay')
        self.assertEqual(self.result('reference.resolve', reference=moment), {'unresolved': 'gone'})
        self.place('one', 0, 2, 0)
        self.assertEqual(self.result('reference.resolve', reference=moment)['timeline_start'], 1.0)
        self.place('two', 0.5, 1.5, 90)
        self.assertEqual(self.result('reference.resolve', reference=moment), {'unresolved': 'ambiguous'})
        anchor = moment['anchors'][0]
        for broken in (None, 'point', {}, {'kind': 'point'}, {**moment, 'extra': 1}, {**moment, 'kind': 'frame'},
                       {**moment, 'kind': ['point']}, {**moment, 'timeline_start': '3.5'},
                       {**moment, 'timeline_start': float('inf')}, {**moment, 'timeline_end': 'never'},
                       {**moment, 'timeline_start': 10 ** 400},
                       {**moment, 'anchors': []}, {**moment, 'anchors': [anchor] * 501}, {**moment, 'anchors': 'x'},
                       *({**moment, 'anchors': [value]} for value in (
                           'x', {**anchor, 'extra': 1}, {**anchor, 'media': 'text'}, {**anchor, 'clip_id': ''},
                           {**anchor, 'asset_id': 'x' * 501}, {**anchor, 'start': None}, {**anchor, 'end': float('nan')},
                           {**anchor, 'side': 'top'}, {key: value for key, value in anchor.items() if key != 'media'}))):
            with self.subTest(broken=broken):
                self.assertEqual(self.refused('reference.resolve', reference=broken), (INVALID_PARAMS, chat.NOT_A_REFERENCE))
                if broken is not None:
                    self.assertEqual(self.refused('chat.send', parts=[{'ref': broken, 'label': 'x'}], **GOOD),
                                     (INVALID_PARAMS, chat.NOT_PARTS))
        self.assertEqual(self.result('reference.resolve', reference={**moment, 'anchors': [{**anchor, 'side': 'left'}] * 500}),
                         {'unresolved': 'ambiguous'})
        self.assertFalse(self.history.exists())

    def test_a_message_takes_text_and_references(self):
        self.fast()
        moment, clip = self.part(kind='point', at=3.5), self.part(kind='clip', clip_id='overlay:overlay')
        self.assertEqual(self.ask(parts=[moment])['status'], 'done')
        self.assertEqual((self.stored()[-2]['parts'], self.prompts[-1].split('New message from the user:\n')[1][:9]),
                         ([moment], '[[3.5]]\n\n'))
        self.ask(parts=[{'text': ''}, clip, moment, {'text': ' and '}, {'text': 'more'}])
        self.assertEqual(self.stored()[-2]['parts'], [clip, moment, {'text': ' and '}, {'text': 'more'}])
        self.assertIn('\n[[clip overlay:overlay]][[3.5]] and more\n', self.prompts[-1])
        self.assertEqual(self.ask(parts=[moment] * 20)['status'], 'done')
        count = len(self.stored())
        for parts, sentence in (
                ([moment] * 21, 'A chat message holds at most 20 references'),
                ([{'text': ' '}], 'Write a message first'), ([], 'Write a message first'),
                ([{**moment, 'label': ''}], chat.NOT_PARTS), ([{**moment, 'label': 'x' * 201}], chat.NOT_PARTS),
                ([{**moment, 'label': 5}], chat.NOT_PARTS), ([{**moment, 'text': 'both'}], chat.NOT_PARTS),
                ([{'ref': moment['ref']}], chat.NOT_PARTS), ([moment] * 65, chat.NOT_PARTS)):
            with self.subTest(parts=str(parts)[:60]):
                self.assertEqual(self.refused('chat.send', parts=parts, **GOOD), (INVALID_PARAMS, sentence))
        self.assertEqual((len(self.stored()), self.server._chat), (count, None))
        key = 'chat-test-key-123456789'
        credentials.set_api_key('elevenlabs', key)
        self.addCleanup(credentials.clear_all)
        self.ask(parts=[{'text': key[:10]}, {'text': key[10:]}, moment, {'text': 'kept'}])
        self.assertEqual(self.stored()[-2]['parts'], [{'text': credentials.REDACTED}, moment, {'text': 'kept'}])

    def test_the_ai_is_told_where_each_reference_points_now(self):
        self.fast()
        moment = self.part(kind='point', at=3.5, clip_id='overlay:overlay')
        bare, end = self.part(kind='point', at=3.5), self.part(kind='point', at=6)
        clip = self.part(kind='clip', clip_id='overlay:overlay')
        both = self.part(kind='range', clip_ids=['segment:2', 'overlay:overlay'])
        cut = self.part(kind='cut', clip_id='segment:1', edge='in')
        self.ask(parts=[{'text': 'Compare '}, moment, {'text': ' with '}, bare, clip, both, cut, end, {'text': '.'}])
        last = '4.0-6.0 | V1 Talking head | segment:2 | 1 | 1.mp4 | source 4.0-6.0 | sound on A1 Narration, sentence 2, hidden 0 s before, 14 s after'
        self.assertEqual(self.prompts[-1].split('New message from the user:\n')[1], '\n'.join([
            'Compare [[3.5]] with [[3.5]][[clip overlay:overlay]]'
            '[[3.0-6.0]][[2.0]][[6.0]].',
            '', 'References in this message:', chat.COLUMNS,
            '[[3.5]] is source second 1.0 of clip overlay:overlay. Every clip playing at that moment:',
            '2.0-4.0 | V1 Talking head | ' + HEAD, FAST,
            '[[3.5]] is source second 3.5 of clip segment:1. Every clip playing at that moment:',
            '2.0-4.0 | V1 Talking head | ' + HEAD, FAST,
            '[[clip overlay:overlay]] is:', FAST,
            '[[3.0-6.0]] is:', FAST, last,
            '[[2.0]] is:',
            '0.0-2.0 | V1 Talking head | segment:0 | 1 | 1.mp4 | source 0.0-2.0 | sound on A1 Narration, sentence 0, hidden 0 s before, 0 s after',
            '2.0-4.0 | V1 Talking head | ' + HEAD,
            '[[6.0]] is source second 6.0 of clip segment:2. Every clip playing at that moment:', last]))

        self.edit('delete', clip_id='overlay:overlay')
        self.ask(parts=[moment, {'text': ' or '}, clip, {'text': ' or '}, bare])
        self.assertEqual(self.prompts[-1].split('\n')[1], (
            'User: Compare [This moment is no longer on the timeline. It was "0:03.5".] with [[3.5]]'
            '[This moment is no longer on the timeline. It was "clip on V2 Screencasts at 0:03".]'
            '[[4.0-6.0]][[2.0]][[6.0]].'))
        self.assertEqual(self.prompts[-1].split('New message from the user:\n')[1], '\n'.join([
            '[This moment is no longer on the timeline. It was "0:03.5".] or '
            '[This moment is no longer on the timeline. It was "clip on V2 Screencasts at 0:03".] or '
            '[[3.5]]', '', 'References in this message:', chat.COLUMNS,
            '[[3.5]] is source second 3.5 of clip segment:1. Every clip playing at that moment:',
            '2.0-4.0 | V1 Talking head | ' + HEAD]))
        self.place('one', 0, 2, 0)
        self.place('two', 0.5, 1.5, 90)
        self.ask(parts=[{**moment, 'label': 'a\nlabel'}])
        self.assertEqual(self.prompts[-1].split('\n')[-1],
                         '[This footage is on the timeline more than once. It was "a label".]')
        self.assertEqual(self.prompts[-1].split('\n')[3], (
            'User: [This footage is on the timeline more than once. It was "0:03.5".] or '
            '[This footage is on the timeline more than once. It was "clip on V2 Screencasts at 0:03".] or '
            '[[3.5]]'))

    def test_a_reference_to_many_clips_names_the_first_eight(self):
        self.furnished()
        for index in range(10):
            self.place(f'small{index}', 0, 0.2, 100 + index * 6, 'silent')
        many = self.part(kind='range', clip_ids=[f'overlay:small{index}' for index in range(10)])
        self.assertEqual(many['label'], '10 clips from 0:03.3 to 0:05.3')
        self.ask(parts=[many])
        lines = self.prompts[-1].split('References in this message:\n')[1].split('\n')
        self.assertEqual((lines[1], len(lines), lines[-1]), ('[[3.3-5.4]] is:', 11, 'and 2 more clips'))
        self.assertEqual([line.split(' | ')[2] for line in lines[2:-1]], [f'overlay:small{index}' for index in range(8)])

    def test_a_reference_to_linked_audio_names_its_current_clip(self):
        audio = self.part(kind='clip', clip_id='audio:segment:1')
        self.ask(parts=[audio])
        self.assertEqual(self.prompts[-1].split('References in this message:\n')[1], '\n'.join([
            chat.COLUMNS, '[[clip audio:segment:1]] is:',
            '2.0-4.0 | A1 Narration | audio:segment:1 | 1 | 1.mp4 | source 2.0-4.0']))
        both = self.part(kind='range', clip_ids=['segment:1', 'audio:segment:1'])
        self.ask(parts=[both])
        self.assertEqual(self.prompts[-1].split('References in this message:\n')[1], '\n'.join([
            chat.COLUMNS, '[[2.0-4.0]] is:', '2.0-4.0 | V1 Talking head | ' + HEAD]))

    def test_an_unreadable_stored_reference_replays_as_its_label(self):
        part = self.part(kind='point', at=1)
        part['ref']['timeline_start'] = 10 ** 400
        self.history.write_text(json.dumps({'schema_version': 1, 'messages': [
            {'id': 'old', 'at': '2026-11-14', 'role': 'user', 'parts': [part]}]}))
        self.ask('What now?')
        self.assertIn('User: 0:01\n', self.prompts[-1])
        self.assertEqual(self.stored()[0]['parts'], [part])


class MarkerTests(ReferenceCase):
    def refs(self, parts):
        return [(part['label'], part['ref']['kind'], part['ref']['timeline_start'], part['ref']['anchors'][0]['clip_id'],
                 part['ref']['anchors'][0]['start']) for part in parts if 'ref' in part]

    def test_proposed_timeline_ranges_keep_both_ends_on_approval(self):
        self.answered('Remove [[1-4]] and keep [[1.016666-1.016667]].')
        self.edit('move_clips', clip_ids=['segment:1', 'audio:segment:1', 'segment:2', 'audio:segment:2'], delta_frames=30)
        self.ask('Yes, do that.')
        replay = next(line for line in self.prompts[-1].splitlines() if line.startswith('Assistant: Remove'))
        self.assertEqual(replay, 'Assistant: Remove [[1.0-5.0]] and keep [[1.016666-1.016667]].')

    def test_ranges_can_use_rounded_clip_ends_from_the_timeline_tool(self):
        self.add('silent.mp4')
        self.edit('trim', clip_id='segment:2', source_in_s=4, source_out_s=179 / 30)
        self.place('tail', 0, 59 / 30, 120, 'silent')
        row = next(line for line in self.tool('timeline', start=4, end=6).splitlines() if ' | overlay:tail | ' in line)
        timeline, _, _, asset, _, source = row.split(' | ')
        self.assertEqual((timeline, source), ('4.0-6.0', 'source 0.0-2.0'))
        parts = self.answered(f'Use [[{timeline}]] or [[source {asset} {source[7:]}]]. '
                              'Skip [[4-6.1]] and [[source silent 0-2.1]].')
        refs = [part['ref'] for part in parts if 'ref' in part]
        self.assertEqual([(ref['kind'], ref['timeline_start'], ref['timeline_end']) for ref in refs],
                         [('span', 4, 179 / 30)] * 2)
        self.ask('Yes, do that.')
        self.assertIn('Assistant: Use [[4.0-5.966666666666667]] or [[4.0-5.966666666666667]].', self.prompts[-1])

    def test_a_replayed_range_at_fractional_frame_edges_stays_clickable(self):
        self.edit('trim', clip_id='segment:2', source_in_s=4, source_out_s=178 / 30)
        self.edit('move_clips', clip_ids=['segment:2', 'audio:segment:2'], delta_frames=2650)
        self.answered('Use [[source 1 4-6]].')
        self.ask('Where is it now?')
        replay = next(line for line in self.prompts[-1].splitlines() if line.startswith('Assistant: Use'))
        marker = '[[92.33333333333333-94.26666666666667]]'
        self.assertEqual(replay, f'Assistant: Use {marker}.')
        parts = self.answered(f'Remove {marker} or [[1:32.333333-1:34.266667]].')
        refs = [part['ref'] for part in parts if 'ref' in part]
        self.assertEqual([(ref['kind'], ref['timeline_start'], ref['timeline_end']) for ref in refs],
                         [('span', 2770 / 30, 2828 / 30)] * 2)

    def test_a_source_range_keeps_both_frames_after_retiming(self):
        self.fast()
        self.edit('move', clip_id='overlay:overlay', start_frame=60)
        self.answered('Use [[source screen 0.233333-0.233334]].')
        self.ask('What range?')
        marker = '[[2.1166665-2.116667]]'
        self.assertIn(f'Assistant: Use {marker}.', self.prompts[-1])
        parts = self.answered(f'Keep {marker}.')
        ref = parts[1]['ref']
        self.assertEqual((ref['timeline_start'], ref['timeline_end']), (2.1166665, 2.116667))

    def test_proposed_source_range_follows_both_ends_of_the_clip(self):
        self.fast()
        self.answered('From source [[source screen 0.5-1.5]].')
        self.edit('move', clip_id='overlay:overlay', start_frame=150)
        self.ask('Yes, do that.')
        self.assertIn('Assistant: From source [[5.25-5.75]].', self.prompts[-1])
        self.assertIn('A replayed time marker gives its current timeline position, even when nearby words '
                      'mention source seconds.', self.options[-1]['instructions'])
        self.assertIn('A clip can move or disappear between messages without making an earlier answer wrong.',
                      self.options[-1]['instructions'])

    def test_a_proposed_range_with_a_removed_end_does_not_replay_as_a_point(self):
        self.fast()
        parts = self.answered('Use [[source screen 0.5-1.5]].')
        self.edit('trim', clip_id='overlay:overlay', source_in_s=0, source_out_s=1)
        self.assertEqual(self.result('reference.resolve', reference=parts[1]['ref']), {'unresolved': 'gone'})
        self.ask('Yes, do that.')
        replay = next(line for line in self.prompts[-1].splitlines() if line.startswith('Assistant: Use'))
        self.assertIn('no longer', replay)
        self.assertNotIn('[[', replay)

    def test_markers_in_an_answer_become_references(self):
        self.fast()
        (self.root / 'my screen.mp4').write_bytes(b'media')
        self.server.m_media_add({'paths': [str(self.root / 'my screen.mp4')]})
        self.place('spaced', 1, 3, 0, 'my screen')
        self.place('twice-a', 0, 1, 60, 'silent')
        self.place('twice-b', 0.5, 1.5, 150, 'silent')
        text = ('At [[3.5]], at [[0:03.5]], from [[2.5 - 3.5]], see [[clip overlay:overlay]], '
                '[[source screen 0.5-1.5]], [[source my screen 2-2.5]], [[source screen 1.25]], '
                '[[source my screen 0.5-1.5]]. Not these: '
                '[[9:00]], [[clip nope]], [[source silent 0.6-0.9]], [[source screen 3-4]], [[source nope 1-2]], '
                '[[source my screen 9]], [[what]].')
        parts = self.answered(text)
        self.assertEqual(''.join(part.get('text', part.get('label')) for part in parts), (
            'At 0:03.5, at 0:03.5, from 0:02.5–0:03.5, see clip on V2 Screencasts at 0:03, '
            'screen.mp4 0:00.5–0:01.5, my screen.mp4 0:02–0:02.5, screen.mp4 0:01.25, '
            'my screen.mp4 0:00.5–0:01.5. Not these: '
            '9:00, clip nope, silent.mp4 0:00.6–0:00.9, screen.mp4 0:03–0:04, nope 0:01–0:02, '
            'my screen.mp4 0:09, [[what]].'))
        self.assertEqual(self.refs(parts), [
            ('0:03.5', 'point', 3.5, 'segment:1', 3.5), ('0:03.5', 'point', 3.5, 'segment:1', 3.5),
            ('0:02.5–0:03.5', 'span', 2.5, 'segment:1', 2.5),
            ('clip on V2 Screencasts at 0:03', 'clip', 3.0, 'overlay:overlay', 0),
            ('screen.mp4 0:00.5–0:01.5', 'span', 3.25, 'overlay:overlay', 0.5),
            ('my screen.mp4 0:02–0:02.5', 'span', 1.0, 'overlay:spaced', 2.0),
            ('screen.mp4 0:01.25', 'point', 3.625, 'overlay:overlay', 1.25)])
        layout = self.layout()
        refs = [part['ref'] for part in parts if 'ref' in part]
        self.assertEqual(refs[3], references.capture(layout, {'kind': 'clip', 'clip_id': 'overlay:overlay'}, 30))
        self.assertEqual([(refs[i]['timeline_end'], refs[i]['anchors'][1]['start']) for i in (2, 4, 5)],
                         [(3.5, 3.5), (3.75, 1.5), (1.5, 2.5)])
        answer = self.stored()[-1]
        self.assertEqual((answer['parts'], self.result('chat.list')['messages'][-1], self.events()[-1]['message']),
                         (parts, answer, answer))
        deltas = ''.join(event['text'] for event in self.events(self.events()[-1]['turn_id']) if event['type'] == 'delta')
        self.assertEqual(deltas, ''.join(part.get('text', part.get('label')) for part in parts))
        self.ask('And then?')
        self.assertIn('Assistant: At [[3.5]], at [[3.5]], from [[2.5-3.5]], '
                      'see [[clip overlay:overlay]], [[3.25-3.75]], [[1.0-1.5]], '
                      '[[3.625]], my screen.mp4 0:00.5–0:01.5. Not these: 9:00,', self.prompts[-1])

    def test_a_time_just_before_a_cut_points_at_the_footage_after_it(self):
        parts = self.answered('[[1.95]] [[1.9]] [[1.95-3]] [[5.95]] [[2]] [[0]]')
        self.assertEqual(self.refs(parts), [
            ('0:01.95', 'point', 2.0, 'segment:1', 2.0), ('0:01.9', 'point', 1.9, 'segment:0', 1.9),
            ('0:01.95–0:03', 'span', 1.95, 'segment:0', 1.95), ('0:05.95', 'point', 5.95, 'segment:2', 5.95),
            ('0:02', 'point', 2.0, 'segment:1', 2.0), ('0:00', 'point', 0.0, 'segment:0', 0.0)])
        self.edit('move_clips', clip_ids=['segment:1', 'audio:segment:1', 'segment:2', 'audio:segment:2'], delta_frames=30)
        self.assertEqual(self.refs(self.answered('[[1.95]]')), [('0:01.95', 'point', 1.95, 'segment:0', 1.95)])

    def test_a_source_range_finds_its_end_in_another_piece(self):
        self.fast()
        self.place('tail', 1.5, 2.5, 150)
        parts = self.answered('[[source screen 0.5-2.5]] [[source screen 2.75-3.5]]')
        self.assertEqual(self.refs(parts), [('screen.mp4 0:00.5–0:02.5', 'span', 3.25, 'overlay:overlay', 0.5)])
        self.assertEqual((parts[0]['ref']['timeline_end'], parts[0]['ref']['anchors'][1]['clip_id']), (6, 'overlay:tail'))
        self.assertEqual(parts[-1], {'text': ' screen.mp4 0:02.75–0:03.5'})

    def test_a_source_marker_excludes_clip_out_points(self):
        self.fast()
        self.place('next', 2, 3, 150)
        parts = self.answered('[[source screen 2-3]] [[source screen 3-4]]')
        self.assertEqual(self.refs(parts), [('screen.mp4 0:02–0:03', 'span', 5.0, 'overlay:next', 2.0)])
        self.assertEqual(parts[0]['ref']['timeline_end'], 6)
        self.assertEqual(parts[-1], {'text': ' screen.mp4 0:03–0:04'})

    def test_a_clip_marker_keeps_spaces_in_its_id(self):
        self.furnished()
        self.place('same-1', 0, 1, 0)
        self.place('same - 1', 2, 3, 150)
        parts = self.answered('[[clip overlay:same - 1]] [[clip overlay:same-1]] [[clip overlay:same  -  1]]')
        self.assertEqual(self.refs(parts), [
            ('clip on V2 Screencasts at 0:05', 'clip', 5.0, 'overlay:same - 1', 2),
            ('clip on V2 Screencasts at 0:00', 'clip', 0.0, 'overlay:same-1', 0)])
        self.assertEqual(self.result('reference.resolve', reference=parts[0]['ref'])['timeline_start'], 5.0)
        self.assertEqual(parts[-1], {'text': ' clip overlay:same  -  1'})

    def test_only_the_first_twenty_markers_and_whole_ones_become_references(self):
        parts = self.answered(' '.join(['[[1]]'] * 22))
        self.assertEqual((len(self.refs(parts)), parts[-1]), (20, {'text': ' 0:01 0:01'}))
        parts = self.answered('y' * 11_996 + '[[1.5]]')
        self.assertEqual(parts, [{'text': 'y' * 11_996 + '0:01'}])
        parts = self.answered('y' * 11_994 + '[[1.5]] and more')
        self.assertEqual(parts, [{'text': 'y' * 11_994}, {'label': '0:01.5', 'ref': references.capture(
            self.layout(), {'kind': 'point', 'at': 1.5}, 30)}])

    def test_a_time_read_before_an_edit_stays_plain_words(self):
        self.fast()

        def model(prompt, call, options):
            self.edit('move', clip_id='overlay:overlay', start_frame=150)
            return {'text': 'At [[3.5]] see [[clip overlay:overlay]] and [[source screen 0.5-1.5]].'}

        parts = self.ask(reply=model)['parts']
        self.assertEqual(parts[0], {'text': 'At 0:03.5 see '})
        self.assertEqual(self.refs(parts), [('clip on V2 Screencasts at 0:03', 'clip', 5.0, 'overlay:overlay', 0),
                                            ('screen.mp4 0:00.5–0:01.5', 'span', 5.25, 'overlay:overlay', 0.5)])
        self.result('edits.undo')
        self.assertEqual(self.refs(self.answered('At [[3.5]].')), [('0:03.5', 'point', 3.5, 'segment:1', 3.5)])

    def test_nothing_is_captured_or_resolved_while_a_job_rebuilds_the_timeline(self):
        self.fast()
        moment = self.part(kind='point', at=3.5)
        text = 'See [[clip overlay:overlay]] at [[3.5]].'
        words = 'See clip on V2 Screencasts at 0:03 at 0:03.5.'
        for method, name in (('broll.run', 'Plan Coverage'), ('media.prepare', None)):
            started, release = threading.Event(), threading.Event()

            def job(params):
                started.set()
                release.wait(10)
                return {'ok': True}

            self.server._methods[method] = (job, True)
            sent, gate = self.waiting(text=text)
            self.server._dispatch({'id': 500, 'method': method})
            self.assertTrue(started.wait(10))
            if name is None:
                self.assertEqual(self.captured(kind='point', at=3.5)['label'], '0:03.5')
                self.assertEqual(self.result('reference.resolve', reference=moment['ref'])['timeline_start'], 3.5)
            else:
                busy = (BUSY, f'The chat waits until {name} is done')
                self.assertEqual(self.refused('reference.capture', target={'kind': 'point', 'at': 3.5},
                                              expected_revision=self.revision()), busy)
                self.assertEqual(self.refused('reference.resolve', reference=moment['ref']), busy)
            gate.set()
            self.result('chat.cancel')
            self.finish()
            answer = self.stored()[-1]
            self.assertEqual((answer['status'], ''.join(part.get('text', part.get('label')) for part in answer['parts'])),
                             ('cancelled', words))
            self.assertEqual(len(self.refs(answer['parts'])), 2 if name is None else 0)
            release.set()
            self.server._worker.join(10)
        self.assertEqual(len(self.refs(self.answered(text))), 2)

    def test_an_answer_that_ends_in_another_project_keeps_its_markers_as_words(self):
        text = 'See [[clip segment:1]] at [[3.5]].'
        words = [{'text': 'See clip on V1 Talking head at 0:02 at 0:03.5.'}]
        for recover in (False, True):
            sent, gate = self.waiting(text=text)
            if recover:
                with patch('traceback.print_exc'):
                    self.request('history.recover', project=str(self.project), revision=10_000)
            else:
                self.server._dispatch({'id': 900, 'method': 'project.open', 'params': {
                    'project': str(self.root / 'other'), 'inputs': [str(self.take)], 'script': str(self.script)}})
                self.server._align()
            gate.set()
            self.finish()
            self.assertEqual((self.stored()[-1]['status'], self.stored()[-1]['parts']), ('cancelled', words))
            self.server = self.opened()
        sent, gate = self.waiting(text=text)
        gate.set()
        self.result('chat.cancel')
        self.finish()
        self.assertEqual(len(self.refs(self.stored()[-1]['parts'])), 2)

    def test_an_answer_whose_markers_cannot_be_read_is_still_stored(self):
        with patch('graycut.chat.references.capture', side_effect=RuntimeError('broken')), patch('traceback.print_exc'):
            answer = self.ask(reply=lambda prompt, call, options: {'text': 'At [[3.5]].'})
        self.assertEqual((answer['status'], answer['parts'], self.stored()[-1], self.server._chat),
                         ('done', [{'text': 'At 0:03.5.'}], answer, None))


class FootageMapNoteTests(ReferenceCase):
    def test_the_footage_map_says_where_a_stretch_is_on_the_timeline(self):
        screen, silent = self.furnished()
        self.write_map(screen, 2)
        head = '## screen (4.0 s)'
        self.assertEqual(self.tool('footage_map', asset_id='screen').split('\n'), [
            head, f'0.0-2.0 {MAP_TEXT} 0 | on the timeline at 1.0 (V2 Screencasts)', f'2.0-4.0 {MAP_TEXT} 1'])
        self.place('later', 1.5, 2.5, 150)
        self.place('last', 3, 4, 120)
        self.edit('add_track', track_kind='video')
        track = [item['id'] for item in self.layout()['tracks'] if item['kind'] == 'video'][-1]
        self.edit('move_clips', clip_ids=['overlay:overlay'], delta_frames=0, track_targets={'overlay:overlay': track})
        self.assertEqual(self.tool('footage_map', asset_id='screen').split('\n'), [
            head, f'0.0-2.0 {MAP_TEXT} 0 | on the timeline at 1.0 (V4 Video 4) +1 more',
            f'2.0-4.0 {MAP_TEXT} 1 | on the timeline at 4.0 (V2 Screencasts) +1 more'])
        self.assertEqual(self.tool('footage_map', asset_id='screen', start=2).split('\n')[1:],
                         [f'0.0-2.0 {MAP_TEXT} 0 | on the timeline at 1.0 (V4 Video 4) +1 more',
                          f'2.0-4.0 {MAP_TEXT} 1 | on the timeline at 4.0 (V2 Screencasts) +1 more'])
        self.assertEqual(self.tool('footage_map', asset_id='silent').split('\n')[1:],
                         [f'0.0-2.0 {MAP_TEXT} 0', f'2.0-4.0 {MAP_TEXT} 1'])
        with patch.object(chat, 'RESULT_CHARS', 400):
            first = self.tool('footage_map', asset_id='screen')
            more = {'offset': 2, 'list': first.rsplit(' ', 1)[1].rstrip('.')}
            self.assertEqual(first.split('\n')[-1][:17], 'Lines 0 to 1 of 3')
            self.assertEqual(self.tool('footage_map', asset_id='screen', **more)[:8], '2.0-4.0 ')
            self.edit('move', clip_id='overlay:last', start_frame=0)
            self.assertEqual(self.tool('footage_map', asset_id='screen', **more), chat.LIST_CHANGED)


if __name__ == '__main__':
    unittest.main()
