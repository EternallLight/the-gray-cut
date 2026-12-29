"""Multi-video take-agreement eval.

Ground truth = the human's Premiere xmeml export per video, committed as
fixtures/<slug>/reference-edit.xml. For each script span: which TAKE did the human
keep, and does the engine's selected attempt come from the same take? Reports v0
(control) vs the weighted scorer, overall and CONTESTED (spans with attempts from
>=2 takes — the only spans a scorer can move).

    uv run python evals/take_agreement.py                    # all fixtures with a reference
    uv run python evals/take_agreement.py cmux               # one slug
    uv run python evals/take_agreement.py --json out.json    # machine-readable results

Inputs come from each manifest's `media` list IN ORDER (the validated input order —
tests/test_golden.py:139-144; globbing breaks on 'fable rerecorded.mp4' and the
gsd-deep 6-takes). Preflight mirrors tests/test_golden.py:186-203: per-take ASR
cache presence (asr.py:49-57 silently cold-transcribes on a miss) and verify-once
media content hashing sharing <run_dir>/media_verified.json. Videos that fail
preflight are SKIPPED with a message; exit 0 unless a guardrail fails on a video
that DID run.
"""
from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from graycut.benchmark import verify_media_once
from graycut.pipeline import prepare
from graycut.scorer import ScorerWeights
from graycut.selection import select, select_weighted

REPO = Path(__file__).resolve().parent.parent
MIN_KEEP_FRAC = 0.5     # attempt window must be this covered by human-kept ranges


def run_dir(slug: str) -> Path:
    """Same repo-root warm-run-dir convention as tests/test_golden.py:57-62."""
    return REPO / (".graycut-run" if slug == "cmux" else f".graycut-run-{slug}")


def _lexicon_drift(rd: Path, script_path: str) -> str | None:
    """build_lexicon treats an existing <run_dir>/lexicon.json as authoritative
    (lexicon.py:62-70), so an LLM-enriched or hand-edited file would silently
    retune match forms and poison the eval. Mirror of
    tests/test_golden.py:_assert_lexicon_pristine (206-228): compare NON-EMPTY
    entries only (empty variant lists are inert). Absent file is fine — prepare
    rebuilds it heuristically, so a prior eval run's rebuilt lexicon passes."""
    lex_path = rd / "lexicon.json"
    if not lex_path.exists():
        return None
    from graycut.lexicon import _heuristic_variants, is_technical
    from graycut.script_norm import normalize_script
    cached = json.loads(lex_path.read_text())
    _, tokens = normalize_script(Path(script_path).read_text())
    terms: dict[str, str] = {}
    for t in tokens:
        if is_technical(t.display):
            terms.setdefault(t.canonical, t.display)
    fresh = {c: _heuristic_variants(d) for c, d in terms.items()}
    live = lambda d: {k: v for k, v in d.items() if v}
    if live(cached) != live(fresh):
        return (f"{lex_path} differs from the heuristic rebuild (LLM-enriched or "
                f"hand-edited?) — remove it; the eval needs the deterministic lexicon")
    return None


def preflight(slug: str, m: dict) -> str | None:
    """Everything a warm deterministic eval needs, cheap checks first
    (mirror of tests/test_golden.py:_skip_reason, 186-203)."""
    ref = REPO / "fixtures" / slug / m["reference_xml"]
    if not ref.exists():
        return f"missing {ref.name} (re-export from Premiere, see PLAN Step 0)"
    if not Path(m["script_path"]).exists():
        return f"script not present ({m['script_path']})"
    rd = run_dir(slug)
    if (rd / "settings.json").exists():
        return f"{rd}/settings.json exists — eval needs pristine defaults; remove it"
    lex = _lexicon_drift(rd, m["script_path"])
    if lex:
        return lex
    for e in m["media"]:
        if not Path(e["path"]).exists():
            return f"media missing ({e['filename']})"
        if not (rd / "cache" / "asr" / f"{e['sha256'][:16]}.json").exists():
            return (f"ASR cache entry for {e['filename']} missing in "
                    f"{rd.name}/cache/asr — a cold transcribe would run silently; "
                    f"seed it first")
    return verify_media_once(run_dir(slug), m["media"], slug)


def parse_reference(xml_path: Path, take_stems: set[str], fps: float) -> dict[str, list[tuple[float, float]]]:
    """take stem -> human-kept source ranges (seconds). Handles BOTH export shapes:
    flat clipitems (fixtures/cmux/reference-edit.xml style, parsed like
    src/graycut/benchmark.py:99-118) and merged clips whose clipitem nests a
    <sequence> (full-project exports, deduped by masterclipid). Clips whose stem is not a take (B-roll, music) are
    ignored, so track hygiene in the export doesn't matter."""
    root = ET.parse(xml_path).getroot()
    seq = root.find("sequence") if root.tag == "xmeml" else root
    kept: dict[str, list[tuple[float, float]]] = {}
    seen_master: set[str] = set()

    def add(clipitem) -> None:
        name = clipitem.findtext("name") or clipitem.findtext("file/name") or ""
        stem = Path(name).stem
        in_f, out_f = clipitem.findtext("in"), clipitem.findtext("out")
        if stem in take_stems and in_f is not None and out_f is not None:
            kept.setdefault(stem, []).append((int(in_f) / fps, int(out_f) / fps))

    for track in seq.findall("media/video/track"):
        for outer in track.findall("clipitem"):
            nested = outer.find("sequence")
            if nested is None:
                add(outer)
                continue
            mc = outer.findtext("masterclipid")
            if mc in seen_master:
                continue
            seen_master.add(mc)
            for itrack in nested.findall("media/video/track"):
                for inner in itrack.findall("clipitem"):
                    add(inner)
    return kept


