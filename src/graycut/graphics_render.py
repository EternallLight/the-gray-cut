from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from .ai_provider import adopt_login_shell_path
from .graphics_adapter import (VERIFIER_FILE, Active, CheckoutLock, PreviewSpec, Problem, Refused, RenderRequest, Scene,
                               SceneFacts, SceneList, TreeFacts, WorkList, WorkspaceSpec, WriteSet, planned)
from .graphics_records import TIMING_PATHS, Transaction, finish_timing, keep_copy, records_dir, sha
from .store import atomic_write

LOCK = ".graycut-render.lock"
SLUG = re.compile(r"""VIDEO_SLUG\s*=\s*["']([^"']*)["']""")
PLAN_LINE = re.compile(r"(\d+) to render, (\d+) reused, (\d+) segments")
SEGMENT_LINE = re.compile(r"\s*✓ \[(\d+)/\d+\] frames \d+-\d+ → (.+)")
FAILURES = {
    "freeze": "The frozen copy of the Remotion project failed.",
    "timing": "The scene timing failed.",
    "scene-fit": "The scene check failed.",
    "backgrounds": "The background check failed.",
    "render": "The render failed.",
    "migration": "The graphics records update failed.",
}
CURRENT = "motion-graphics/src/videos/current-video"
TIMING_FILE = f"{CURRENT}/timing.ts"
COMPOSITIONS = f"{CURRENT}/compositions"
LOOK_FILE = "motion-graphics/src/look.ts"
LOOKS = "motion-graphics/src/looks"
LOOK = re.compile(r"""^export \{ look \} from (["'])\./looks/(.+?)\1""", re.M)
SCENE_FILE = re.compile(rf"{re.escape(COMPOSITIONS)}/([^_/][^/]*)/(Scene[^/]*)\.tsx")
HINT = re.compile(r"<Capture(Image|Frame)\b")
OVERLAY = re.compile(r"<(ChromaOverlay|OverlayPlate|ChipStack)\b|OVERLAY_BACKGROUND")
SCENES_BLOCK = re.compile(r"export\s+const\s+SCENES\b[^=]*=\s*[\[{]([^\]}]*)")
SECTIONS_BLOCK = re.compile(r"\bSCENES_BY_SECTION\b[^=]*=\s*\{([^}]*)")
MERGE_FILES = {
    ".claude/skills/video-style-guide/references/feedback-log.md": "feedback-log",
    ".codex/skills/video-style-guide/references/feedback-log.md": "feedback-log",
    "motion-graphics/src/shared/data/icon-catalog.json": "catalog-append",
    "motion-graphics/src/shared/data/graycat-icon-catalog.json": "catalog-sorted",
    "motion-graphics/icon-provenance.json": "provenance",
}
MIRROR = {
    ".gitignore": None,
    "motion-graphics/": None,
    ".claude/": None,
    ".codex/skills/video-style-guide/references/feedback-log.md": None,
    "CLAUDE.md": None,
    "STYLE-GUIDE.md": None,
    "CREATOR-PROFILE.md": None,
    "videos/{slug}/": ("*.md", "*.json", "*.txt", "*.srt"),
}
LEFT_OUT = ("out", "3d", ".verify", "build", "design-update")
FPS = 60
GET_NODE = "Install Node.js from nodejs.org, or run “brew install node” in Terminal, then try again."
CHECKS = {"scene_fit": "check:scene-fit", "backgrounds": "check:backgrounds"}
COMMENT_RULE = '''## Code Comments — READ THIS TWICE

**THE DEFAULT NUMBER OF COMMENTS IS ZERO. EVERY COMMENT YOU WRITE IS A DEFECT UNTIL PROVEN
OTHERWISE.** I have force-pushed whole branches to strip your comments. I will not do it again.
This applies to you AND to every worker, subagent, or Codex session you brief — copy this section
into the brief verbatim.

**NEVER WRITE:**
- Multi-line comments. Headers. Banners. Docstrings that restate the signature. Essays above a
  function. Narration of the design. Prose belongs in the PR description or an ADR. NEVER in source.
- Comments that say WHAT the code does. The code says what it does. `// increment counter` is a
  firing offence.
- Comments that narrate the change: `// now we handle X`, `// updated to use Y`, `// moved from Z`.
  Git has the diff. Nobody reads a diff in the source file.
- Section labels: `// validation`, `// helpers`, `// --- setup ---`. If a block needs a label it
  needs to be a function.
- Plan-relative or task-relative banners: `// Part A2`, `// Phase 3`, `// per review finding`,
  `// as requested`. The plan is gone tomorrow. The comment is not.
- Comments on config, schema, constant, enum, env, or struct-field entries. Rename the key or
  write docs. NEVER a comment.
- Comments explaining caller obligations, defensive "just in case" notes, TODOs for work you were
  supposed to do now, or reassurance ("this is safe because…") aimed at a reviewer.
- Comments in a compressed, stylized, or caveman voice. Comments, commit messages, PR bodies, and
  docs are ALWAYS plain English with normal grammar.

**THE ONLY COMMENT THAT MAY EXIST:** one line, about ten words, normal grammar, stating a
non-obvious WHY that a competent reader could not infer from the code — a workaround, a business
rule, an external constraint, a surprising edge case. "Retries twice because the upstream
rate-limits bursts." If the why does not fit in one line, it is a PR-description paragraph, not a
comment. Match or undercut the surrounding file's comment density; never raise it.

**BEFORE YOU SHOW ME A DIFF:** reread every comment you added. Delete each one that fails the
rules above. Then delete half of what is left. If a reviewer or I find one of these comments in
your diff, the diff is not done — fix it before anything else. The ship pipeline no longer cleans
this up after you. There is no safety net. Write no comments.'''
COMMENTS = "Follow the creator's code-comment rule, word for word:\n\n" + COMMENT_RULE
NO_OPEN = "Never run open. Never use the render skill or render-timeline.ts."
SCRATCH_RULE = "Put scratch output in {scratch}."
SOUND_RULE = ("Treat motion-graphics/sound-src/ and motion-graphics/public/sound-lib/ as read only: Studio "
              "hard-links the second to the first, so writing either changes the creator's sound library.")
