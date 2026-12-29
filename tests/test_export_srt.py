"""Word-level SRT export: cue timing across manual edits and external inserts,
split assignment, cut containment, and the failure cases that must never
silently invent timing. Pure synthetic fixtures — no media, no ASR:

    uv run python tests/test_export_srt.py
"""
from __future__ import annotations

import math
import io
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.export_srt import (SubtitleStyle, transcript_cues, word_cues, write_transcript_srt,
                                write_transcript_txt, write_words_srt)
from graycut.words import CorrectedWord, WordStreamError, corrected_by_asset
from graycut.models import EditSegment, Label, SpokenToken
from graycut.edits import EditContext
from graycut.reconciler import reconcile
from graycut.script_norm import normalize_script
from graycut.transcript import corrected_stream

TMP = Path(tempfile.mkdtemp())


def _seg(asset_id="1", in_s=0.0, out_s=2.0, span_id=1, external=False):
    return EditSegment(asset_id=asset_id, span_id=None if external else span_id,
                       source_in_s=in_s, source_out_s=out_s, handle_before_ms=0,
                       handle_after_ms=0, confidence=1.0,
                       kind="external" if external else "speech",
                       seg_id=f"{asset_id}:{span_id}")


def _w(idx, start, end, text, asset_id="1", label=Label.MATCH):
    return SpokenToken(idx=idx, asset_id=asset_id, start=start, end=end,
                       text=text, confidence=0.9, label=label)


def _stream(asset_id="1"):
    return [_w(0, 0.10, 0.40, "Hello,", asset_id), _w(1, 0.50, 0.90, "world.", asset_id),
            _w(2, 1.10, 1.40, "Second", asset_id), _w(3, 1.50, 1.90, "half!", asset_id)]


def _texts(cues):
    return [c[2] for c in cues]


def test_cues_follow_the_cut_and_preserve_punctuation():
    cues = word_cues([_seg()], {"1": _stream()})
    assert _texts(cues) == ["Hello,", "world.", "Second", "half!"], _texts(cues)
    assert cues[0][:2] == (100, 400) and cues[3][:2] == (1500, 1900), cues
    for a, b, _ in cues:
        assert 0 <= a < b <= 2000


def test_trimming_a_clip_drops_words_and_pulls_later_cues_earlier():
    spoken = {"1": _stream(), "2": _stream("2")}
    full = word_cues([_seg("1"), _seg("2", span_id=2)], spoken)
    trimmed = word_cues([_seg("1", out_s=1.0), _seg("2", span_id=2)], spoken)
    assert _texts(full)[:4] == ["Hello,", "world.", "Second", "half!"]
    assert _texts(trimmed)[:2] == ["Hello,", "world."], "words past the new out are gone"
    assert len(trimmed) == 6, _texts(trimmed)
    for before, after in zip(full[4:], trimmed[2:]):
        assert before[0] - after[0] == 1000 and before[1] - after[1] == 1000, (before, after)


def test_external_insert_emits_no_cues_but_advances_the_clock():
    spoken = {"1": _stream(), "2": _stream("2")}
    plain = word_cues([_seg("1"), _seg("2", span_id=2)], spoken)
    ext = _seg("ext-logo", in_s=0.0, out_s=3.0, external=True)
    with_ext = word_cues([_seg("1"), ext, _seg("2", span_id=2)], spoken)
    assert len(with_ext) == len(plain), "an external clip contributes no word cues"
    assert _texts(with_ext) == _texts(plain)
    for before, after in zip(plain[4:], with_ext[4:]):
        assert after[0] - before[0] == 3000 and after[1] - before[1] == 3000, (before, after)
    assert with_ext[:4] == plain[:4], "cues before the insert do not move"


def test_deleted_material_contributes_nothing():
    spoken = {"1": _stream(), "2": _stream("2")}
    kept = word_cues([_seg("2", span_id=2)], spoken)
    assert _texts(kept) == ["Hello,", "world.", "Second", "half!"]
    assert kept[0][0] == 100, "the surviving clip starts the output clock at zero"


