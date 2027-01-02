"""Pipeline coordinator (PLAN §3): ingest -> normalize + lexicon -> coarse map ->
VAD-gated ASR -> reconcile -> weighted select -> conservative trims -> MFA
precision (Phase 2) -> export + diagnostics.

The engine is deterministic given cached ASR + lexicon + MFA (D6). `prepare`
builds everything up to Attempt candidates and is reused by the selection-
agreement eval so it runs the exact same stages off the warm cache."""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import mfa as mfa_adapter
from .ai_provider import ProviderError, run_provider
from .asr import DEFAULT_ENGINE, TURBO, get_engine, resolve_model, transcribe, vocab_key
from .autoscript import (PLACE, _derive, anchor_spans, derive_script, heading_lines, left_out_notes,
                         place_errors, retell_prompt, retold_ids, retold_markdown, tuning_hash)
from .broll_effects import has_enabled_effects
from .coarse_map import map_regions
from .diagnostics import DIAGNOSTIC_FILES, write_diagnostics
from .export_otio import write_otio
from .export_safety import validate_export_paths
from .export_xmeml import TIMEBASE, write_xmeml
from .ingest import ingest
from .lexicon import apply_lexicon, build_lexicon
from .models import (Asset, Attempt, Sentence, ScriptToken, SpokenToken,
                     speech_segments)
from .reconciler import finalize_labels, flag_opposites, reconcile, repair_heads, repair_tails
from .rescue import rescue_uncovered
from .scorer import ScorerWeights, ScoringContext
from .script_norm import normalize_script, vocab_prompt
from .settings import load as load_settings
from .sequences import MAIN, start_size, stored_size
from .selection import enforce_source_order, select_weighted
from .store import atomic_write, load_json
from .trim import make_segments
from .words import corrected_by_asset


@dataclass
class AlignState:
    assets: list[Asset]
    by_id: dict[str, Asset]
    spans: list[Sentence]
    tokens: list[ScriptToken]
    lex: dict[str, list[str]]
    spoken_by_asset: dict[str, list[SpokenToken]]
    regions_by_asset: dict[str, list]        # per-asset VAD speech regions (handle clamp, FIX 1)
    attempts: list[Attempt]
    ctx: ScoringContext
    corrected: dict[str, list] = field(default_factory=dict)
    script_sha: str | None = None
    anchors: dict[int, list[tuple[str, int, int]]] = field(default_factory=dict)
    derived_script: tuple[str, dict] | None = None
    retold: bool = False


AUTOSCRIPT_MD = "script.auto.md"
RETOLD_MD = "script.retold.md"
AUTOSCRIPT_PROVENANCE = "autoscript.json"
RETOLD_PROVENANCE = "retold.json"


def _text_sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _provenance_path(project, name=AUTOSCRIPT_PROVENANCE) -> Path:
    return Path(project) / "cache" / name


def _load_provenance(path: Path) -> dict:
    prov = load_json(path, {})
    if not isinstance(prov, dict):
        return {}
    prov = dict(prov)
    notes = prov.pop("notes", None)
    if isinstance(notes, list):
        prov["notes"] = [n for n in notes if isinstance(n, dict)]
    return prov


def derived_script_state(project: str, script=AUTOSCRIPT_MD, provenance=AUTOSCRIPT_PROVENANCE) -> dict | None:
    """Provenance for <project>/script.auto.md, or None if the project has no derived script."""
    md = Path(project) / script
    prov = _load_provenance(_provenance_path(project, provenance))
    if not md.exists():
        return None
    sha = prov.get("markdown_sha")
    return {**prov, "path": str(md),
            "edited": sha is not None and _text_sha(md.read_text()) != sha}


def derived_notes(project: str, *names) -> list[dict]:
    """Review notes from the last derivation; none once the script was hand-edited."""
    state = derived_script_state(project, *names) or {}
    return [] if state.get("edited") else (state.get("notes") or [])


def retold_notes(project: str, assets: list[Asset]) -> list[dict]:
    # Take ids are file names, and files get renumbered between builds.
    ids = {a.sha256: a.id for a in assets}
    return [{**n, "asset_id": ids[n["sha"]]} for n in derived_notes(project, RETOLD_MD, RETOLD_PROVENANCE)
            if n.get("sha") in ids]


