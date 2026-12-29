"""Output QA: a defect census on a RENDERED cut (overnight follow-up, 2026-07-05).

Transcribes the rendered MP4 with hallucination-resistant chunked Whisper —
independent chunks split at VAD gaps (<=45s, force-split when a continuous region
offers no gap), EMPTY prompt each, no cross-chunk conditioning (whole-file Whisper
self-feeds repetition loops; measured: 230 junk words on gray-cat-os). Censuses
the transcript for missing script sentences (difflib-fuzzy: digits vs spelled
numbers must not read as missing), real repeats (the script is ground truth for
legitimacy, same rule as audit.repeated_runs), and long silences — including a
trailing one. Read-only over a finished render; never edits anything (D4).

The QA model is pinned to TURBO: the cache is keyed by mp4 sha alone, which is
only sound with exactly one model, and the overnight numbers are calibrated to it.

Pure functions over plain dicts up top (unit-test without ASR); run_qa is the
orchestrator: stamp check -> cached chunked transcript -> report -> qa_report.json."""
from __future__ import annotations

import json
import math
import os
from difflib import SequenceMatcher
from pathlib import Path

from .cancel import CancelToken
from .export_xmeml import TIMEBASE
from .models import speech_segments
from .sequences import MAIN, QA_REPORT, sequence_path
from .store import atomic_write, load_json
from .timeutil import snap

CHUNK_MAX_S = 45.0        # max independent-transcription chunk (qa2-proven)
SILENCE_MIN_S = 0.9       # output silence long enough to flag
FUZZY_MIN = 0.66          # difflib ratio: sentence counts as spoken (qa2-proven)
GRAM_N = 4                # phrase-repeat n-gram
REPEAT_WINDOW_S = 15.0    # two occurrences within this = a repeat
LOOP_MAX_REPS = 3         # more consecutive reps of a 1-3 gram = hallucination loop


class QAStaleRender(RuntimeError):
    """The MP4 predates the current edit log — a census of it would lie."""


def _norm(w: str) -> str:
    return "".join(c for c in w.lower() if c.isalnum())


def chunk_bounds(regions, duration: float, max_s: float = CHUNK_MAX_S):
    """Chunk boundaries at VAD gaps, then force-split any chunk still longer than
    max_s into equal parts — a continuous speech region (or the silencedetect
    whole-file fallback, vad.py:44) offers no gap, and one long chunk would
    recreate the exact whole-file hallucination failure this exists to prevent.
    A forced split can clip one word at its boundary; that word appears once per
    side at worst — the accepted cost. Gap boundaries land 0.2s before a speech
    region so gap splits normally don't clip; when regions are packed tighter
    than the 1.0s minimum advance (bounds[-1] + 1.0 wins the max below) a gap
    boundary can still land inside speech — same accepted cost as a force split."""
    bounds = [0.0]
    for r0, r1 in regions:
        if r0 - bounds[-1] >= max_s or (r0 > bounds[-1] and r1 - bounds[-1] > max_s):
            bounds.append(max(bounds[-1] + 1.0, r0 - 0.2))
    bounds.append(max(duration, bounds[-1]))
    out = []
    for i in range(len(bounds) - 1):
        t0, t1 = bounds[i], bounds[i + 1]
        if t1 - t0 < 0.3:
            continue
        n = max(1, math.ceil((t1 - t0) / max_s))
        step = (t1 - t0) / n
        out.extend((t0 + j * step, t0 + (j + 1) * step) for j in range(n))
    return out


def collapse_loops(words):
    """Drop residual hallucination loops: > LOOP_MAX_REPS consecutive repeats of a
    1-3 gram keep one copy. Returns (clean_words, dropped_count)."""
    out, dropped, i = [], 0, 0
    while i < len(words):
        looped = False
        for g in (3, 2, 1):
            if i + 2 * g > len(words):
                continue
            a = [_norm(x["w"]) for x in words[i:i + g]]
            reps = 1
            while (i + (reps + 1) * g <= len(words)
                   and [_norm(x["w"]) for x in words[i + reps * g:i + (reps + 1) * g]] == a):
                reps += 1
            if reps > LOOP_MAX_REPS:
                out.extend(words[i:i + g])
                dropped += (reps - 1) * g
                i += reps * g
                looped = True
                break
        if not looped:
            out.append(words[i])
            i += 1
    return out, dropped