def test_split_assigns_a_boundary_word_to_exactly_one_side():
    # 1.2s is exactly frame 36, so snapping adds no slack here
    spoken = {"1": [_w(0, 0.10, 0.40, "Hello,"), _w(1, 0.50, 0.90, "world."),
                    _w(2, 1.10, 1.30, "Second"), _w(3, 1.50, 1.90, "half!")]}
    left, right = _seg("1", 0.0, 1.2), _seg("1", 1.2, 2.0, span_id=2)
    both = _texts(word_cues([left, right], spoken))
    assert both == ["Hello,", "world.", "Second", "half!"], both
    assert both.count("Second") == 1, "a word at a split belongs to exactly one side"
    assert _texts(word_cues([left], spoken)) == ["Hello,", "world."], "midpoint at out is excluded"
    assert _texts(word_cues([right], spoken)) == ["Second", "half!"], "midpoint at in is included"


def test_no_cue_is_stretched_across_a_cut():
    clips = [_seg("1", 0.0, 1.0), _seg("1", 1.0, 2.0, span_id=2)]
    cues = word_cues(clips, {"1": [_w(0, 0.80, 1.10, "spills-right")]})
    assert len(cues) == 1 and cues[0] == (800, 1000, "spills-right"), cues
    cues = word_cues(clips, {"1": [_w(0, 0.80, 1.60, "spills-left")]})
    assert len(cues) == 1 and cues[0] == (1000, 1600, "spills-left"), cues


def test_empty_and_external_only_timelines_export_an_empty_file():
    out = TMP / "empty.words.srt"
    assert write_words_srt([], {}, str(out)) == 0
    assert out.read_text() == ""
    ext = _seg("ext-logo", 0.0, 3.0, external=True)
    assert write_words_srt([ext], {}, str(out)) == 0
    assert out.read_text() == ""


def test_blank_tokens_are_skipped_and_whitespace_is_trimmed():
    spoken = {"1": [_w(0, 0.1, 0.4, "  spaced  "), _w(1, 0.5, 0.9, "   "), _w(2, 1.0, 1.4, "")]}
    assert _texts(word_cues([_seg()], spoken)) == ["spaced"]


def test_audible_words_are_included_whatever_their_label():
    spoken = {"1": [_w(0, 0.1, 0.4, "um", label=Label.FILLER),
                    _w(1, 0.5, 0.9, "wait-", label=Label.FALSE_START),
                    _w(2, 1.0, 1.4, "anyway", label=Label.AD_LIB),
                    _w(3, 1.5, 1.9, "right", label=Label.UNCERTAIN)]}
    assert _texts(word_cues([_seg()], spoken)) == ["um", "wait-", "anyway", "right"]


def test_missing_word_stream_for_retained_speech_is_an_error():
    try:
        word_cues([_seg("1")], {})
    except WordStreamError as e:
        assert "no word stream" in str(e), e
    else:
        raise AssertionError("a speech clip with no word stream must fail loudly")


def test_unusable_word_timings_fail_loudly():
    for spoken, why in (
        ({"1": [_w(0, float("nan"), 0.4, "x")]}, "non-finite start"),
        ({"1": [_w(0, 0.1, math.inf, "x")]}, "non-finite end"),
        ({"1": [_w(0, 0.9, 0.4, "x")]}, "reversed"),
        ({"1": [_w(0, 0.4, 0.4, "x")]}, "zero length"),
    ):
        try:
            word_cues([_seg()], spoken)
        except WordStreamError:
            pass
        else:
            raise AssertionError(f"{why} must raise, not invent timing")


def test_sub_millisecond_word_gets_a_one_millisecond_cue():
    cues = word_cues([_seg()], {"1": [_w(0, 0.10001, 0.10002, "blink")]})
    assert cues == [(100, 101, "blink")], cues
    for a, b, _ in cues:
        assert 0 <= a < b <= 2000


def test_a_bad_word_outside_the_cut_does_not_fail_the_export():
    spoken = {"1": [_w(0, 0.2, 0.5, "kept"), _w(1, 1.5, 1.5, "cut-out-zero-length"),
                    _w(2, 1.9, 1.6, "cut-out-reversed")]}
    assert _texts(word_cues([_seg(out_s=1.0)], spoken)) == ["kept"]
    try:
        word_cues([_seg()], spoken)
    except WordStreamError:
        pass
    else:
        raise AssertionError("the same words inside the cut must still fail loudly")


def test_a_sub_millisecond_word_at_the_tail_of_a_clip_still_gets_a_cue():
    cues = word_cues([_seg()], {"1": [_w(0, 1.99995, 1.99996, "tail")]})
    assert cues == [(1999, 2000, "tail")], cues