def _fill_retold_notes(project, markdown, spoken_by_asset, assets):
    path = _provenance_path(project, RETOLD_PROVENANCE)
    prov, sha = _load_provenance(path), _text_sha(markdown)
    if "notes" in prov or prov.get("markdown_sha", sha) != sha:
        return
    takes = {a.sha256: a for a in assets}
    notes = left_out_notes(markdown, spoken_by_asset, [takes[s] for s in prov.get("asset_shas", takes) if s in takes])
    if notes is not None:
        atomic_write(path, {**prov, "markdown_sha": sha, "notes": notes})


def _derive_bundle_script(assets, project: Path, cache: Path, model, engine, vocab, log, deferred=None) -> str:
    md_path = project / AUTOSCRIPT_MD
    prov_path = _provenance_path(project)
    prov = _load_provenance(prov_path)
    fresh = {"engine": engine, "model": model, "asset_shas": [a.sha256 for a in assets],
             "tuning_sha": tuning_hash(), "vocab_key": vocab_key(vocab)}

    if md_path.exists():
        sha = prov.get("markdown_sha")
        if sha is not None and _text_sha(md_path.read_text()) != sha:
            log("      script.auto.md differs from what was derived — using it verbatim")
            return str(md_path)
        # defaulted, so a bundle derived before hints existed is not re-derived
        known = {"vocab_key": "", **prov}
        if all(known.get(k) == v for k, v in fresh.items()):
            log("      derived script cache hit — no re-derive")
            return str(md_path)

    log("      deriving script from the takes…")
    spoken_by_asset = {}
    for a in assets:
        spoken_by_asset[a.id], _ = transcribe(a.id, a.wav_path, a.sha256, "", cache,
                                              model, engine, vocab)
    markdown, notes = derive_script(spoken_by_asset, assets)
    if not markdown.strip():
        raise ValueError(
            "the takes transcribed to nothing usable, so no script could be derived — "
            "supply a script with --script, or check that the takes contain speech")
    provenance = {**fresh, "markdown_sha": _text_sha(markdown),
                  "notes": [asdict(n) for n in notes]}
    if deferred is None:
        atomic_write(md_path, markdown)
        atomic_write(prov_path, provenance)
    else:
        deferred.append((markdown, provenance))
    log(f"      derived {len([l for l in markdown.splitlines() if l])} sentence line(s), "
        f"{len(notes)} review note(s) -> {md_path.name}")
    return str(md_path)


def _require_model(ai):
    if not isinstance(ai.get("provider"), str) or not isinstance(ai.get("model"), str) or not ai["model"].strip():
        raise ValueError("Choose an AI model in Settings first. It sorts your retold takes under the "
                         "script's headings.")


def retell_script(guide, inputs, project, model, engine, vocab, ai, log=print, cancel=None) -> str:
    path, cache = Path(project) / RETOLD_MD, Path(project) / "cache"
    if not path.exists():
        _require_model(ai)
    load_settings(project, log).apply()
    log("Checking the retold takes…")
    assets = ingest(inputs, cache, cancel)
    guide_md, prov_path = Path(guide).read_text(), cache / RETOLD_PROVENANCE
    fresh = {"engine": engine, "model": resolve_model(get_engine(engine), model),
             "asset_shas": [a.sha256 for a in assets], "tuning_sha": tuning_hash(), "vocab_key": vocab_key(vocab),
             "guide_sha": _text_sha(guide_md)}
    if path.exists():
        prov = _load_provenance(prov_path)
        sha = prov.get("markdown_sha")
        if sha is not None and _text_sha(path.read_text()) != sha:
            log("You edited script.retold.md by hand, so it is used as it is.")
            return str(path)
        if all(prov.get(k) == v for k, v in fresh.items()):
            log("The takes and the script are the same, so script.retold.md is used again.")
            return str(path)
        _require_model(ai)
    log("Listening to the retold takes…")
    spoken = {a.id: transcribe(a.id, a.wav_path, a.sha256, "", cache, model, engine, vocab)[0] for a in assets}
    sentences = _derive(spoken, assets)[0]
    if not sentences:
        raise ValueError("The takes have no speech to sort. Check that they contain your voice.")
    headings, valid = heading_lines(guide_md), []

    def place(name, arguments):
        errors = place_errors(arguments.get("sections"), len(sentences), headings)
        if not errors:
            valid.append(arguments["sections"])
        return {"content": [{"type": "text", "text": json.dumps({"valid": not errors, "errors": errors})}]}

    log(f"Sorting {len(sentences)} spoken sentences under the script's headings…")
    try:
        run_provider(ai["provider"], retell_prompt(guide_md, sentences), [PLACE], place, model=ai["model"],
                     effort=ai.get("effort"), executable=ai.get("executable"), timeout=900, cancel=cancel)
    except ProviderError as exc:
        raise RuntimeError(f"The AI could not sort the takes: {exc}") from exc
    if not valid:
        raise ValueError("The AI did not sort the takes, so no retold script was written. Build the cut again.")
    markdown = retold_markdown(guide_md, sentences, valid[-1])
    # A stop between the writes must not look like a hand edit.
    prov_path.unlink(missing_ok=True)
    atomic_write(path, markdown)
    atomic_write(prov_path, {**fresh, "markdown_sha": _text_sha(markdown),
                             "notes": left_out_notes(markdown, spoken, assets)})
    return str(path)