VERIFY_RULE = (f"Run verify-scenes with port={{port}} no-browser pid-file={{scratch}}/{VERIFIER_FILE}. It starts its own "
               "Studio from this workspace on that port with no browser tab; never use port 3000. If verification "
               "cannot run, write \"verification degraded\" in your result.")
LOGO_RULE = ("Logos, in this order: use an icon listed as official in motion-graphics/icon-provenance.json whose "
             "file exists. Else fetch the real logo from the tool's own website, repository or press kit, save it "
             "under motion-graphics/public/icons/ with a new name, add it to the icon catalog and record it as "
             "official with its source in icon-provenance.json. Only if no real logo exists, generate one with "
             "placeholder-logo and record it as generated, without asking. A blocked download is reported in "
             "your result and never means that no real logo exists.")
CODEX_RULE = ("Generate images (placeholder-logo, generate-graycat-icons) only through codex exec image "
              "generation in the scratch folder, with Codex's own sandbox: codex exec --sandbox workspace-write "
              "--skip-git-repo-check -C {scratch}/<task folder> \"<prompt>\". Never add the bypass flag. If image "
              "generation is denied, say in your result that images cannot be generated from the chat.")
UNATTENDED = ("The Gray Cut runs you. No person is watching. Never ask a question and never wait for an answer. "
              "When something stops you, say what stopped you in your report and end.")
RESULT_RULE = ("End your last message with one line of its own: `BUILD RESULT: verified` when verify-scenes ran to "
               "its end and passed, `BUILD RESULT: findings` when it ran to its end and left findings (list them "
               "above that line), or `BUILD RESULT: stopped` in every other case, with the reason above it.")
NO_BUILDER = "The video repo has no scripts/scene-record.py or no video-builder skill. Update the video repo first."
RECORD_FAILED = "The scene record script failed."
TIMING_OLD = "The timing script in this repository cannot check scene lengths yet. Update the repository first."
TIMING_FAILED = "The timing check failed: "


def numbered(rules: list[str]) -> str:
    return "\n\n".join(f"{number}. {rule}" for number, rule in enumerate(rules, 1))


def resolves(index: str, name: str) -> bool:
    imported = re.search(rf"""import\s*\{{\s*{name}\s*\}}\s*from\s*["']\./{name}["']""", index)
    listed = SCENES_BLOCK.search(index)
    return bool(imported and listed and re.search(rf"\b{name}\b", listed[1]))


def registered(current: str, section: str) -> bool:
    name = re.escape(section)
    imported = re.search(rf"""import\s*\{{\s*SCENES\s+as\s+(\w+)\s*\}}\s*from\s*["']\./compositions/{name}(?:/index)?["']""", current)
    listed = SECTIONS_BLOCK.search(current)
    return bool(imported and listed and re.search(rf"""(?:^|[\s,])(["']?){name}\1\s*:\s*{imported[1]}\b""", listed[1]))


