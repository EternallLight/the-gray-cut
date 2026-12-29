"""Score the auto-cut against a human Premiere edit (reference xmeml).

The reference edit reflects the editor's TASTE, not correctness — so this scores
similarity, it never passes/fails (see the regression hook: informational only).
Three views plus one headline scalar:

  - kept-source diff: seconds the engine keeps that the human cut (engine-only)
    and seconds the human keeps that the engine cut (reference-only), per source.
  - take-choice agreement: fraction of reference clips whose engine counterpart
    covers the same source region (overlap >=50%) vs a different take/region.
  - boundary deltas: head/tail (engine edge - reference edge) where matched edges
    fall within 1.5s, median + quartiles, split by boundary class (sentence vs
    paragraph end, derived from the script spans).
  - headline: total mismatched seconds = engine-only + reference-only (last line).

Clock: reference source frames are read at the sequence timebase (30) as exact
frames/30 — the engine's golden stores raw Whisper seconds on the same exact-30
clock, so the two are directly comparable (and 30 reproduces the human's measured
12.2 min to the decimal; the per-file 29/30 ntsc flags are Premiere rounding of
the ~29.999 avg fps and would inject a fake engine-vs-reference drift)."""
from __future__ import annotations

import hashlib
import json
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from statistics import median

MATCH_WINDOW_S = 1.5     # a head/tail edge pair this close counts as "the same boundary"
SAME_REGION_FRAC = 0.5   # overlap >= half the clip => same take/region, not a different read