def test_internal_whitespace_in_a_token_cannot_split_the_cue_block():
    out = TMP / "newline.words.srt"
    write_words_srt([_seg()], {"1": [_w(0, 0.1, 0.4, "two\n\nlines")]}, str(out))
    assert out.read_text(encoding="utf-8") == "1\n00:00:00,100 --> 00:00:00,400\ntwo lines\n\n"


def test_a_failed_export_preserves_the_existing_destination():
    out = TMP / "keepme.words.srt"
    out.write_text("PREVIOUS EXPORT\n")
    before = out.read_bytes()
    try:
        write_words_srt([_seg()], {"1": [_w(0, 0.9, 0.4, "bad")]}, str(out))
    except WordStreamError:
        pass
    else:
        raise AssertionError("expected the export to fail")
    assert out.read_bytes() == before, "a failed export must not touch the destination"
    assert not [p for p in out.parent.iterdir() if p.name.startswith(".keepme")], "no temp left"


def test_file_format_is_utf8_srt_numbered_from_one():
    out = TMP / "cues.words.srt"
    n = write_words_srt([_seg()], {"1": _stream()}, str(out))
    text = out.read_text(encoding="utf-8")
    assert n == 4
    blocks = [b.splitlines() for b in text.split("\n\n") if b.strip()]
    assert [b[0] for b in blocks] == ["1", "2", "3", "4"], text
    assert blocks[0][1] == "00:00:00,100 --> 00:00:00,400", blocks[0]
    assert blocks[0][2] == "Hello," and blocks[3][2] == "half!"
    assert text.endswith("\n\n")


def test_one_frame_clips_accumulate_in_frames_not_milliseconds():
    clips = [_seg("1", 10 + i / 30, 10 + (i + 1) / 30, span_id=i) for i in range(3)]
    spoken = {"1": [_w(i, 10 + i / 30 + 0.002, 10 + (i + 1) / 30 - 0.002, f"f{i}")
                    for i in range(3)]}
    cues = word_cues(clips, spoken)
    assert _texts(cues) == ["f0", "f1", "f2"], cues
    assert cues == [(2, 31, "f0"), (35, 65, "f1"), (69, 98, "f2")], cues


def test_a_word_past_the_raw_cut_but_inside_the_snapped_clip_is_kept():
    clip = _seg("1", 0.0, 1.25)
    spoken = {"1": [_w(0, 1.20, 1.26, "near"), _w(1, 1.28, 1.34, "past")]}
    cues = word_cues([clip], spoken)
    assert _texts(cues) == ["near"], cues
    assert cues[0] == (1200, 1260, "near"), cues


def test_hour_long_timelines_get_two_digit_hour_stamps():
    out = TMP / "hour.words.srt"
    write_words_srt([_seg("1", 0.0, 3700.0)],
                    {"1": [_w(0, 3661.5, 3661.9, "later")]}, str(out))
    assert out.read_text(encoding="utf-8") == "1\n01:01:01,500 --> 01:01:01,900\nlater\n\n"


def test_export_emits_no_transcription_activity():
    import graycut.asr as asr
    import graycut.mfa as mfa

    def boom(*a, **k):
        raise AssertionError("export reached a transcription path")

    patched = [(asr, "transcribe"), (asr, "download_model"), (asr, "_raw_transcribe"),
               (asr, "get_engine"), (mfa, "refine")]
    saved = [(m, n, getattr(m, n)) for m, n in patched]
    before = set(sys.modules)
    try:
        for m, n in patched:
            setattr(m, n, boom)
        write_words_srt([_seg()], {"1": _stream()}, str(TMP / "quiet.words.srt"))
    finally:
        for m, n, fn in saved:
            setattr(m, n, fn)
    loaded = {m for m in set(sys.modules) - before
              if any(k in m for k in ("whisper", "mlx", "torch", "silero", "elevenlabs"))}
    assert not loaded, f"export pulled in transcription machinery: {sorted(loaded)}"


def test_export_reads_only_cached_tokens():
    import graycut.export_srt as mod
    src = Path(mod.__file__).read_text()
    for forbidden in ("import asr", "from .asr", "assist", "whisper", "align("):
        assert forbidden not in src, f"export_srt must not reach {forbidden!r}"


