"""Vocabulary hints typed on the setup screen (script-free mode).

What is pinned here:

  - parsing: commas AND line breaks, blanks and duplicates dropped, with the
    limits Scribe enforces applied where its request is built;
  - the hints join the ASR cache key, so editing them re-transcribes — the one
    deliberate exception to "the ASR cache is keyed by audio alone" (the script
    prompt stays out of it, see test_reprocess);
  - no hints leaves every existing cache path byte-identical, so warm caches and
    the golden fixtures stay valid;
  - local Whisper receives them ahead of the script prompt in initial_prompt;
  - ElevenLabs receives them as repeated `keyterms` parts, and none when empty;
  - the RPC takes the blob the user typed and rejects anything else.

    uv run python tests/test_vocabulary.py
"""
from __future__ import annotations

import io
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut import asr
from graycut import asr_elevenlabs as el
from graycut.script_norm import parse_vocabulary
from graycut.server import RpcError, Server


def test_parse_splits_on_commas_and_newlines():
    assert parse_vocabulary("cmux, Herdr\nGray Cut") == ["cmux", "Herdr", "Gray Cut"]
    assert parse_vocabulary("a\r\nb") == ["a", "b"]
    assert parse_vocabulary("  spaced   out  ") == ["spaced out"]


def test_parse_drops_blanks_and_duplicates():
    assert parse_vocabulary(",, \n , ") == []
    assert parse_vocabulary("") == []
    # first spelling wins, so the user's own capitalization is what biases the engine
    assert parse_vocabulary("Herdr, herdr, HERDR") == ["Herdr"]


def test_parse_pasted_lists_matches_native_dictionary():
    assert parse_vocabulary('  - "Claude Code"; • OpenSpec\t1. TypeScript\n2) MCP, claude code, “Gray Cut” ') == [
        'Claude Code', 'OpenSpec', 'TypeScript', 'MCP', 'Gray Cut']
    assert parse_vocabulary('---, - , 3. , "", ;\t\r\n') == ['---']


def test_normalized_terms_survive_round_trips_and_nested_prefixes():
    cases = {'1. 2. Claude': ['Claude'], '- -': [], '"- Claude"': ['Claude'],
             '1. \'2. Claude\'': ['Claude'], '-\'\'': [], '• • OpenSpec': ['OpenSpec'],
             '1. ""': [], '---': ['---'], '5) - MCP': ['MCP']}
    for raw, expected in cases.items():
        parsed = parse_vocabulary(raw)
        assert parsed == expected, (raw, parsed)
        assert parse_vocabulary(', '.join(parsed)) == parsed, raw
    prefixes = ['', '- ', '1. ', '"', "'", '• ']
    for first in prefixes:
        for second in prefixes:
            raw = first + second + 'Claude' + '"'
            parsed = parse_vocabulary(raw)
            assert parse_vocabulary(', '.join(parsed)) == parsed, raw


def test_the_hosted_engine_drops_terms_scribe_would_reject():
    """The limits are Scribe's, so they are applied where the request is built."""
    assert el.keyterms_for(["x" * 49]) == ["x" * 49]
    assert el.keyterms_for(["x" * 50]) == []
    assert el.keyterms_for(["one two three four five"]) == ["one two three four five"]
    assert el.keyterms_for(["one two three four five six"]) == []
    over = [f"t{i}" for i in range(el.KEYTERM_MAX_TERMS + 10)]
    assert len(el.keyterms_for(over)) == el.KEYTERM_MAX_TERMS
    # one banned character fails the whole request, so the term goes, not the run
    for bad in el.KEYTERM_BANNED_CHARS:
        assert el.keyterms_for([f"cm{bad}ux", "Herdr"]) == ["Herdr"], bad


def test_no_vocab_leaves_every_cache_path_unchanged():
    """The golden fixtures and every warm cache on disk live at these paths."""
    cache = Path("/tmp/cache")
    sha = "0123456789abcdef" * 4
    assert asr.asr_cache_path(cache, sha) == cache / "asr" / "0123456789abcdef.json"
    assert asr.asr_cache_path(cache, sha, vocab=[]) == cache / "asr" / "0123456789abcdef.json"
    assert asr.asr_cache_path(cache, sha, "elevenlabs") == \
        cache / "asr" / "elevenlabs" / "0123456789abcdef.json"
    named = asr.asr_cache_path(cache, sha, "elevenlabs", "scribe_v1")
    assert named.name.startswith("0123456789abcdef.") and named.name.count(".") == 2, named


def test_vocab_partitions_the_cache_by_the_exact_terms():
    cache = Path("/tmp/cache")
    sha = "0123456789abcdef" * 4
    plain = asr.asr_cache_path(cache, sha)
    one = asr.asr_cache_path(cache, sha, vocab=["cmux"])
    two = asr.asr_cache_path(cache, sha, vocab=["cmux", "Herdr"])
    assert plain != one != two and plain != two
    assert one.parent == plain.parent and one.name.startswith("0123456789abcdef.v")
    # the hints reach both engines as literal text, so order and casing both count
    assert asr.asr_cache_path(cache, sha, vocab=["Herdr", "cmux"]) != two
    assert asr.asr_cache_path(cache, sha, vocab=["CMUX", "HERDR"]) != two


