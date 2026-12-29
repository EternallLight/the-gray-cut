from dataclasses import replace
import unittest

from graycut.broll_sections import (associate_source_words, hook_anchor, parse_sections, script_words, section_runs,
                                    section_slots)
from graycut.models import EditSegment
from graycut.script_norm import normalize_script
from graycut.words import CorrectedWord, output_words


def clip(span_id, start, end, seg_id, kind="speech"):
    return EditSegment("take", span_id, start, end, 0, 0, 1.0,
                       seg_id=seg_id, kind=kind)


class BrollSectionsTests(unittest.TestCase):
    def test_raw_repeated_takes_keep_exact_unique_ownership_and_unmatched_gaps(self):
        md = '# Hook\nOpen settings.\n# Demo\nSave changes.'
        sections = parse_sections(md, normalize_script(md)[0])
        text = ['noise', 'Open', 'settings.', 'noise', 'Open', 'settings.', 'Save', 'changes.', 'noise']
        words = [CorrectedWord(i, 'take', None, i * .5, (i + 1) * .5, value, -1, -1)
                 for i, value in enumerate(text)]
        associated = associate_source_words(sections, {'take': words})
        self.assertEqual([w.span_id for w in associated['take']], [None, 0, 0, None, 0, 0, 1, 1, None])
        clips = [clip(None, 1, 4.5, 'retained', 'source')]
        slots = section_slots(sections, clips, 30, output_words(clips, associated, 30))
        self.assertEqual([(s.section_id, s.start_frame, s.end_frame, s.text) for s in slots],
                         [('section:0', 0, 15, 'settings.'),
                          ('section:0', 30, 60, 'Open settings.'),
                          ('section:1', 60, 90, 'Save changes.')])
        self.assertTrue(all(w.span_id is None for w in words))

    def test_source_clips_in_a_row_cover_their_pauses(self):
        md = '# Hook\nOpen settings.\n# Demo\nSave changes.'
        sections = parse_sections(md, normalize_script(md)[0])
        words = [CorrectedWord(i, 'take', None, start, start + .5, value, -1, -1)
                 for i, (start, value) in enumerate([(.5, 'Open'), (1, 'settings.'), (2.5, 'Save'), (3, 'changes.')])]
        associated = associate_source_words(sections, {'take': words})
        clips = [clip(None, 0, 2, 'first', 'source'), clip(None, 2, 4, 'second', 'source')]
        slots = section_slots(sections, clips, 30, output_words(clips, associated, 30))
        self.assertEqual([(s.section_id, s.start_frame, s.end_frame) for s in slots],
                         [('section:0', 0, 60), ('section:1', 60, 120)])

    def test_every_occurrence_of_a_repeated_first_word_is_tried(self):
        md = '# Hook\nOpen the settings.\n# Demo\nOpen the door.'
        sections = parse_sections(md, normalize_script(md)[0])
        text = ['Open', 'Open', 'the', 'settings.', 'Open', 'the', 'door.', 'Open', 'the']
        words = [CorrectedWord(i, 'take', None, i * .5, (i + 1) * .5, value, -1, -1)
                 for i, value in enumerate(text)]
        mapped = associate_source_words(sections, {'take': words})
        self.assertEqual([w.span_id for w in mapped['take']], [None, 0, 0, 0, 1, 1, 1, None, None])

    def test_raw_duplicate_script_sentence_is_ambiguous(self):
        md = '# Hook\nRepeat this.\n# Demo\nRepeat this.'
        sections = parse_sections(md, normalize_script(md)[0])
        words = [CorrectedWord(0, 'take', None, 0, .5, 'Repeat', -1, -1),
                 CorrectedWord(1, 'take', None, .5, 1, 'this.', -1, -1)]
        mapped = associate_source_words(sections, {'take': words})
        self.assertEqual([w.span_id for w in mapped['take']], [None, None])
        clips = [clip(None, 0, 1, 'raw', 'source')]
        self.assertEqual(section_slots(sections, clips, 30, output_words(clips, mapped, 30)), [])

    def test_heading_flush_keeps_earlier_owner(self):
        md = "# Title\n# Hook\nHello.\n# Setup\nInstall it."
        spans, _ = normalize_script(md)
        sections = parse_sections(md, spans)
        self.assertEqual([(s.title, s.span_ids) for s in sections],
                         [("Hook", [0]), ("Setup", [1])])
        self.assertEqual([s.heading_index for s in sections], [1, 2])

    def test_empty_and_nonspoken_sections(self):
        md = ("# Title\n# Empty\n[VISUAL: demo]\n(Outro Music)\n"
              "- bullet\n> quote\n| table |\n# Spoken\n(Yes, I tried it.)")
        spans, _ = normalize_script(md)
        self.assertEqual([(s.title, s.span_ids) for s in parse_sections(md, spans)],
                         [("Spoken", [0])])
        self.assertEqual(parse_sections("# Title\n## Empty", []), [])

    def test_headingless_checklist(self):
        md = "Hello without headings."
        headingless_spans, _ = normalize_script(md)
        self.assertEqual(parse_sections(md, headingless_spans), [])
        self.assertIsNone(hook_anchor([], [clip(0, 0, 1, "speech")]))

    def test_edited_slots_and_hook_anchor(self):
        md = "# Hook\nHello.\n# Setup\nInstall it."
        spans, _ = normalize_script(md)
        sections = parse_sections(md, spans)
        edited_v1 = [clip(0, 0, 1, "first-hook-clip"),
                     clip(0, 2, 3, "last-hook-clip"),
                     clip(None, 0, 1, "intro", "external"),
                     clip(1, 0, 2, "setup-a"),
                     clip(1, 0, 1, "external", "external"),
                     clip(1, 3, 5, "setup-b")]
        self.assertEqual(hook_anchor(sections, edited_v1), "last-hook-clip")
        slots = section_slots(sections, edited_v1, 30)
        setup_slots = [s for s in slots if s.section_id == sections[1].id]
        self.assertEqual([(s.start_frame, s.end_frame) for s in setup_slots],
                         [(90, 150), (180, 240)])
        self.assertEqual([s.text for s in setup_slots], ["Install it.", "Install it."])
        self.assertEqual(section_runs(slots, edited_v1, 30), [range(0, 2), range(3, 4), range(5, 6)])

    def test_repeated_headings_and_sentence_text_have_distinct_owners(self):
        md = "# Root\n## Same\nRepeat.\n## Same\nRepeat."
        spans, _ = normalize_script(md)
        sections = parse_sections(md, spans)
        self.assertEqual([s.span_ids for s in sections], [[0], [1]])
        self.assertNotEqual(sections[0].id, sections[1].id)
        edited = [clip(1, 0, 1, "second"), clip(0, 0, 1, "first")]
        self.assertEqual([s.section_id for s in section_slots(sections, edited, 30)],
                         [sections[1].id, sections[0].id])
        self.assertEqual([s.id for s in parse_sections(md, spans)],
                         [s.id for s in sections])

    def test_comments_code_and_reference_sections_do_not_claim_spans(self):
        md = ("# Hook\nHello <!-- hidden --> there.\n"
              "<!--\n# False\nHidden.\n-->\n```python\n# Code\nFake.\n```\n"
              "# Sources\nResearch.\n## References\nMore research.\n"
              "# Setup\n\\- Spoken dash.\n!!!\nDone.")
        spans, _ = normalize_script(md)
        sections = parse_sections(md, spans)
        self.assertEqual([(s.title, s.span_ids) for s in sections],
                         [("Hook", [0]), ("Setup", [1, 2])])
        self.assertEqual([s.heading_index for s in sections], [0, 3])

    def test_empty_title_heading_and_unheaded_preamble(self):
        md = "Preamble.\n#\n# Hook\nHello."
        spans, _ = normalize_script(md)
        sections = parse_sections(md, spans)
        self.assertEqual([(s.title, s.span_ids) for s in sections], [("Hook", [1])])
        self.assertEqual(sections[0].heading_index, 1)

    def test_hook_without_retained_clip_has_no_anchor(self):
        md = "# Hook\nHello.\n# Setup\nInstall it."
        spans, _ = normalize_script(md)
        sections = parse_sections(md, spans)
        self.assertIsNone(hook_anchor(sections, [clip(1, 0, 1, "setup")]))
        self.assertIsNone(hook_anchor(sections, [clip(0, 0, 1, "intro", "external")]))
        self.assertEqual(hook_anchor(sections[:1], [clip(0, 0, 1, "only")]), "only")

    def test_slots_use_supplied_span_ids_text_and_absolute_source_snapping(self):
        md = "# Spoken\nOriginal."
        spans, _ = normalize_script(md)
        spans = [replace(spans[0], span_id=42, text="Corrected.")]
        sections = parse_sections(md, spans)
        segments = [clip(999, 0.02, 0.06, "unknown"),
                    clip(42, 0.02, 0.06, "known")]
        slots = section_slots(sections, segments, 30)
        self.assertEqual([(s.start_frame, s.end_frame, s.text) for s in slots],
                         [(1, 2, "Corrected.")])

    def test_heading_that_only_starts_with_a_notes_word_is_narration(self):
        md = ("# Intro\n\nToday we look at how the editor reads your script.\n\n"
              "## Source code walkthrough\n\nThe engine is a small Python package. It runs next to the app.\n\n"
              "## Links between clips\n\nEvery clip remembers which sentence it came from.\n\n"
              "## Sources\n\nResearch notes stay here.\n")
        spans, _ = normalize_script(md)
        self.assertEqual([(s.title, s.span_ids) for s in parse_sections(md, spans)],
                         [("Intro", [0]), ("Source code walkthrough", [1, 2]), ("Links between clips", [3])])

    def test_line_led_by_bold_or_italic_word_stays_in_its_section(self):
        md = ("# Backups\n\nBefore you start, copy the project folder.\n\n"
              "**Never** edit the only copy of your footage.\n\n"
              "*This* is the step everyone skips.\n\n"
              "- Open the app and drop your takes in.\n")
        spans, _ = normalize_script(md)
        self.assertEqual([(s.title, s.span_ids) for s in parse_sections(md, spans)], [("Backups", [0, 1, 2])])
        md += "\n## Outro\n\nWatch again.\n"
        spans, _ = normalize_script(md)
        self.assertEqual([(s.title, s.span_ids) for s in parse_sections(md, spans)],
                         [("Backups", [0, 1, 2]), ("Outro", [3])])


