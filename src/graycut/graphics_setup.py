from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import suppress
from pathlib import Path

from .ai_provider import adopt_login_shell_path
from .graphics_adapter import Refused, open_adapter
from .graphics_render import SLUG, TIMING_FILE, node_tools
from .graphics_run import Failed, Run, Steps, Stopped, stop_group
from .section_script import read_document

STARTER = "remotion-starter"
LEFT_OUT = shutil.ignore_patterns("node_modules", "out", "__pycache__", ".DS_Store")
FOLDER_FILES = ("script.md", "transcription-dictionary.txt")
BREAKS_REMOTION = re.compile("[!?:]")
ONLINE = "Check the internet connection and the free disk space, then try again."


def starter() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / STARTER / "motion-graphics").is_dir():
            return parent / STARTER
    raise Refused("The Remotion starter is missing from this copy of The Gray Cut. Install the app again.")


def remotion(folder: str | Path):
    with suppress(Refused):
        return open_adapter(str(folder))


def refuse_working_link(linked: str | None) -> None:
    if linked and not Path(linked).is_dir():
        raise Refused(f"The linked video folder {linked} was not found. Connect its drive, or choose another video folder.")
    if linked and remotion(linked):
        raise Refused("This project is already linked to a Remotion project.")


def finished(folder: Path) -> bool:
    adapter = remotion(folder)
    return adapter is not None and adapter.check().state == "this" and (adapter.root / "node_modules").is_dir()


def check_node(node: str, package: Path) -> None:
    oldest = int(re.search(r"\d+", json.loads(package.read_text(encoding="utf-8"))["engines"]["node"])[0])
    try:
        version = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=15).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        version = ""
    major = re.match(r"v(\d+)", version)
    if not major or int(major[1]) < oldest:
        raise Refused(f"Node.js {version or 'of an unknown version'} at {node} is too old. Motion graphics need version "
                      f"{oldest} or newer. Install it from nodejs.org, or run “brew upgrade node” in Terminal, then try again.")


def create(project: Path, linked: str | None, run: Run, say) -> Path:
    refuse_working_link(linked)
    source = starter()
    if found := BREAKS_REMOTION.search(str(project.parent)):
        raise Refused(f"Remotion cannot work in a folder with “{found[0]}” in its name. Move this project out of "
                      f"{project.parent}, then try again.")
    root = project.parent / f"{BREAKS_REMOTION.sub('_', project.stem)} Graphics"
    slug = re.sub(r"[^a-z0-9]+", "-", project.stem.lower()).strip("-") or "video"
    if finished(root / "videos" / slug):
        return root / "videos" / slug
    taken = Refused(f"The folder “{root.name}” already exists next to this project. Rename or move it, then try again.")
    if os.path.lexists(root):
        raise taken
    adopt_login_shell_path.cache_clear()
    node, npm, path = node_tools()
    check_node(node, source / "motion-graphics/package.json")
    staging = Path(tempfile.mkdtemp(prefix=f".{root.name}.setup-", dir=root.parent))
    try:
        say("Copying the starter…")
        shutil.copytree(source, staging, ignore=LEFT_OUT, dirs_exist_ok=True)
        timing = staging / TIMING_FILE
        timing.write_text(SLUG.sub(f'VIDEO_SLUG = "{slug}"', timing.read_text(encoding="utf-8"), count=1), encoding="utf-8")
        video = staging / "videos" / slug
        video.mkdir(parents=True)
        for name in FOLDER_FILES:
            kept = next((folder / name for folder in (Path(linked or project), project) if (folder / name).is_file()), None)
            if kept:
                shutil.copyfile(kept, video / name)
        replaced = read_document(project)
        if replaced and not (linked and (Path(linked) / "script.md").is_file()):
            (video / "script.md").write_text(replaced["text"], encoding="utf-8")
        with tempfile.TemporaryDirectory(prefix="graycut-setup-") as tmp:
            steps = Steps(run, io.StringIO(), tmp, emit=lambda *args, **fields: None)
            where = {"cwd": staging / "motion-graphics", "env": {"PATH": path}}
            say("Installing packages. This can take a few minutes…")
            steps.run("install", [npm, "ci", "--no-audit", "--no-fund"],
                      failure=f"The packages could not be installed. {ONLINE}", **where)
            say("Downloading the browser that draws the scenes…")
            steps.run("browser", [npm, "run", "browser"], on_line=lambda line: " - " in line and say(line),
                      failure=f"The browser that draws the scenes could not be downloaded. {ONLINE}", **where)
        if run.stopping:
            raise Stopped()
        if os.path.lexists(root):
            raise taken
        os.rename(staging, root)
    finally:
        if run.proc is not None and run.proc.poll() is None:
            stop_group(run.proc)
        shutil.rmtree(staging, ignore_errors=True)
    return root / "videos" / slug


def set_up(project: Path, linked: str | None, notify, run: Run) -> None:
    def say(line: str) -> None:
        notify("graphics.progress", {"operation": "setup", "line": line})

    try:
        folder = create(project, linked, run, say)
        result = {"ok": True, "folder": str(folder),
                  "message": f"The Remotion project is in “{folder.parents[1].name}”, next to this project."}
    except Failed as error:
        result = {"ok": False, "message": " ".join([error.message, *error.detail[:1]])}
    except Refused as error:
        result = {"ok": False, "message": str(error)}
    except Exception as error:
        result = {"ok": False, "message": f"The setup stopped: {error}"}
    if run.stopping and not result["ok"]:
        result["message"] = "The setup was stopped."
    notify("graphics.operation", {"operation": "setup", **result})
