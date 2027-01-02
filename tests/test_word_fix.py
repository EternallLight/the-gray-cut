import unittest
from dataclasses import replace

from test_captions_server import cue_words
from test_sequence_server import Fixture

from graycut.edits import save_history
from graycut.sequences import MAIN
from graycut.server import RpcError
from graycut.words import _word


class WordFixCase(Fixture):
    script_text = 'First sentence runs long enough to wrap. Second sentence.\n# Demo\nThird sentence.'

    def setUp(self):
        super().setUp()
        self.script.write_text(self.script_text)
        self.ready()
        self.server.m_sequences_update({'id': MAIN, 'captions': {'on': True, 'style': 'clean'}})

    def build(self, *args, **kwargs):
        st, base, by_id, a, b = super().build(*args, **kwargs)
        aid, words = st.assets[0].id, []
        for clip in base:
            span = by_id[clip.span_id]
            tokens = st.tokens[span.lo:span.hi]
            step = 2 / len(tokens)
            words += [_word(token, span, aid, clip.source_in_s + i * step, clip.source_in_s + (i + 1) * step)
                      for i, token in enumerate(tokens)]
        st.corrected = {aid: words}
        return st, base, by_id, a, b

    def lines(self):
        return [cue['text'] for cue in self.server.m_transcript_get({})['cues']]

    def saved(self):
        correction = self.server._session.history.ops[-1]['correction']
        return correction['original'], correction['text']

    def split(self, frame):
        segment = self.server._last.segments[frame // 60]
        return self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'split_clips', 'at_frame': frame,
                                          'clip_ids': [f'segment:{segment.seg_id}']})

    def trim(self, milliseconds):
        return self.server.m_edits_apply({'kind': 'adjust', 'seg_id': '0', 'edge': 'out', 'delta_ms': -milliseconds})

    def undo(self):
        self.server._move_history(-1, None)

    def shown(self):
        srt, transcript = self.root / 'words.srt', self.root / 'lines.srt'
        self.server.m_export({'out_srt': str(srt), 'out_transcript_srt': str(transcript)})
        text = lambda path: ' '.join(line for block in path.read_text().strip().split('\n\n')
                                     for line in block.splitlines()[2:])
        readings = {' '.join(self.lines()), ' '.join(cue_words(self.timeline())), text(srt), text(transcript)}
        self.assertEqual(len(readings), 1, readings)
        return readings.pop()