class SpeechFormTests(unittest.TestCase):
    def owners(self, sentence, spoken):
        md = f'# S\n{sentence}'
        sections = parse_sections(md, normalize_script(md)[0])
        words = [CorrectedWord(i, 'take', None, i * .5, (i + 1) * .5, value, -1, -1)
                 for i, value in enumerate(spoken.split())]
        return [w.span_id for w in associate_source_words(sections, {'take': words})['take']]

    def test_spelled_money_finds_money_in_digits(self):
        self.assertEqual(self.owners('Max gets you a hundred dollars a month.', 'Max gets you $100 a month.'), [0] * 6)

    def test_numbers_match_however_they_are_written(self):
        for sentence, spoken in [('With Ultra, it’s two hundred.', "With Ultra, it's 200."),
                                 ('after seven days', 'after 7 days'), ('forty cents', '$0.40'),
                                 ('two dollars and thirty-six cents', '$2.36'),
                                 ('Opus five point five', 'Opus 5.5'), ('one hundred and fifty', '150'),
                                 ('a thousand users', '1,000 users'), ('a hundred percent', '100%'),
                                 ('zero dollars', '$0'), ('IT’S FINE.', "it's fine"), ('$1.5', '$1.50'), ('It is -5 degrees', 'It is minus 5 degrees'), ('from 3-5 days', 'from 3 5 days')]:
            with self.subTest(sentence):
                self.assertEqual(self.owners(sentence, spoken), [0] * len(spoken.split()))

    def test_a_sentence_starting_with_and_after_a_number_still_matches(self):
        for sentence, spoken in [('We paid two hundred. And one more thing happened today.',
                                  'We paid 200. And one more thing happened today.'),
                                 ('Was it two hundred? And one more thing happened today.',
                                  'Was it 200? And one more thing happened today.')]:
            with self.subTest(sentence):
                self.assertEqual(self.owners(sentence, spoken), [0, 0, 0, 1, 1, 1, 1, 1, 1])

    def test_money_in_digits_finds_spelled_money(self):
        self.assertEqual(self.owners('Max gets you $100 a month.', 'Max gets you a hundred dollars a month.'), [0] * 8)

    def test_a_filler_inside_the_sentence_is_skipped(self):
        self.assertEqual(self.owners('Max gets you a hundred dollars a month.', 'Max gets you, um, $100 a month.'),
                         [0, 0, 0, None, 0, 0, 0])

    def test_a_different_number_or_a_missing_word_never_matches(self):
        for sentence, spoken in [('a hundred dollars', '$200'), ('seven days', '70 days'),
                                 ('it’s two hundred.', "it's $200."), ('$1.5', '$1.05'), ('$1.05', '$1.5'),
                                 ('It is $1.50', 'It is -$1.5'), ('It is -5 degrees', 'It is 5 degrees'),
                                 ('It was -5 degrees outside this morning.', 'It was 5 degrees outside this morning.'),
                                 ('Max gets you a hundred dollars a month.', 'Max gets you a hundred a month.')]:
            with self.subTest(sentence):
                self.assertEqual(self.owners(sentence, spoken), [None] * len(spoken.split()))

    def test_one_dropped_or_one_added_word_in_a_long_sentence_still_matches(self):
        for sentence, spoken in [('I get that every month, and whatever I leave there just expires.',
                                  'I get that every month, and whatever leave there just expires.'),
                                 ('If you’ve got one that’s working for you, come tell me about it in Discord.',
                                  "If you've got one that's working for you, come and tell me about it in Discord")]:
            with self.subTest(sentence):
                self.assertEqual(self.owners(sentence, spoken), [0] * len(spoken.split()))

    def test_two_words_off_a_short_sentence_or_another_number_never_matches_loosely(self):
        for sentence, spoken in [('I get that every month, and whatever I leave there just expires.',
                                  'I get that every month, whatever leave there just expires.'),
                                 ('Open the big settings page.', 'Open the settings page.'),
                                 ('It costs one hundred fifty dollars a month now.', 'It costs $100 a month now.')]:
            with self.subTest(sentence):
                self.assertEqual(self.owners(sentence, spoken), [None] * len(spoken.split()))

    def test_a_loose_match_never_takes_words_another_sentence_owns(self):
        md = '# S\nOpen the settings page and save changes now.\n# T\nOpen the settings page and save now.'
        sections = parse_sections(md, normalize_script(md)[0])
        spoken = 'Open the settings page and save changes now.'.split()
        words = [CorrectedWord(i, 'take', None, i * .5, (i + 1) * .5, value, -1, -1) for i, value in enumerate(spoken)]
        self.assertEqual([w.span_id for w in associate_source_words(sections, {'take': words})['take']], [0] * 8)

    def test_a_sentence_only_partly_in_the_cut_keeps_its_spoken_words(self):
        md = '# S\nI get that every month, and whatever I leave there just expires.'
        sections = parse_sections(md, normalize_script(md)[0])
        said = [{'text': text, 'start_ms': i * 100, 'end_ms': i * 100 + 80, 'span_id': 0}
                for i, text in enumerate('I get that every month,'.split())]
        self.assertEqual(script_words(said, sections), said)


    def test_two_reads_of_a_short_sentence_keep_both_spoken_reads(self):
        md = '# S\nYes.'
        sections = parse_sections(md, normalize_script(md)[0])
        said = [{'text': 'Yes.', 'start_ms': i * 100, 'end_ms': i * 100 + 80, 'span_id': 0} for i in range(2)]
        self.assertEqual(script_words(said, sections), said)

    def test_a_dash_in_the_script_rides_on_the_word_before_it(self):
        md = '# S\nIt costs a hundred dollars \u2014 really.'
        sections = parse_sections(md, normalize_script(md)[0])
        said = [{'text': text, 'start_ms': i * 100, 'end_ms': i * 100 + 80, 'span_id': 0}
                for i, text in enumerate('It costs $100 really.'.split())]
        self.assertEqual([w['text'] for w in script_words(said, sections)],
                         ['It', 'costs', 'a', 'hundred', 'dollars \u2014', 'really.'])

if __name__ == "__main__":
    unittest.main()
