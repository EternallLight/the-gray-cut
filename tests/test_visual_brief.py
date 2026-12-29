import hashlib
import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from graycut.broll_sections import ScriptSection, associate_source_words, parse_sections
from graycut.cli import main
from graycut.models import EditSegment
from graycut.script_norm import normalize_script
from graycut.store import atomic_write
from graycut.visual_brief import (ScriptHint, brief_data, brief_json, estimate_times, graphics_seconds, parse_hints,
                                  parse_plan, readable_plan, render_brief, scene_names, write_plan_files)
from graycut.words import CorrectedWord, output_words

HINTED = ("<!-- before any heading -->\n# Title\n\n<!-- emphasis-overlays -->\n\n"
          "### Hook\n\nHello there. Second <!-- mid paragraph --> sentence.\n\nAnother paragraph.\n\n"
          "<!-- hook hint -->\n\n### Demo\n\nOpen settings.\n\n<!--\n# Not a heading\nNot narration.\n-->\n")
TIMED = ("### Hook\n\nHi there. Absolutely; wonderful!\n\nBye **now.**\n\n"
         "### Demo\n\nGo.\n\n### End\n\nDone.\n")
LINE = "One two three four."
CAPPED = (f"### Hook\n\n{LINE} {LINE}\n\n<!-- Visual: draw the flow as a diagram. -->\n\n"
          f"### Demo\n\n{LINE} {LINE} {LINE}\n\n### End\n\n{LINE} {LINE} {LINE} {LINE} {LINE}\n")
SHOT = {"reason": "shown", "asset": "demo.mov", "source_in_s": 1.0, "source_out_s": 2.0}
BUILD = {"verdict": "motion_graphics", "reason": "concept", "idea": "Flow diagram", "mode": "full"}
CAPPED_PLAN = [
    {"span_id": 1, **BUILD}, {"span_id": 0, "verdict": "talking_head", "reason": "promise"},
    {"span_id": 2, "verdict": "weak", **SHOT}, {"span_id": 4, **BUILD, "mode": "overlay"},
    {"span_id": 3, "verdict": "screencast", **SHOT},
    *({"span_id": span_id, "verdict": "talking_head", "reason": "outro"} for span_id in range(5, 10))]
NAMED = ("# RTK reaches version 1\n\nIn that earlier test, RTK was about 31% cheaper. "
         "It’s the user's “best” café—maybe. RTK is fast. Rtk is fast.\n\n"
         "# One two three four five six seven eight nine ten eleven twelve\n\n"
         "v1.0-beta of the new/old tool's (really) fast mode works.\n\n# 日本語\n\nNext. Next. Next2.\n")
ROW = ("### Hook\n\nAlpha beta gamma. Delta **epsilon** zeta.\n\n<!-- Visual: draw a chart here. -->\n\n"
       "### Demo\n\nEta theta iota. Kappa lambda mu. Nu xi omicron.\n\n### End\n\nPi rho sigma.\n")
ROW_PLAN = [
    {"span_id": 0, **BUILD}, {"span_id": 1, "verdict": "motion_graphics", "reason": "concept", "mode": "overlay"},
    {"span_id": 2, "verdict": "weak", **SHOT},
    {"span_id": 3, "verdict": "motion_graphics", "reason": "concept", "idea": "Three boxes"},
    {"span_id": 5, "verdict": "talking_head", "reason": "outro"}]
SPOKEN = "# Demo\n\nThe first one. The second one here. Third. Last words.\n"
EXAMPLE = ("# Hook\n\nHello there.\n\n# RTK reaches version 1\n\nRTK reaches version one today. "
           "In Claude Code, those rules shorten tool output. That saves some tokens.\n\n"
           "# Compared with the earlier test\n\nRTK was about 31% cheaper than plain Claude.\n")
EXAMPLE_PLAN = [
    {"span_id": 2, "verdict": "motion_graphics", "reason": "concept", "mode": "full",
     "idea": "Claude Code branches to two paths: shorten tool output, or send it whole."},
    {"span_id": 4, "verdict": "motion_graphics", "reason": "number", "mode": "overlay"}]
EXAMPLE_WORDS = [
    (1, 60, 370, "RTK"), (1, 410, 840, "reaches"), (1, 880, 1310, "version"), (1, 1350, 1660, "one"),
    (1, 1700, 2070, "today."), (2, 2410, 2690, "In"), (2, 2730, 3130, "Claude"), (2, 3170, 3510, "Code,"),
    (2, 3550, 3920, "those"), (2, 3960, 4330, "rules"), (2, 4370, 4800, "shorten"), (2, 4840, 5180, "tool"),
    (2, 5220, 5620, "output."), (3, 5960, 6300, "That"), (3, 6340, 6710, "saves"), (3, 6750, 7090, "some"),
    (3, 7130, 7530, "tokens."), (4, 7870, 8180, "RTK"), (4, 8220, 8530, "was"), (4, 8570, 8940, "about"),
    (4, 8980, 9260, "31"), (4, 9300, 9730, "cheaper"), (4, 9770, 10110, "than"), (4, 10150, 10520, "plain"),
    (4, 10560, 10960, "Claude.")]
EXAMPLE_SHA256 = "9796e9829fd03da6f7bc0f80182c7ce44c77957162a2c389ac30e52bbcb3b519"
SCENE_SHAPE = [("id", str), ("section", str), ("section_title", str), ("span", int), ("mode", str), ("idea", str),
               ("sentence", str), ("at", list), ("voiceover", str)]