def test_transcript_srt_matches_script_sentences_and_current_cut():
    from graycut.server import INVALID_PARAMS, RpcError, Server

    words = [CorrectedWord(idx=i, asset_id="1", span_id=i // 2,
                           start=w.start, end=w.end, text=w.text,
                           char_lo=0, char_hi=len(w.text))
             for i, w in enumerate(_stream())]
    words[0] = CorrectedWord(idx=0, asset_id="1", span_id=0, start=0.1, end=0.4,
                             text="Привіт,", char_lo=0, char_hi=7)
    srv = Server(io.StringIO())
    export = lambda params: srv.m_export({**params, "subtitles": {"min_ms": 0}})
    srv._last = SimpleNamespace(segments=[_seg()], assets={}, st=SimpleNamespace(corrected={"1": words}))
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "transcript.srt"
        word_out = Path(d) / "words.srt"
        result = export({"out_transcript_srt": str(out), "out_srt": str(word_out)})
        assert result == {"transcript_srt": str(out), "srt": str(word_out)}
        full = ("1\n00:00:00,100 --> 00:00:01,100\nПривіт, world.\n\n"
                "2\n00:00:01,100 --> 00:00:01,900\nSecond half!\n\n")
        assert out.read_text(encoding="utf-8") == full
        assert len(word_out.read_text().strip().split("\n\n")) == 4
        text_out, words_out = Path(d) / "subtitles.txt", Path(d) / "words.txt"
        result = export({"out_transcript_txt": str(text_out), "out_words_txt": str(words_out)})
        assert result == {"transcript_txt": str(text_out), "words_txt": str(words_out)}
        assert text_out.read_text(encoding="utf-8") == (
            "[00:00:00,100 --> 00:00:01,100] Привіт, world.\n"
            "[00:00:01,100 --> 00:00:01,900] Second half!\n")
        assert words_out.read_text(encoding="utf-8") == (
            "[00:00:00,100 --> 00:00:00,400] Привіт,\n"
            "[00:00:00,500 --> 00:00:00,900] world.\n"
            "[00:00:01,100 --> 00:00:01,400] Second\n"
            "[00:00:01,500 --> 00:00:01,900] half!\n")

        srv._last.segments = [_seg(out_s=0.45), _seg("ext", out_s=3.0, external=True),
                              _seg(in_s=0.45, span_id=2)]
        export({"out_transcript_srt": str(out)})
        assert out.read_text(encoding="utf-8") == (
            "1\n00:00:00,100 --> 00:00:00,400\nПривіт,\n\n"
            "2\n00:00:03,500 --> 00:00:04,100\nworld.\n\n"
            "3\n00:00:04,100 --> 00:00:04,900\nSecond half!\n\n")

        srv._last.segments = [_seg(in_s=1.0)]
        export({"out_transcript_srt": str(out)})
        assert out.read_text() == "1\n00:00:00,100 --> 00:00:00,900\nSecond half!\n\n"
        export({"out_transcript_txt": str(text_out), "out_words_txt": str(words_out)})
        assert text_out.read_text() == "[00:00:00,100 --> 00:00:00,900] Second half!\n"
        assert words_out.read_text() == (
            "[00:00:00,100 --> 00:00:00,400] Second\n"
            "[00:00:00,500 --> 00:00:00,900] half!\n")

        srv._last.segments = [_seg()]
        export({"out_transcript_srt": str(out)})
        assert out.read_text(encoding="utf-8") == full
        srv._last.st.corrected = {}
        try:
            export({"out_transcript_srt": str(out)})
        except RpcError as e:
            assert e.code == INVALID_PARAMS
        else:
            raise AssertionError("missing word timing must fail")
        assert out.read_text(encoding="utf-8") == full
        for segments in ([], [_seg("ext", external=True)]):
            assert write_transcript_srt(segments, {}, str(out)) == 0
            assert out.read_text() == ""
            srv._last.segments = segments
            export({"out_transcript_txt": str(text_out), "out_words_txt": str(words_out)})
            assert text_out.read_text() == words_out.read_text() == ""


