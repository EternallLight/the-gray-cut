"""MFA precision-alignment adapter (Δ2 / D13, Oracle Stage G).

Refines cut boundaries on SELECTED spans only, using Montreal Forced Aligner in
its OWN conda env (the graycut engine venv has no MFA). Everything here is
best-effort: if the env, models, or an individual span alignment is missing or
fails, we keep the Whisper timestamps + wider handles. The pipeline NEVER
hard-requires MFA.

Determinism (D6): refined (in,out) per span are cached to JSON, so warm re-runs
are byte-identical without invoking MFA.

Env creation (documented, run once):
    mamba create -n graycut-mfa -c conda-forge montreal-forced-aligner=3.3.9
    conda activate graycut-mfa
    mfa model download acoustic english_us_arpa
    mfa model download dictionary english_us_arpa
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import wave
from pathlib import Path

from .store import atomic_write
from .models import Asset, EditSegment, Sentence, ScriptToken
from .trim import _butted

MFA_BIN = str(Path.home() / "miniforge3/envs/graycut-mfa/bin/mfa")
_MFA_HOME = Path.home() / "Documents/MFA/pretrained_models"
BASE_DICT = _MFA_HOME / "dictionary/english_us_arpa.dict"
ACOUSTIC = "english_us_arpa"
MFA_HANDLE_MS = 60          # tiny handle around the precise word boundary


def available(env_bin: str = MFA_BIN) -> tuple[bool, str]:
    if not Path(env_bin).exists():
        return False, f"mfa binary not found ({env_bin})"
    if not BASE_DICT.exists() or not (_MFA_HOME / "acoustic/english_us_arpa.zip").exists():
        return False, "english_us_arpa acoustic/dictionary model not downloaded"
    return True, "ok"


def _word_for_mfa(t: ScriptToken) -> str:
    """A dictionary-friendly spoken form: expand jargon/numerals to their spoken
    variant words so the transcript stays in-vocabulary; else the plain word
    (display keeps apostrophes so contractions like "don't" stay in-dict)."""
    if t.spoken_variants:
        alpha = [v for v in t.spoken_variants if all(c.isalpha() or c.isspace() for c in v)]
        if alpha:
            return alpha[0]
    return t.display.lower()


def _phones(base_line: str) -> str:
    return base_line.rstrip("\n").split("\t")[-1].strip()


def build_custom_dict(lexicon: dict[str, list[str]], out_path: Path) -> None:
    """Custom pronunciation dictionary = base english_us_arpa + project-lexicon
    entries (accent handling): borrow the phones of a jargon term's single-word
    spoken variant (e.g. cmux -> phones of 'cloud')."""
    if out_path.exists():
        return
    base = BASE_DICT.read_text().splitlines(keepends=True)
    pron: dict[str, str] = {}
    for line in base:
        w = line.split("\t", 1)[0]
        pron.setdefault(w.lower(), _phones(line))
    extra = []
    for canon, variants in lexicon.items():
        if canon in pron:
            continue
        donor = next((v for v in variants if v in pron), None)  # single-word variant in base dict
        if donor:
            extra.append(f"{canon}\t{pron[donor]}\n")
    atomic_write(out_path, "".join(base) + "".join(extra))


def _slice_wav(src_wav: str, t0: float, t1: float, dst: Path) -> None:
    with wave.open(src_wav, "rb") as wf:
        sr, n = wf.getframerate(), wf.getnframes()
        a = max(0, int(t0 * sr)); b = min(n, int(t1 * sr))
        wf.setpos(a)
        frames = wf.readframes(b - a)
        params = wf.getparams()
    with wave.open(str(dst), "wb") as out:
        out.setparams(params)
        out.writeframes(frames)


_INTERVAL = re.compile(r"intervals \[\d+\]:\s*xmin = ([\d.]+)\s*xmax = ([\d.]+)\s*text = \"([^\"]*)\"")
_NONWORD = {"", "sil", "sp", "spn", "<eps>"}


def _parse_textgrid(path: Path) -> tuple[float, float] | None:
    """(first_word_start, last_word_end) from the words tier; None if empty."""
    text = path.read_text()
    m = re.search(r'name = "words".*?(?=item \[\d+\]:|$)', text, re.S)
    tier = m.group(0) if m else text
    words = [(float(a), float(b)) for a, b, t in _INTERVAL.findall(tier)
             if t.strip().lower() not in _NONWORD]
    return (words[0][0], words[-1][1]) if words else None


def refine(segments: list[EditSegment], assets: dict[str, Asset],
           span_by_id: dict[int, Sentence], tokens: list[ScriptToken],
           lexicon: dict[str, list[str]], cache_dir: Path,
           env_bin: str = MFA_BIN, log=print) -> dict:
    """Tighten source_in/out of selected segments to MFA word boundaries.
    Returns a stats dict (median |shift| ms, counts, fallback reason)."""
    cache_path = cache_dir / "mfa" / "aligncache.json"
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}

    def key(seg: EditSegment, text: str) -> str:
        raw = f"{assets[seg.asset_id].sha256[:16]}|{seg.source_in_s:.3f}|{seg.source_out_s:.3f}|{text}"
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    texts = {}
    for seg in segments:
        span = span_by_id[seg.span_id]
        texts[id(seg)] = " ".join(_word_for_mfa(t) for t in tokens[span.lo:span.hi]).strip()

    todo = [s for s in segments if key(s, texts[id(s)]) not in cache]
    ok, reason = available(env_bin)
    if todo and not ok:
        log(f"      MFA unavailable ({reason}) — keeping Whisper boundaries + wider handles")
    elif todo:
        aligned = _run_mfa(todo, texts, assets, lexicon, cache_dir, env_bin, key, log)
        cache.update(aligned)
        atomic_write(cache_path, json.dumps(cache, indent=2, sort_keys=True))

    butted = {k for k, (a, b) in enumerate(zip(segments, segments[1:])) if _butted(a, b)}
    shifts_in, shifts_out, refined = [], [], 0
    for k, seg in enumerate(segments):
        hit = cache.get(key(seg, texts[id(seg)]))
        if not hit:
            continue
        new_in = seg.source_in_s if k - 1 in butted else hit["in"]
        new_out = seg.source_out_s if k in butted else hit["out"]
        shifts_in.append(abs(new_in - seg.source_in_s))
        shifts_out.append(abs(new_out - seg.source_out_s))
        seg.source_in_s, seg.source_out_s = new_in, new_out
        seg.boundary_source = "mfa"
        refined += 1

    def med(xs):
        xs = sorted(xs)
        return round(1000 * (xs[len(xs) // 2] if xs else 0.0), 1)   # ms

    return {"used": refined > 0, "reason": reason if refined == 0 else "ok",
            "spans_refined": refined, "spans_total": len(segments),
            "median_in_shift_ms": med(shifts_in), "median_out_shift_ms": med(shifts_out),
            "median_shift_ms": med(shifts_in + shifts_out)}


def _run_mfa(segs, texts, assets, lexicon, cache_dir, env_bin, key, log) -> dict:
    corpus = cache_dir / "mfa" / "corpus"
    out_dir = cache_dir / "mfa" / "aligned"
    for d in (corpus, out_dir):
        d.mkdir(parents=True, exist_ok=True)
    names = {}
    for i, seg in enumerate(segs):
        name = f"seg_{i:04d}"
        names[name] = seg
        _slice_wav(assets[seg.asset_id].wav_path, seg.source_in_s, seg.source_out_s,
                   corpus / f"{name}.wav")
        (corpus / f"{name}.lab").write_text(texts[id(seg)] + "\n")

    custom = cache_dir / "mfa" / "custom.dict"
    build_custom_dict(lexicon, custom)
    log(f"      MFA aligning {len(segs)} selected span(s) (own conda env)…")
    # MFA shells out to Kaldi binaries living beside the mfa entrypoint — put the
    # env's bin dir on PATH so they resolve without a full `conda activate`.
    env = {**os.environ, "PATH": f"{Path(env_bin).parent}{os.pathsep}{os.environ['PATH']}"}
    r = subprocess.run(
        [env_bin, "align", "--clean", "--quiet", "--single_speaker",
         str(corpus), str(custom), ACOUSTIC, str(out_dir)],
        capture_output=True, text=True, env=env)
    if r.returncode != 0:
        log(f"      MFA align failed (rc={r.returncode}) — Whisper boundaries kept. "
            f"{r.stderr.strip()[-200:]}")
        return {}

    aligned = {}
    for name, seg in names.items():
        tg = out_dir / f"{name}.TextGrid"
        bounds = _parse_textgrid(tg) if tg.exists() else None
        if not bounds:
            continue
        h = MFA_HANDLE_MS / 1000
        new_in = round(max(0.0, seg.source_in_s + bounds[0] - h), 3)
        new_out = round(seg.source_in_s + bounds[1] + h, 3)
        aligned[key(seg, texts[id(seg)])] = {"in": new_in, "out": new_out}
    log(f"      MFA refined {len(aligned)}/{len(segs)} span boundaries")
    return aligned
