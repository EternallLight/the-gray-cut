"""Lexicon draft (Δ5): spoken variants for technical terms, cached as JSON so the
pipeline stays deterministic. Heuristic is the workhorse; `claude -p` is an
optional enrichment with a hard fallback (never required for a run)."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from .models import ScriptToken, normalize
from .numerals import take_number

_LETTER = {"a": "ay", "b": "bee", "c": "see", "d": "dee", "e": "ee", "f": "eff",
           "g": "gee", "h": "aitch", "i": "eye", "j": "jay", "k": "kay", "l": "el",
           "m": "em", "n": "en", "o": "oh", "p": "pee", "q": "cue", "r": "are",
           "s": "ess", "t": "tee", "u": "you", "v": "vee", "w": "double you",
           "x": "ex", "y": "why", "z": "zee"}

# Coined names ASR reliably mangles on this speaker's accent (phase-0 §3b).
_SEED = {"cmux": ["cloud", "see mux", "c mux"], "claude": ["cloud"]}


def _spell(s: str) -> str:
    return " ".join(_LETTER.get(c, c) for c in s.lower())


def is_technical(term: str) -> bool:
    return (normalize(term) in _SEED or any(c in term for c in "._/")
            or term.isupper() and term.isalpha() and 2 <= len(term) <= 5
            or any(c.isdigit() for c in term))


def _heuristic_variants(term: str) -> list[str]:
    v: set[str] = set(_SEED.get(normalize(term), []))
    parts = [p for p in term.split(".") if p]
    if "." in term and len(parts) >= 2:
        spelled = [_spell(p) if p.isalpha() and len(p) <= 3 else p for p in parts]
        v.update({" dot ".join(parts), " dot ".join(spelled),
                  " ".join(parts), " ".join(spelled)})
    if term.isupper() and term.isalpha() and 2 <= len(term) <= 5:
        v.update({" ".join(term.lower()), _spell(term)})
    low = term.lower()
    return sorted(x for x in v if x and x.lower() != low)


def _llm_variants(terms: list[str]) -> dict[str, list[str]]:
    """Best-effort `claude -p`; any failure -> {} (heuristic still applies)."""
    prompt = ("Return ONLY a JSON object mapping each term to a list of strings, "
              "each string being how the term sounds when spoken aloud as plain "
              "words (spell out symbols/letters). No prose. Terms: "
              + json.dumps(terms))
    try:
        r = subprocess.run(["claude", "-p", prompt, "--output-format", "text"],
                           capture_output=True, text=True, timeout=120)
        m = re.search(r"\{.*\}", r.stdout, re.S)
        data = json.loads(m.group()) if m else {}
        return {k: [str(x) for x in v] for k, v in data.items() if isinstance(v, list)}
    except Exception:
        return {}


def build_lexicon(tokens: list[ScriptToken], cache_path: Path,
                  use_llm: bool = False) -> dict[str, list[str]]:
    """Canonical-keyed {term: [spoken variants]}. Cached JSON (incl. a user's
    lexicon-editor changes) wins if present; a corrupt file rebuilds, never crashes."""
    from .store import atomic_write, load_json
    cached = load_json(cache_path)
    if cached is not None:
        return cached
    lex = draft_lexicon(tokens, use_llm=use_llm)
    atomic_write(cache_path, json.dumps(lex, indent=2, sort_keys=True) + "\n")
    return lex


def draft_lexicon(tokens: list[ScriptToken], use_llm: bool = False) -> dict[str, list[str]]:
    terms: dict[str, str] = {}      # canonical -> a display form
    for t in tokens:
        if is_technical(t.display):
            terms.setdefault(t.canonical, t.display)

    lex = {canon: _heuristic_variants(disp) for canon, disp in terms.items()}
    if use_llm:
        for term, variants in _llm_variants(sorted(set(terms.values()))).items():
            lex.setdefault(normalize(term), [])
            lex[normalize(term)] = sorted(set(lex[normalize(term)]) | set(variants))
    return {k: v for k, v in lex.items() if v}


def apply_lexicon(tokens: list[ScriptToken], lex: dict[str, list[str]]) -> None:
    by_key: dict[str, list[str]] = {}
    for term, variants in lex.items():
        num = take_number([term], 0)
        by_key.setdefault(num[1] if num else normalize(term), []).extend(variants)
    for t in tokens:
        for v in by_key.get(t.canonical, []):
            if v not in t.spoken_variants:
                t.spoken_variants.append(v)


def transcription_preview(project, inputs, media, engine, model, vocabulary, saved_source):
    from . import asr, ingest
    from .broll_media import _audio_timing, screencast_status
    from .broll_run import switched_off

    takes = set()
    if not saved_source:
        for path in dict.fromkeys(inputs):
            asset = ingest.external_asset(path, allow_audio=True)
            if asset.has_audio:
                stat = Path(asset.path).stat()
                paths = asr.asr_cache_paths(Path(project) / "cache", asset.sha256, engine, model, vocabulary,
                                            audio_timing=_audio_timing(asset.path, stat.st_size, stat.st_ctime_ns))
                if all(asr.load_asr_cache(path) is None for path in paths):
                    takes.add(paths[0])
    off = switched_off(project)
    statuses = [screencast_status(project, entry, engine, model, vocabulary)
                for entry in media if entry.role == 'screencast' and entry.asset.has_audio
                and entry.id not in off]
    screens = {status['cache_key'] for status in statuses if status['readiness'] == 'pending'}
    return {"engine": engine, "talking_head": len(takes), "screencasts": len(screens),
            "saved_talking_head": len(inputs) if saved_source else 0}


if __name__ == "__main__":
    # self-check: the phase-0 failure terms get the rescuing variants
    assert "cloud" in _heuristic_variants("cmux")
    assert "cloud dot em dee" in _heuristic_variants("cloud.md")
    assert "c l i" in _heuristic_variants("CLI")
    print("lexicon heuristics ok")
