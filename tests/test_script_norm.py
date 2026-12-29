"""Editor directions in scripts are never treated as spoken text.

Patterns taken verbatim from real scripts:
HTML comments, whole-line [VISUAL: ...] brackets, *[Insert clip: ...]* and
whole-line parentheticals like (Outro Music)."""
from graycut.script_norm import normalize_script

MD = """# Title never spoken

<!-- visual editor: OpenSpec run repo https://example.com -->

First spoken sentence. Second spoken sentence.

[VISUAL: show the board columns, then a simple phase diagram.]

*[Insert AI-generated clip: cat typing.]*

Third spoken sentence after the directions.

(Outro Music)

(And yes, I actually tried that.)

<!-- a comment
spanning two lines -->

Last spoken sentence.
"""


def test_directions_stripped_speech_kept():
    spans, _ = normalize_script(MD)
    texts = [s.text for s in spans]
    joined = " ".join(texts)
    for direction in ("VISUAL", "Insert AI-generated", "Outro Music",
                      "visual editor", "spanning two lines", "Title never"):
        assert direction not in joined, direction
    assert texts[0] == "First spoken sentence."
    assert "Third spoken sentence after the directions." in texts
    # a parenthetical that ends like a sentence is speech, not a direction
    assert "(And yes, I actually tried that.)" in texts
    assert texts[-1] == "Last spoken sentence."


def test_direction_breaks_paragraph_not_sentences():
    spans, _ = normalize_script(MD)
    # the two sentences around [VISUAL: ...] stay intact and ordered
    idx = [s.text for s in spans].index("Second spoken sentence.")
    assert spans[idx + 1].text == "Third spoken sentence after the directions."


SOURCES_MD = """# Script Draft

### 1. Hook

Spoken opener sentence. Another spoken line.

## Sources

- Claude Design launched April 17, 2026 — source: https://example.com (checked 2026-05-28)

A prose research note under Sources that is not a bullet and must not be spoken.

### References

More prose notes here. Also never spoken.

## Outro spoken section

The actual last spoken sentence.
"""


def test_sources_sections_omitted():
    spans, _ = normalize_script(SOURCES_MD)
    texts = [s.text for s in spans]
    assert "Spoken opener sentence." in texts
    assert texts[-1] == "The actual last spoken sentence."
    joined = " ".join(texts).lower()
    assert "source:" not in joined and "research note" not in joined and "never spoken" not in joined


ESCAPE_MD = """# Title

\\- dash led spoken line.

\\hello there, a hand-authored backslash.

\\\\ a literal backslash leader.
"""


def test_unescape_only_for_markdown_leaders():
    texts = [s.text for s in normalize_script(ESCAPE_MD)[0]]
    assert "- dash led spoken line." in texts, texts
    assert "\\hello there, a hand-authored backslash." in texts, texts
    assert "\\ a literal backslash leader." in texts, texts


def test_curly_apostrophe_keeps_contraction_whole():
    spans, tokens = normalize_script("I’m sure Headroom’s proxy wasn’t it.")
    assert [t.canonical for t in tokens] == ["im", "sure", "headrooms", "proxy", "wasnt", "it"]
    assert spans[0].text[tokens[0].char_lo:tokens[0].char_hi] == "I’m"


NOTES_HEADINGS_MD = """# Intro

Today we look at how the editor reads your script.

## Source code walkthrough

The engine is a small Python package. It runs next to the app.

## Links between clips

Every clip remembers which sentence it came from.

## Sources

Research notes stay here.

## Sources:

Colon notes stay here.

### References ##

Reference notes stay here.

## Links

Link notes stay here.
"""


def test_only_whole_notes_headings_skip_their_section():
    texts = [s.text for s in normalize_script(NOTES_HEADINGS_MD)[0]]
    assert texts == ["Today we look at how the editor reads your script.",
                     "The engine is a small Python package.",
                     "It runs next to the app.",
                     "Every clip remembers which sentence it came from."], texts


EMPHASIS_MD = """# Backups

Before you start, copy the project folder.

**Never** edit the only copy of your footage.

*This* is the step everyone skips.

* bullet

- bullet

*[Insert clip: demo]*

*On screen — the setup I use:*
"""


def test_line_led_by_closed_emphasis_is_spoken():
    spans, tokens = normalize_script(EMPHASIS_MD)
    assert [s.text for s in spans] == ["Before you start, copy the project folder.",
                                       "**Never** edit the only copy of your footage.",
                                       "*This* is the step everyone skips."], [s.text for s in spans]
    firsts = [tokens[s.lo] for s in spans[1:]]
    assert [(t.canonical, t.original) for t in firsts] == [("never", "Never"), ("this", "This")]


def test_second_emphasis_does_not_hide_narration():
    spans, _ = normalize_script("# Backups\n\n**Never** *ever* delete the original recording.\n")
    assert [s.text for s in spans] == ["**Never** *ever* delete the original recording."], [s.text for s in spans]


def test_star_inside_italic_stage_note_does_not_close_it():
    spans, _ = normalize_script("# Demo\n\nOpen the database.\n\n*On screen: show SELECT * FROM users.*\n")
    assert [s.text for s in spans] == ["Open the database."], [s.text for s in spans]


def test_paragraph_above_heading_keeps_its_own_section():
    spans, _ = normalize_script("# Hook\nStart here.\n**Never** skip this.\n# Demo\nOpen it.\n")
    assert [s.section_idx for s in spans] == [0, 0, 1], [(s.text, s.section_idx) for s in spans]


if __name__ == "__main__":
    test_directions_stripped_speech_kept()
    test_direction_breaks_paragraph_not_sentences()
    test_sources_sections_omitted()
    test_unescape_only_for_markdown_leaders()
    test_curly_apostrophe_keeps_contraction_whole()
    test_only_whole_notes_headings_skip_their_section()
    test_line_led_by_closed_emphasis_is_spoken()
    test_second_emphasis_does_not_hide_narration()
    test_star_inside_italic_stage_note_does_not_close_it()
    test_paragraph_above_heading_keeps_its_own_section()
    print("ok")
