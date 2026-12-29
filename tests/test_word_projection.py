import hashlib
import io
import json
import tempfile
import unittest
from dataclasses import replace
from copy import copy
from pathlib import Path
from unittest.mock import patch

from graycut.broll_sections import associate_source_words
from graycut.edits import EditHistory, load_history, save_history
from graycut.models import Asset, EditSegment, SpokenToken
from graycut.server import RpcError, Server
from graycut.source import save_generation
from graycut.transcript import corrected_stream, cues, write_edited_transcript
from graycut.words import CorrectedWord, WordStreamError, output_words


def clip(start=0, end=10, identity='clip'):
    return EditSegment('take', 0, start, end, 0, 0, 1, seg_id=identity)


def word(index, start, end, text, **kwargs):
    return CorrectedWord(index, 'take', 0, start, end, text, -1, -1, **kwargs)


class WordProjectionTests(unittest.TestCase):
    def test_midpoints_overlaps_equal_times_and_sparse_indices_preserve_output(self):
        stream = {'take': [word(50, 0, 10, 'long'), word(3, .1, .3, 'early'),
                           word(90, .1, .3, 'equal'), word(8, .3, .5, 'next')]}
        records = output_words([clip(end=.5), clip(4, 6, 'later')], stream, 30)
        self.assertEqual([(w['text'], w['script_idx'], w['start_ms'], w['end_ms']) for w in records],
                         [('early', 3, 100, 101), ('equal', 90, 101, 300),
                          ('next', 8, 300, 500), ('long', 50, 500, 2500)])
        rows = cues([clip(end=.5), clip(4, 6, 'later')], stream, records=records)
        self.assertEqual(rows, [
            {'id': 'clip:0:3:91', 'seg_id': 'clip', 'asset_id': 'take', 'span_id': 0,
             'word_lo': 3, 'word_hi': 91, 'start_ms': 100, 'end_ms': 500,
             'source_start': .1, 'source_end': .5, 'text': 'early equal next', 'scripted': True},
            {'id': 'later:0:50:51', 'seg_id': 'later', 'asset_id': 'take', 'span_id': 0,
             'word_lo': 50, 'word_hi': 51, 'start_ms': 500, 'end_ms': 2500,
             'source_start': 0, 'source_end': 10, 'text': 'long', 'scripted': True}])

    def test_correction_falls_back_when_its_midpoint_is_outside_the_clip(self):
        originals = (word(3, 0, .4, 'first'), word(19, 4, 4.4, 'last'))
        corrected = replace(originals[0], end=4.4, text='corrected phrase', original_words=originals)
        estimated = word(21, 1, 2, 'estimate', anchor_midpoints=(.2, 4.2))
        stream = {'take': [corrected, estimated]}
        segments = [clip(end=.5), clip(4, 4.5, 'right')]
        records = output_words(segments, stream, 30)
        self.assertEqual([(w['text'], w['start_ms'], w['end_ms']) for w in records],
                         [('first', 0, 400), ('last', 500, 900)])
        self.assertEqual([row['text'] for row in cues(segments, stream, records=records)], ['first', 'last'])
        self.assertEqual([w['text'] for w in output_words([clip()], stream, 30)],
                         ['corrected phrase', 'estimate'])
        self.assertEqual(output_words([clip(1, 2)], {'take': [estimated]}, 30), [])

    def test_invalid_words_are_not_hidden_by_interval_lookup(self):
        for start, end in ((float('nan'), 100), (100, float('inf'))):
            with self.assertRaisesRegex(WordStreamError, 'non-finite timing'):
                output_words([clip(end=1)], {'take': [word(9, start, end, 'invalid')]}, 30)
        reversed_word = word(9, .8, .2, 'reversed')
        with self.assertRaisesRegex(WordStreamError, 'reversed timing'):
            output_words([clip(end=1)], {'take': [reversed_word]}, 30)
        self.assertEqual(output_words([clip(2, 3)], {'take': [reversed_word]}, 30), [])
        invalid = word(1, float('nan'), 5, 'invalid original')
        corrected = word(0, 0, 5, 'corrected', original_words=(invalid,))
        with self.assertRaisesRegex(WordStreamError, 'non-finite timing'):
            output_words([clip(end=1)], {'take': [corrected]}, 30)

    def test_saved_transcript_reuses_supplied_cues_and_standalone_helpers_work(self):
        segments, stream = [clip()], {'take': [word(9, 1, 1.4, 'Hello.')]}
        records = output_words(segments, stream, 30)
        with patch('graycut.transcript.output_words', side_effect=AssertionError('Repeated projection')):
            rows = cues(segments, stream, records=records)
        with tempfile.TemporaryDirectory() as project:
            write_edited_transcript(project, 4, segments, stream)
            before = (Path(project) / 'transcript.edited.md').read_bytes()
            with patch('graycut.transcript.cues', side_effect=AssertionError('Repeated cues')):
                write_edited_transcript(project, 4, segments, stream, rows=rows)
            self.assertEqual((Path(project) / 'transcript.edited.md').read_bytes(), before)


class RevisionProjectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.media = self.root / 'take.mp4'
        self.media.write_bytes(b'synthetic source metadata')
        asset = Asset('take', str(self.media), self.media.name, 10, '30/1', '30/1', 30,
                      64, 64, 48000, 1, hashlib.sha256(self.media.read_bytes()).hexdigest())
        spoken = {'take': [SpokenToken(i, 'take', start, start + .4, text, 1)
                           for i, (start, text) in enumerate([(1, 'First'), (2, 'sentence.'),
                                                             (4, 'Last'), (5, 'sentence.')])]}
        generation = save_generation(self.root, [asset], spoken, {'take': [(0, 10)]}, 'local', None, [])
        save_history(self.root, EditHistory(source_generation=generation, revision=1), 0)
        self.script = self.root / 'script.md'
        self.script.write_text('# Hook\nFirst sentence.\n# End\nLast sentence.')
        self.server = Server(io.StringIO())
        self.open()

    def open(self):
        self.server.m_project_open({'project': str(self.root), 'inputs': [str(self.media)],
                                    'script': str(self.script)})
        self.server._align()

    def assert_current(self, result):
        last = self.server._last
        self.assertEqual(result['words'], output_words(last.segments, last.st.corrected, 30))
        self.assertEqual(result['cues'], cues(last.segments, last.st.corrected))
        self.assertEqual(result['cues'], self.server.m_transcript_get({})['cues'])
        self.assertEqual(result['sections'], self.server.m_broll_sections({})['sections'])
        saved = (self.root / 'transcript.edited.md').read_text()
        self.assertIn(f'revision {result["revision"]}.', saved)
        for row in result['cues']:
            self.assertIn(f"**{row['start_ms'] / 1000:.2f}s** {row['text']}", saved)

    def test_takes_keep_the_same_transcript_bytes(self):
        expected = (b'{"cues":[{"id":"source:0:take:0:0:2","seg_id":"source:0","asset_id":"take",'
                    b'"span_id":null,"word_lo":0,"word_hi":2,"start_ms":1000,"end_ms":2400,'
                    b'"source_start":1,"source_end":2.4,"text":"First sentence.","scripted":false},'
                    b'{"id":"source:0:take:2:2:4","seg_id":"source:0","asset_id":"take",'
                    b'"span_id":null,"word_lo":2,"word_hi":4,"start_ms":4000,"end_ms":5400,'
                    b'"source_start":4,"source_end":5.4,"text":"Last sentence.","scripted":false}]}')
        for original in (False, True):
            actual = json.dumps(self.server.m_transcript_get({'original': original}), separators=(',', ':')).encode()
            self.assertEqual(actual, expected.replace(b'source:0', b'original:take') if original else expected)

    def test_apply_correction_undo_redo_realign_and_project_replacement(self):
        original = self.server.m_transcript_get({'original': True})
        before = self.server._edit_result()
        cue = before['cues'][0]
        with patch('graycut.server.output_words', wraps=output_words) as project, \
                patch('graycut.server.cues', wraps=cues) as generate_cues:
            corrected = self.server.m_transcript_correct({'id': cue['id'], 'revision': before['revision'],
                                                         'text': 'Changed sentence.'})
            self.assertEqual(project.call_count, 1)
            self.assertEqual(generate_cues.call_count, 1)
        self.assertEqual(corrected['cues'][0]['text'], 'Changed sentence.')
        self.assert_current(corrected)
        self.assertEqual(self.server.m_transcript_get({'original': True}), original)
        self.assertEqual(corrected['sections'][0]['slots'], [])
        undone = self.server._move_history(-1)
        self.assert_current(undone)
        self.assertEqual(undone['words'], before['words'])
        self.assertEqual(undone['cues'], before['cues'])
        redone = self.server._move_history(1)
        self.assert_current(redone)
        self.assertEqual(redone['words'], corrected['words'])
        self.assertEqual(redone['sections'], corrected['sections'])
        self.server._align()
        self.assert_current(self.server._edit_result())
        self.assertEqual(self.server.m_words_get({})['words'], corrected['words'])
        self.open()
        self.assertEqual(self.server._edit_result()['cues'], corrected['cues'])
        other = self.root / 'other'
        other.mkdir()
        self.server.m_project_open({'project': str(other), 'inputs': [str(self.media)]})
        with self.assertRaises(RpcError):
            self.server.m_words_get({})
        self.server.m_project_open({'project': str(self.root), 'inputs': [str(self.media)]})
        self.server._align()
        self.assertEqual(self.server.m_words_get({})['words'], corrected['words'])

    def test_rejected_edit_and_history_write_failure_preserve_revision(self):
        before = json.dumps(self.server._edit_result(), sort_keys=True)
        saved = (self.root / 'transcript.edited.md').read_bytes()
        revision = self.server._session.history.revision
        with self.assertRaises(RpcError):
            self.server.m_edits_apply({'kind': 'delete', 'seg_id': 'missing'})
        with patch('graycut.server.save_history', side_effect=OSError('Disk unavailable')):
            with self.assertRaisesRegex(OSError, 'Disk unavailable'):
                self.server.m_edits_apply({'kind': 'delete', 'seg_id': self.server._last.segments[0].seg_id})
        self.assertEqual(json.dumps(self.server._edit_result(), sort_keys=True), before)
        self.assertEqual((self.root / 'transcript.edited.md').read_bytes(), saved)
        self.assertEqual(load_history(self.root).revision, revision)

    def test_derived_write_failure_exposes_the_accepted_revision(self):
        sid = self.server._last.segments[0].seg_id
        with patch('graycut.server.write_edited_transcript', side_effect=OSError('Disk unavailable')):
            with self.assertRaisesRegex(OSError, 'Disk unavailable'):
                self.server.m_edits_apply({'kind': 'delete', 'seg_id': sid})
        self.assertEqual(self.server._session.history.revision, 2)
        self.assertEqual(load_history(self.root).revision, 2)
        self.assertEqual(self.server.m_timeline_get({})['segments'], [])
        self.assertEqual(self.server.m_words_get({})['words'], [])
        self.assertEqual(self.server.m_transcript_get({})['cues'], [])
        self.assertTrue(all(not section['slots'] for section in self.server.m_broll_sections({})['sections']))
        restored = self.server._move_history(-1)
        self.assert_current(restored)
        self.assertEqual(len(restored['words']), 4)

    def test_failed_projection_preserves_the_previous_revision(self):
        project = self.root / 'crowded'
        asset = self.server._last.st.assets[0]
        spoken = {'take': [SpokenToken(i, 'take', 0, .001, str(i), 1) for i in range(34)]}
        generation = save_generation(project, [asset], spoken, {'take': [(0, 10)]}, 'local', None, [])
        save_history(project, EditHistory(source_generation=generation, revision=1), 0)
        self.server.m_project_open({'project': str(project), 'inputs': [str(self.media)]})
        self.server._align()
        self.assertEqual(len(self.server.m_words_get({})['words']), 34)
        sid = self.server._last.segments[0].seg_id
        before = self.server._edit_result()
        saved = (project / 'edits.json').read_bytes()
        with self.assertRaisesRegex(RpcError, 'too short for its spoken words'):
            self.server.m_edits_apply({'kind': 'adjust', 'seg_id': sid, 'edge': 'out', 'delta_ms': -9967})
        self.assertEqual(load_history(project).revision, 1)
        self.assertEqual((project / 'edits.json').read_bytes(), saved)
        self.assertEqual(self.server._edit_result(), before)
        history = self.server._session.history
        invalid = history.append({'kind': 'adjust', 'seg_id': sid, 'edge': 'out', 'delta_ms': -9967})
        save_history(project, invalid, history.revision)
        repaired = invalid.append({'kind': 'adjust', 'seg_id': sid, 'edge': 'out', 'delta_ms': 9967})
        save_history(project, repaired, invalid.revision)
        self.server._session.history = repaired
        self.server._reapply()
        before = self.server._edit_result()
        saved = (project / 'edits.json').read_bytes()
        self.assertEqual(len(before['words']), 34)
        with self.assertRaisesRegex(RpcError, 'too short for its spoken words'):
            self.server._move_history(-1)
        self.assertIs(self.server._session.history, repaired)
        self.assertEqual((project / 'edits.json').read_bytes(), saved)
        self.assertEqual(self.server._edit_result(), before)

    def test_section_words_use_the_captured_alignment(self):
        expected = self.server._broll_words()
        self.server._match_cache = None
        previous = self.server._last
        replacement = copy(previous)
        replacement.segments = []
        replacement.transcript = type(previous.transcript)(words=[], cues=[], origins={},
                                                           segments=replacement.segments,
                                                           streams=previous.transcript.streams)

        def swap_alignment(sections, streams):
            self.server._last = replacement
            return associate_source_words(sections, streams)

        with patch('graycut.server.associate_source_words', side_effect=swap_alignment):
            actual = self.server._broll_words()
        self.assertEqual(actual, expected)
        self.assertIs(self.server._last, replacement)

    def test_section_words_use_one_projection_during_in_place_replay(self):
        expected = self.server._broll_words()
        self.server._match_cache = None
        last = self.server._last

        def replay_during_association(sections, streams):
            previous = self.server._session.history
            history = previous.append({'kind': 'delete', 'seg_id': last.segments[0].seg_id})
            save_history(self.root, history, previous.revision)
            self.server._session.history = history
            self.server._reapply()
            return associate_source_words(sections, streams)

        with patch('graycut.server.associate_source_words', side_effect=replay_during_association):
            actual = self.server._broll_words()
        self.assertEqual(actual, expected)
        self.assertIs(self.server._last, last)
        self.assertEqual(self.server.m_words_get({})['words'], [])

    def test_read_during_trial_projection_uses_the_live_revision(self):
        observed = []
        before = self.server._edit_result()

        def read_during_rebuild(ctx, corrections):
            observed.append((self.server.m_timeline_get({})['segments'], self.server.m_words_get({})['words']))
            return corrected_stream(ctx, corrections)

        sid = self.server._last.segments[0].seg_id
        with patch('graycut.server.corrected_stream', side_effect=read_during_rebuild):
            result = self.server.m_edits_apply({'kind': 'delete', 'seg_id': sid})
        self.assertEqual(observed, [(before['timeline']['segments'], before['words'])])
        self.assertEqual(result['words'], [])
        self.assert_current(result)

    def test_delayed_older_projection_cannot_replace_the_live_revision(self):
        last = self.server._last
        last.transcript = None
        replayed = False

        def replay_during_projection(*args, **kwargs):
            nonlocal replayed
            records = output_words(*args, **kwargs)
            if not replayed:
                replayed = True
                self.server.m_edits_apply({'kind': 'delete', 'seg_id': last.segments[0].seg_id})
            return records

        with patch('graycut.server.output_words', side_effect=replay_during_projection):
            captured = self.server._transcript(last)
        self.assertEqual(len(captured.words), 4)
        self.assertEqual(self.server.m_words_get({})['words'], [])
        self.assertEqual(self.server.m_transcript_get({})['cues'], [])
        self.assert_current(self.server._edit_result())

    def test_delayed_projection_cannot_hide_a_changed_correction_stream(self):
        last = self.server._last
        last.transcript = None
        streams = corrected_stream(last.ctx, [{'asset_id': 'take', 'word_lo': 0, 'word_hi': 2,
                                               'text': 'Changed sentence.'}])

        def change_stream_during_projection(*args, **kwargs):
            records = output_words(*args, **kwargs)
            last.st.corrected = streams
            return records

        with patch('graycut.server.output_words', side_effect=change_stream_during_projection):
            captured = self.server._transcript(last)
        self.assertEqual(len(captured.words), 4)
        self.assertEqual([w['text'] for w in self.server.m_words_get({})['words']],
                         ['Changed sentence.', 'Last', 'sentence.'])


if __name__ == '__main__':
    unittest.main()