def script_gram_counts(spans, n: int = GRAM_N):
    """Normalized n-gram -> occurrences in the SCRIPT. The script is ground truth
    for repeat legitimacy (D1): a gram it repeats (a CTA) is never a defect."""
    counts: dict[tuple, int] = {}
    for sp in spans:
        toks = [_norm(t) for t in sp.text.split() if _norm(t)]
        for i in range(len(toks) - n + 1):
            g = tuple(toks[i:i + n])
            counts[g] = counts.get(g, 0) + 1
    return counts


def script_adjacent_doubles(spans) -> set[str]:
    """Normalized words the SCRIPT itself doubles back-to-back ("very very") — a
    consecutive repeat of one of these in the output is scripted, not a defect.
    (Cross-sentence doubles are the source audit's boundary_echoes territory.)"""
    out: set[str] = set()
    for sp in spans:
        toks = [_norm(t) for t in sp.text.split() if _norm(t)]
        out.update(a for a, b in zip(toks, toks[1:]) if a == b)
    return out


def census(words, regions, script_counts, script_doubles=frozenset(), duration=None,
           masked=()):
    """{'word-repeat': [{'t','word'}...], 'phrase-repeat': [{'t','run'}...],
    'silence': [[t,dur]...]} over output-clock words + VAD regions of the rendered
    audio. `duration` (output length in seconds) closes the trailing-silence blind
    spot; None skips that check (legacy cache entries without a duration).
    `masked` = External Clip timeline ranges [(t0,t1)...]: they carry no script
    speech, so a silent logo sting or its stray transcribed words must not read
    as defects — all three checks skip them."""
    if masked:
        words = [x for x in words
                 if not any(t0 <= (x["s"] + x["e"]) / 2 < t1 for t0, t1 in masked)]
    iss = {"word-repeat": [], "phrase-repeat": [], "silence": []}
    for i in range(1, len(words)):
        a, b = words[i - 1], words[i]
        na = _norm(a["w"])
        if na and na == _norm(b["w"]) and b["s"] - a["e"] < 1.0 \
                and na not in script_doubles:
            iss["word-repeat"].append({"t": round(a["s"], 1), "word": a["w"].strip()})
    seq = [_norm(x["w"]) for x in words]
    seen, hits = {}, set()   # hits keyed (t, gram): distinct grams in one 0.1s bucket both survive
    for i in range(len(seq) - GRAM_N + 1):
        key = tuple(seq[i:i + GRAM_N])
        if not all(key) or script_counts.get(key, 0) >= 2:
            continue
        if key in seen and words[i]["s"] - words[seen[key]]["s"] < REPEAT_WINDOW_S \
                and i - seen[key] >= GRAM_N:
            hits.add((round(words[seen[key]]["s"], 1), " ".join(
                x["w"] for x in words[seen[key]:seen[key] + GRAM_N])))
        # slide the anchor to the latest NON-overlapping occurrence so a third
        # repeat within the window of the second (but not the first) still flags;
        # overlapping shingles keep the anchor so a stutter run isn't self-matched
        if key not in seen or i - seen[key] >= GRAM_N:
            seen[key] = i
    iss["phrase-repeat"] = [{"t": t, "run": r} for t, r in sorted(hits)]
    gaps, prev = [], 0.0
    for r0, r1 in regions:
        if r0 > prev:
            gaps.append((prev, r0))
        prev = max(prev, r1)
    if duration is not None and duration > prev:
        gaps.append((prev, duration))
    for g0, g1 in gaps:
        pieces = [(g0, g1)]
        for m0, m1 in masked:
            pieces = [q for p0, p1 in pieces
                      for q in ((p0, min(p1, m0)), (max(p0, m1), p1)) if q[1] > q[0]]
        iss["silence"] += [[round(p0, 1), round(p1 - p0, 1)]
                           for p0, p1 in pieces if p1 - p0 > SILENCE_MIN_S]
    return iss


