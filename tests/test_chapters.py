import re
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import test_broll_server as fixtures
from graycut.export_srt import chapter_lines
from graycut.server import RpcError
from graycut.words import CorrectedWord

SCRIPT = '# Hook\nAlpha one. Alpha two.\n# Demo\nBravo one.\n# Wrap\nCharlie one.'


def clock(ms):
    seconds = (ms + 500) // 1000
    return f'{seconds // 60}:{seconds % 60:02d}'


class ChapterTests(unittest.TestCase):
    asset = fixtures.BrollServerTests.asset
    open = fixtures.BrollServerTests.open

    def setUp(self):
        fixtures.BrollServerTests.setUp(self)
        self.script.write_text(SCRIPT)

    def build(self, *args, **kwargs):
        st, base, spans, stats, forces = fixtures.BrollServerTests.build(self, *args, **kwargs)
        words = []
        for i, span in enumerate(st.spans):
            offset = 0
            for j, token in enumerate(span.text.split()):
                start = i * 2 + .7 + j * .5
                words.append(CorrectedWord(len(words), '1', span.span_id, start, start + .4,
                                           token, offset, offset + len(token)))
                offset += len(token) + 1
        st.corrected = {'1': words}
        return st, base, spans, stats, forces

    def ready(self):
        self.open()
        self.server._align()

    def export(self):
        out = self.root / 'out'
        out.mkdir(exist_ok=True)
        result = self.server.m_export({'out_srt': str(out / 'words.srt'), 'out_chapters': str(out / 'chapters.txt')})
        self.assertEqual(result['chapters'], str(out / 'chapters.txt'))
        starts = {}
        for h, m, s, ms, text in re.findall(r'(\d+):(\d+):(\d+),(\d+) --> .*\n(.+)', (out / 'words.srt').read_text()):
            starts.setdefault(text, int(h) * 3600000 + int(m) * 60000 + int(s) * 1000 + int(ms))
        text = (out / 'chapters.txt').read_text(encoding='utf-8')
        self.assertTrue(text.endswith('\n'))
        return text.splitlines(), starts

    def test_each_chapter_is_its_sections_first_word_in_words_srt_not_the_clip_edge(self):
        self.ready()
        lines, starts = self.export()
        self.assertEqual(starts['Bravo'], 4700)
        self.assertEqual(lines, ['0:00 Hook', f"{clock(starts['Bravo'])} Demo", f"{clock(starts['Charlie'])} Wrap"])
        self.assertEqual(lines, ['0:00 Hook', '0:05 Demo', '0:07 Wrap'])
        ranges = [s['spoken_ranges'][0]['start_frame'] for s in self.server.m_broll_sections({})['sections']]
        self.assertEqual(ranges, [0, 120, 180])

    def test_the_first_chapter_is_zero_even_when_its_first_word_comes_later(self):
        self.ready()
        lines, starts = self.export()
        self.assertEqual(clock(starts['Alpha']), '0:01')
        self.assertEqual(lines[0], '0:00 Hook')

    def test_narration_moved_later_by_hand_moves_its_chapter_and_the_order(self):
        self.ready()
        for op in (dict(action='unlink', clip_id='audio:segment:2'),
                   dict(action='move', clip_id='audio:segment:2', track_id='a1', start_frame=300)):
            self.server.m_edits_apply({'op': dict(kind='timeline_edit', **op)})
        lines, starts = self.export()
        self.assertEqual(starts['Bravo'], 10700)
        self.assertEqual(lines, ['0:00 Hook', f"{clock(starts['Charlie'])} Wrap", f"{clock(starts['Bravo'])} Demo"])
        self.assertEqual(lines, ['0:00 Hook', '0:07 Wrap', '0:11 Demo'])

    def test_a_section_with_no_kept_words_is_left_out(self):
        self.ready()
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': '2'})
        lines, starts = self.export()
        self.assertNotIn('Bravo', starts)
        self.assertEqual(lines, ['0:00 Hook', f"{clock(starts['Charlie'])} Wrap"])
        self.assertEqual(lines, ['0:00 Hook', '0:05 Wrap'])

    def test_a_replaced_script_names_the_chapters(self):
        self.ready()
        path = self.root / 'replacement.md'
        path.write_text('# New hook\nAlpha one. Alpha two.\n# Finish\nCharlie one.')
        self.server._methods['script.replace'][0]({'path': str(path)})
        self.assertEqual(self.export()[0], ['0:00 New hook', '0:07 Finish'])

    def test_no_chapters_is_refused_and_keeps_an_existing_file(self):
        self.script.write_text('Alpha one. Bravo one.')
        self.ready()
        target = self.root / 'chapters.txt'
        target.write_text('0:00 Mine\n')
        with self.assertRaisesRegex(RpcError, 'No chapter times'):
            self.server.m_export({'out_chapters': str(target)})
        self.assertEqual(target.read_text(), '0:00 Mine\n')

    def markers(self, chapters=True):
        path, times = self.root / 'cut.xml', self.root / 'chapters.txt'
        with patch('graycut.export_tracks._verify_sources'):
            self.server.m_export({'out_xml': str(path), 'track_export': True, **({'out_chapters': str(times)} if chapters else {})})
        root = ET.parse(path).getroot()
        markers = root.find('sequence').findall('marker')
        self.assertEqual(list(root.iter('marker')), markers)
        self.assertEqual({m.findtext('out') for m in markers} - {'-1'}, set())
        found = [(int(m.findtext('in')), m.findtext('name'), m.findtext('comment')) for m in markers]
        if chapters:
            listed = {title: int(minutes) * 60 + int(seconds) for minutes, seconds, title
                      in re.findall(r'(\d+):(\d+) (.+)', times.read_text(encoding='utf-8'))}
            starts = {name: frame / 30 for frame, name, comment in found if not comment}
            self.assertEqual(starts.keys(), listed.keys())
            for title, start in starts.items():
                self.assertLessEqual(abs(start - listed[title]), 1, title)
        return found

    def mark(self, span_id, mark):
        self.server.m_edits_apply({'kind': 'mark', 'span_id': span_id, 'mark': mark})

    def test_sections_and_marked_sentences_become_premiere_markers(self):
        self.ready()
        self.mark(2, 'needs-review')
        self.assertEqual(self.markers(), [(0, 'Hook', ''), (120, 'Demo', ''), (120, 'needs-review', 'Bravo one.'), (180, 'Wrap', '')])

    def test_only_the_creators_own_marks_are_exported(self):
        self.ready()
        for segment in self.server._last.segments:
            segment.markers.append('low-confidence')
        self.assertEqual([name for _, name, _ in self.markers()], ['Hook', 'Demo', 'Wrap'])
        self.server._last.segments[1].markers.append('keep-exactly')
        self.assertEqual(self.markers()[1], (60, 'keep-exactly', 'Alpha two.'))

    def test_markers_follow_footage_inserted_before_them(self):
        self.ready()
        self.mark(2, 'needs-review')
        footage = self.root / 'footage.mp4'
        footage.write_bytes(b'footage')
        with patch('graycut.ingest.external_asset', side_effect=lambda path, timebase=30: replace(self.asset(path), duration_s=5)):
            self.server.m_edits_apply({'kind': 'insert', 'after_seg_id': '1', 'path': str(footage)})
            self.assertEqual([marker[:2] for marker in self.markers()], [(0, 'Hook'), (270, 'Demo'), (270, 'needs-review'), (330, 'Wrap')])

    def test_markers_follow_narration_moved_by_hand(self):
        self.ready()
        self.mark(2, 'needs-review')
        for op in (dict(action='unlink', clip_id='audio:segment:2'),
                   dict(action='move', clip_id='audio:segment:2', track_id='a1', start_frame=300)):
            self.server.m_edits_apply({'op': dict(kind='timeline_edit', **op)})
        self.assertEqual([marker[:2] for marker in self.markers()], [(0, 'Hook'), (180, 'Wrap'), (300, 'Demo'), (300, 'needs-review')])

    def test_a_section_split_by_another_one_gets_one_marker(self):
        self.ready()
        self.server.m_edits_apply({'op': dict(kind='timeline_edit', action='move_clips', clip_ids=['segment:1'], delta_frames=180)})
        self.assertEqual([marker[:2] for marker in self.markers()], [(0, 'Hook'), (120, 'Demo'), (180, 'Wrap')])

    def test_a_section_with_a_long_silent_opening_is_marked_at_its_first_word(self):
        self.ready()
        st = self.server._last.st
        st.corrected = {'1': [replace(word, start=word.start + .8, end=word.end + .8) if word.span_id == 2 else word
                              for word in st.corrected['1']]}
        self.assertEqual(self.markers()[1][:2], (165, 'Demo'))

    def test_a_cut_without_sections_or_marks_has_no_markers(self):
        self.script.write_text('Alpha one. Bravo one.')
        self.ready()
        self.assertEqual(self.markers(chapters=False), [])

    def test_titles_and_sentences_with_xml_characters_survive(self):
        long = 'Say "a < b & c > d" ' + 'and more ' * 12 + 'now.'
        self.script.write_text(f'# Hook\nAlpha one.\n# Q&A "live" <now>\n{long}')
        self.ready()
        self.mark(1, 'keep-exactly')
        self.assertEqual(self.markers(), [(0, 'Hook', ''), (60, 'Q&A "live" <now>', ''), (60, 'keep-exactly', long[:80])])

    def test_hidden_control_characters_do_not_break_the_xml(self):
        self.script.write_text('# Ho\x1fok\nAlpha\x02 one.\n# Wrap\nCharlie one.')
        self.ready()
        self.mark(0, 'keep-exactly')
        self.assertEqual(self.markers(chapters=False), [(0, 'Ho ok', ''), (0, 'keep-exactly', 'Alpha  one.'), (60, 'Wrap', '')])

    def test_other_sequences_have_no_section_markers(self):
        self.ready()
        self.mark(2, 'needs-review')
        self.server.m_sequences_open({'id': self.server.m_sequences_duplicate({'id': 'main'})['sequence']['id']})
        self.assertEqual(self.markers(chapters=False), [(120, 'needs-review', 'Bravo one.')])

    def test_times_round_to_the_nearest_second_and_show_hours_past_one_hour(self):
        sections = [SimpleNamespace(title=title, span_ids=[index]) for index, title in enumerate(['A', 'B', 'C', 'D'])]
        words = [{'span_id': 0, 'start_ms': 900}, {'span_id': 1, 'start_ms': 4499}, {'span_id': 1, 'start_ms': 9000},
                 {'span_id': 2, 'start_ms': 4500}, {'span_id': 3, 'start_ms': 3605200}, {'span_id': None, 'start_ms': 0}]
        self.assertEqual(chapter_lines(sections, words), ['0:00 A', '0:04 B', '0:05 C', '1:00:05 D'])
        self.assertEqual(chapter_lines(sections, []), [])


if __name__ == '__main__':
    unittest.main()