def prepare(script: str | None, inputs: list[str], project: str, model: str | None = TURBO,
            use_llm: bool = False, log=print, *,
            engine: str = DEFAULT_ENGINE, vocab=(), cancel=None) -> AlignState:
    args = (script, inputs, project, model, use_llm, engine, vocab)
    if cancel is not None:
        from .source import _prepare_in_process
        state = _prepare_in_process(_prepare, args, engine, log, cancel)
        cancel.commit(lambda: publish_derived_script(project, state))
        return state
    return _prepare(*args, log=log)


def _prepare(script, inputs, project, model, use_llm, engine, vocab, log, cancel=None):
    if cancel is not None:
        cancel.check()
    proj = Path(project)
    cache = proj / "cache"

    log(f"[1/9] ingest {len(inputs)} take(s)…")
    assets = ingest(inputs, cache, cancel) if cancel is not None else ingest(inputs, cache)
    by_id = {a.id: a for a in assets}
    vfr = [a.id for a in assets if a.r_frame_rate != a.avg_frame_rate]
    if vfr:
        log(f"      note: VFR-ish takes (r!=avg fps): {vfr} — nominal {assets[0].timebase}fps used (D12)")

    derived = script is None
    deferred = [] if cancel is not None else None
    if derived:
        log("[1b/9] no script supplied — script-free mode…")
        script = _derive_bundle_script(assets, proj, cache, model, engine, vocab, log, deferred)

    log("[2/9] normalize script + draft lexicon…")
    md = deferred[0][0] if deferred else Path(script).read_text()
    digest = _text_sha(md)
    retold = retold_ids(md) is not None
    spans, tokens = normalize_script(md)
    if not tokens:
        raise ValueError(f"{script} has no narration to align — the script is empty "
                         "once headings, code and stage directions are dropped")
    lex = build_lexicon(tokens, proj / "lexicon.json", use_llm=use_llm)
    apply_lexicon(tokens, lex)
    prompt = vocab_prompt(spans, tokens)
    n_num = sum(1 for t in tokens if t.is_numeral)
    log(f"      {len(spans)} sentences, {len(tokens)} tokens ({n_num} numeral), {len(lex)} lexicon entries")

    label = (model or "").split("/")[-1] if engine == DEFAULT_ENGINE else engine
    log(f"[3/9] ASR ({label}), VAD-gated…")
    spoken_by_asset, regions_by_asset = {}, {}
    for a in assets:
        sp, regions_by_asset[a.id] = transcribe(a.id, a.wav_path, a.sha256, prompt, cache,
                                                model, engine, vocab)
        spoken_by_asset[a.id] = sp
        log(f"      take {a.id}: {len(sp)} spoken words")

    log("[4/9] coarse file→region mapping…")
    regions = map_regions(spoken_by_asset, tokens, spans)

    log("[5/9] reconcile (anchors + windowed alignment, retakes)…")
    anchors = anchor_spans(md, tokens, spoken_by_asset, assets) if derived or retold else {}
    if retold:
        _fill_retold_notes(proj, md, spoken_by_asset, assets)
    if anchors:
        log(f"      {len(anchors)} derived sentence(s) pinned to where they were said")
    attempts: list[Attempt] = []
    for a in assets:
        lo, hi = regions[a.id]
        attempts += reconcile(spans[lo:hi + 1], tokens, spoken_by_asset[a.id], anchors)
    log(f"      {len(attempts)} attempt candidates")

    span_by_id = {s.span_id: s for s in spans}
    ctx = ScoringContext(spoken_by_asset, tokens, span_by_id, by_id)
    return AlignState(assets, by_id, spans, tokens, lex, spoken_by_asset,
                      regions_by_asset, attempts, ctx, script_sha=digest,
                      anchors=anchors, derived_script=deferred[0] if deferred else None, retold=retold)