class WordFixTests(WordFixCase):
    def test_a_fix_survives_a_split_and_a_trim_of_the_same_line(self):
        rest = ' Second sentence. Third sentence.'
        self.correct(0, 'Fixed sentence runs long enough to wrap.')
        fixed = self.shown()
        self.assertEqual(fixed, 'Fixed sentence runs long enough to wrap.' + rest)
        self.split(20)
        self.assertEqual(self.lines()[:2], ['Fixed sentence', 'runs long enough to wrap.'])
        self.assertEqual(self.shown(), fixed)
        self.undo()
        self.trim(1000)
        self.assertEqual(self.shown(), 'Fixed sentence runs' + rest)
        self.undo()
        self.assertEqual(self.shown(), fixed)
        self.undo()
        self.assertEqual(self.shown(), 'First sentence runs long enough to wrap.' + rest)

    def test_four_fixes_in_one_line_survive_a_split_and_a_reopen(self):
        for text in ('Fixed sentence runs long enough to wrap.', 'Fixed sentence runs long and far enough to wrap.',
                     'Fixed sentence runs long and far enough to.', 'Fixed line runs long and far enough to.'):
            self.correct(0, text)
            self.assertEqual(self.lines()[0], text)
        self.split(20)
        self.assertEqual(self.lines()[:2], ['Fixed line', 'runs long and far enough to.'])
        shown = self.shown()
        self.fresh()
        self.assertEqual(self.shown(), shown)

    def test_only_the_changed_words_are_saved(self):
        for text, saved in (('First sentence runs quite long enough to wrap.', ('runs', 'runs quite')),
                            ('The First sentence runs long enough to wrap.', ('First', 'The First')),
                            ('sentence runs long enough to wrap.', ('First sentence', 'sentence')),
                            ('First sentence runs long enough to.', ('to wrap.', 'to.')),
                            ('First sentence runs long long enough to wrap.', ('long', 'long long')),
                            ('Another line.', ('First sentence runs long enough to wrap.', 'Another line.'))):
            with self.subTest(text=text):
                self.correct(0, text)
                self.assertEqual(self.lines()[0], text)
                self.assertEqual(self.saved(), saved)
                self.undo()

    def test_a_fix_covers_every_earlier_fix_it_touches(self):
        self.correct(0, 'First sentence runs very far to wrap.')
        self.assertEqual(self.saved(), ('long enough', 'very far'))
        self.correct(0, 'First sentence runs very close to wrap.')
        self.assertEqual(self.saved(), ('long enough', 'very close'))
        self.correct(0, 'First sentence walks slowly close to wrap.')
        self.assertEqual(self.saved(), ('runs long enough', 'walks slowly close'))
        self.assertEqual(self.lines()[0], 'First sentence walks slowly close to wrap.')
        self.assertEqual(len(self.server._last.corrections), 1)

    def test_a_cut_through_the_fixed_words_brings_the_heard_words_back(self):
        self.correct(0, 'Mended line runs long enough to wrap.')
        self.split(9)
        self.assertEqual(self.lines()[:2], ['First', 'sentence runs long enough to wrap.'])
        self.correct(1, 'sentence runs long enough to fit.')
        self.assertEqual(self.lines()[:2], ['First', 'sentence runs long enough to fit.'])

    def test_a_saved_whole_line_fix_still_reads_the_same(self):
        cue = self.server.m_transcript_get({})['cues'][0]
        text = 'Fixed sentence runs long enough to wrap.'
        correction = {key: cue[key] for key in ('asset_id', 'word_lo', 'word_hi', 'scripted', 'source_start', 'source_end')}
        correction.update(text=text, original=cue['text'], reason='Manual cue correction',
                          script_sha=self.server._last.ctx.script_sha)
        history = self.server._session.history
        save_history(self.project, history.append({'kind': 'correct', 'correction': correction,
                                                   'source_generation': None}), history.revision)
        self.fresh()
        self.assertEqual(self.lines()[0], text)
        self.correct(0, 'Mended sentence runs long enough to wrap.')
        self.assertEqual(self.lines()[0], 'Mended sentence runs long enough to wrap.')
        self.undo()
        self.split(20)
        self.assertEqual(self.lines()[:2], ['First sentence', 'runs long enough to wrap.'])

    def test_empty_text_is_refused(self):
        before = self.server._session.history
        for text in (None, '', ' \n'):
            with self.subTest(text=text), self.assertRaisesRegex(RpcError, '1–12000 characters'):
                self.correct(0, text)
        self.assertIs(self.server._session.history, before)


class RepeatedReadTests(WordFixCase):
    script_text = 'One two three four five.'

    def build(self, *args, **kwargs):
        st, base, by_id, a, b = super().build(*args, **kwargs)
        words = st.corrected[st.assets[0].id]
        words += [replace(word, start=word.start + 2, end=word.end + 2) for word in words]
        return st, [base[0], replace(base[0], source_in_s=2, source_out_s=4, seg_id='1')], by_id, a, b

    def test_a_fix_changes_only_its_own_read(self):
        self.correct(1, 'One two tree four five.')
        self.assertEqual(self.lines(), ['One two three four five.', 'One two tree four five.'])

    def test_overlapping_fixes_of_two_reads_are_both_accepted(self):
        self.correct(0, 'One too tree four five.')
        self.correct(1, 'One two free four five.')
        self.assertEqual(self.lines(), ['One too tree four five.', 'One two free four five.'])
        self.assertEqual(self.saved(), ('two three', 'two free'))


class RestartedReadTests(WordFixCase):
    script_text = 'One two three.'

    def build(self, *args, **kwargs):
        st, base, by_id, a, b = super().build(*args, **kwargs)
        words = st.corrected[st.assets[0].id]
        words += [replace(word, start=word.start + 2, end=word.end + 2) for word in words]
        return st, [replace(base[0], source_out_s=4)], by_id, a, b

    def test_a_fix_at_the_end_of_one_read_leaves_the_next_read_alone(self):
        self.correct(0, 'One two tree. One two three.')
        self.assertEqual(self.lines(), ['One two tree. One two three.'])
        self.assertEqual(self.saved(), ('three.', 'tree.'))


