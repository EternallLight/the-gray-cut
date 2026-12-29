"""Golden regression: pin end-to-end cut ranges across real-video fixtures.

Runs the real pipeline against every fixture in FIXTURES and compares each
selected cut (take + source in/out, ± 1-frame tolerance), the marker census,
the uncovered-span set, and the residual same-asset overlap count to a
committed golden. Any behavior change in ingest/ASR-labelling/reconciler/
selection/trim becomes a visible diff instead of a silent surprise. cmux
additionally pins the edit stage (a fixed op log replayed over the base cut).
openspec-speckit pins the FIX 8 paraphrase-rescue path (rescued-paraphrase
markers) and its never-recorded spans (uncovered). scriptless has no script at
all (manifest script_path is null) and additionally pins the DERIVED script and
its review notes in golden_derived.json — derivation can rewrite sentence text
without moving a cut range.

Each fixture needs its media volume; the per-take ASR cache is COMMITTED under
fixtures/<name>/asr and seeded into the run dir before build_segments, so the
transcription step is byte-identical everywhere and only selection/trimming is
under test (MLX Whisper is not reproducible across machines or model snapshots,
so a locally-transcribed cache would pin the machine, not the engine). A fixture
whose media is absent SKIPs cleanly BEFORE build_segments (asr.py silently
cold-transcribes on a cache miss — never let that happen inside a "warm"
compare); a local cache entry that DIFFERS from the committed one is a hard
error, never silently overwritten. Media CONTENT is verified against the manifest sha256 —
stream-hashed once, then re-trusted by (size, mtime_ns) via
<run_dir>/media_verified.json — because ingest re-hashes real bytes but caches
the 16k WAV by filename stem, so a swapped file would silently pair stale
audio with a fresh transcription.

The golden itself is gated on GIT, not the filesystem: a fixture whose golden
is not yet tracked SKIPs (mid-transition state), but a golden that is tracked
and missing on disk is a HARD FAILURE — regression.sh only checks process
exit, so a passing skip would print ALL GREEN over a deleted committed
golden. A settings.json in a run dir, or a lexicon.json that differs from the
heuristic rebuild, is likewise a hard error: goldens pin pristine defaults.

    uv run python tests/test_golden.py                     # compare all
    uv run python tests/test_golden.py generate            # regenerate all present
    uv run python tests/test_golden.py generate cmux       # regenerate one
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.audit import OVERLAP_EPS_S
from graycut.benchmark import verify_media_once
from graycut.edits import EditContext, apply_edit_log
from graycut.lexicon import _heuristic_variants, is_technical
from graycut.pipeline import AUTOSCRIPT_MD, build_segments, derived_script_state
from graycut.script_norm import normalize_script
from graycut.trim import POST_PARAGRAPH_MS

REPO = Path(__file__).resolve().parent.parent
TOL_S = 1.0 / 30 + 1e-6                             # 1 timeline frame

# fixture name -> warm run dir at the repo root (cmux keeps the historical
# .graycut-run so existing caches and docs stay valid). All are gitignored.
FIXTURES = {
    "cmux": ".graycut-run",
    "evals-intro": ".graycut-run-evals-intro",
    "grill-me-codex": ".graycut-run-grill-me-codex",
    "openspec-speckit": ".graycut-run-openspec-speckit",
    "scriptless": ".graycut-run-scriptless",
}

SCRIPTLESS = "scriptless"
DERIVED_GOLDEN = REPO / "fixtures" / SCRIPTLESS / "golden_derived.json"


def _is_scripted(name: str) -> bool:
    """A fixture with a real script file, i.e. one the scripted regression gate
    counts. Read from the manifest so a future script-free fixture is classed
    automatically rather than by name."""
    m = _manifest(name)
    return bool(json.loads(m.read_text())["script_path"]) if m.exists() else False

# A fixed edit-log scenario replayed over the real cmux cut (Phase 7): extend the
# first clip's tail, keep-exactly the second sentence, restore a pause on the third.
# Deterministic given the pinned base, so the post-edit cut is itself a golden.
# cmux-only: the seg_ids/span_id are cmux-specific and the edit stage is
# geometry-independent of which video it runs on.
EDIT_LOG = [
    {"id": 1, "kind": "adjust", "seg_id": "0", "edge": "out", "delta_ms": 500},
    {"id": 2, "kind": "mark", "span_id": 1, "mark": "keep-exactly"},
    {"id": 3, "kind": "restore_pause", "seg_id": "2", "edge": "out"},
]
EDIT_GOLDEN = REPO / "fixtures" / "cmux" / "golden_edits.json"


def _manifest(name: str) -> Path:
    return REPO / "fixtures" / name / "manifest.json"


def _golden(name: str) -> Path:
    return REPO / "fixtures" / name / "golden_segments.json"


def _tracked_goldens() -> set[str] | None:
    """Repo-relative paths of goldens git knows about: the union of
    HEAD-tracked (so a golden staged for deletion via git rm still counts
    and hard-fails, instead of vanishing from the index into a silent SKIP)
    and index-tracked (so a newly staged golden activates before its
    commit). None when git is unavailable — then on-disk existence is the
    fallback and the deleted-golden guard is inert (tarball copies only;
    this repo is git)."""
    paths: set[str] = set()
    for cmd in (["git", "-C", str(REPO), "ls-tree", "-r", "--name-only",
                 "HEAD", "fixtures"],
                ["git", "-C", str(REPO), "ls-files",
                 "fixtures/*/golden_segments.json"]):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True)
        except OSError:
            return None
        if r.returncode != 0:        # not a git checkout (or no HEAD yet)
            return None
        paths.update(p for p in r.stdout.split()
                     if p.endswith("/golden_segments.json"))
    return paths


_TRACKED = _tracked_goldens()


def _golden_expected(name: str) -> bool:
    """The compare contract for a fixture activates once its golden is
    tracked in git. Untracked -> the caller SKIPs (legitimate mid-transition
    state); tracked -> the caller must HARD-ASSERT the file exists, because
    regression.sh only checks process exit and a passing skip would print
    ALL GREEN over a deleted committed golden."""
    if _TRACKED is None:
        return _golden(name).exists()
    return f"fixtures/{name}/golden_segments.json" in _TRACKED


def _require_golden(name: str) -> dict | None:
    """None = not yet committed (caller prints SKIP). Tracked-but-missing
    fails hard. Otherwise the parsed golden."""
    if not _golden_expected(name):
        return None
    assert _golden(name).exists(), (
        f"{name}: golden is tracked in git but MISSING on disk — restore it: "
        f"git checkout -- fixtures/{name}/golden_segments.json "
        f"(or regenerate + commit if the deletion was intentional)")
    return json.loads(_golden(name).read_text())


def _run_dir(name: str) -> Path:
    return REPO / FIXTURES[name]


def _seed_asr_cache(name: str) -> str | None:
    """Install the fixture's COMMITTED ASR entries into its run dir cache, so the
    transcription step is identical on every machine and only selection/trimming
    is under test. MLX Whisper is not reproducible across machines or model
    snapshots, so a golden derived from a locally-transcribed cache pins the
    machine, not the engine. Never overwrites: a differing local entry is an
    error the caller must resolve, not data this test may destroy."""
    src = REPO / "fixtures" / name / "asr"
    if not src.is_dir():
        return f"{name}: no committed ASR cache (fixtures/{name}/asr)"
    dest = _run_dir(name) / "cache" / "asr"
    dest.mkdir(parents=True, exist_ok=True)
    for e in json.loads(_manifest(name).read_text())["media"]:
        f = f"{e['sha256'][:16]}.json"
        assert (src / f).exists(), (
            f"{name}: committed ASR cache is missing {f} for {e['filename']} — "
            f"the fixture is incomplete, see README 'Tests'")
        if not (dest / f).exists():
            shutil.copy2(src / f, dest / f)
            continue
        assert (dest / f).read_bytes() == (src / f).read_bytes(), (
            f"{name}: {dest / f} differs from the committed fixture cache — "
            f"goldens pin the committed transcription; delete the local entry "
            f"and rerun")
    return None


def _inputs(name: str):
    m = json.loads(_manifest(name).read_text())
    # the manifest media list is authoritative (order = the validated input
    # order); a numbered {i}.mp4 pattern breaks on openspec-speckit
    # ("1 - hook.mp4", no take 6) and on grill-me-codex ("fable rerecorded.mp4").
    return m["script_path"], [e["path"] for e in m["media"]]


def _skip_reason(name: str) -> str | None:
    """Everything a warm deterministic compare needs, checked BEFORE
    build_segments — cheap checks first, the (verify-once) content hash last.
    The per-take ASR cache is seeded from the committed fixture rather than
    merely checked, because asr.py:127-136 silently cold-transcribes any single
    missing {sha[:16]}.json; never let that happen inside a "warm" compare."""
    if not _manifest(name).exists():
        return f"{name}: no manifest committed"
    m = json.loads(_manifest(name).read_text())
    if m["script_path"] and not Path(m["script_path"]).exists():
        return f"{name}: script not present ({m['script_path']})"
    for e in m["media"]:
        if not Path(e["path"]).exists():
            return f"{name}: media missing ({e['filename']})"
    reason = _seed_asr_cache(name)
    if reason:
        return reason
    return verify_media_once(_run_dir(name), m["media"], name)


def _assert_lexicon_pristine(name: str, script: str | None) -> None:
    """build_lexicon treats an existing <run_dir>/lexicon.json as authoritative
    (lexicon.py:62-70), so an LLM-enriched or hand-edited file would silently
    retune match forms. Goldens pin the deterministic heuristic lexicon.
    Compare NON-EMPTY entries only: empty variant lists are inert (apply_lexicon
    adds no match forms), and older run dirs legitimately lack modern empty
    entries (cmux's lacks "1": [])."""
    lex_path = _run_dir(name) / "lexicon.json"
    if not lex_path.exists():
        return                       # build_segments rebuilds it heuristically
    # script-free: the lexicon was built from the derived script, not a repo file
    script = script or str(_run_dir(name) / AUTOSCRIPT_MD)
    if not Path(script).exists():
        return
    cached = json.loads(lex_path.read_text())
    _, tokens = normalize_script(Path(script).read_text())
    terms: dict[str, str] = {}
    for t in tokens:
        if is_technical(t.display):
            terms.setdefault(t.canonical, t.display)
    fresh = {c: _heuristic_variants(d) for c, d in terms.items()}
    live = lambda d: {k: v for k, v in d.items() if v}
    assert live(cached) == live(fresh), (
        f"{lex_path} differs from the heuristic rebuild (LLM-enriched or "
        f"hand-edited?) — goldens pin the deterministic heuristic lexicon; "
        f"delete the file and rerun")


def _assert_derived_pristine(name: str) -> None:
    """pipeline._derive_bundle_script uses a hand-edited script.auto.md verbatim,
    which would pin the edit instead of the derivation. Goldens pin the derivation."""
    state = derived_script_state(str(_run_dir(name)))
    assert state and not state["edited"], (
        f"{_run_dir(name) / AUTOSCRIPT_MD} was hand-edited (or its provenance is "
        f"missing) — goldens pin the derived script; delete it and rerun")


def _derived_dump(name: str) -> dict:
    """The derivation output itself: the script markdown the takes produced and
    the notes it refused to decide. Frozen separately from the cut because a
    derivation change can move sentence text without moving a single cut range."""
    md = (_run_dir(name) / AUTOSCRIPT_MD).read_text()
    notes = derived_script_state(str(_run_dir(name)))["notes"] or []
    return {
        "script_lines": md.splitlines(),
        "sentence_count": sum(1 for l in md.splitlines() if l.strip()),
        "paragraph_count": len([b for b in md.split("\n\n") if b.strip()]),
        "notes": [{"kind": n["kind"], "asset_id": n["asset_id"],
                   "start": round(n["start"], 3), "end": round(n["end"], 3),
                   "reason": n["reason"]} for n in notes],
    }


_MEMO: dict[str, tuple] = {}
_SKIPPED: set[str] = set()
_COMPARED: set[str] = set()


def _run(name: str):
    """(st, segments, span_by_id) for a fixture, memoized per process."""
    if name not in _MEMO:
        settings = _run_dir(name) / "settings.json"
        assert not settings.exists(), (
            f"{settings} exists — goldens pin pristine engine defaults "
            f"(settings.py rebinds constants); remove it and rerun")
        script, paths = _inputs(name)
        _assert_lexicon_pristine(name, script)
        st, segments, span_by_id, _, _ = build_segments(
            script, paths, str(_run_dir(name)), log=lambda *a: None)
        if script is None:
            _assert_derived_pristine(name)
        _MEMO[name] = (st, segments, span_by_id)
    return _MEMO[name]


def _dump(segments):
    return [{"span_id": s.span_id, "asset_id": s.asset_id,
             "source_in_s": round(s.source_in_s, 3), "source_out_s": round(s.source_out_s, 3)}
            for s in segments]


def _residual_overlaps(segments) -> list[tuple[int, int]]:
    """Adjacent same-asset pairs still overlapping in source after the FIX 5
    word-safe clamp — the degenerate span-inside-span residue the audit owns."""
    return [(a.span_id, b.span_id) for a, b in zip(segments, segments[1:])
            if a.asset_id == b.asset_id and a.source_out_s - b.source_in_s > OVERLAP_EPS_S]


def _summary(segments, span_by_id) -> dict:
    """Pinned censuses: every marker kind with its count (this is what makes
    rescued-paraphrase / ad-lib / low-confidence regressions visible), the
    script spans that produced no segment (never-recorded spans MUST stay
    uncovered — the FIX 8 negative case), and the residual overlap count
    (measured 2026-07-07: cmux ≤1, evals-intro 1, grill-me-codex 4,
    openspec-speckit 5 — growth means the clamp regressed)."""
    return {
        "marker_counts": dict(sorted(Counter(
            m for s in segments for m in s.markers).items())),
        "uncovered_span_ids": sorted(set(span_by_id) - {s.span_id for s in segments}),
        "residual_overlap_count": len(_residual_overlaps(segments)),
    }


def _run_edited():
    """The real cmux base cut with EDIT_LOG replayed on top (the Phase-5 edit
    stage over real footage) — plus the per-op status log."""
    st, segments, span_by_id = _run("cmux")
    ctx = EditContext(st.spoken_by_asset, span_by_id, st.by_id, 30, st.regions_by_asset)
    post, log, _ = apply_edit_log(segments, EDIT_LOG, ctx)
    return post, log


def _dump_edit(segments):
    return [{**row, "markers": list(s.markers)} for row, s in zip(_dump(segments), segments)]


def test_golden_cut_ranges_match():
    for name in FIXTURES:
        reason = _skip_reason(name)
        if reason:
            print(f"SKIP: {reason}")
            _SKIPPED.add(name)
            continue
        golden = _require_golden(name)   # tracked-but-missing fails hard here
        if golden is None:
            print(f"SKIP: {name}: golden not committed yet — generate it, then "
                  f"git add fixtures/{name}/golden_segments.json")
            _SKIPPED.add(name)
            continue
        _COMPARED.add(name)
        _, segments, span_by_id = _run(name)
        cur = _dump(segments)
        gsegs = golden["segments"]
        assert len(cur) == len(gsegs), (
            f"{name}: segment count {len(cur)} != golden {len(gsegs)}")
        for c, g in zip(cur, gsegs):
            assert c["span_id"] == g["span_id"] and c["asset_id"] == g["asset_id"], (name, c, g)
            assert abs(c["source_in_s"] - g["source_in_s"]) <= TOL_S, (name, c, g)
            assert abs(c["source_out_s"] - g["source_out_s"]) <= TOL_S, (name, c, g)
        cur_sum = _summary(segments, span_by_id)
        assert cur_sum["marker_counts"] == golden["marker_counts"], (
            name, cur_sum["marker_counts"], golden["marker_counts"])
        assert cur_sum["uncovered_span_ids"] == golden["uncovered_span_ids"], (
            name, cur_sum["uncovered_span_ids"], golden["uncovered_span_ids"])


def test_golden_edit_log_end_to_end():
    """The edit stage over real footage is pinned too: replay a fixed op log on the
    cmux cut and diff every post-edit clip (geometry + markers) against a golden.
    Proves adjust/mark/restore_pause land, and that untouched clips don't move."""
    reason = _skip_reason("cmux")
    if reason:
        print(f"SKIP: {reason}")
        return
    assert EDIT_GOLDEN.exists(), \
        "edit golden missing — run: uv run python tests/test_golden.py generate cmux"
    golden = json.loads(EDIT_GOLDEN.read_text())["segments"]
    post, log = _run_edited()
    assert all(e["status"] in ("applied", "clamped") for e in log), log   # no rejects/orphans
    cur = _dump_edit(post)
    assert len(cur) == len(golden), f"post-edit segment count {len(cur)} != golden {len(golden)}"
    for c, g in zip(cur, golden):
        assert c["span_id"] == g["span_id"] and c["asset_id"] == g["asset_id"], (c, g)
        assert abs(c["source_in_s"] - g["source_in_s"]) <= TOL_S, (c, g)
        assert abs(c["source_out_s"] - g["source_out_s"]) <= TOL_S, (c, g)
        assert c["markers"] == g["markers"], (c, g)
    assert "keep-exactly" in next(c for c in cur if c["span_id"] == 1)["markers"], "mark op lost"


def test_golden_derived_script_matches():
    """Script-free mode: pin the DERIVED script and its review notes, not just the
    cut. Sentence splitting, filler/false-start dropping, repeat collapse and take
    abandonment can all rewrite the script while the cut ranges barely move."""
    reason = _skip_reason(SCRIPTLESS)
    if reason:
        print(f"SKIP: {reason}")
        return
    assert DERIVED_GOLDEN.exists(), (
        "derived golden missing — run: "
        f"uv run python tests/test_golden.py generate {SCRIPTLESS}")
    golden = json.loads(DERIVED_GOLDEN.read_text())
    _run(SCRIPTLESS)
    cur = _derived_dump(SCRIPTLESS)
    cur_l, gold_l = cur["script_lines"], golden["script_lines"]
    first = next((i for i, (a, b) in enumerate(zip(cur_l, gold_l)) if a != b), "tail")
    assert cur_l == gold_l, (
        f"derived script changed: {len(cur_l)} lines vs golden {len(gold_l)}, "
        f"first diff at line {first}")
    assert cur["paragraph_count"] == golden["paragraph_count"], (
        cur["paragraph_count"], golden["paragraph_count"])
    assert cur["notes"] == golden["notes"], (cur["notes"], golden["notes"])


def test_golden_residual_overlaps_pinned():
    """FIX 5 item 2: the word-safe clamp leaves a small per-video residue of
    adjacent same-asset source overlaps. The count is pinned in each fixture's
    golden (cmux ≤1 historically; grill-me-codex 4 / openspec-speckit 5 as
    measured 2026-07-07) — growth means the clamp regressed."""
    for name in FIXTURES:
        reason = _skip_reason(name)
        if reason:
            print(f"SKIP: {reason}")
            continue
        golden = _require_golden(name)   # tracked-but-missing fails hard here
        if golden is None:
            print(f"SKIP: {name}: golden not committed yet")
            continue
        _, segs, _ = _run(name)
        overlaps = _residual_overlaps(segs)
        assert len(overlaps) == golden["residual_overlap_count"], (
            f"{name}: {len(overlaps)} residual overlaps != pinned "
            f"{golden['residual_overlap_count']}: {overlaps}")


def _scenarios(segments) -> dict:
    """Representative span ids per scenario, detected from segment data (documentation)."""
    def ids(pred):
        return [s.span_id for s in segments if pred(s)][:6]
    return {
        "repeated_read_alternates": ids(lambda s: "alternates" in s.markers),
        "long_pause_preserved": ids(lambda s: s.handle_after_ms >= POST_PARAGRAPH_MS),
        "ad_lib_kept_and_marked": ids(lambda s: "ad-lib" in s.markers),
        "low_confidence_marked": ids(lambda s: "low-confidence" in s.markers),
        "clean_read": ids(lambda s: not s.markers and s.confidence >= 0.9),
        "note": "technical-term survival + accented read span the whole fixture; "
                "filler/false-start are dropped tokens (see diagnostics label_counts); "
                "VFR is covered by test_render (synthetic variant).",
    }


def _generate(only: str | None = None) -> None:
    for name in FIXTURES:
        if only and name != only:
            continue
        reason = _skip_reason(name)
        if reason:
            print(f"SKIP generate: {reason}")
            continue
        _, segments, span_by_id = _run(name)
        _golden(name).parent.mkdir(parents=True, exist_ok=True)
        _golden(name).write_text(json.dumps({
            "fixture": name, "segments_total": len(segments),
            "tolerance_seconds": round(TOL_S, 6),
            "scenarios": _scenarios(segments),
            **_summary(segments, span_by_id),
            "segments": _dump(segments),
        }, indent=2) + "\n")
        print(f"wrote {_golden(name)} ({len(segments)} segments)")

        if name == SCRIPTLESS:
            DERIVED_GOLDEN.write_text(json.dumps({
                "fixture": SCRIPTLESS,
                "note": "derived script + review notes from the committed ASR cache "
                        "(script-free mode); no script file is involved",
                **_derived_dump(name),
            }, indent=2) + "\n")
            print(f"wrote {DERIVED_GOLDEN}")

        if name == "cmux":
            post, _ = _run_edited()
            EDIT_GOLDEN.write_text(json.dumps({
                "fixture": "cmux",
                "note": "base cut with EDIT_LOG replayed (Phase 7 edit-stage golden)",
                "edit_log": EDIT_LOG, "tolerance_seconds": round(TOL_S, 6),
                "segments": _dump_edit(post),
            }, indent=2) + "\n")
            print(f"wrote {EDIT_GOLDEN} ({len(post)} post-edit segments)")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "generate":
        _generate(sys.argv[2] if len(sys.argv) > 2 else None)
    else:
        n = 0
        for fn in (test_golden_cut_ranges_match, test_golden_edit_log_end_to_end,
                   test_golden_derived_script_matches,
                   test_golden_residual_overlaps_pinned):
            fn(); print(f"ok  {fn.__name__}"); n += 1
        skipped = f", {len(_SKIPPED)} golden fixture(s) SKIPPED " \
                  f"({', '.join(sorted(_SKIPPED))})" if _SKIPPED else ""
        scripted = {f for f in _COMPARED if _is_scripted(f)}
        print(f"\n{n} passed, {len(_COMPARED)} golden fixture(s) compared "
              f"({len(scripted)} scripted, {len(_COMPARED) - len(scripted)} "
              f"script-free){skipped}")
        # a golden suite that compared nothing is a failed gate, not a pass —
        # and script-free fixtures alone must never satisfy the scripted gate
        if not _COMPARED:
            print("FAIL: no golden fixture ran — seed the ASR caches, see README 'Tests'")
            sys.exit(1)
        if not scripted:
            print("FAIL: no SCRIPTED golden fixture ran — the script-free fixture "
                  "cannot stand in for the scripted regression gate; seed the "
                  "scripted media/ASR caches, see README 'Tests'")
            sys.exit(1)
