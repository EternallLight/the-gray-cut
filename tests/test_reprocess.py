"""Cached reprocessing — precise, hash-keyed invalidation (Phase 7, D6/D13).

The load-bearing property: ASR (the expensive stage) is cached by the AUDIO
sha256 alone. So the three edits the task names fall out structurally —

  - add a take   -> only the new take's sha is uncached -> only it re-transcribes;
  - edit script  -> audio unchanged -> ASR REUSED (the script is applied
                    downstream in the reconciler, D1/D2); only reconcile/select/
                    trim (all uncached) re-run;
  - edit lexicon -> same: the lexicon feeds the reconciler's match forms, not the
                    ASR prompt, so ASR is reused and reconcile re-runs.

The one deliberate exception is the hand-typed vocabulary hints, which DO join
the key — pinned in test_vocabulary.py.

Proven here by counting real _raw_transcribe calls (no media, no MLX). The cut
geometry over real footage is pinned separately by test_golden; edits re-applying
on top of a reprocess is pinned by test_edits.

    uv run python tests/test_reprocess.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut import asr


def _install_fake_asr(monkey_counter: list[int]):
    """Replace the MLX call + VAD with cheap fakes; count real transcriptions."""
    def fake_raw(wav_path, prompt, model, trim_to):
        monkey_counter[0] += 1
        return {"segments": [{"words": [
            {"word": "hello", "start": 0.1, "end": 0.4, "probability": 0.9},
            {"word": "world", "start": 0.5, "end": 0.8, "probability": 0.9},
        ]}]}
    asr._raw_transcribe = fake_raw
    asr.speech_regions = lambda wav_path: [(0.0, 1.0)]
    asr.last_speech_end = lambda regions, fallback=1e9: 1.0


def test_asr_hash_keyed_reuse_and_new_take_invalidation():
    calls = [0]
    _install_fake_asr(calls)
    with tempfile.TemporaryDirectory() as d:
        cache = Path(d) / "cache"

        # take A, first run -> transcribes
        asr.transcribe("1", "/m/1.wav", "shaA", "prompt one", cache)
        assert calls[0] == 1, calls

        # take A again, SAME sha -> warm cache reuse, no re-transcribe
        asr.transcribe("1", "/m/1.wav", "shaA", "prompt one", cache)
        assert calls[0] == 1, "warm run re-transcribed"

        # SAME sha, DIFFERENT prompt (an edited script / lexicon) -> still reused:
        # the prompt is a soft bias, not part of the key. This IS the "script edit
        # reuses ASR" guarantee, proven at the cache boundary.
        asr.transcribe("1", "/m/1.wav", "shaA", "a totally different prompt", cache)
        assert calls[0] == 1, "a prompt change (edited script) wrongly busted the ASR cache"

        # a NEW take (new sha) -> exactly one new transcription; A stays cached
        asr.transcribe("2", "/m/2.wav", "shaB", "prompt one", cache)
        assert calls[0] == 2, "adding a take did not transcribe exactly the new take"
        asr.transcribe("1", "/m/1.wav", "shaA", "prompt one", cache)
        assert calls[0] == 2, "existing take re-transcribed after a take was added"


def test_asr_cache_file_is_per_sha():
    calls = [0]
    _install_fake_asr(calls)
    with tempfile.TemporaryDirectory() as d:
        cache = Path(d) / "cache"
        asr.transcribe("1", "/m/1.wav", "0123456789abcdef0000", "p", cache)
        asr.transcribe("2", "/m/2.wav", "fedcba98765432100000", "p", cache)
        names = sorted(p.name for p in (cache / "asr").glob("*.json"))
        assert names == ["0123456789abcdef.json", "fedcba9876543210.json"], names


def test_lexicon_edit_is_honored_and_feeds_reconciler():
    """A saved lexicon edit is read back by build_lexicon (cached file wins, not a
    heuristic rebuild) and flows into a token's match_forms — the reconciler input.
    It never touches the ASR prompt, so no ASR cache is invalidated (proven above)."""
    import tempfile
    from pathlib import Path

    from graycut.lexicon import apply_lexicon, build_lexicon
    from graycut.models import ScriptToken
    from graycut.store import atomic_write

    with tempfile.TemporaryDirectory() as d:
        lex_path = Path(d) / "lexicon.json"
        atomic_write(lex_path, {"cmux": ["cloud", "see mux", "sea mux"]})   # a user's edit
        tok = ScriptToken(idx=0, section_idx=0, sent_idx=0, original="cmux",
                          canonical="cmux", display="cmux")

        lex = build_lexicon([tok], lex_path)                  # cached edit wins, not rebuilt
        assert lex == {"cmux": ["cloud", "see mux", "sea mux"]}, lex
        apply_lexicon([tok], lex)
        forms = [" ".join(f) for f in tok.match_forms]
        assert "sea mux" in forms, forms                      # the edited variant reaches matching


def test_hand_typed_lexicon_keys_reach_their_tokens():
    from graycut.lexicon import apply_lexicon
    from graycut.script_norm import normalize_script

    _, tokens = normalize_script("Whiskers wrote cloud.md with cmux. Version 2.0 has 20 users.")
    apply_lexicon(tokens, {"Whiskers": ["whisk hers"], "cloud.md": ["cloud dot md"],
                           "CMux": ["see mux", "c mux"], "cmux": ["c mux", "sea mux"],
                           "2.0": ["two dot oh"]})
    variants = {t.display: t.spoken_variants for t in tokens}
    assert variants["Whiskers"] == ["whisk hers"], variants
    assert variants["cloud.md"] == ["cloud dot md"], variants
    assert sorted(variants["cmux"]) == ["c mux", "sea mux", "see mux"], variants
    assert "two dot oh" in variants["2.0"], variants
    assert variants["20"] == ["twenty"], variants


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