class EstimatedWordTests(WordFixCase):
    def build(self, *args, **kwargs):
        st, base, by_id, a, b = super().build(*args, **kwargs)
        words = st.corrected[st.assets[0].id]
        middle = lambda word: (word.start + word.end) / 2
        words[2] = replace(words[2], anchor_midpoints=(middle(words[1]), middle(words[3])))
        return st, base, by_id, a, b

    def test_a_cut_beside_a_fix_keeps_all_of_its_words(self):
        self.correct(0, 'First sentence ran far enough to wrap.')
        self.split(17)
        self.assertEqual(self.lines()[:2], ['First sentence', 'ran far enough to wrap.'])


class ScriptSignTests(WordFixCase):
    script_text = 'We hit 50% of "big" users — today. It ran — slowly.'

    def script_line(self, index):
        return self.server.m_script_get({})['spans'][index]['text']

    def test_typed_signs_are_not_doubled_in_the_edited_script(self):
        self.assertEqual(self.lines(), ['We hit 50 of big" users today.', 'It ran slowly.'])
        for text, script in (('We hit 50% of big" users today.', 'We hit 50% of "big" users — today.'),
                             ('We hit 50 of "big" users today.', 'We hit 50% of "big" users — today.'),
                             ('We hit 50 of big" users — today.', 'We hit 50% of "big" users — today.'),
                             ('We hit 50 of big" people today.', 'We hit 50% of "big" people — today.')):
            with self.subTest(text=text):
                self.correct(0, text)
                line, edited = self.lines()[0], self.script_line(0)
                self.undo()
                self.assertEqual((line, edited), (text, script))

    def test_a_hidden_sign_or_hyphen_leaves_with_its_word(self):
        for script, line, text, edited in (
                ('We hit 50% of users.', 'We hit 50 of users.', 'We hit half of users.', None),
                ('We hit 50% of users.', 'We hit 50 of users.', 'We hit 50 percent of users.', None),
                ('We use C++ daily.', 'We use C daily.', 'We use Rust daily.', None),
                ('Use A & B now.', 'Use A B now.', 'Use A and B now.', None),
                ('We saw (maybe) two cats.', 'We saw maybe) two cats.', 'We saw three cats.', None),
                ('We meet at 5:30 today.', 'We meet at 5: 30 today.', 'We meet at 5 30 today.', None),
                ('Play the 16:9 cut.', 'Play the 16: 9 cut.', 'Play the 16 by 9 cut.', None),
                ('We work 9–5 daily.', 'We work 9 5 daily.', 'We work 9 to 5 daily.', None),
                ('It is a one-time fix.', 'It is a one time fix.', 'It is a one big fix.', None),
                ('We run grill-me-codex now.', 'We run grill me codex now.', 'We run grill me codec now.', None),
                ('The sign-in page opens.', 'The sign in page opens.', 'The sign in panel opens.',
                 'The sign-in panel opens.')):
            with self.subTest(text=text):
                self.script.write_text(script)
                self.ready()
                self.assertEqual(self.lines(), [line])
                result = self.correct(0, text)
                shown = ' '.join(cue_words(result['timeline']))
                read = self.lines(), self.script_line(0), shown
                self.undo()
                self.assertEqual(read, ([text], edited or text, edited or text))

    def test_a_fix_beside_a_dash_keeps_the_dash_and_survives_a_cut_there(self):
        for script, edited in (('It ran — slowly.', 'It walked — slowly.'), ('It ran—slowly.', 'It walked—slowly.')):
            with self.subTest(script=script):
                self.script.write_text(script)
                self.fresh()
                self.correct(0, 'It walked slowly.')
                self.assertEqual(self.script_line(0), edited)
                self.split(40)
                self.assertEqual(self.lines(), ['It walked', 'slowly.'])
                self.undo()
                self.undo()


if __name__ == '__main__':
    unittest.main()