def test_text_exports_hold_only_the_narration_you_can_hear():
    from copy import deepcopy
    from graycut import sequences
    from graycut.models import Asset
    from graycut.server import Server
    from graycut.tracks import default_layout

    with tempfile.TemporaryDirectory() as d:
        media = Path(d) / "take.mov"
        media.write_bytes(b"fixture")
        asset = Asset("take", str(media), media.name, 10, "30/1", "30/1", 30, 1920, 1080, 48000, 1, "0" * 64,
                      size=media.stat().st_size, mtime=media.stat().st_mtime)
        kept = EditSegment(asset.id, 0, 1, 3, 0, 0, 1, seg_id="kept")
        alt = EditSegment(asset.id, 1, 5, 7, 0, 0, 1, seg_id="alt")
        words = {"take": [CorrectedWord(0, "take", 0, 1.1, 1.5, "Ship", 0, 4),
                          CorrectedWord(1, "take", 0, 1.6, 2.4, "today.", 5, 11),
                          CorrectedWord(2, "take", 1, 5.1, 5.5, "Ship", 12, 16),
                          CorrectedWord(3, "take", 1, 5.6, 6.4, "tomorrow.", 17, 26)]}
        base = default_layout([kept, alt], [], {asset.id: asset})
        keys = ("srt", "transcript_srt", "words_txt", "transcript_txt")

        def export(change, **extra):
            layout = deepcopy(base)
            change(layout)
            srv = Server(io.StringIO())
            srv._session = SimpleNamespace(project=d, sequence=sequences.MAIN, script=None, inputs=[str(media)],
                                           history=SimpleNamespace(source_generation=None))
            srv._last = SimpleNamespace(segments=[kept, alt], layout=layout, assets={asset.id: asset}, overlays=[],
                                        media={}, ctx=SimpleNamespace(sections=[]), st=SimpleNamespace(corrected=words))
            out = {key: Path(d) / f"out.{key}" for key in keys}
            srv.m_export({**{f"out_{key}": str(path) for key, path in out.items()}, **extra})
            assert [w["text"] for w in srv._words()] == ["Ship", "today.", "Ship", "tomorrow."]
            return {key: path.read_text() for key, path in out.items()}

        def clip(layout, identity):
            return next(c for c in layout["clips"] if c["id"] == identity)

        def track(layout, identity):
            return next(t for t in layout["tracks"] if t["id"] == identity)

        def alt_on_muted_track(layout):
            layout["tracks"].append(dict(deepcopy(track(layout, "a1")), id="a9", name="Old read", muted=True))
            clip(layout, "audio:segment:alt")["track_id"] = "a9"

        heard = export(lambda layout: None)
        for text in heard.values():
            assert "today." in text and "tomorrow." in text, text
        for change in (alt_on_muted_track, lambda layout: clip(layout, "audio:segment:alt").update(suppressed=True)):
            for key, text in export(change).items():
                assert "today." in text and "tomorrow" not in text, (key, text)
        assert set(export(lambda layout: track(layout, "a1").update(muted=True)).values()) == {""}
        assert export(lambda layout: track(layout, "a1").update(muted=False)) == heard
        assert export(lambda layout: track(layout, "a1").update(muted=True), graphics=True)["srt"] == heard["srt"]


def _cw(idx, start, end, text, span_id=0, **kw):
    return CorrectedWord(idx=idx, asset_id="1", span_id=span_id, start=start, end=end, text=text,
                         char_lo=0, char_hi=len(text), **kw)


def _spoken(text, start=0.1, step=0.3, pause_after=(), span_id=0, first_idx=0):
    out, t = [], start
    for i, word in enumerate(text.split()):
        out.append(_cw(first_idx + i, t, t + step - 0.05, word, span_id))
        t += step + (0.3 if i in pause_after else 0)
    return out


def _cut(words, out_s=60.0, style=SubtitleStyle(min_ms=0), extra=()):
    return transcript_cues([_seg(out_s=out_s), *extra], {"1": words}, style)


def _assert_valid(cues):
    for (a, b, _), nxt in zip(cues, cues[1:] + [(math.inf, None, None)]):
        assert a < b <= nxt[0], cues


LONG = ("so the thing about cheap models is that they are fast and they are cheap but they "
        "make small mistakes that a careful editor will notice before the viewer ever does")