def coverage(spans, words, covered_span_ids):
    """Which timeline-covered script sentences are audible in the output. Fuzzy
    (difflib >= FUZZY_MIN over normalized tokens): digits vs spelled numbers and
    small mishears must not read as missing. Spans the timeline never covered are
    SKIPPED — they are already `uncovered` review items (no double-report)."""
    seq = [_norm(x["w"]) for x in words]
    tot = hit = 0
    missing = []
    for sp in spans:
        if sp.span_id not in covered_span_ids:
            continue
        toks = [_norm(t) for t in sp.text.split() if _norm(t)]
        if len(toks) < GRAM_N:
            continue
        tot += 1
        n, best = len(toks), 0.0
        starts = list(range(0, max(1, len(seq) - n + 1), max(1, n // 3)))
        if starts[-1] != max(0, len(seq) - n):     # coarse stride may overshoot the
            starts.append(max(0, len(seq) - n))    # tail window — sample it explicitly
        for i in starts:
            best = max(best, SequenceMatcher(None, toks, seq[i:i + n + 2]).ratio())
            if best >= FUZZY_MIN:
                break
        if best >= FUZZY_MIN:
            hit += 1
        else:
            missing.append({"span_id": sp.span_id, "text": sp.text[:90],
                            "best": round(best, 2)})
    return {"sentences": tot, "spoken_in_output": hit, "missing": missing}


def timeline_sig(segments, timebase: int = TIMEBASE, assets=None) -> str:
    """Content signature of the cut geometry: a QA report is valid only for the
    exact timeline that was rendered. Frame-snapped so it matches what rendered.
    With `assets`, each used file's content hash joins the rows, so replacing a
    file in place (path-stable asset id, new content) invalidates a stale render.
    Schema note: stamps written before hashes joined the rows read as stale once,
    costing one re-render after upgrade — intended, the old stamps can't vouch."""
    import hashlib
    rows = [(s.seg_id, s.asset_id, assets[s.asset_id].sha256 if assets else "",
             *snap(s.source_in_s, s.source_out_s, timebase))
            for s in segments]
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def _transcribe_chunked(mp4: str, sha: str, cache_dir: Path, log,
                        cancel: CancelToken) -> dict:
    """Chunked transcript of the mp4's audio, cached by the mp4's sha256 under
    cache/qa/ — its OWN namespace: the source-ASR cache (cache/asr/, keyed by take
    audio sha) must never see rendered-output entries. Reads through load_json
    (a torn entry is quarantined and recomputed) and writes through atomic_write —
    the same self-healing stance as the render clip cache. ffmpeg goes through
    cancel.run so a cancel kills it promptly; the per-chunk Whisper call itself is
    uninterruptible (seconds), so cancel.check() runs right before each one."""
    cache = cache_dir / "qa" / f"{sha[:16]}.json"
    cached = load_json(cache, default=None)
    if isinstance(cached, dict) and "words" in cached and "regions" in cached:
        return {"sha": sha, **cached}

    from .asr import TURBO, _raw_transcribe
    from .vad import _duration, speech_regions
    cache.parent.mkdir(parents=True, exist_ok=True)
    # pid-scoped temp names: a concurrent CLI `graycut qa` and app-driven qa.run on
    # the same project must not clobber each other's extraction mid-run (the JSON
    # cache itself is safe — atomic_write, identical content, last writer wins)
    wav = cache.parent / f"{sha[:16]}.{os.getpid()}.16k.wav"
    tmp = wav.with_suffix(".chunk.wav")
    try:
        cancel.run(["ffmpeg", "-y", "-v", "error", "-i", mp4, "-vn",
                    "-ac", "1", "-ar", "16000", str(wav)])
        regions = speech_regions(str(wav))
        duration = _duration(str(wav))
        chunks = chunk_bounds(regions, duration)
        words = []
        for i, (t0, t1) in enumerate(chunks):
            # "[i/N]" is the app's progress-bar fraction (chunks COMPLETED, hence
            # 0-based); the prose "chunk i+1/N" names the chunk being worked on
            log(f"[{i}/{len(chunks)}]       QA transcribe chunk {i + 1}/{len(chunks)}…")
            cancel.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t0:.2f}",
                        "-t", f"{t1 - t0:.2f}", "-i", str(wav),
                        "-ac", "1", "-ar", "16000", str(tmp)])
            cancel.check()
            raw = _raw_transcribe(str(tmp), prompt="", model=TURBO, trim_to=None)
            for seg in raw["segments"]:
                for x in seg.get("words", []):
                    words.append({"w": x["word"].strip(), "s": float(x["start"]) + t0,
                                  "e": float(x["end"]) + t0})
        log(f"[{len(chunks)}/{len(chunks)}]       QA transcription done…")
        atomic_write(cache, {"regions": regions, "words": words, "duration": duration})
        return {"sha": sha, "regions": regions, "words": words, "duration": duration}
    finally:
        wav.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)