def verify_media_once(run_dir: Path, entries: list[dict], label: str) -> str | None:
    """Verify each take's CONTENT matches its manifest sha256 — stream-hashed
    once, then re-trusted while (size, mtime_ns) are unchanged, via
    <run_dir>/media_verified.json (gitignored, derived). THE single copy of the
    verify-once contract, shared by tests/test_golden.py and
    evals/take_agreement.py — the golden fixtures share one media_verified.json
    per run dir. Needed because ingest re-hashes real bytes and asr keys by that
    sha while the 16k WAV is cached by filename stem and never refreshed: a
    same-size replacement would silently pair a stale WAV with a fresh cold
    transcription. Returns a skip reason or None."""
    vpath = run_dir / "media_verified.json"
    try:
        cache = json.loads(vpath.read_text()) if vpath.exists() else {}
    except ValueError:
        cache = {}
    dirty = False
    for e in entries:
        p = Path(e["path"])
        st = p.stat()
        rec = cache.get(e["path"])
        if rec and rec.get("size") == st.st_size and rec.get("mtime_ns") == st.st_mtime_ns:
            sha = rec["sha256"]
        else:
            h = hashlib.sha256()
            with p.open("rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            sha = h.hexdigest()
            cache[e["path"]] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": sha}
            dirty = True
        if sha != e["sha256"]:
            return (f"{label}: {e['filename']} content sha {sha[:16]} != manifest "
                    f"{e['sha256'][:16]} — media replaced/re-exported; regenerate the "
                    f"manifest, reseed, and delete stale cache/audio WAVs before "
                    f"trusting goldens")
    if dirty:
        vpath.parent.mkdir(parents=True, exist_ok=True)
        vpath.write_text(json.dumps(cache, indent=2) + "\n")
    return None


@dataclass(frozen=True)
class Clip:
    """A kept source interval (seconds) on one asset."""
    asset_id: str
    in_s: float
    out_s: float

    @property
    def dur(self) -> float:
        return self.out_s - self.in_s


# ---- interval math (pure) -------------------------------------------------

def _merge(ivals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Sorted, disjoint union of [start, end) intervals."""
    out: list[tuple[float, float]] = []
    for a, b in sorted(i for i in ivals if i[1] > i[0]):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _union_len(ivals: list[tuple[float, float]]) -> float:
    return sum(b - a for a, b in _merge(ivals))


def _subtract_len(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> float:
    """Length of union(a) minus union(b) (seconds only in `a`)."""
    return _union_len(a) - _overlap_total(_merge(a), _merge(b))


def _overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def _overlap_total(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> float:
    return sum(_overlap(*x, *y) for x in a for y in b)


def _by_asset(clips) -> dict[str, list[tuple[float, float]]]:
    d: dict[str, list[tuple[float, float]]] = {}
    for c in clips:
        d.setdefault(c.asset_id, []).append((c.in_s, c.out_s))
    return d


def _quartiles(xs: list[float]) -> dict:
    if not xs:
        return {"n": 0}
    s = sorted(xs)
    lo = s[: len(s) // 2]
    hi = s[(len(s) + 1) // 2:]
    return {
        "n": len(s),
        "median_ms": round(median(s) * 1000, 1),
        "mean_ms": round(sum(s) / len(s) * 1000, 1),
        "q1_ms": round(median(lo) * 1000, 1) if lo else round(median(s) * 1000, 1),
        "q3_ms": round(median(hi) * 1000, 1) if hi else round(median(s) * 1000, 1),
    }


# ---- reference xmeml parsing ---------------------------------------------

def parse_reference_xml(path: str, timebase: int | None = None) -> list[Clip]:
    """Video-track clipitems -> kept source intervals. Filename `N.mp4` maps to
    engine asset id `N` (ingest uses the file stem). Source in/out frames are read
    at the sequence timebase (default: the sequence's own <rate><timebase>)."""
    root = ET.parse(path).getroot()
    seq = root.find("sequence") if root.tag == "xmeml" else root
    if timebase is None:
        tb = seq.findtext("rate/timebase")
        timebase = int(tb) if tb else 30
    fps = float(timebase)
    clips: list[Clip] = []
    for track in seq.findall("media/video/track"):
        for c in track.findall("clipitem"):
            name = c.findtext("name") or (c.find("file/name") is not None and c.findtext("file/name")) or ""
            in_f, out_f = c.findtext("in"), c.findtext("out")
            if not name or in_f is None or out_f is None:
                continue
            asset_id = Path(name).stem
            clips.append(Clip(asset_id, int(in_f) / fps, int(out_f) / fps))
    return clips


# ---- engine intervals -----------------------------------------------------

def load_golden_segments(path: str) -> list[tuple[str, int, float, float]]:
    """(asset_id, span_id, in_s, out_s) rows from a committed golden_segments.json."""
    data = json.loads(Path(path).read_text())
    return [(s["asset_id"], s["span_id"], s["source_in_s"], s["source_out_s"])
            for s in data["segments"]]


def segments_to_rows(segments) -> list[tuple[str, int, float, float]]:
    """Same rows from live EditSegments (build_segments output)."""
    return [(s.asset_id, s.span_id, s.source_in_s, s.source_out_s) for s in segments]


def span_classes_from_script(script_path: str) -> dict[int, bool]:
    """{span_id: para_end} from the normalized script (boundary-class source)."""
    from .script_norm import normalize_script
    spans, _ = normalize_script(Path(script_path).read_text())
    return {s.span_id: s.para_end for s in spans}


# ---- the three views ------------------------------------------------------

def kept_source_diff(ref: list[Clip], eng_rows) -> dict:
    ref_by = _by_asset(ref)
    eng_by: dict[str, list[tuple[float, float]]] = {}
    for asset_id, _sp, in_s, out_s in eng_rows:
        eng_by.setdefault(asset_id, []).append((in_s, out_s))
    assets = set(ref_by) | set(eng_by)
    engine_only = sum(_subtract_len(eng_by.get(a, []), ref_by.get(a, [])) for a in assets)
    reference_only = sum(_subtract_len(ref_by.get(a, []), eng_by.get(a, [])) for a in assets)
    return {
        "engine_kept_s": round(sum(_union_len(v) for v in eng_by.values()), 1),
        "reference_kept_s": round(sum(_union_len(v) for v in ref_by.values()), 1),
        "engine_only_s": round(engine_only, 1),
        "reference_only_s": round(reference_only, 1),
    }


def take_choice_agreement(ref: list[Clip], eng_rows) -> dict:
    eng_by: dict[str, list[tuple[float, float]]] = {}
    for asset_id, _sp, in_s, out_s in eng_rows:
        eng_by.setdefault(asset_id, []).append((in_s, out_s))
    eng_by = {a: _merge(v) for a, v in eng_by.items()}
    agree = 0
    disagreements: list[dict] = []
    for c in ref:
        cover = _overlap_total([(c.in_s, c.out_s)], eng_by.get(c.asset_id, []))
        if c.dur > 0 and cover >= SAME_REGION_FRAC * c.dur:
            agree += 1
        else:
            disagreements.append({"asset": c.asset_id, "in_s": round(c.in_s, 2),
                                  "out_s": round(c.out_s, 2), "covered_frac": round(cover / c.dur, 2) if c.dur else 0.0})
    n = len(ref)
    return {"reference_clips": n, "agree": agree,
            "agreement_frac": round(agree / n, 3) if n else 0.0,
            "disagreements": disagreements}


def boundary_deltas(ref: list[Clip], eng_rows, span_para_end: dict[int, bool] | None) -> dict:
    """For each reference clip, the signed distance (engine - reference) from its head
    to the NEAREST engine segment head on the same asset, and from its tail to the
    nearest engine tail, each kept only when within 1.5s (a matched boundary). Class
    of a delta = the para_end of the matched engine segment's span (sentence vs
    paragraph end). A reference clip whose take the engine dropped or chose elsewhere
    simply has no engine edge within 1.5s and contributes nothing — so the deltas
    describe only where both agreed on the read, which is exactly what the tail
    handles (POST_PERIOD_MS / POST_PARAGRAPH_MS) govern."""
    eng_by: dict[str, list[tuple[float, float, int]]] = {}   # (in, out, span_id)
    for asset_id, span_id, in_s, out_s in eng_rows:
        eng_by.setdefault(asset_id, []).append((in_s, out_s, span_id))
    heads: list[tuple[float, bool | None]] = []
    tails: list[tuple[float, bool | None]] = []

    def cls(span_id: int) -> bool | None:
        return None if span_para_end is None else span_para_end.get(span_id)

    for c in ref:
        cand = eng_by.get(c.asset_id)
        if not cand:
            continue
        eh = min(cand, key=lambda e: abs(e[0] - c.in_s))
        if abs(eh[0] - c.in_s) <= MATCH_WINDOW_S:
            heads.append((eh[0] - c.in_s, cls(eh[2])))
        et = min(cand, key=lambda e: abs(e[1] - c.out_s))
        if abs(et[1] - c.out_s) <= MATCH_WINDOW_S:
            tails.append((et[1] - c.out_s, cls(et[2])))
    return {"head": _split_by_class(heads), "tail": _split_by_class(tails)}


def _split_by_class(pairs: list[tuple[float, bool | None]]) -> dict:
    allv = [d for d, _ in pairs]
    out = {"all": _quartiles(allv)}
    if any(cls is not None for _, cls in pairs):
        out["sentence"] = _quartiles([d for d, cls in pairs if cls is False])
        out["paragraph"] = _quartiles([d for d, cls in pairs if cls is True])
    return out


def score(ref: list[Clip], eng_rows, span_para_end: dict[int, bool] | None = None) -> dict:
    """Full benchmark report dict. `eng_rows` = (asset_id, span_id, in_s, out_s) rows
    from either load_golden_segments or segments_to_rows."""
    kept = kept_source_diff(ref, eng_rows)
    agree = take_choice_agreement(ref, eng_rows)
    bounds = boundary_deltas(ref, eng_rows, span_para_end)
    headline = round(kept["engine_only_s"] + kept["reference_only_s"], 1)
    return {"kept_source": kept, "take_choice": agree, "boundary_deltas": bounds,
            "mismatched_seconds": headline}


# ---- rendering / CLI ------------------------------------------------------

def format_report(rep: dict) -> str:
    k, tc, bd = rep["kept_source"], rep["take_choice"], rep["boundary_deltas"]
    L = []
    L.append("kept-source diff:")
    L.append(f"  engine kept {k['engine_kept_s']}s ({k['engine_kept_s']/60:.1f} min) vs "
             f"reference {k['reference_kept_s']}s ({k['reference_kept_s']/60:.1f} min)")
    L.append(f"  engine-only (kept, human cut):    {k['engine_only_s']}s")
    L.append(f"  reference-only (cut, human kept): {k['reference_only_s']}s")
    L.append(f"take-choice agreement: {tc['agree']}/{tc['reference_clips']} "
             f"reference clips = {tc['agreement_frac']:.1%} same take/region")

    def line(tag, q):
        if not q.get("n"):
            return f"    {tag}: n=0"
        return (f"    {tag}: n={q['n']}  median {q['median_ms']:+.0f}ms  "
                f"mean {q['mean_ms']:+.0f}ms  IQR [{q['q1_ms']:+.0f}, {q['q3_ms']:+.0f}]ms")
    for edge in ("head", "tail"):
        L.append(f"boundary {edge} deltas (engine - reference):")
        L.append(line("all", bd[edge]["all"]))
        if "sentence" in bd[edge]:
            L.append(line("sentence-end", bd[edge]["sentence"]))
            L.append(line("paragraph-end", bd[edge]["paragraph"]))
    L.append(f"HEADLINE mismatched seconds (engine-only + reference-only): {rep['mismatched_seconds']}s")
    return "\n".join(L)


def run_cli(reference: str, golden: str | None, script: str | None,
            project: str | None, inputs: list[str] | None, log=print) -> dict:
    ref = parse_reference_xml(reference)
    span_cls = span_classes_from_script(script) if script and Path(script).exists() else None
    if project and inputs:
        from .pipeline import build_segments
        _st, segments, _sbi, _mfa, _f = build_segments(script, inputs, project, log=lambda *a: None)
        rows = segments_to_rows(segments)
    else:
        rows = load_golden_segments(golden or str(
            Path(__file__).resolve().parents[2] / "fixtures" / "cmux" / "golden_segments.json"))
    rep = score(ref, rows, span_cls)
    log(format_report(rep))
    return rep