def publish_derived_script(project, state):
    derived = getattr(state, "derived_script", None)
    if derived is not None:
        markdown, provenance = derived
        atomic_write(Path(project) / AUTOSCRIPT_MD, markdown)
        atomic_write(_provenance_path(project), provenance)


def _load_overrides(path: str | None) -> dict:
    if not path or not Path(path).exists():
        return {}
    data = json.loads(Path(path).read_text())
    # without the forceTake wrapper the whole object is the map — a stray
    # non-numeric key ("notes": …) must not break every align for the project
    return {int(k): str(v) for k, v in data.get("forceTake", data).items()
            if str(k).lstrip("-").isdigit()}


def build_segments(script: str | None, inputs: list[str], project: str, model: str | None = TURBO,
                   use_llm: bool = False, overrides: str | None = None,
                   use_mfa: bool = False, mfa_bin: str = mfa_adapter.MFA_BIN,
                   weights: ScorerWeights = ScorerWeights(), log=print, *,
                   engine: str = DEFAULT_ENGINE, vocab=(), cancel=None):
    """The cut pipeline shared by `align` (exports) and `render_cut` (MP4): one
    source of EditSegments so a render can never diverge from the XML/OTIO."""
    args = (script, inputs, project, model, use_llm, overrides, use_mfa, mfa_bin, weights, engine, vocab)
    if cancel is not None:
        from .source import _prepare_in_process
        return _prepare_in_process(_build_segments, args, engine, log, cancel)
    result = _build_segments(*args, log=log)
    from .edits import load_history
    if not load_history(project).source_generation:
        write_timeline(project, result[1])
    return result


def _build_segments(script, inputs, project, model, use_llm, overrides, use_mfa, mfa_bin,
                    weights, engine, vocab, log, cancel=None):
    tuning = load_settings(project, log)
    tuning.apply()
    weights = tuning.merge_weights(weights)
    from .edits import load_history
    history = load_history(project)
    if history.source_generation:
        from .source import source_state
        st, base = source_state(project, history.source_generation, verify_media=True)
        return st, base, {}, {"used": False}, {}
    st = _prepare(script, inputs, project, model, use_llm, engine, vocab, log, cancel)

    log("[6/9] weighted best-take select + finalize labels…")
    forces = _load_overrides(overrides) or _load_overrides(str(Path(project) / "overrides.json"))
    chosen = select_weighted(st.attempts, st.ctx, weights, forces)
    repaired_heads = repair_heads(chosen, st.tokens, {s.span_id: s for s in st.spans},
                                  st.spoken_by_asset)
    if repaired_heads:
        log(f"      head-repair: extended {repaired_heads} window(s) that skipped phrase openings")
    finalize_labels(st.attempts, st.spoken_by_asset)
    if forces:
        log(f"      applied {len(forces)} forceTake override(s)")

    repaired = repair_tails(chosen, st.tokens, {s.span_id: s for s in st.spans},
                            st.spoken_by_asset)
    if repaired:
        log(f"      tail-repair: extended {repaired} window(s) that closed mid-sentence")
    flag_opposites(chosen, st.tokens, {s.span_id: s for s in st.spans}, st.spoken_by_asset)

    rescued = rescue_uncovered(chosen, st.spans, st.tokens, st.spoken_by_asset, st.anchors)
    if rescued:
        st.attempts += rescued
        chosen = sorted(chosen + rescued, key=lambda a: a.span_id)
        log(f"      rescued {len(rescued)} paraphrased span(s) from unclaimed audio (FIX 8, review)")
    chosen = enforce_source_order(chosen, st.spoken_by_asset)
    source_drops = len({
        attempt.span_id for attempt in st.attempts
        if any(reason.startswith("source-order drop:") for reason in attempt.reasons)
    })
    if source_drops:
        log(f"      source-order: omitted {source_drops} clip(s) that rewound to an earlier take")


    log("[7/9] conservative trims…")
    span_by_id = {s.span_id: s for s in st.spans}
    st.corrected = corrected_by_asset(st.attempts, st.tokens, span_by_id, st.spoken_by_asset)
    segments = make_segments(chosen, st.spoken_by_asset, st.spans, st.by_id,
                             st.regions_by_asset, st.tokens, ctx=st.ctx, smooth=script is None or st.retold)

    log("[8/9] MFA precision on selected spans…" if use_mfa else "[8/9] MFA precision (off)…")
    mfa_stats = {"used": False, "reason": "disabled (--mfa off)"}
    if use_mfa:
        mfa_stats = mfa_adapter.refine(segments, st.by_id, span_by_id, st.tokens, st.lex,
                                       Path(project) / "cache", mfa_bin, log)

    if cancel is not None:
        cancel.check()
        st.ctx._audio.clear()
    return st, segments, span_by_id, mfa_stats, forces