def test_pieces_never_exceed_the_line_limit():
    for max_chars in (10, 20, 42, 60):
        for lines in (1, 2):
            cues = _cut(_spoken(LONG), style=SubtitleStyle(max_chars=max_chars, lines=lines))
            _assert_valid(cues)
            assert " ".join(c[2].replace("\n", " ") for c in cues) == LONG
            for _, _, text in cues:
                assert len(text.split("\n")) <= lines, text
                assert all(len(line) <= max_chars for line in text.split("\n")), (max_chars, text)
    assert len(_cut(_spoken(LONG))) == 4


def test_breaks_prefer_punctuation_then_pauses_then_even_pieces():
    style = SubtitleStyle(max_chars=30, min_ms=0)
    texts = lambda words: _texts(_cut(words, style=style))
    assert texts(_spoken("alpha beta, gamma delta epsilon zeta eta")) == [
        "alpha beta,", "gamma delta epsilon zeta eta"]
    assert texts(_spoken("alpha beta gamma delta epsilon zeta eta", pause_after={1})) == [
        "alpha beta", "gamma delta epsilon zeta eta"]
    assert texts(_spoken("alpha beta gamma delta epsilon zeta eta")) == [
        "alpha beta gamma", "delta epsilon zeta eta"]


def test_a_piece_does_not_end_on_a_short_function_word_when_a_neighbour_break_fits():
    style = SubtitleStyle(max_chars=30, min_ms=0)
    assert _texts(_cut(_spoken("alpha beta gamma the delta epsilon zeta"), style=style)) == [
        "alpha beta gamma", "the delta epsilon zeta"]
    assert _texts(_cut(_spoken("alpha beta gamma delta, the epsilon zeta"), style=style)) == [
        "alpha beta gamma delta,", "the epsilon zeta"]


def test_a_sentence_just_over_the_limit_leaves_no_one_word_tail():
    text = "these words make a sentence just over the limit"
    assert 42 < len(text) <= 50
    pieces = _texts(_cut(_spoken(text)))
    assert pieces == ["these words make a sentence", "just over the limit"], pieces


def test_a_piece_ends_on_a_weak_word_only_when_no_other_split_fits():
    style = SubtitleStyle(max_chars=30, min_ms=0)
    assert _texts(_cut(_spoken("alpha beta gamma the delta epsilon zeta", pause_after={3}), style=style)) == [
        "alpha beta gamma", "the delta epsilon zeta"]
    assert _texts(_cut(_spoken("zeta beta, theta alpha the epsilon delta eta"), style=SubtitleStyle(
        max_chars=20, min_ms=0))) == ["zeta beta, theta", "alpha the epsilon", "delta eta"]
    assert _texts(_cut(_spoken("It often tries edge cases I wouldn't think to check myself."), style=SubtitleStyle(
        max_chars=35, min_ms=0))) == ["It often tries edge cases", "I wouldn't think to check myself."]


def test_a_word_stands_alone_only_when_no_other_split_fits():
    style = SubtitleStyle(max_chars=35, min_ms=0)
    assert _texts(_cut(_spoken("Some choices still need work, though."), style=style)) == [
        "Some choices still", "need work, though."]
    assert _texts(_cut(_spoken("Here, I'm working in one repository."), style=style)) == [
        "Here, I'm working", "in one repository."]


def test_a_word_longer_than_the_limit_stands_alone():
    cues = _cut(_spoken("a supercalifragilistic b c"), style=SubtitleStyle(max_chars=10, min_ms=0))
    assert _texts(cues) == ["a", "supercalifragilistic", "b c"], _texts(cues)
    cues = _cut(_spoken("a supercalifragilistic b c"), style=SubtitleStyle(max_chars=10, lines=2, min_ms=0))
    assert _texts(cues) == ["a", "supercalifragilistic", "b c"], _texts(cues)


def test_two_line_pieces_are_balanced_and_txt_keeps_one_line_per_piece():
    words = _spoken("this sentence needs two lines to fit nicely")
    style = SubtitleStyle(max_chars=30, lines=2, min_ms=0)
    assert _texts(_cut(words, style=style)) == ["this sentence needs\ntwo lines to fit nicely"]
    with tempfile.TemporaryDirectory() as d:
        srt, txt = Path(d) / "s.srt", Path(d) / "s.txt"
        write_transcript_srt([_seg(out_s=60.0)], {"1": words}, str(srt), style)
        write_transcript_txt([_seg(out_s=60.0)], {"1": words}, str(txt), style)
        assert "this sentence needs\ntwo lines to fit nicely\n\n" in srt.read_text()
        assert txt.read_text().endswith("] this sentence needs two lines to fit nicely\n")