def _overlap(a0: float, a1: float, ranges: list[tuple[float, float]]) -> float:
    return sum(max(0.0, min(a1, r1) - max(a0, r0)) for r0, r1 in ranges)


def human_take_per_span(st, kept) -> dict[int, str]:
    """span_id -> take the human kept it from (the best-covered
    attempt, labeled only when clearly kept). Spans the human dropped entirely get NO
    label — pacing cuts are not a take-choice question."""
    by_span: dict[int, list] = {}
    for a in st.attempts:
        by_span.setdefault(a.span_id, []).append(a)
    out: dict[int, str] = {}
    for span_id, group in by_span.items():
        by_take: dict[str, object] = {}
        for a in group:
            if a.asset_id not in by_take or a.coverage > by_take[a.asset_id].coverage:
                by_take[a.asset_id] = a
        best_take, best_frac = None, 0.0
        for take, a in by_take.items():
            sp = st.spoken_by_asset[take]
            t0, t1 = sp[a.spoken_lo].start, sp[a.spoken_hi - 1].end
            frac = _overlap(t0, t1, kept.get(take, [])) / max(1e-6, t1 - t0)
            if frac > best_frac:
                best_take, best_frac = take, frac
        if best_take and best_frac >= MIN_KEEP_FRAC:
            out[span_id] = best_take
    return out


def load_video(slug: str):
    """(st, labels) for one fixture, or (None, reason) to skip."""
    mpath = REPO / "fixtures" / slug / "manifest.json"
    if not mpath.exists():
        return None, "no manifest committed"
    m = json.loads(mpath.read_text())
    if "reference_xml" not in m:
        return None, "no reference edit for this fixture"
    reason = preflight(slug, m)
    if reason:
        return None, reason
    paths = [e["path"] for e in m["media"]]            # manifest order is authoritative
    st = prepare(m["script_path"], paths, str(run_dir(slug)), log=lambda *a: None)
    stems = {Path(p).stem for p in paths}
    ref = REPO / "fixtures" / slug / m["reference_xml"]
    tb = ET.parse(ref).getroot().findtext("sequence/rate/timebase")
    kept = parse_reference(ref, stems, float(tb) if tb else 30.0)
    return (st, human_take_per_span(st, kept)), None


def agreement(st, human: dict[int, str], weights: ScorerWeights | None) -> dict:
    """{'agree','total','pct','contested_agree','contested_total','contested_pct'}
    for v0 (weights=None) or the weighted scorer. Resets selection flags —
    attempts are shared across repeated calls (score_attempt overwrites
    score/breakdown; appended reasons are cosmetic)."""
    takes_per_span: dict[int, set] = {}
    for a in st.attempts:
        takes_per_span.setdefault(a.span_id, set()).add(a.asset_id)
    contested = {s for s, t in takes_per_span.items() if len(t) >= 2}
    for a in st.attempts:
        a.selected = False
    chosen = select(st.attempts) if weights is None else select_weighted(st.attempts, st.ctx, weights)
    pick = {a.span_id: a.asset_id for a in chosen}
    agree = tot = cagree = ctot = 0
    for span_id, htake in human.items():
        if span_id not in pick:
            continue
        tot += 1
        hit = pick[span_id] == htake
        agree += hit
        if span_id in contested:
            ctot += 1
            cagree += hit
    return {"agree": agree, "total": tot,
            "pct": round(100 * agree / max(1, tot), 1),
            "contested_agree": cagree, "contested_total": ctot,
            "contested_pct": round(100 * cagree / max(1, ctot), 1)}


def run(slugs: list[str] | None = None, weights: ScorerWeights = ScorerWeights()) -> dict:
    if slugs is None:
        slugs = sorted(p.parent.name for p in REPO.glob("fixtures/*/manifest.json")
                       if "reference_xml" in json.loads(p.read_text()))
    results, failures = {}, []
    for slug in slugs:
        loaded, reason = load_video(slug)
        if loaded is None:
            print(f"SKIP {slug}: {reason}")
            continue
        st, human = loaded
        v0 = agreement(st, human, None)
        w = agreement(st, human, weights)
        results[slug] = {"labels": len(human), "v0": v0, "weighted": w}
        print(f"{slug:18s} labels={len(human):3d}  "
              f"v0 {v0['agree']}/{v0['total']} ({v0['pct']}%) "
              f"contested {v0['contested_agree']}/{v0['contested_total']} ({v0['contested_pct']}%)  |  "
              f"weighted {w['agree']}/{w['total']} ({w['pct']}%) "
              f"contested {w['contested_agree']}/{w['contested_total']} ({w['contested_pct']}%)")
        if w["agree"] < v0["agree"]:
            failures.append(f"{slug}: weighted ({w['agree']}) lost to v0 ({v0['agree']}) overall")
    for f in failures:
        print(f"GUARDRAIL FAIL {f}")
    return {"results": results, "failures": failures}


if __name__ == "__main__":
    argv = sys.argv[1:]
    json_out = None
    if "--json" in argv:
        i = argv.index("--json")
        if i + 1 >= len(argv):
            sys.exit("usage: take_agreement.py [slug ...] --json <path>")
        json_out = argv[i + 1]
        argv = argv[:i] + argv[i + 2:]
    out = run(argv or None)
    if json_out:
        Path(json_out).write_text(json.dumps(out, indent=2) + "\n")
        print(f"wrote {json_out}")
    if not out["results"]:
        print("no videos ran (all skipped) — nothing to conclude")
    sys.exit(1 if out["failures"] else 0)