def outline(md):
    spans = normalize_script(md)[0]
    return spans, parse_sections(md, spans)


def plan_for(md, passages):
    return {"schema_version": 1, "script_sha256": hashlib.sha256(md.encode()).hexdigest(), "passages": passages}


def built(md, *span_ids):
    return plan_for(md, [{"span_id": span_id, **BUILD} for span_id in span_ids])


def cut(*words):
    return [{"span_id": span_id, "start_ms": 1000 * place, "end_ms": 1000 * place + 400, "text": text}
            for place, (span_id, text) in enumerate(words)]


def placed(data):
    return [(scene["id"], scene["at"], scene["voiceover"]) for scene in data["scenes"]]


def runs(brief):
    found, section = [], None
    for line in brief.splitlines():
        if line.startswith("`section:"):
            section = line.split("`")[1]
        match = re.match(r"- \*\*([A-Z ]+)\*\* \S+, spans? ([\d–]+):", line)
        if match:
            found.append((section, match.group(1), match.group(2)))
    return found


class VisualBriefTests(unittest.TestCase):
    def test_hints_attach_to_the_section_they_follow(self):
        spans, sections = outline(HINTED)
        self.assertEqual([s.id for s in sections], ["section:0/1", "section:0/2"])
        self.assertEqual(parse_hints(HINTED, sections), [
            ScriptHint(None, "before any heading"),
            ScriptHint(None, "emphasis-overlays"),
            ScriptHint("section:0/1", "mid paragraph"),
            ScriptHint("section:0/1", "hook hint"),
            ScriptHint("section:0/2", "# Not a heading\nNot narration."),
        ])
        self.assertEqual([" ".join(s.text.split()) for s in spans],
                         ["Hello there.", "Second sentence.", "Another paragraph.", "Open settings."])

    def test_hints_render_verbatim_and_never_as_passages(self):
        brief = render_brief(HINTED.encode())
        document, hook, demo = brief.split("\n## ")[3:6]
        self.assertIn("> before any heading\n\n> emphasis-overlays", document)
        self.assertIn("> mid paragraph\n\n> hook hint", hook)
        self.assertIn("> # Not a heading\n> Not narration.", demo)
        passages = [line for line in brief.splitlines() if line.startswith("- **")]
        self.assertFalse(any("hint" in line or "Not narration" in line for line in passages))

    def test_clock_reproduces_scene_timing(self):
        spans, sections = outline(TIMED)
        self.assertEqual(estimate_times(sections, spans), {
            0: (0.0, 0.67), 1: (0.89, 1.864), 2: (2.754, 3.424), 3: (11.714, 12.049), 4: (14.139, 14.474)})

    def test_plan_validation_errors(self):
        script = TIMED.encode()
        span_ids = set(range(5))
        good = {"span_id": 3, "verdict": "screencast", "reason": "shown", "source_in_s": 1.0, "source_out_s": 2.0}
        self.assertEqual(parse_plan(plan_for(TIMED, [good]), script, span_ids), {3: good})
        cases = [
            ([{**good, "verdict": "b-roll"}], "unknown verdict 'b-roll'"),
            ([{**good, "span_id": 9}], "unknown span_id 9"),
            ([good, {**good, "verdict": "weak"}], "duplicate span_id 3"),
            ([{**good, "source_out_s": None}], "screencast span 3 needs source_in_s < source_out_s"),
            ([{**good, "source_in_s": 5.0}], "screencast span 3 needs source_in_s < source_out_s"),
        ]
        record = {"kind": "page", "where": "https://github.com/rtk-ai/rtk", "what": "Scroll the README."}
        asked = {"span_id": 4, "verdict": "talking_head", "reason": "no footage", "record": record}
        self.assertEqual(parse_plan(plan_for(TIMED, [asked, {**good, "record": None}]), script, span_ids),
                         {4: asked, 3: {**good, "record": None}})
        cases += [
            ([{**good, "record": record}], "coverage plan: span 3 is screencast and cannot carry a record"),
            ([{**asked, "verdict": "motion_graphics"}], "span 4 is motion_graphics and cannot carry a record"),
            ([{**asked, "record": {**record, "where": "the RTK website"}}],
             "coverage plan: span 4: record of kind page needs a full URL in where"),
            ([{**asked, "record": {"kind": "app", "where": "The Gray Cut"}}],
             "coverage plan: span 4: record needs kind (page, terminal or app), where and what"),
            ([{**asked, "verdict": "weak", "record": {**record, "what": "One.\nTwo."}}],
             "coverage plan: span 4: record needs kind (page, terminal or app), where and what"),
        ]
        cases += [([{**asked, "record": {**record, "where": url}}], "record of kind page needs a full URL")
                  for url in ("https:///missing-host", "https://#fragment", "https://[broken", "https://host:bad")]
        cases.append(([{**asked, "record": {**record, "what": "\ud800"}}], "record needs kind"))
        card = {"span_id": 2, "verdict": "motion_graphics", "reason": "card", "mode": "overlay", "idea": "Card"}
        ref = {"asset_id": "demo.mov", "source_s": 1.5}
        self.assertEqual(parse_plan(plan_for(TIMED, [{**card, "under": "screencast", "refs": [ref]}]), script, span_ids),
                         {2: {**card, "under": "screencast", "refs": [ref]}})
        cases += [([{**card, "under": under}], f"coverage plan: span 2 has unknown under {under!r}")
                  for under in ("desk", 3, [])]
        cases += [([{**card, "refs": refs}], "coverage plan: span 2 refs must be a list of {asset_id, source_s}")
                  for refs in ("demo.mov", [{"asset_id": "demo.mov"}], [{**ref, "source_s": -1}],
                               [{**ref, "source_s": float("nan")}], [{**ref, "asset_id": ""}], [{**ref, "source_s": True}])]
        for passages, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, re.escape(message)):
                parse_plan(plan_for(TIMED, passages), script, span_ids)
        with self.assertRaisesRegex(ValueError, "script_sha256 does not match"):
            parse_plan(plan_for(TIMED + "\nEdited.", [good]), script, span_ids)

    def test_plan_turns_into_build_and_skip_runs(self):
        plan = plan_for(TIMED, [
            {"span_id": 2, "verdict": "motion_graphics", "reason": "concept", "idea": "Greeting card", "mode": "full"},
            {"span_id": 1, "verdict": "weak", "reason": "roughly fits"},
            {"span_id": 3, "verdict": "screencast", "reason": "shown", "asset": "demo.mov",
             "source_in_s": 72.5, "source_out_s": 80.0},
            {"span_id": 4, "verdict": "talking_head", "reason": "outro"},
        ])
        brief = render_brief(TIMED.encode(), plan)
        self.assertEqual(runs(brief), [("section:0", "UNASSESSED", "0"), ("section:0", "WEAK", "1"),
                                       ("section:0", "BUILD", "2"), ("section:1", "SKIP", "3"),
                                       ("section:2", "TALKING HEAD", "4")])
        self.assertIn('- **BUILD** 0:02.754–0:03.424, span 2: "Bye now.". Build motion graphics here.\n'
                      "  - scene `SceneByeNow`, span 2, full screen\n"
                      "  - span 2 idea (full screen): Greeting card\n", brief)
        overlay = plan_for(TIMED, [{"span_id": 2, "verdict": "motion_graphics", "reason": "concept",
                                    "idea": "Greeting card", "mode": "overlay"}])
        self.assertIn("  - scene `SceneByeNow`, span 2, overlay\n"
                      "  - span 2 idea (overlay above the talking head or screencast): Greeting card",
                      render_brief(TIMED.encode(), overlay))
        with self.assertRaisesRegex(ValueError, "unknown mode"):
            render_brief(TIMED.encode(), plan_for(TIMED, [{"span_id": 2, "verdict": "motion_graphics",
                                                          "reason": "concept", "mode": "corner"}]))
        self.assertIn("- **SKIP** 0:11.714–0:12.049, span 3:", brief)
        self.assertIn("  - `demo.mov` 1:12.500–1:20.000", brief)

    def test_an_overlay_scene_says_what_is_under_it(self):
        card = {"span_id": 2, "verdict": "motion_graphics", "reason": "concept", "idea": "Greeting card", "mode": "overlay"}
        side = "overlay beside the big talking head in the 900 px side band"
        over = "overlay over a screencast that stays visible"
        for under, words in (("talking_head", side), ("screencast", over)):
            plan = plan_for(TIMED, [{**card, "under": under}])
            self.assertIn(f"  - scene `SceneByeNow`, span 2, {words}\n  - span 2 idea ({words}): Greeting card\n",
                          render_brief(TIMED.encode(), plan))
            self.assertEqual(brief_data(TIMED.encode(), plan)["scenes"][0]["under"], under)
        old = brief_data(TIMED.encode(), plan_for(TIMED, [card]))["scenes"][0]
        self.assertNotIn("under", old)
        full = plan_for(TIMED, [{**card, "mode": "full", "under": "talking_head"}])
        self.assertNotIn("under", brief_data(TIMED.encode(), full)["scenes"][0])
        self.assertIn("  - scene `SceneByeNow`, span 2, full screen\n", render_brief(TIMED.encode(), full))

    def test_without_the_media_refs_are_listed_by_screencast_and_second(self):
        refs = [{"asset_id": "demo.mov", "source_s": 1.5}, {"asset_id": "other.mov", "source_s": 0}]
        plan = plan_for(TIMED, [{"span_id": 2, "verdict": "motion_graphics", "reason": "mascot", "mode": "full",
                                 "idea": "Cloud mascot", "refs": refs}])
        self.assertEqual(brief_data(TIMED.encode(), plan)["scenes"][0]["refs"], refs)
        self.assertIn("  - scene `SceneByeNow`, span 2, full screen\n    - ref `demo.mov` at 1.50 s\n"
                      "    - ref `other.mov` at 0.00 s\n  - span 2 idea", render_brief(TIMED.encode(), plan))
        with tempfile.TemporaryDirectory() as tmp:
            write_plan_files(tmp, TIMED.encode(), plan)
            self.assertEqual(json.loads(Path(tmp, "motion-graphics-brief.json").read_text())["scenes"][0]["refs"], refs)
            self.assertFalse(Path(tmp, "motion-graphics-refs").exists())
            write_plan_files(tmp, TIMED.encode(), plan, assets={})
            self.assertNotIn("refs", json.loads(Path(tmp, "motion-graphics-brief.json").read_text())["scenes"][0])
            self.assertNotIn("    - ref ", Path(tmp, "motion-graphics-brief.md").read_text())

    def test_the_rules_say_each_overlay_names_what_is_under_it(self):
        brief = render_brief(TIMED.encode())
        self.assertNotIn("Keep matching screencasts beneath them", brief)
        self.assertIn("- Each overlay scene names what is under it: talking_head puts the card beside the big talking "
                      "head in the 900 px side band; screencast puts the card over footage that stays visible. Only "
                      "full-screen graphics replace the footage.\n", brief)

    def test_skip_run_lists_each_shared_source_once(self):
        shot = {"verdict": "screencast", "reason": "shown", "asset": "demo.mov", "source_in_s": 1.0, "source_out_s": 9.0}
        plan = plan_for(TIMED, [{**shot, "span_id": 0}, {**shot, "span_id": 1},
                                {**shot, "span_id": 2, "asset": "other.mov"}])
        brief = render_brief(TIMED.encode(), plan)
        self.assertEqual(runs(brief)[0], ("section:0", "SKIP", "0–2"))
        self.assertIn('- **SKIP** 0:00.000–0:03.424, spans 0–2: "Hi there." … "Bye now.".', brief)
        self.assertEqual(re.findall(r"^  - .*$", brief, re.M), ["  - `demo.mov` 0:01.000–0:09.000",
                                                                 "  - `other.mov` 0:01.000–0:09.000"])

    def test_no_plan_leaves_every_section_unassessed(self):
        brief = render_brief(TIMED.encode())
        self.assertEqual(runs(brief), [("section:0", "UNASSESSED", "0–2"), ("section:1", "UNASSESSED", "3"),
                                       ("section:2", "UNASSESSED", "4")])
        self.assertIn("`section:0`, estimated 0:00.000–0:03.424", brief)

    def test_a_fully_assessed_brief_allows_graphics_only_in_build_runs_and_states_the_budget(self):
        plan = plan_for(CAPPED, CAPPED_PLAN)
        brief = render_brief(CAPPED.encode(), plan)
        spans, sections = outline(CAPPED)
        times = estimate_times(sections, spans)
        build = graphics_seconds(parse_plan(plan, CAPPED.encode(), set(times)), times)
        self.assertAlmostEqual(build, 2.68)
        self.assertIn("## Graphics budget\n\n- Cap: 30% of the narration, 4 s of 13 s. Graphics include their holds and pauses; "
                      f"narration seconds exclude pauses.\n- BUILD runs below: {build:.0f} s, 20.0%.\n\n## ", brief)
        self.assertEqual([run for run in runs(brief) if run[1] == "BUILD"],
                         [("section:0", "BUILD", "1"), ("section:1", "BUILD", "4")])
        refusals = {"SKIP": "Do not build graphics here.", "WEAK": "Do not build graphics here.",
                    "TALKING HEAD": "No graphics."}
        marked = [line for line in brief.splitlines() if line.startswith("- **")]
        self.assertEqual({line.split("**")[1] for line in marked}, {"BUILD", *refusals})
        for line in marked:
            label = line.split("**")[1]
            self.assertTrue(label == "BUILD" or line.endswith(refusals[label]), line)
        self.assertIn('span 2: "One two three four.". The screencast only roughly fits. Keep it or the talking head. '
                      "Do not build graphics here.", brief)
        self.assertIn("> Visual: draw the flow as a diagram.", brief)
        self.assertTrue(brief.endswith(
            "## Checklist\n\n- Build exactly the scenes listed in `motion-graphics-brief.json`, one file per scene, "
            "named by its id. Build no other graphics: a scene file that is not in that list stops the graphics from "
            "being aligned.\n- A script hint adds no scene by itself; it only says what a BUILD run should show.\n"
            "- After recording, re-time every scene from `words.srt` instead of these estimates.\n"
            "- Scene ids come from this brief. Do not rename a scene.\n"), brief[-500:])
        self.assertIn('span 1: "One two three four.". Build motion graphics here.\n'
                      "  - scene `SceneOneTwoThreeFour2`, span 1, full screen\n", brief)
        self.assertIn("  - scene `SceneOneTwoThreeFour5`, span 4, overlay\n", brief)
        self.assertEqual(brief.count("  - scene `"), 2)

    def test_no_line_of_the_brief_permits_a_graphic_outside_a_build_run(self):
        partial = render_brief(CAPPED.encode(), plan_for(CAPPED, CAPPED_PLAN[:5]))
        self.assertIn("- Cap: 30% of the narration, 4 s of 13 s. Graphics include their holds and pauses; narration seconds exclude "
                      "pauses.\n- BUILD runs below: 3 s, 20.0%.\n\n## ", partial)
        self.assertIn('spans 5–9: "One two three four." … "One two three four.". No coverage verdict. '
                      "No scene is planned here.", partial)
        self.assertIn("- Middle sections are screencast-first.\n", partial)
        self.assertIn("big talking head. A scene in the first or last section is full screen or an `[OVERLAY]` scene "
                      "in the 900 px side band.\n", partial)
        for brief in (partial, render_brief(CAPPED.encode()), render_brief(CAPPED.encode(), plan_for(CAPPED, CAPPED_PLAN))):
            checklist = brief.split("## Checklist\n\n")[1].splitlines()[0]
            for line in brief.splitlines():
                self.assertTrue("Build" not in line or line.startswith("- **BUILD**") or line == checklist, line)
            for gone in ("FALLBACK", "cheap", "Follow the global rules", "Build graphics there only", "may be built",
                         "explicit script hint", "UNASSESSED runs may add", "Outside UNASSESSED runs",
                         "the checklist says", "The checklist says", "Build the BUILD runs", "Keep scene ids stable"):
                self.assertNotIn(gone, brief)
        self.assertNotIn("  - scene `", render_brief(CAPPED.encode()))

    def test_stretching_over_the_cap_gets_no_brief(self):
        with self.assertRaisesRegex(ValueError, "over the 30% cap"):
            render_brief(CAPPED.encode(), built(CAPPED, 0, 2, 3))
        spans, sections = outline(CAPPED)
        times = estimate_times(sections, spans)
        raw = parse_plan(built(CAPPED, 0, 2, 3), CAPPED.encode(), set(times))
        held = readable_plan(raw, times, sections)
        self.assertGreater(graphics_seconds(held, times), .3 * sum(b-a for a, b in times.values()))
        with tempfile.TemporaryDirectory() as tmp:
            script, plan = Path(tmp, "script.md"), Path(tmp, "coverage.json")
            script.write_text(CAPPED)
            plan.write_text(json.dumps(built(CAPPED, 0, 2, 3)))
            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(main(["mg-brief", "--script", str(script), "--plan", str(plan)]), 2)
            self.assertIn("over the 30% cap", err.getvalue())

    def test_cli_writes_the_brief_and_rejects_a_stale_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            script, plan, out = Path(tmp, "script.md"), Path(tmp, "coverage.json"), Path(tmp, "brief.md")
            script.write_text(TIMED)
            self.assertEqual(main(["mg-brief", "--script", str(script), "--out", str(out)]), 0)
            self.assertEqual(out.read_text(), render_brief(TIMED.encode()))
            self.assertEqual(Path(tmp, "brief.json").read_text(), brief_json(brief_data(TIMED.encode())))
            plan.write_text(json.dumps(built(TIMED, 3)))
            self.assertEqual(main(["mg-brief", "--script", str(script), "--plan", str(plan), "--out", str(out)]), 0)
            data = json.loads(Path(tmp, "brief.json").read_text())
            self.assertEqual((data["plan"], data["timing"], placed(data)), ("used", "estimated", [("SceneGo", [6, 6], "Go.")]))
            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(main(["mg-brief", "--script", str(script), "--out", str(Path(tmp, "brief.json"))]), 2)
            self.assertIn("--out names the brief's Markdown file", err.getvalue())
            self.assertEqual(json.loads(Path(tmp, "brief.json").read_text()), data)
            plan.write_text(json.dumps(plan_for(TIMED + "\nEdited.", [])))
            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(main(["mg-brief", "--script", str(script), "--plan", str(plan)]), 2)
            self.assertIn("script_sha256 does not match", err.getvalue())

    def test_cli_reports_a_missing_file_or_folder_in_one_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            script, missing = Path(tmp, "script.md"), Path(tmp, "missing")
            script.write_text(TIMED)
            for argv in (["--script", str(missing / "script.md")], ["--script", str(script), "--plan", str(missing)],
                         ["--script", str(script), "--out", str(missing / "brief.md")]):
                with redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(main(["mg-brief", *argv]), 2)
                self.assertEqual(len(err.getvalue().splitlines()), 1, err.getvalue())
            self.assertEqual(sorted(path.name for path in Path(tmp).iterdir()), ["script.md"])

    def test_both_writers_keep_the_old_pair_when_either_file_cannot_be_written(self):
        for caller in ("engine", "cli"):
            for existing in (False, True):
                for stage in (True, False):
                    for suffix in ("json", "md"):
                        with self.subTest(caller=caller, existing=existing, stage=stage, suffix=suffix), tempfile.TemporaryDirectory() as tmp:
                            root = Path(tmp)
                            script, plan = root / "script.md", root / "coverage.json"
                            script.write_text(TIMED)
                            plan.write_text(json.dumps(built(TIMED, 3)))
                            brief = root / "motion-graphics-brief.md"
                            data = brief.with_suffix(".json")
                            if existing:
                                write_plan_files(root, TIMED.encode())
                            before = {path: path.read_bytes() if path.exists() else None for path in (brief, data)}

                            def write(path, text):
                                if Path(path).suffix == f".{suffix}":
                                    raise OSError("disk full")
                                atomic_write(path, text)

                            replace = os.replace

                            def publish(source, target):
                                if Path(target) == brief.with_suffix(f".{suffix}"):
                                    raise OSError("cannot replace file")
                                return replace(source, target)

                            target = "graycut.visual_brief.atomic_write" if stage else "os.replace"
                            with patch(target, side_effect=write if stage else publish):
                                if caller == "engine":
                                    with self.assertRaises(OSError):
                                        write_plan_files(root, TIMED.encode(), built(TIMED, 3))
                                else:
                                    with redirect_stderr(io.StringIO()):
                                        self.assertEqual(main(["mg-brief", "--script", str(script), "--plan", str(plan),
                                                               "--out", str(brief)]), 2)
                            self.assertEqual({path: path.read_bytes() if path.exists() else None for path in before}, before)
                            self.assertEqual(sorted(path.name for path in root.iterdir()),
                                             sorted(["script.md", "coverage.json"] + ([brief.name, data.name] if existing else [])))

    def test_invalid_scene_ideas_leave_the_old_files_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_plan_files(root, TIMED.encode())
            before = {path: path.read_bytes() for path in root.iterdir()}
            for idea in ({"unexpected": "object"}, ["diagram"], 7, True):
                with self.subTest(idea=idea):
                    plan = built(TIMED, 3)
                    plan["passages"][0]["idea"] = idea
                    with self.assertRaisesRegex(ValueError, "span 3.*idea.*string"):
                        write_plan_files(root, TIMED.encode(), plan)
                    self.assertEqual({path: path.read_bytes() for path in root.iterdir()}, before)
            plan = built(TIMED, 3)
            plan["passages"][0]["idea"] = None
            self.assertEqual(brief_data(TIMED.encode(), plan)["scenes"][0]["idea"], "")

    def test_a_failed_restore_keeps_the_saved_files_and_names_their_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_plan_files(root, TIMED.encode())
            before = {path.name: path.read_bytes() for path in root.iterdir()}
            replace = os.replace

            def publish(source, target):
                if Path(target) == root / "motion-graphics-brief.md" or Path(source).suffix == ".previous":
                    raise OSError("cannot replace file")
                return replace(source, target)

            with patch("os.replace", side_effect=publish), self.assertRaisesRegex(OSError, "saved copies are in") as raised:
                write_plan_files(root, TIMED.encode(), built(TIMED, 3))
            saved, = root.glob(".motion-graphics-brief-*")
            self.assertIn(str(saved), str(raised.exception))
            for name, body in before.items():
                self.assertEqual((saved / f"{name}.previous").read_bytes(), body)