def test_hyphenated_script_words_keep_their_hyphen_and_stay_in_one_piece():
    sentence = "My AI-assisted, tgc-skills workflow."
    spans, tokens = normalize_script(sentence + "\n")
    for heard in ("My AI assisted, tgc skills workflow.", sentence):
        spoken = [_w(i, i * 0.5, i * 0.5 + 0.4, text) for i, text in enumerate(heard.split())]
        words = corrected_by_asset(reconcile(spans, tokens, spoken), tokens,
                                   {s.span_id: s for s in spans}, {"1": spoken})
        with tempfile.TemporaryDirectory() as d:
            srt, txt = Path(d) / "s.srt", Path(d) / "s.txt"
            write_transcript_srt([_seg(out_s=10.0)], words, str(srt))
            write_transcript_txt([_seg(out_s=10.0)], words, str(txt))
            assert srt.read_text().endswith(f"\n{sentence}\n\n"), (heard, srt.read_text())
            assert txt.read_text().endswith(f"] {sentence}\n"), (heard, txt.read_text())
        narrow = _texts(transcript_cues([_seg(out_s=10.0)], words, SubtitleStyle(max_chars=14, min_ms=0)))
        assert {"AI-assisted,", "tgc-skills"} <= {w for piece in narrow for w in piece.split()}, narrow


def _script_words(sentence, heard):
    spans, tokens = normalize_script(sentence + "\n")
    spoken = [_w(i, i * 0.5, i * 0.5 + 0.4, text) for i, text in enumerate(heard.split())]
    words = corrected_by_asset(reconcile(spans, tokens, spoken), tokens,
                               {s.span_id: s for s in spans}, {"1": spoken})
    return spans, tokens, words


def test_a_hyphen_before_a_word_the_script_does_not_tokenize_joins_nothing():
    _, _, words = _script_words("Use the API-ключ for auth.", "Use the API for auth.")
    assert _texts(transcript_cues([_seg(out_s=10.0)], words)) == ["Use the API for auth."]


def test_a_correction_over_a_hyphenated_word_does_not_glue_to_the_next_one():
    spans, tokens, words = _script_words("My AI-assisted, tgc-skills workflow.",
                                         "My AI assisted, tgc skills workflow.")
    ctx = EditContext({}, {s.span_id: s for s in spans}, {}, corrected=words, tokens=tokens)
    change = {"asset_id": "1", "word_lo": 1, "word_hi": 3, "scripted": True,
              "source_start": 0.5, "source_end": 1.4, "original": "AI-assisted,",
              "text": "automated,", "reason": "Manual correction"}
    stream = corrected_stream(ctx, [change])
    assert _texts(transcript_cues([_seg(out_s=10.0)], stream)) == ["My automated, tgc-skills workflow."]


def test_short_pieces_grow_to_the_minimum_until_the_next_cue_the_clip_or_the_timeline_ends():
    words = [_cw(0, 0.1, 0.3, "Hi.", 0), _cw(1, 0.6, 0.8, "Next.", 1), _cw(2, 3.0, 3.2, "Last.", 2)]
    style = SubtitleStyle()
    assert _cut(words, style=style) == [(100, 600, "Hi."), (600, 1600, "Next."), (3000, 4000, "Last.")]
    assert _cut(words, out_s=3.5, style=style)[-1] == (3000, 3500, "Last.")
    ext = _seg("ext", out_s=3.0, external=True)
    cues = transcript_cues([_seg(out_s=0.5), ext, _seg(in_s=0.5, out_s=4.0, span_id=2)], {"1": words}, style)
    assert cues[0] == (100, 500, "Hi."), cues
    assert cues[1:] == [(3600, 4600, "Next."), (6000, 7000, "Last.")], cues


def test_gap_frames_leave_room_before_the_next_cue():
    words = [_cw(0, 0.1, 0.3, "Hi.", 0), _cw(1, 0.6, 0.8, "Next.", 1), _cw(2, 0.85, 1.0, "Close.", 2)]
    cues = _cut(words, style=SubtitleStyle(gap_frames=3))
    assert cues == [(100, 500, "Hi."), (600, 750, "Next."), (850, 1850, "Close.")], cues