def test_changed_vocab_retranscribes_and_the_same_vocab_reuses():
    calls = []

    def fake_raw(wav_path, prompt, model, trim_to):
        calls.append(prompt)
        return {"segments": [{"words": [
            {"word": "hi", "start": 0.1, "end": 0.4, "probability": 0.9}]}]}

    saved = (asr._raw_transcribe, asr.speech_regions, asr.last_speech_end)
    asr._raw_transcribe = fake_raw
    asr.speech_regions = lambda wav_path: [(0.0, 1.0)]
    asr.last_speech_end = lambda regions, fallback=1e9: 1.0
    try:
        with tempfile.TemporaryDirectory() as d:
            cache = Path(d) / "cache"
            asr.transcribe("1", "/m/1.wav", "shaA", "script", cache, vocab=["cmux"])
            assert len(calls) == 1, calls
            asr.transcribe("1", "/m/1.wav", "shaA", "script", cache, vocab=["cmux"])
            assert len(calls) == 1, "the same hints re-transcribed"
            asr.transcribe("1", "/m/1.wav", "shaA", "script", cache, vocab=["cmux", "Herdr"])
            assert len(calls) == 2, "edited hints served a stale transcript"
            asr.transcribe("1", "/m/1.wav", "shaA", "script", cache)
            assert len(calls) == 3, "clearing the hints served a hinted transcript"
    finally:
        asr._raw_transcribe, asr.speech_regions, asr.last_speech_end = saved
    # hints lead: Whisper weights the head of initial_prompt most
    assert calls[0] == "cmux script", calls[0]
    assert calls[1] == "cmux Herdr script", calls[1]
    assert calls[2] == "script", calls[2]


def test_elevenlabs_sends_keyterms_as_repeated_parts():
    sent = {}

    def fake_post(body, content_type, api_key, timeout):
        sent["body"] = body
        return b'{"words": [{"type": "word", "text": "hi", "start": 0.0, "end": 0.2}]}'

    saved = el._post
    el._post = fake_post
    try:
        with tempfile.NamedTemporaryFile(suffix=".wav") as f:
            f.write(b"RIFFfake"); f.flush()
            el.transcribe_words(f.name, "key", keyterms=["cmux", "Gray Cut"])
            with_terms = sent["body"].decode("utf-8", "replace")
            el.transcribe_words(f.name, "key", keyterms=[])
            without = sent["body"].decode("utf-8", "replace")
    finally:
        el._post = saved
    assert with_terms.count('name="keyterms"') == 2, with_terms
    assert "\r\n\r\ncmux\r\n" in with_terms and "\r\n\r\nGray Cut\r\n" in with_terms
    assert "keyterms" not in without, without


def test_rpc_takes_the_typed_blob_and_rejects_anything_else():
    """The app sends what the user typed, verbatim; the server does the splitting."""
    with tempfile.TemporaryDirectory() as d:
        take = Path(d) / "1.mp4"
        take.write_bytes(b"")
        server = Server(io.BytesIO())
        opened = server.m_project_open(
            {"project": str(Path(d) / "p"), "inputs": [str(take)],
             "vocabulary": "cmux, Herdr\ncmux"})
        assert opened["vocabulary"] == 2, opened

        for bad in (7, 0, False, None, [], ["cmux"], {"a": 1}):
            try:
                server.m_project_open({"project": str(Path(d) / "p"),
                                       "inputs": [str(take)], "vocabulary": bad})
            except RpcError:
                continue
            raise AssertionError(f"accepted {bad!r}")

def test_scripted_open_keeps_vocabulary_for_alignment():
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as directory:
        take = Path(directory) / '1.mp4'
        take.write_bytes(b'fixture')
        script = Path(directory) / 'script.md'
        script.write_text('Claude Code.')
        server = Server(io.BytesIO())
        server.m_project_open({'project': str(Path(directory) / 'p'), 'inputs': [str(take)],
                               'script': str(script), 'vocabulary': 'Claude Code; OpenSpec'})
        with patch('graycut.server.build_segments', side_effect=RuntimeError('captured')) as build:
            try:
                server._align()
            except RuntimeError as error:
                assert str(error) == 'captured'
        assert build.call_args.kwargs['vocab'] == ('Claude Code', 'OpenSpec')


def test_fresh_source_preparation_captures_dictionary_in_transcription_and_generation():
    import hashlib
    from unittest.mock import patch
    from graycut.models import Asset, SpokenToken
    from graycut.source import load_generation, _prepare_sources
    with tempfile.TemporaryDirectory() as project:
        take = Path(project) / 'take.mp4'
        take.write_bytes(b'fixture')
        asset = Asset('take', str(take), take.name, 3, '30/1', '30/1', 30,
                      32, 32, 16000, 1, hashlib.sha256(take.read_bytes()).hexdigest())
        vocabulary = ('Claude Code', 'OpenSpec')
        with patch('graycut.source.ingest', return_value=[asset]), \
                patch('graycut.source.transcribe', return_value=([SpokenToken(0, 'take', 1, 2, 'Claude', .9)], [[1, 2]])) as transcribe:
            generation = _prepare_sources([str(take)], project, 'local', None, vocabulary, lambda _: None)
        assert transcribe.call_args.args[-1] == vocabulary
        assert transcribe.call_args.kwargs['full_source'] is True
        assert load_generation(project, generation)[0]['vocabulary'] == list(vocabulary)



if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
