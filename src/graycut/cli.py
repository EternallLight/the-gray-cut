"""graycut CLI (PLAN Phase 1 deliverable).

    graycut align [--script script.md] --inputs 1.mp4 2.mp4 ... \
      --out exports/premiere.xml --otio exports/timeline.otio --diagnostics diagnostics/
"""
from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path

from .asr import DEFAULT_ENGINE, TURBO
from .mfa import MFA_BIN
from .pipeline import align, render_cut
from .sequences import COVERAGE, MAIN, sequence_path


def _common_engine_args(p) -> None:
    p.add_argument("--script", default=None,
                   help="script.md; omit to derive one from the takes (script-free mode)")
    p.add_argument("--inputs", required=True, nargs="+")
    p.add_argument("--engine", default=DEFAULT_ENGINE,
                   help=f"transcription engine (default: {DEFAULT_ENGINE}); a hosted "
                        "engine authenticates from the environment in headless use — "
                        "there is deliberately no flag for a credential")
    p.add_argument("--model", default=TURBO,
                   help="MLX Whisper HF repo; ignored by a non-local engine unless "
                        "you pass one of its own model ids")
    p.add_argument("--llm-lexicon", action="store_true",
                   help="draft spoken variants with `claude -p` (cached; heuristic fallback)")
    p.add_argument("--overrides", default=None,
                   help="JSON with forceTake {span_id: take_id} (default: <project>/overrides.json)")
    p.add_argument("--mfa", action="store_true",
                   help="MFA precision alignment on selected spans (own conda env; falls back if absent)")
    p.add_argument("--mfa-bin", default=MFA_BIN, help="path to the mfa binary in its conda env")
    p.add_argument("--vocab", default="",
                   help="names and jargon to bias transcription towards, separated by "
                        "commas or newlines; changing them re-transcribes the takes")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="graycut")
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("align", help="raw takes + script -> Premiere-importable rough cut")
    _common_engine_args(a)
    a.add_argument("--out", required=True, help="FCP7 xmeml output path")
    a.add_argument("--otio", required=True, help="OTIO output path")
    a.add_argument("--diagnostics", required=True, help="diagnostics output dir")
    a.add_argument("--project", default=None,
                   help="bundle dir for cache/lexicon (default: alongside diagnostics)")

    r = sub.add_parser("render", help="raw takes + script -> frame-accurate rendered MP4")
    _common_engine_args(r)
    r.add_argument("--out", required=True, help="rendered MP4 output path")
    r.add_argument("--project", required=True,
                   help="bundle dir with the warm cache from `align` (reuses ASR/MFA)")

    s = sub.add_parser("serve", help="JSON-RPC 2.0 server over stdio (app shell backend, D8)")
    s.add_argument("--model", default=TURBO, help="default MLX Whisper HF repo")
    s.add_argument("--engine", default=DEFAULT_ENGINE,
                   help=f"transcription engine the server starts on (default: "
                        f"{DEFAULT_ENGINE}); a client may select another one in the "
                        "initialize handshake")

    b = sub.add_parser("benchmark",
                       help="score the auto-cut against a human Premiere edit (informational; taste, not correctness)")
    b.add_argument("--reference", required=True, help="reference edit xmeml (fixtures/cmux/reference-edit.xml)")
    b.add_argument("--golden", default=None,
                   help="engine golden_segments.json (default: fixtures/cmux/golden_segments.json)")
    b.add_argument("--script", default=None, help="script.md for the boundary-class split (optional)")
    b.add_argument("--project", default=None, help="live mode: bundle dir with warm cache (else uses --golden)")
    b.add_argument("--inputs", nargs="+", default=None, help="live mode: take files (recomputes segments)")
    b.add_argument("--json", action="store_true", help="also print the full report as JSON")

    q = sub.add_parser("qa", help="defect census on a RENDERED cut (missing sentences, "
                                  "repeats, silences) — chunked-whisper, local")
    _common_engine_args(q)
    q.add_argument("--mp4", required=True, help="the rendered MP4 to audit")
    q.add_argument("--project", required=True,
                   help="bundle dir with the warm cache from `align`")
    q.add_argument("--allow-unverified", action="store_true",
                   help="QA an MP4 no render stamp vouches for (pre-stamp or external "
                        "render); seek times may not match the current timeline")

    g = sub.add_parser("mg-brief", help="script (+ coverage plan) -> instructions for the motion-graphics agent")
    g.add_argument("--script", required=True, help="script.md")
    g.add_argument("--plan", default=None, help="coverage.json with per-passage verdicts (optional)")
    g.add_argument("--out", default=None,
                   help="brief output path (default: stdout); the data file is written next to it as .json")

    c = sub.add_parser("plan-coverage", help="project bundle -> coverage.json for `graycut mg-brief --plan`")
    c.add_argument("--project", required=True, help="bundle dir with project.json and prepared screencasts")
    c.add_argument("--script", default=None, help="script.md (default: the script named in project.json)")
    c.add_argument("--provider", required=True, help="AI provider id")
    c.add_argument("--model", required=True, help="AI model")
    c.add_argument("--effort", default=None, help="AI effort level")
    c.add_argument("--sections", default=None, help="comma-separated section ids (default: every section)")
    c.add_argument("--engine", default=DEFAULT_ENGINE,
                   help=f"engine the screencast transcripts were made with (default: {DEFAULT_ENGINE})")
    c.add_argument("--dry-run", action="store_true",
                   help="show sections, screencast readiness and transcript size without calling the provider")

    t = sub.add_parser("retell",
                       help="written script + takes that retell it -> <project>/script.retold.md: the script's "
                            "headings over the sentences really said; pass that file to `graycut align --script`")
    t.add_argument("--script", required=True, help="the written script.md the takes retell")
    t.add_argument("--inputs", required=True, nargs="+")
    t.add_argument("--project", required=True, help="bundle dir for the cache and script.retold.md")
    t.add_argument("--provider", required=True, help="AI provider id")
    t.add_argument("--model", required=True, help="AI model")
    t.add_argument("--effort", default=None, help="AI effort level")
    t.add_argument("--engine", default=DEFAULT_ENGINE,
                   help=f"transcription engine (default: {DEFAULT_ENGINE}); use the one `graycut align` will use")
    t.add_argument("--vocab", default="", help="the same names and jargon `graycut align` gets")

    k = sub.add_parser("pick-score",
                       help="share of a frozen reference's narration seconds where a cut shows the same footage")
    k.add_argument("--reference", required=True, help="frozen reference JSON (fixtures/pick-reference/)")
    k.add_argument("--project", default=None, help="bundle dir to score; it is read through a private copy")
    k.add_argument("--candidate", default=None, help="pick file to score instead of a project")
    k.add_argument("--cursor", type=int, default=None,
                   help="score the project as it was after this many edits (default: its saved state)")
    k.add_argument("--engine", default=DEFAULT_ENGINE,
                   help=f"engine the takes were transcribed with (default: {DEFAULT_ENGINE})")
    k.add_argument("--save", default=None, help="also write the scored cut's picks to this file")
    k.add_argument("--json", action="store_true", help="print the result as JSON")

    n = sub.add_parser("check-clip-notes",
                       help="project bundle -> screencast clips that break the script's Clip and Do not use notes")
    n.add_argument("--project", required=True, help="bundle dir with project.json, edits.json and bin.json or media.json")

    h = sub.add_parser("graphics-render",
                       help="time, check and render a video's motion graphics into a staging folder")
    h.add_argument("--video-folder", default=None, help="the project's linked folder, <repository>/videos/<slug>")
    h.add_argument("--srt", default=None, help="words.srt exported from the current cut")
    h.add_argument("--plan", default=None,
                   help="motion-graphics-brief.json written for the current cut; needed when the video folder "
                        "has no visual-plan.md")
    h.add_argument("--log", default=None, help="file for everything the scripts print (default: stderr)")
    h.add_argument("--all", action="store_true", help="render every segment again, reuse nothing")
    h.add_argument("--preflight", action="store_true", help="only run the refusal checks; nothing is written")
    h.add_argument("--draft", action="store_true",
                   help="render the scenes that need it at a quarter of their size, as drafts under the same file names")
    h.add_argument("--only", default=None, help="render only this scene id and reuse every other published file")
    h.add_argument("--placed", default=None, help="comma-separated scene ids placed on the timeline, for --only")
    h.add_argument("--build", default=None, metavar="WORK",
                   help="the project's graphics work folder; build the planned scenes with the video-builder skill "
                        "before the render")
    h.add_argument("--archive", default=None, metavar="SLUG",
                   help="with --build, the other video in current-video that may be archived")
    h.add_argument("--build-note", action="append", default=None, metavar="TEXT",
                   help="with --build, a paragraph for the build session; makes the session run")
    h.add_argument("--publish", default=None, metavar="PROJECT",
                   help="bundle dir with project.json; publish the staged set for it at once instead of waiting "
                        "for done on stdin")

    f = sub.add_parser("footage-map",
                       help="project bundle -> a timed log of what is on screen in every screencast, made once "
                            "by Claude Haiku and cached in the project; use it on a project that is not being "
                            "mapped in the app")
    f.add_argument("--project", required=True, help="bundle dir with media.json")
    f.add_argument("--dry-run", action="store_true",
                   help="print what is left to map and the estimated cost and time without calling the model")

    argv = sys.argv[1:] if argv is None else argv
    args = ap.parse_args(argv)
    if args.cmd == "graphics-render":
        if not args.preflight and not args.srt:
            ap.error("graphics-render needs --srt unless --preflight is given")
        if args.draft and args.all:
            ap.error("--draft cannot be used with --all")
        if args.build and (args.only or args.all or not args.plan):
            ap.error("--build needs --plan and cannot be used with --only or --all")
        from .graphics_run import run
        return run(args)
    if args.cmd == "check-clip-notes":
        from .clip_notes import check
        try:
            lines, code = check(args.project)
        except (OSError, ValueError, LookupError, TypeError, AttributeError) as exc:
            print(f"check-clip-notes failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 2
        print("\n".join(lines))
        return code

    if args.cmd == "mg-brief":
        from .visual_brief import brief_data, render_brief, write_brief_files
        try:
            script = Path(args.script).read_bytes()
            plan = json.loads(Path(args.plan).read_bytes()) if args.plan else None
            brief = render_brief(script, plan)
            if args.out:
                out = Path(args.out)
                if out.suffix == ".json":
                    raise ValueError("--out names the brief's Markdown file; its data file gets the same name with .json")
                write_brief_files(out, brief, brief_data(script, plan))
            else:
                sys.stdout.write(brief)
        except (ValueError, OSError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        return 0
    if hasattr(args, "vocab"):
        from .script_norm import parse_vocabulary
        args.vocab = parse_vocabulary(args.vocab)

    # Redact both streams when a key is in the environment; `serve` wraps its own.
    from . import credentials
    if args.cmd != "serve" and any(credentials.has_api_key(e) for e in credentials.ENV_VARS):
        sys.stdout = credentials.RedactingStream(sys.stdout)
        sys.stderr = credentials.RedactingStream(sys.stderr)

    if getattr(args, "engine", None) is not None:
        # Fail on a bad engine id before ingest, and before `serve` takes stdout.
        from .asr import UnknownEngineError, get_engine
        try:
            get_engine(args.engine)
        except UnknownEngineError as e:
            print(str(e), file=sys.stderr)
            return 2

    if args.cmd == "serve":
        from .server import serve
        return serve(model=args.model, engine=args.engine)

    if args.cmd == "plan-coverage":
        from .broll_run import plan_project

        def phase(event):
            if "phase" in event:
                text = f": {event['text']}" if event.get("text") else ""
                print(f"{event['section_id']} {event['phase']}{text}", file=sys.stderr)
        try:
            plan = plan_project(args.project, args.provider, args.model, script=args.script, effort=args.effort,
                                engine=args.engine, dry_run=args.dry_run, progress=phase,
                                section_ids=args.sections.split(",") if args.sections else None)
        except Exception as exc:
            print(f"plan-coverage failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 2
        if args.dry_run:
            print("Would run: " + shlex.join(["graycut", *(a for a in argv if a != "--dry-run")]))
        else:
            from . import graphics_scenes
            from .visual_brief import share_percent, write_plan_files
            graphics, cut, project = plan["graphics"], plan["cut_short"], Path(args.project)
            graphics_scenes.clear(project)
            print(sequence_path(project, MAIN, COVERAGE))
            print(f"Graphics: {graphics['seconds']:.1f} s of {graphics['narration_s']:.1f} s narration, "
                  f"{share_percent(graphics['seconds'], graphics['narration_s']):.1f}% (cap {graphics['cap']:.0%})")
            if cut:
                print(f"Cut short: {cut} section{'s' * (cut != 1)} kept an earlier draft")
            try:
                script = args.script or project / json.loads((project / "project.json").read_bytes())["script"]
                record = write_plan_files(project, Path(script).read_bytes(), plan)["record"]
            except (ValueError, OSError) as exc:
                print(f"coverage.json was written, but the brief and the record list were not: {exc}"
                      + (". Plan every section again, without --sections." if isinstance(exc, ValueError) else ""),
                      file=sys.stderr)
                return 2
            print(f"Record list: {record['items']} recording{'s' * (record['items'] != 1)} "
                  f"for {record['seconds']:.1f} s of narration")
        return 0

    if args.cmd == "retell":
        from .pipeline import retell_script
        try:
            print(retell_script(args.script, args.inputs, args.project, TURBO, args.engine, args.vocab,
                                {"provider": args.provider, "model": args.model, "effort": args.effort},
                                log=lambda message: print(message, file=sys.stderr)))
        except Exception as exc:
            print(f"retell failed: {exc}", file=sys.stderr)
            return 2
        return 0

    if args.cmd == "footage-map":
        import signal
        from .broll_media import load_bin, visible_media
        from .cancel import Cancelled, CancelToken
        from .edits import load_history, replay_media
        from .footage_map import estimate, map_footage
        cancel = CancelToken()
        try:
            media_bin = load_bin(args.project)
            media = visible_media(replay_media(load_history(args.project), media_bin.entries, whole_bin=True).media, media_bin)
            names = {entry.id: entry.asset.filename for entry in media.values()}
            if args.dry_run:
                plan = estimate(args.project, media.values())
                for item in plan["files"]:
                    print(f"{names[item['media_id']]}: {item['seconds']:.0f} s to map in {item['stretches']} parts, "
                          f"about ${item['cost_usd']:.2f}")
                print(f"To map: {plan['screencasts']} screencasts, {plan['seconds']:.0f} s, {plan['stretches']} parts, "
                      f"about ${plan['cost_usd']:.2f} and {plan['time_s'] / 60:.0f} min")
                return 0
            previous = signal.signal(signal.SIGINT, lambda *_: cancel.cancel())
            try:
                result = map_footage(args.project, media.values(), cancel, lambda event: print(
                    f"{names[event['media_id']]}: {event['done_s']:.0f} of {event['duration_s']:.0f} s, part "
                    f"{event['stretches_done']} of {event['stretches_total']}, ${event['cost_usd']:.2f}", file=sys.stderr))
            finally:
                signal.signal(signal.SIGINT, previous)
        except Cancelled:
            print("footage-map cancelled; every finished part is saved", file=sys.stderr)
            return 130
        except (ValueError, OSError) as exc:
            print(f"footage-map failed: {exc}", file=sys.stderr)
            return 2
        for item in result["files"]:
            print(f"{names[item['media_id']]}: {item['state']}, {item['done_s']:.0f} of {item['duration_s']:.0f} s"
                  + (f": {item['error']}" if item["error"] else ""))
        print(f"{result['sessions']} sessions, ${result['cost_usd']:.2f}, {result['elapsed_s']:.0f} s")
        return 0 if all(item["state"] in ("mapped", "off") for item in result["files"]) else 2

    if args.cmd == "pick-score":
        from .pick_score import load_pieces, project_pieces, report, score
        from .server import RpcError
        from .store import atomic_write
        if (args.project is None) == (args.candidate is None):
            print("pick-score needs exactly one of --project and --candidate", file=sys.stderr)
            return 2
        try:
            candidate = (load_pieces(args.candidate) if args.candidate
                         else project_pieces(args.project, args.cursor, args.engine))
            result = score(load_pieces(args.reference), candidate)
            if args.save:
                atomic_write(args.save, {"schema_version": 1, "pieces": candidate})
        except (ValueError, OSError, RpcError) as exc:
            print(f"pick-score failed: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result) if args.json else report(result))
        return 0

    project = getattr(args, "project", None)
    if args.cmd == "align":
        project = project or str(Path(args.diagnostics).resolve().parent)
    from .edits import load_history
    if getattr(args, "inputs", None) and not (project and load_history(project).source_generation):
        from .ingest import validate_recording_ids
        try:
            validate_recording_ids(args.inputs)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    if args.cmd == "benchmark":
        from .benchmark import run_cli
        rep = run_cli(args.reference, args.golden, args.script, args.project, args.inputs)
        if args.json:
            print("\n" + json.dumps(rep, indent=2))
        return 0

    if args.cmd == "qa":
        from .asr import asr_cache_paths, load_asr_cache
        from .ingest import _probe, _sha256
        from .pipeline import apply_project_edits, build_segments
        from .qa import run_qa
        # build_segments would source-transcribe any take missing from the ASR
        # cache (minutes, and real money on a hosted engine) under a "qa" banner;
        # align owns warming it. Caches are per engine, so a locally warmed take
        # is cold for a hosted one and the guard still holds.
        cache_root = Path(args.project) / "cache"
        cold = [p for p in args.inputs
                if all(load_asr_cache(path) is None
                       for path in asr_cache_paths(cache_root, _sha256(Path(p)), args.engine,
                                                   args.model, args.vocab,
                                                   audio_timing=_probe(Path(p))['audio_timing']))]
        if cold:
            names = ", ".join(Path(p).name for p in cold[:4])
            print(f"no {args.engine} ASR cache for {len(cold)} take(s) "
                  f"({names}{'…' if len(cold) > 4 else ''}): run `graycut align "
                  f"--engine {args.engine}` first — qa never transcribes source takes",
                  file=sys.stderr)
            return 2
        st, segments, _span_by_id, _mfa, _forces = build_segments(
            script=args.script, inputs=args.inputs, project=args.project,
            model=args.model, use_llm=args.llm_lexicon, overrides=args.overrides,
            use_mfa=args.mfa, mfa_bin=args.mfa_bin, engine=args.engine, vocab=args.vocab)
        segments, _, assets, _ = apply_project_edits(segments, st, args.project)
        report = run_qa(args.mp4, st.spans, segments, args.project, assets=assets,
                        require_stamp=not args.allow_unverified)
        print("\n" + json.dumps(report, indent=2))
        return 0

    if args.cmd == "render":
        summary = render_cut(
            script=args.script, inputs=args.inputs, out_mp4=args.out, project=args.project,
            model=args.model, use_llm=args.llm_lexicon, overrides=args.overrides,
            use_mfa=args.mfa, mfa_bin=args.mfa_bin, engine=args.engine, vocab=args.vocab)
    else:
        summary = align(
            script=args.script, inputs=args.inputs, out_xml=args.out, out_otio=args.otio,
            diagnostics=args.diagnostics, project=project, model=args.model,
            use_llm=args.llm_lexicon, overrides=args.overrides, use_mfa=args.mfa,
            mfa_bin=args.mfa_bin, engine=args.engine, vocab=args.vocab)
    print("\n" + json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