def find_node() -> tuple[str | None, str | None, str]:
    node, path = shutil.which("node"), os.environ.get("PATH", "")
    if node:
        path = os.pathsep.join([os.path.dirname(os.path.realpath(node)), path])
    return node, shutil.which("npm", path=path), path


def node_tools() -> tuple[str, str, str]:
    node, npm, path = find_node()
    if not (node and npm):
        adopt_login_shell_path()
        node, npm, path = find_node()
    if not node:
        raise Refused(f"node was not found. {GET_NODE}")
    if not npm:
        raise Refused(f"npm was not found. {GET_NODE}")
    return node, npm, path


class RemotionAdapter:
    name = "Remotion"
    frozen = False
    drafts = False

    def __init__(self, video_folder: Path):
        self.folder = Path(video_folder)
        self.repo = self.folder.parent.parent
        self.root = self.repo / "motion-graphics"
        if self.folder.parent.name != "videos" or not self.root.is_dir():
            raise Refused(f"The video folder {self.folder.name} is not in a videos folder next to a motion-graphics folder.")
        self.published = self.root / "out" / f"{self.folder.name}-timeline"
        self.lock_file = self.root / "out" / LOCK
        self.clone = records_dir(self.repo) / "frozen-app" / "motion-graphics"

    def check(self) -> Active:
        timing = self.root / "src/videos/current-video/timing.ts"
        found = SLUG.search(timing.read_text(encoding="utf-8")) if timing.is_file() else None
        if not found or not found.group(1):
            return Active("none", None)
        return Active("this" if found.group(1) == self.folder.name else "other", found.group(1))

    def looks(self) -> dict:
        names = sorted(path.stem for path in (self.repo / LOOKS).glob("[!.]*.ts"))
        picked = self.repo / LOOK_FILE
        found = LOOK.search(picked.read_text(encoding="utf-8")) if names and picked.is_file() and self.check().state != "other" else None
        return {"looks": names, "look": found[2]} if found else {}

    def pick_look(self, name: str) -> None:
        if name not in self.looks().get("looks", []):
            raise Refused(f"The look “{name}” was not found in {LOOKS}.")
        picked = self.repo / LOOK_FILE
        atomic_write(picked, LOOK.sub(lambda _: f'export {{ look }} from "./looks/{name}"', picked.read_text(encoding="utf-8"), count=1))

    def _tools(self) -> None:
        _, self.npm, self.path = node_tools()
        os.environ["GRAYCUT_PYTHON"] = sys.executable

    def _scale(self) -> list[str]:
        scale = os.environ.get("GRAYCUT_GRAPHICS_SCALE")
        return ["--scale", scale] if scale else []

    def prepare_render(self, uses_brief: bool) -> None:
        timing_script = self.root / "scripts/scene-timing.py"
        if uses_brief:
            if not timing_script.is_file() or "--plan" not in timing_script.read_text(encoding="utf-8"):
                raise Refused("The timing script in this repository cannot read The Gray Cut's brief yet. "
                              "Update the repository first.")
        script = self.root / "scripts/render-timeline.ts"
        if not script.is_file() or "--out" not in script.read_text(encoding="utf-8"):
            raise Refused("The render script in this repository cannot render into a staging folder yet. "
                          "Update the repository first.")
        self.frozen = (uses_brief and "--frozen" in script.read_text(encoding="utf-8") and timing_script.is_file()
                       and "--out-root" in timing_script.read_text(encoding="utf-8"))
        self.drafts = self.frozen and "--draft" in script.read_text(encoding="utf-8")
        self._tools()
        if not (self.root / "node_modules").is_dir():
            raise Refused("The Remotion project has no node_modules folder. Run npm install in motion-graphics first.")

    def render(self, request: RenderRequest, staging: Path, steps) -> None:
        if request.only and not self.frozen:
            raise Refused("Render one needs an updated YouTube repo.")
        plan_args = ["--plan", str(request.plan), "--complete"] if request.plan else []
        work = self.clone if self.frozen else self.root
        render = ([str(work / "node_modules/.bin/tsx"), str(work / "scripts/render-timeline.ts"), "--frozen"]
                  if self.frozen else [str(self.root / "node_modules/.bin/tsx"), "scripts/render-timeline.ts"])
        render += ["--out", str(staging)]
        if not request.force or request.only:
            render += ["--reuse", str(self.published)]
        if request.only:
            render += ["--only", request.only, "--placed", ",".join(request.placed)]
        if request.draft:
            render += ["--draft"]
        render += self._scale()

        def on_render_line(line):
            if found := PLAN_LINE.fullmatch(line):
                steps.plan(int(found[1]), int(found[2]), int(found[3]))
            elif found := SEGMENT_LINE.fullmatch(line):
                steps.segment(int(found[1]), found[2])

        env = {"PATH": self.path}
        if self.frozen:
            shutil.rmtree(self.clone, ignore_errors=True)
            steps.run("freeze", [str(self.root / "node_modules/.bin/tsx"), str(self.root / "scripts/frozen-copy.ts"),
                                 str(self.root), str(self.clone)], failure=FAILURES["freeze"], cwd=self.root, env=env)
            plan_args += ["--out-root", str(self.clone)]
        steps.run("timing", [sys.executable, str(self.root / "scripts/scene-timing.py"), self.folder.name,
                             "--srt", str(request.srt), *plan_args], failure=FAILURES["timing"], cwd=self.root, env=env)
        steps.run("scene-fit", [self.npm, "run", "check:scene-fit"], failure=FAILURES["scene-fit"], cwd=work, env=env)
        steps.run("backgrounds", [self.npm, "run", "check:backgrounds"], failure=FAILURES["backgrounds"], cwd=work, env=env)
        steps.run("render", render, failure=FAILURES["render"], on_line=on_render_line, cwd=work, env=env, refuse_on=2)

    def freeze(self, record: Path) -> None:
        atomic_write(record / "freeze.json", {"slug": self.check().slug,
                                              "dest": {rel: sha(self.repo / rel) for rel in TIMING_PATHS}})

    def after_publish(self, record: Path) -> str:
        frozen = json.loads((record / "freeze.json").read_text())
        if missing := [rel for rel in TIMING_PATHS if not (self.clone.parent / rel).is_file()]:
            shutil.rmtree(record, ignore_errors=True)
            return f"live timing not updated: the frozen copy has no {', '.join(missing)}"
        for rel in TIMING_PATHS:
            keep_copy(self.clone.parent / rel, record / "run" / rel)
        txn = Transaction(self.repo, "timing", record.name, frozen["slug"], None, [
            {"path": rel, "before_sha": frozen["dest"][rel], "after_sha": sha(record / "run" / rel)} for rel in TIMING_PATHS])
        txn.begin()
        return finish_timing(txn, self.check().slug)["note"]

    def scenes(self, brief: Path, cache: Path) -> SceneList:
        try:
            self._tools()
            done = subprocess.run([str(self.root / "node_modules/.bin/tsx"), str(self.root / "scripts/list-state.ts"),
                                   "--slug", self.folder.name, "--plan", str(brief), "--cache", str(cache), "--drafts", *self._scale()],
                                  cwd=self.root, env={**os.environ, "PATH": self.path}, capture_output=True, text=True)
        except (Refused, OSError) as error:
            return self._unlisted(str(error))
        try:
            found = json.loads(done.stdout)
            listed = SceneList(found["slug"], found["active"], [Problem(**p) for p in found["problems"]], [
                Scene(s["id"], s["section"], s["name"], s["start"] / FPS, (s["end"] + 1) / FPS, s["source"], s["media"],
                      s["blocked"], s["file"], s["overlay"], s["hint"], s["usesWebGL"], s["preview"])
                for s in found["scenes"]])
        except (ValueError, KeyError, TypeError):
            return self._unlisted(next(reversed(done.stderr.strip().splitlines()), "The graphics listing failed."))
        facts = self.tree_facts(self.repo).scenes
        return replace(listed, scenes=[
            replace(s, source="missing") if s.source == "present" and not (s.id in facts and facts[s.id].resolves) else s
            for s in listed.scenes])

    def _unlisted(self, reason: str) -> SceneList:
        return SceneList(self.folder.name, None, [Problem("listing", reason, True)], [])

    def tree_facts(self, root: Path, overrides: dict[str, bytes | None] | None = None) -> TreeFacts:
        root, overrides = Path(root), overrides or {}

        def read(rel: str) -> str | None:
            if rel in overrides:
                return None if overrides[rel] is None else overrides[rel].decode("utf-8")
            path = root / rel
            return path.read_text(encoding="utf-8") if path.is_file() else None

        timing = SLUG.search(read(TIMING_FILE) or "")
        current = read(f"{CURRENT}/CurrentVideo.tsx") or ""
        files = {path.relative_to(root).as_posix() for path in (root / COMPOSITIONS).glob("[!_]*/Scene*.tsx")}
        scenes = {}
        for rel in sorted(files | {rel for rel in overrides if SCENE_FILE.fullmatch(rel)}):
            if (text := read(rel)) is None:
                continue
            section, name = SCENE_FILE.fullmatch(rel).groups()
            scenes[f"{section}__{name}"] = SceneFacts(rel, bool(HINT.search(text)), bool(OVERLAY.search(text)),
                                                      resolves(read(f"{COMPOSITIONS}/{section}/index.tsx") or "", name)
                                                      and registered(current, section))
        return TreeFacts(timing[1] if timing else None, scenes)

    def validate(self, base: TreeFacts, now: TreeFacts, target: str) -> list[str]:
        problems = [] if base.slug == now.slug else [f"The active video changed from {base.slug} to {now.slug}."]
        for id in sorted(base.scenes.keys() | now.scenes.keys()):
            was, found = base.scenes.get(id), now.scenes.get(id)
            if found is None:
                problems.append(f"{id} was deleted or renamed; scenes may not be deleted or renamed.")
            elif was is None:
                problems.append(f"{id} is a new scene file; scenes may not be added.")
            elif (was.hint, was.overlay) != (found.hint, found.overlay):
                problems.append(f"{id} adds or removes a capture or overlay component; propose it instead.")
            elif was.resolves and not found.resolves and id != target:
                problems.append(f"{id} no longer resolves to a component.")
        if target in now.scenes and not now.scenes[target].resolves:
            problems.append(f"{target} does not resolve to a component.")
        return problems

    def workspace_spec(self) -> WorkspaceSpec:
        def write_set(slug: str, sections: list[str]) -> WriteSet:
            public = "motion-graphics/public"
            return WriteSet([f"{COMPOSITIONS}/{section}/" for section in sections],
                            [f"{public}/icons/", f"{public}/graycat-icons/", f"{public}/generated/{slug}/",
                             f"{public}/images/{slug}/", f"{public}/images/{slug}-comments/"], dict(MERGE_FILES))

        def timing_command(workspace: Path, slug: str, brief: Path) -> list[str]:
            return [sys.executable, str(self.root / "scripts/scene-timing.py"), slug, "--plan", str(brief),
                    "--out-root", str(Path(workspace) / "motion-graphics")]

        def instructions(slug: str, scene_id: str, sections: list[str], scratch: Path, port: int) -> str:
            allowed = write_set(slug, sections)
            logs = [rel for rel, rule in MERGE_FILES.items() if rule == "feedback-log"]
            rules = [
                "Work only inside this workspace. Change only these files; any other change makes the whole fix fail.\n"
                + "".join(f"- {folder}** (scene files and the section's own files)\n" for folder in allowed.folders)
                + "".join(f"- {folder}** (add new files only; never change or delete a file that is already there. "
                          "To replace a picture, save a new file under a name the catalogs do not hold yet and point "
                          "the scene at it)\n" for folder in allowed.add_only)
                + "".join(f"- {rel}\n" for rel in allowed.merge)
                + "Propose any other change (a shared component, a style rule, a geometry-audit pattern) in your "
                  "result. Do not copy shared code into a scene to get round this.",
                f"Fix only the scene {scene_id}. Do not add, rename or delete scenes, do not edit the brief in "
                f"videos/{slug}/, and do not run scene-record.py.",
                f"Add each feedback-log entry to the end of both copies of the log: {logs[0]} and {logs[1]}.",
                "Do not add or remove a capture component (CaptureImage, CaptureFrame) or an overlay component "
                "(ChromaOverlay, OverlayPlate, ChipStack, OVERLAY_BACKGROUND); propose it instead.",
                NO_OPEN,
                SCRATCH_RULE.format(scratch=scratch),
                SOUND_RULE,
                "Relief fixes (create-image-relief, which writes public/experiments/) are proposals.",
                VERIFY_RULE.format(port=port, scratch=scratch),
                LOGO_RULE,
                CODEX_RULE.format(scratch=scratch),
                "When a choice really needs the creator (for example two generated cat pictures), call return_choice "
                "with the question, two to four options and the candidate pictures by workspace path, then stop.",
                COMMENTS,
                "End with a short result: what you changed, what you propose that needs the terminal, and whether "
                "verification ran.",
            ]
            return numbered(rules)

        try:
            self._tools()
            npm, environment = ["/usr/bin/env", f"PATH={self.path}", self.npm], {"PATH": self.path}
        except Refused:
            npm, environment = ["npm"], {}

        def checks(workspace: Path) -> dict[str, tuple[list[str], Path]]:
            return {key: ([*npm, "run", script], Path(workspace) / "motion-graphics") for key, script in CHECKS.items()}

        generated = [f"{CURRENT}/captions.json", *TIMING_PATHS, "motion-graphics/public/layouts-manifest.json",
                     f"{COMPOSITIONS}/*/section.manifest.json"]
        return WorkspaceSpec(write_set, dict(MERGE_FILES), self.root / ".graycut-catalog.lock", timing_command,
                             dict(MIRROR), [f"motion-graphics/{name}" for name in LEFT_OUT], ["motion-graphics/sound-src"],
                             generated, [f"{COMPOSITIONS}/", *MERGE_FILES], instructions, checks, environment)

    def timed(self, brief: Path) -> dict:
        script = self.root / "scripts/scene-timing.py"
        if not script.is_file() or "--print" not in script.read_text(encoding="utf-8"):
            raise Refused(TIMING_OLD)
        try:
            done = subprocess.run([sys.executable, str(script), self.folder.name, "--plan", str(brief), "--print"],
                                  cwd=self.root, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Refused(TIMING_FAILED + str(exc)) from exc
        if done.returncode == 0:
            try:
                return json.loads(done.stdout)["timing"]
            except (ValueError, KeyError, TypeError):
                raise Refused(TIMING_FAILED + "it printed no timing.") from None
        raise Refused(TIMING_FAILED + next((line.strip() for line in reversed(done.stderr.splitlines()) if line.strip()),
                                           f"exit {done.returncode}"))

    def unbuilt(self, brief: Path) -> list[str]:
        facts = self.tree_facts(self.repo).scenes
        return [id.replace("__", "/", 1) for id in planned(brief) if not (id in facts and facts[id].resolves)]

    def work_list(self) -> WorkList:
        script = self.root / "scripts/scene-record.py"
        if not script.is_file() or not (self.repo / ".claude/skills/video-builder/SKILL.md").is_file():
            raise Refused(NO_BUILDER)
        try:
            done = subprocess.run([sys.executable, str(script), self.folder.name], cwd=self.root, stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            return WorkList([], RECORD_FAILED)
        if done.returncode == 0:
            return WorkList([line.strip() for line in done.stdout.splitlines() if line.strip()], None)
        return WorkList([], next((line.strip() for line in reversed(done.stderr.splitlines()) if line.strip()), RECORD_FAILED))

    def build_rules(self, scratch: Path, port: int, paragraphs: list[str]) -> str:
        return numbered([UNATTENDED, VERIFY_RULE.format(port=port, scratch=scratch), NO_OPEN,
                         SCRATCH_RULE.format(scratch=scratch), SOUND_RULE, LOGO_RULE, CODEX_RULE.format(scratch=scratch),
                         COMMENTS, RESULT_RULE, *(["This run:\n\n" + "\n\n".join(paragraphs)] if paragraphs else [])])

    def lock(self, kind: str, run: str) -> CheckoutLock:
        return CheckoutLock(self.lock_file, kind, run)

    def preview_spec(self) -> PreviewSpec:
        cwd = self.repo / "graphics-preview"
        missing = (None if (cwd / "node_modules").is_dir()
                   else "This Remotion project has no live preview page." if not cwd.is_dir()
                   else "The preview page's tooling is not installed. Run npm ci in graphics-preview.")
        try:
            self._tools()
        except Refused as error:
            missing = missing or str(error)
        return PreviewSpec(lambda port: ["/usr/bin/env", f"PATH={self.path}", self.npm, "run", "dev", "--", str(port)],
                           cwd, ["fonts.googleapis.com", "fonts.gstatic.com"], missing)

    def migrate(self, brief: Path, steps) -> None:
        self._tools()
        steps.run("migration", [str(self.root / "node_modules/.bin/tsx"), str(self.root / "scripts/migrate-manifest.ts"),
                                self.folder.name, "--plan", str(brief), "--caller-holds-lock", *self._scale()],
                  failure=FAILURES["migration"], cwd=self.root, env={"PATH": self.path}, refuse_on=2)