def write_timeline(project, segments):
    atomic_write(Path(project) / "timeline.json", {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "segments": [{
            "seg_id": s.seg_id, "span_id": s.span_id, "asset": s.asset_id,
            "source_in_s": round(s.source_in_s, 4), "source_out_s": round(s.source_out_s, 4),
            "confidence": s.confidence, "markers": list(s.markers),
        } for s in segments],
    })


def apply_project_edits(base, st: AlignState, project: str):
    """Replay the bundle's manual edit log (edits.json) over the pipeline output,
    so CLI exports/renders reflect hand edits too — one post-edit timeline (Phase 5).
    Re-runs the output audit on the result (FIX 5 item 3): a manual slip that recreates
    a double-play is surfaced as a `possible-repeat`, never silently exported (D5)."""
    from .broll_media import load_bin
    from .edits import EditContext, check_script_corrections, replay_edits, load_history
    from .motion_graphics import load_facts
    from .transcript import corrected_stream, script_projection, write_edited_script, write_edited_transcript
    from .trim import audit_post_edit
    history = load_history(project)
    ops = history.active
    if not history.source_generation and st.script_sha:
        check_script_corrections(ops, st.script_sha)
    if not ops:
        write_edited_transcript(project, history.revision, base, st.corrected)
        if not history.source_generation:
            write_edited_script(project, history.revision, st.spans)
        return base, [], dict(st.by_id), []
    span_by_id = {s.span_id: s for s in st.spans}
    ctx = EditContext(st.spoken_by_asset, span_by_id, st.by_id, TIMEBASE, st.regions_by_asset,
                      history.source_generation, st.corrected, st.tokens, st.script_sha,
                      initial_media=load_bin(project).entries, whole_bin=True, retain_orphaned_media=True,
                      attempts=st.attempts, trim_context=getattr(st, "ctx", None), graphics=load_facts(project),
                      frame_size=start_size(project, MAIN, ops))
    state = replay_edits(base, ops, ctx)
    post, log, assets = state.segments, state.log, state.assets
    st.corrected = corrected_stream(ctx, state.corrections)
    write_edited_transcript(project, history.revision, post, st.corrected)
    audit_post_edit(post, st.spoken_by_asset, span_by_id, ctx.tokens)
    st.spans, st.tokens, _ = script_projection(ctx, state.corrections)
    if not history.source_generation:
        write_edited_script(project, history.revision, st.spans)
    return post, log, assets, state.overlays


def summarize(st: AlignState, segments, mfa_stats: dict, forces: dict,
              seconds: float) -> dict:
    """Pipeline-fact counts shared by the CLI summary, the JSON-RPC align result
    and diagnostics.get — one source of truth, no export paths (callers add those)."""
    covered = len({s.span_id for s in speech_segments(segments)})
    return {
        "takes": len(st.assets), "sentences": len(st.spans), "attempts": len(st.attempts),
        "segments": len(segments), "spans_covered": covered,
        "spans_uncovered": len(st.spans) - covered,
        "flagged_segments": sum(1 for s in segments if s.markers),
        "alternates_spans": sum(1 for s in segments if s.alternates),
        "forced_spans": len(forces),
        "numeral_matches": sum(1 for sp in st.spoken_by_asset.values() for t in sp if t.via_numeral),
        "vfr_conform": [a.id for a in st.assets if a.is_vfr],
        "mfa": mfa_stats,
        "seconds": round(seconds, 1), "label_counts": _label_counts(st.spoken_by_asset),
    }