def run_qa(mp4: str, spans, segments, project: str, assets=None, log=print,
           cancel: CancelToken | None = None, require_stamp: bool = True, sequence: str = MAIN) -> dict:
    """Census the rendered mp4 against the CURRENT segments — all checks land
    BEFORE any transcription. A stamp naming this mp4 but an older geometry means
    the edit log moved on since the render: refuse (a census of it would lie).
    No stamp / a stamp for a different file also refuses under require_stamp (the
    app/RPC default — nothing vouches the file matches this project); the CLI's
    --allow-unverified maps to require_stamp=False, which proceeds with the report
    marked stamp_verified=false (review collapses it to a qa-stale warning)."""
    from .ingest import _sha256
    proj = Path(project)
    sha = _sha256(Path(mp4))
    stamp = load_json(proj / "render_stamp.json", default=None)
    # sign at the stamp's recorded timebase: a render at a non-default timebase
    # must not read as "stale" purely because we re-signed at TIMEBASE
    tb = stamp.get("timebase", TIMEBASE) if isinstance(stamp, dict) else TIMEBASE
    sig = timeline_sig(segments, tb, assets)
    matches = isinstance(stamp, dict) and stamp.get("mp4_sha") == sha
    if matches and stamp.get("timeline_sig") != sig:
        raise QAStaleRender("this render predates your current edits — "
                            "re-render the MP4, then run Output QA")
    if not matches and require_stamp:
        raise QAStaleRender("no render stamp matches this MP4 — re-render it, or "
                            "use --allow-unverified for a pre-stamp/external render")
    stamp_verified = matches
    data = _transcribe_chunked(mp4, sha, proj / "cache", log, cancel or CancelToken())
    words, dropped = collapse_loops(data["words"])
    log(f"      QA census: {len(words)} words"
        f"{f' ({dropped} hallucination-loop words dropped)' if dropped else ''}…")
    masked, cursor = [], 0
    for s in segments:
        in_f, out_f = snap(s.source_in_s, s.source_out_s, tb)
        if s.kind == "external":
            masked.append((cursor / tb, (cursor + out_f - in_f) / tb))
        cursor += out_f - in_f
    # coverage must never see words spoken INSIDE an external clip: its dialogue
    # could fuzzy-match a scripted sentence and falsely read as "spoken in output"
    speech_words = [w for w in words
                    if not any(m0 <= (w["s"] + w["e"]) / 2 < m1 for m0, m1 in masked)]
    report = {
        "mp4": mp4, "mp4_sha": sha, "timeline_sig": sig, "timebase": tb,
        "stamp_verified": stamp_verified,
        "qa_words": len(words), "loop_words_dropped": dropped,
        "census": census(words, data["regions"], script_gram_counts(spans),
                         script_adjacent_doubles(spans), data.get("duration"), masked),
        "coverage": coverage(spans, speech_words,
                             {s.span_id for s in speech_segments(segments)}),
    }
    atomic_write(sequence_path(proj, sequence, QA_REPORT), report)
    return report


if __name__ == "__main__":               # self-check: no fixtures, no framework
    ws = [{"w": x, "s": i * 0.3, "e": i * 0.3 + 0.2} for i, x in
          enumerate("a a a a a done".split())]
    clean, dropped = collapse_loops(ws)
    assert [x["w"] for x in clean] == ["a", "done"] and dropped == 4
    assert all(b1 - b0 <= 45.0 + 1e-6 for b0, b1 in chunk_bounds([(0.0, 120.0)], 120.0))
    assert chunk_bounds([], 10.0) == [(0.0, 10.0)]
    from types import SimpleNamespace
    sp = [SimpleNamespace(span_id=0, text="if you want to trade if you want to win"),
          SimpleNamespace(span_id=1, text="a very very good one")]
    assert script_gram_counts(sp)[("if", "you", "want", "to")] == 2
    assert script_adjacent_doubles(sp) == {"very"}
    dup = [{"w": "very", "s": 0.0, "e": 0.2}, {"w": "very", "s": 0.4, "e": 0.6}]
    assert census(dup, [(0.0, 1.0)], {}, {"very"}, 1.0)["word-repeat"] == []
    print("qa self-check ok")