def test_cues_close_gaps_shorter_than_a_pause_even_across_a_cut():
    words = [_cw(0, 0.1, 0.5, "One.", 0), _cw(1, 0.6, 1.0, "Two.", 1), _cw(2, 1.3, 1.7, "Three.", 2)]
    expected = [(100, 600, "One."), (600, 1000, "Two."), (1300, 1700, "Three.")]
    assert _cut(words) == expected
    assert transcript_cues([_seg(out_s=0.55), _seg(in_s=0.55, out_s=2.0, span_id=2)], {"1": words},
                           SubtitleStyle(min_ms=0)) == expected


def test_an_oversized_gap_never_moves_starts_or_makes_cues_overlap():
    words = [_cw(0, 0.100, 0.105, "A.", 0), _cw(1, 0.110, 0.500, "B.", 1), _cw(2, 0.505, 0.9, "C.", 2)]
    for style in (SubtitleStyle(gap_frames=30, min_ms=10_000), SubtitleStyle(gap_frames=30, min_ms=0)):
        cues = _cut(words, style=style)
        assert [c[0] for c in cues] == [100, 110, 505], cues
        _assert_valid(cues)


def test_a_long_corrected_phrase_splits_into_pieces_in_both_modes():
    phrase = "this corrected phrase is far too long to sit in a single subtitle piece on screen"
    originals = (_cw(0, 0.1, 1.0, "wrong"), _cw(1, 1.1, 4.0, "words"))
    for extra in ({}, {"sentence_key": "1:0", "source_lo": 0, "source_hi": 2}):
        word = _cw(0, 0.1, 4.0, phrase, original_words=originals, precise=False, **extra)
        cues = _cut([word])
        assert len(cues) == 2 and " ".join(_texts(cues)) == phrase, cues
        assert all(len(c[2]) <= 42 for c in cues), cues
        assert cues[0][0] == 100 and cues[-1][1] == 4000, cues
        _assert_valid(cues)


def test_a_corrected_phrase_squeezed_into_the_last_millisecond_stays_one_cue():
    from graycut.server import Server

    phrase = "a long corrected phrase that would normally need two pieces"
    originals = (_cw(0, 1.9991, 1.9995, "x"), _cw(1, 1.9995, 1.9999, "y"))
    word = _cw(0, 1.9991, 1.9999, phrase, original_words=originals, precise=False)
    srv = Server(io.StringIO())
    srv._last = SimpleNamespace(segments=[_seg(), _seg("ext", out_s=3.0, external=True)], assets={},
                                st=SimpleNamespace(corrected={"1": [word]}))
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "subtitles.srt"
        srv.m_export({"out_transcript_srt": str(out)})
        assert out.read_text() == f"1\n00:00:01,999 --> 00:00:02,000\n{phrase}\n\n"


def test_a_sentence_that_fits_is_exactly_one_cue_per_sentence():
    words = [_cw(i, w.start, w.end, w.text, i // 2) for i, w in enumerate(_stream())]
    assert _cut(words, out_s=2.0) == [(100, 1100, "Hello, world."), (1100, 1900, "Second half!")]


def test_bad_subtitle_settings_are_rejected_before_anything_is_written():
    from graycut.server import INVALID_PARAMS, RpcError, Server

    srv = Server(io.StringIO())
    srv._last = SimpleNamespace(segments=[_seg()], assets={}, st=SimpleNamespace(corrected={"1": _spoken("Hi.")}))
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "subtitles.srt"
        for bad in ({"max_chars": 9}, {"max_chars": 201}, {"lines": 0}, {"lines": 3}, {"min_ms": -1},
                    {"min_ms": 10_001}, {"gap_frames": -1}, {"gap_frames": 31}, {"max_chars": "42"},
                    {"max_chars": 42.0}, {"lines": True}, {"maxChars": 42}, [], "42"):
            try:
                srv.m_export({"out_transcript_srt": str(out), "subtitles": bad})
            except RpcError as e:
                assert e.code == INVALID_PARAMS, bad
            else:
                raise AssertionError(f"{bad!r} must be rejected")
            assert not out.exists(), bad
        for good in ({"max_chars": 10, "lines": 2, "min_ms": 10_000, "gap_frames": 30},
                     {"max_chars": 200, "lines": 1, "min_ms": 0, "gap_frames": 0}, {}):
            srv.m_export({"out_transcript_srt": str(out), "subtitles": good})


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
