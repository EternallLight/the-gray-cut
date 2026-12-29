from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from test_export_srt import _cw, _script_words, _seg, _spoken

from graycut.captions import LOOKS, STYLES, captions_wire, look, subtitle_style
from graycut.edits import EditContext
from graycut.export_srt import TIMEBASE, SubtitleStyle, caption_cues, transcript_cues
from graycut.transcript import corrected_stream
from graycut.words import output_words

SENTENCE = "So the extraordinarily cheap models are fast and they make small mistakes nobody notices."


def _lines(cue):
    return [" ".join(w["text"] for w in cue["words"] if w["line"] == n) for n in sorted({w["line"] for w in cue["words"]})]


def _words(cues):
    return [w["text"] for cue in cues for w in cue["words"]]


def test_caption_cues_use_the_look_line_length():
    words = _spoken(SENTENCE)
    assert len(SENTENCE.split()) == 14
    for name, lines, chars in (("punch", 2, 16), ("clean", 1, 30)):
        cues = caption_cues([_seg(out_s=60.0)], {"1": words}, subtitle_style(look(name)))
        assert _words(cues) == SENTENCE.split(), cues
        for cue in cues:
            assert len(_lines(cue)) <= lines, cue
            assert all(len(line) <= chars or " " not in line for line in _lines(cue)), cue
            assert all(len(w["text"]) <= chars or cue["words"] == [w] for w in cue["words"]), cue


def test_caption_cue_times_match_the_srt_cues():
    words = _spoken(SENTENCE, pause_after=(4, 9))
    segments = [_seg(out_s=1.5), _seg(in_s=2.0, out_s=60.0, span_id=2)]
    timed = {(w["start_ms"], w["end_ms"]) for w in output_words(segments, {"1": words}, TIMEBASE)}
    for item in LOOKS:
        style = subtitle_style(item)
        cues, srt = caption_cues(segments, {"1": words}, style), transcript_cues(segments, {"1": words}, style)
        assert [(c["start_ms"], c["end_ms"]) for c in cues] == [(a, b) for a, b, _ in srt]
        assert ["\n".join(_lines(c)) for c in cues] == [text for _, _, text in srt]
        assert {(w["start_ms"], w["end_ms"]) for c in cues for w in c["words"]} == timed


def test_caption_cues_follow_cuts_and_word_fixes():
    words = _spoken(SENTENCE)
    style = subtitle_style(look("punch"))
    trimmed = caption_cues([_seg(in_s=1.0, out_s=60.0)], {"1": words}, style)
    assert _words(trimmed) == SENTENCE.split()[3:], trimmed
    spans, tokens, heard = _script_words("My AI-assisted, tgc-skills workflow.", "My AI assisted, tgc skills workflow.")
    ctx = EditContext({}, {s.span_id: s for s in spans}, {}, corrected=heard, tokens=tokens)
    change = {"asset_id": "1", "word_lo": 1, "word_hi": 3, "scripted": True, "source_start": 0.5, "source_end": 1.4,
              "original": "AI-assisted,", "text": "automated,", "reason": "Manual correction"}
    fixed = caption_cues([_seg(out_s=10.0)], corrected_stream(ctx, [change]), style)
    assert _words(fixed) == ["My", "automated,", "tgc-skills", "workflow."], fixed


def test_hyphenated_and_split_words():
    _, _, heard = _script_words("My AI-assisted, tgc-skills workflow.", "My AI assisted, tgc skills workflow.")
    cues = caption_cues([_seg(out_s=10.0)], heard, subtitle_style(look("punch")))
    assert "AI-assisted," in _words(cues) and "tgc-skills" in _words(cues), cues
    many = [_cw(0, 0.1, 2.0, "one two three four five six seven eight nine ten eleven"),
            _cw(1, 2.1, 2.104, "tiny words packed into four milliseconds here")]
    for item in LOOKS:
        cues = caption_cues([_seg(out_s=10.0)], {"1": many}, subtitle_style(item))
        assert " ".join(_words(cues)).split() == " ".join(w.text for w in many).split(), cues
        assert any(" " in w for w in _words(cues))
        for cue in cues:
            lines = [w["line"] for w in cue["words"]]
            assert lines == sorted(lines) and set(lines) <= {0, 1}, cue


def test_looks_are_one_settings_set():
    assert [item["id"] for item in LOOKS] == ["punch", "boxed", "clean"]
    assert all(set(item) == set(LOOKS[0]) for item in LOOKS)
    assert look("default") is look("punch") and look("neon") is look("punch")
    assert STYLES == ("default", "punch", "boxed", "clean")
    assert subtitle_style(look("boxed")) == SubtitleStyle(max_chars=24, lines=2)
    assert captions_wire({"on": False, "style": "boxed"}, [_seg()], {"1": []}) is None
    assert captions_wire({"on": True, "style": "zzz"}, [], {}) == {"style": "zzz", "look": look("punch"), "cues": []}


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