class SceneTests(unittest.TestCase):
    def read_as_the_timing_script_does(self, data):
        data = json.loads(brief_json(data))
        self.assertEqual([(key, type(value)) for key, value in data.items()],
                         [("version", int), ("plan", str), ("timing", str), ("scenes", list), ("not_found", list),
                          ("split", list), ("words", list)])
        self.assertEqual(data["version"], 1)
        self.assertIn(data["plan"], ("used", "stale", "none"))
        self.assertIn(data["timing"], ("estimated", "recorded"))
        words, before, earlier = data["words"], -1, (0, 0)
        for word in words:
            self.assertEqual([type(part) for part in word], [float, float, str], word)
            self.assertTrue(earlier[0] <= word[0] <= word[1] >= earlier[1] and word[2].strip(), word)
            earlier = word[:2]
        for scene in data["scenes"]:
            self.assertEqual([(key, type(value)) for key, value in scene.items()], SCENE_SHAPE)
            self.assertIn(scene["mode"], ("full", "overlay"))
            self.assertTrue(all(scene[key].strip() for key in ("id", "section", "sentence", "voiceover")), scene)
            first, last = scene["at"]
            self.assertTrue(type(first) is int and type(last) is int and before < first <= last < len(words), scene)
            self.assertEqual(scene["voiceover"], " ".join(text for _, _, text in words[first:last + 1]))
            before = last
        ids = {scene["id"] for scene in data["scenes"]}
        self.assertEqual(len(ids), len(data["scenes"]))
        self.assertTrue(all(type(name) is str and name.strip() for name in data["not_found"] + data["split"]), data)
        self.assertFalse(ids & set(data["not_found"]))
        self.assertLessEqual(set(data["split"]), ids)
        return data

    def test_the_data_file_is_what_the_timing_script_of_the_video_repository_reads(self):
        script, plan = EXAMPLE.encode(), plan_for(EXAMPLE, EXAMPLE_PLAN)
        said = [{"span_id": span_id, "start_ms": start, "end_ms": end, "text": text}
                for span_id, start, end, text in EXAMPLE_WORDS]
        example = brief_data(script, plan, said)
        self.assertEqual(hashlib.sha256(brief_json(example).encode()).hexdigest(), EXAMPLE_SHA256)
        data = self.read_as_the_timing_script_does(example)
        self.assertEqual(placed(data), [("SceneInClaudeCodeThoseRules", [5, 16], "In Claude Code, those rules shorten tool output. That saves some tokens."),
                                        ("SceneRTKWasAbout31Cheaper", [17, 24], "RTK was about 31 cheaper than plain Claude.")])
        self.assertEqual([(scene["section"], scene["idea"] == "") for scene in data["scenes"]],
                         [("RTKReachesVersion1", False), ("ComparedWithTheEarlierTest", True)])
        estimated = self.read_as_the_timing_script_does(brief_data(script, plan))
        self.assertEqual((estimated["timing"], [scene["at"] for scene in estimated["scenes"]]), ("estimated", [[7, 18], [19, 26]]))
        lost = self.read_as_the_timing_script_does(brief_data(script, plan, said[:17]))
        self.assertEqual(([scene["id"] for scene in lost["scenes"]], lost["not_found"]),
                         (["SceneInClaudeCodeThoseRules"], ["SceneRTKWasAbout31Cheaper"]))
        moved = [{**word, "start_ms": slot["start_ms"], "end_ms": slot["end_ms"]}
                 for word, slot in zip(said[:9] + said[13:17] + said[9:13], said)]
        split = self.read_as_the_timing_script_does(brief_data(script, plan, moved))
        self.assertEqual(split["split"], ["SceneInClaudeCodeThoseRules"])
        for stale in (False, True):
            self.assertEqual(self.read_as_the_timing_script_does(brief_data(script, None, None, stale))["scenes"], [])

    def test_names_come_from_the_words_after_signs_became_spaces(self):
        ids, keys = scene_names(outline(NAMED)[1])
        self.assertEqual(list(ids.values()), [
            "SceneInThatEarlierTestRTK", "SceneItsTheUsersBestCaf", "SceneRTKIsFast", "SceneRtkIsFast2",
            "SceneV10BetaOfThe", "SceneNext", "SceneNext3", "SceneNext2"])
        self.assertEqual(list(keys.values()), ["RTKReachesVersion1", "OneTwoThreeFourFiveSixSevenEight", "Section3"])
        made = [ScriptSection("a", "Same", 0, [7], {7: "—"}), ScriptSection("b", "!!!", 1, [8], {8: "**Bold** move."}),
                ScriptSection("c", "same", 2, [9], {9: "7"})]
        self.assertEqual(scene_names(made), ({7: "Scene7", 8: "SceneBoldMove", 9: "Scene72"},
                                             {"a": "Same", "b": "Section2", "c": "Same2"}))
        for names in (ids, keys):
            self.assertTrue(all(re.fullmatch(r"[A-Za-z0-9]+", name) for name in names.values()), names)

    def test_a_name_never_depends_on_the_plan_and_no_two_are_equal(self):
        twins = "# Demo\n\nA code check found that one. Other words here. A code check found that two.\n"
        for span_ids in ((0, 2), (2,), (0,)):
            data = brief_data(twins.encode(), built(twins, *span_ids))
            self.assertEqual([(scene["span"], scene["id"]) for scene in data["scenes"]],
                             [(i, {0: "SceneACodeCheckFoundThat", 2: "SceneACodeCheckFoundThat2"}[i])
                              for i in span_ids])
        long = "# Long\n\n" + " ".join(f"Sentence about topic {number % 12} again." for number in range(144)) + "\n"
        ids = scene_names(outline(long)[1])[0]
        self.assertEqual((len(ids), len({name.lower() for name in ids.values()})), (144, 144))
        self.assertEqual([ids[0], ids[12], ids[24], ids[143]],
                         ["SceneSentenceAboutTopic0Again", "SceneSentenceAboutTopic0Again2",
                          "SceneSentenceAboutTopic0Again3", "SceneSentenceAboutTopic11Again12"])

    def test_one_scene_for_each_graphic_and_its_reserved_sentences(self):
        data = brief_data(ROW.encode(), plan_for(ROW, ROW_PLAN))
        words = data.pop("words")
        hook = {"section": "Hook", "section_title": "Hook"}
        self.assertEqual(data, {"version": 1, "plan": "used", "timing": "estimated", "not_found": [], "split": [], "scenes": [
            {"id": "SceneAlphaBetaGamma", **hook, "span": 0, "mode": "full", "idea": "Flow diagram",
             "sentence": "Alpha beta gamma.", "at": [0, 2], "voiceover": "Alpha beta gamma."},
            {"id": "SceneDeltaEpsilonZeta", **hook, "span": 1, "mode": "overlay", "idea": "",
             "sentence": "Delta epsilon zeta.", "at": [3, 5], "voiceover": "Delta epsilon zeta."},
            {"id": "SceneKappaLambdaMu", "section": "Demo", "section_title": "Demo", "span": 3, "mode": "full",
             "idea": "Three boxes", "sentence": "Kappa lambda mu.", "at": [9, 14], "voiceover": "Kappa lambda mu. Nu xi omicron."}]})
        self.assertEqual(" ".join(text for _, _, text in words),
                         "Alpha beta gamma. Delta epsilon zeta. Eta theta iota. Kappa lambda mu. Nu xi omicron. Pi rho sigma.")
        for plan, stale, word in ((None, False, "none"), (None, True, "stale")):
            empty = brief_data(ROW.encode(), plan, None, stale)
            self.assertEqual((empty["plan"], empty["scenes"], empty["words"]), (word, [], words))

    def test_estimated_words_are_the_briefs_own_clock_and_skip_what_is_not_spoken(self):
        spans, sections = outline(TIMED)
        words = brief_data(TIMED.encode())["words"]
        self.assertEqual([text for _, _, text in words], "Hi there. Absolutely; wonderful! Bye now. Go. Done.".split())
        firsts, lasts = [0, 2, 4, 6, 7], [1, 3, 5, 6, 7]
        self.assertEqual({span_id: (words[firsts[span_id]][0], words[lasts[span_id]][1]) for span_id in range(5)},
                         estimate_times(sections, spans))
        self.assertEqual(words[:3], [[0.0, 0.335, "Hi"], [0.335, 0.67, "there."], [0.89, 1.273, "Absolutely;"]])
        staged = "# Demo\n\nFirst real sentence.\n\n[VISUAL: icon]\n\n- a list line\n\n| a | table |\n\nSecond one.\n"
        self.assertEqual([text for _, _, text in brief_data(staged.encode())["words"]],
                         ["First", "real", "sentence.", "Second", "one."])

    def test_the_same_input_gives_the_same_bytes_in_a_fixed_order(self):
        plan = plan_for(ROW, ROW_PLAN)
        text = brief_json(brief_data(ROW.encode(), plan))
        self.assertEqual(text, brief_json(brief_data(ROW.encode(), json.loads(json.dumps(plan)))))
        data = json.loads(text)
        self.assertEqual(data, brief_data(ROW.encode(), plan))
        self.assertEqual(list(data), ["version", "plan", "timing", "scenes", "not_found", "split", "words"])
        self.assertEqual(list(data["scenes"][0]),
                         ["id", "section", "section_title", "span", "mode", "idea", "sentence", "at", "voiceover"])
        self.assertTrue(text.endswith('    [16.759, 17.094, "sigma."]\n  ]\n}\n'), text[-80:])
        self.assertEqual(text.count("\n    ["), len(data["words"]))

    def test_a_scene_in_the_cut_is_the_first_unbroken_piece_of_its_sentence(self):
        said = cut((0, "The"), (0, "first"), (0, "one."), (1, "The"), (1, "second"), (1, "1"), (1, "here."), (None, "um"),
                   (2, "Third."), (3, "Last"), (3, "words."))
        data = brief_data(SPOKEN.encode(), built(SPOKEN, 1, 2), said)
        self.assertEqual((data["timing"], data["not_found"], data["split"]), ("recorded", [], []))
        self.assertEqual(placed(data), [("SceneTheSecondOneHere", [3, 6], "The second 1 here."),
                                        ("SceneThird", [8, 10], "Third. Last words.")])
        self.assertEqual(data["scenes"][0]["sentence"], "The second one here.")
        self.assertEqual(data["words"][3:5], [[3.0, 3.4, "The"], [4.0, 4.4, "second"]])
        self.assertEqual(len(data["words"]), 11)

    def test_a_sentence_in_two_pieces_keeps_its_first_piece_and_is_named_as_split(self):
        twice = cut((1, "The"), (1, "second"), (1, "one"), (1, "here."), (0, "The"), (0, "first"), (0, "one."),
                    (1, "The"), (1, "second"), (1, "one"), (1, "here."))
        data = brief_data(SPOKEN.encode(), built(SPOKEN, 0, 1), twice)
        self.assertEqual(placed(data), [("SceneTheSecondOneHere", [0, 3], "The second one here."),
                                        ("SceneTheFirstOne", [4, 6], "The first one.")])
        self.assertEqual(data["split"], ["SceneTheSecondOneHere"])
        broken = cut((0, "The"), (0, "first"), (0, "one."), (1, "The"), (None, "uh"), (1, "second"), (1, "one"), (1, "here."))
        data = brief_data(SPOKEN.encode(), built(SPOKEN, 1), broken)
        self.assertEqual((placed(data), data["split"]), ([("SceneTheSecondOneHere", [3, 3], "The")], ["SceneTheSecondOneHere"]))

    def test_a_sentence_that_stands_in_the_script_twice_is_placed_on_its_own_read(self):
        md = "# Demo\n\nRepeat this. Other words. Repeat this.\n"
        said = cut((0, "Repeat"), (0, "this."), (1, "Other"), (1, "words."), (2, "Repeat"), (2, "this."))
        for span_id, scene in ((0, ("SceneRepeatThis", [0, 5], "Repeat this. Other words. Repeat this.")),
                               (2, ("SceneRepeatThis2", [4, 5], "Repeat this."))):
            data = brief_data(md.encode(), built(md, span_id), said)
            self.assertEqual((placed(data), data["split"], data["not_found"]), ([scene], [], []))

    def test_a_sentence_with_no_word_in_the_cut_is_not_found(self):
        said = cut((0, "The"), (0, "first"), (0, "one."), (3, "Last"), (3, "words."))
        data = brief_data(SPOKEN.encode(), built(SPOKEN, 2), said)
        self.assertEqual((data["scenes"], data["not_found"], data["plan"]), ([], ["SceneThird"], "used"))
        data = brief_data(SPOKEN.encode(), built(SPOKEN, 1, 2, 3), said)
        self.assertEqual((placed(data), data["not_found"]),
                         ([("SceneLastWords", [3, 4], "Last words.")], ["SceneTheSecondOneHere", "SceneThird"]))

    def test_scenes_stand_in_spoken_order_under_their_script_names(self):
        said = cut((3, "Last"), (3, "words."), (1, "The"), (1, "second"), (1, "one"), (1, "here."))
        plan = built(SPOKEN, 1, 3)
        data = brief_data(SPOKEN.encode(), plan, said)
        self.assertEqual(placed(data), [("SceneLastWords", [0, 1], "Last words."),
                                        ("SceneTheSecondOneHere", [2, 5], "The second one here.")])
        self.assertEqual([scene["id"] for scene in brief_data(SPOKEN.encode(), plan)["scenes"]],
                         ["SceneTheSecondOneHere", "SceneLastWords"])

    def test_words_matched_to_sentences_by_text_find_a_unique_sentence_and_not_a_repeated_one(self):
        md = "# Hook\nOpen settings.\n# Demo\nRepeat this.\n# End\nRepeat this."
        heard = [CorrectedWord(i, "take", None, i * .5, (i + 1) * .5, text, -1, -1)
                 for i, text in enumerate(["Open", "settings.", "Repeat", "this."])]
        clips = [EditSegment("take", None, 0, 2, 0, 0, 1.0, seg_id="raw", kind="source")]
        said = output_words(clips, associate_source_words(outline(md)[1], {"take": heard}), 30)
        data = brief_data(md.encode(), built(md, 0, 1, 2), said)
        self.assertEqual(placed(data), [("SceneOpenSettings", [0, 1], "Open settings.")])
        self.assertEqual(data["not_found"], ["SceneRepeatThis", "SceneRepeatThis2"])
        self.assertEqual(data["words"], [[0.0, 0.5, "Open"], [0.5, 1.0, "settings."], [1.0, 1.5, "Repeat"], [1.5, 2.0, "this."]])


if __name__ == "__main__":
    unittest.main()