def align(script: str | None, inputs: list[str], out_xml: str, out_otio: str,
          diagnostics: str, project: str, model: str | None = TURBO, use_llm: bool = False,
          overrides: str | None = None, use_mfa: bool = False,
          mfa_bin: str = mfa_adapter.MFA_BIN, weights: ScorerWeights = ScorerWeights(),
          log=print, *, engine: str = DEFAULT_ENGINE, vocab=()) -> dict:
    t0 = time.perf_counter()
    st, segments, span_by_id, mfa_stats, forces = build_segments(
        script, inputs, project, model, use_llm, overrides, use_mfa, mfa_bin, weights, log,
        engine=engine, vocab=vocab)
    segments, _elog, assets, overlays = apply_project_edits(segments, st, project)
    span_by_id = {span.span_id: span for span in st.spans}
    validate_export_paths([out_xml, out_otio, *(Path(diagnostics) / name for name in DIAGNOSTIC_FILES)], assets)

    log("[9/9] export xmeml + otio + diagnostics…")
    # the replay registry, not st.by_id: it carries insert-op external assets
    from .broll_inset import XML_INSET_WARNINGS, inset_appearances
    appearances, crops, warnings = inset_appearances(project, segments, overlays, assets, TIMEBASE)
    write_xmeml(segments, assets, span_by_id, out_xml, overlays=overlays,
                insets=appearances, inset_crops=crops, size=stored_size(project, MAIN))
    write_otio(segments, assets, out_otio, overlays=overlays)
    if appearances:
        warnings.extend(XML_INSET_WARNINGS)
        warnings.append("OTIO export omits the inset picture.")
    if has_enabled_effects(overlays):
        warnings.append("OTIO export omits zooms and highlights.")
    for warning in warnings:
        log(f"Warning: {warning}")
    write_diagnostics(diagnostics, st.spans, st.attempts, segments, st.spoken_by_asset,
                      assets, mfa_stats)

    dt = time.perf_counter() - t0
    summary = summarize(st, segments, mfa_stats, forces, dt)
    summary.update({"xml": out_xml, "otio": out_otio,
                    "diagnostics": str(Path(diagnostics) / "report.html")})
    if warnings:
        summary['warnings'] = warnings
    log(f"done in {dt:.1f}s · {len(segments)} segments · "
        f"{summary['spans_covered']}/{len(st.spans)} sentences covered")
    return summary


def render_cut(script: str | None, inputs: list[str], out_mp4: str, project: str,
               model: str | None = TURBO, use_llm: bool = False, overrides: str | None = None,
               use_mfa: bool = False, mfa_bin: str = mfa_adapter.MFA_BIN,
               weights: ScorerWeights = ScorerWeights(), log=print, *,
               engine: str = DEFAULT_ENGINE, vocab=()) -> dict:
    from .render import render                     # local: only the render path needs ffmpeg wiring
    t0 = time.perf_counter()
    st, segments, span_by_id, mfa_stats, forces = build_segments(
        script, inputs, project, model, use_llm, overrides, use_mfa, mfa_bin, weights, log,
        engine=engine, vocab=vocab)
    segments, _elog, assets, overlays = apply_project_edits(segments, st, project)

    log(f"[9/9] render MP4 ({len(segments)} segments)…")
    r = render(segments, assets, out_mp4, str(Path(project) / "cache"), log=log,
               size=stored_size(project, MAIN))
    from .broll_inset import inset_appearances
    appearances, _, warnings = inset_appearances(project, segments, overlays, assets, TIMEBASE)
    if appearances:
        warnings.insert(0, "MP4 export omits the inset picture.")
    if has_enabled_effects(overlays):
        warnings.append("MP4 export omits zooms and highlights.")
    if warnings:
        r['warnings'] = warnings
        for warning in warnings:
            log(f"Warning: {warning}")
    dt = time.perf_counter() - t0
    r.update({
        "takes": len(st.assets), "sentences": len(st.spans),
        "spans_covered": len({s.span_id for s in speech_segments(segments)}),
        "seconds": round(dt, 1),
    })
    log(f"done in {dt:.1f}s · rendered {r['rendered_frames']} frames "
        f"(expected {r['expected_frames']}, Δ{r['frame_delta']}) · A/V skew {r['av_sync_seconds']}s")
    return r


def _label_counts(spoken_by_asset) -> dict:
    counts: dict[str, int] = {}
    for spoken in spoken_by_asset.values():
        for t in spoken:
            counts[t.label.value] = counts.get(t.label.value, 0) + 1
    return counts
