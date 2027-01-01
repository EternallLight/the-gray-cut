from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CURRENT = "src/videos/current-video"
COMPOSITIONS = f"{CURRENT}/compositions"
BRIEF = "motion-graphics-brief.json"
BUILT = "motion-graphics-built.json"
RECORDED = ("sentence", "mode", "idea")


def own_slug() -> str:
    return re.search(r'VIDEO_SLUG = "([^"]*)"', (ROOT / CURRENT / "timing.ts").read_text(encoding="utf-8"))[1]


def video_folder(slug: str) -> Path:
    return ROOT.parent / "videos" / slug


def read_brief(path: Path) -> dict:
    try:
        brief = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SystemExit(f"no brief: {path.name} could not be read ({error}); plan coverage in The Gray Cut first") from None
    if not isinstance(brief, dict) or brief.get("version") != 1:
        raise SystemExit(f"{path.name} has a version this project cannot read")
    if not brief["scenes"]:
        raise SystemExit("the plan holds no motion graphics" if brief["plan"] == "used"
                         else "the coverage plan is missing or out of date; plan coverage again in The Gray Cut")
    return brief


def read_record(slug: str) -> dict:
    path = video_folder(slug) / BUILT
    return json.loads(path.read_text(encoding="utf-8"))["scenes"] if path.is_file() else {}


def compare(slug: str, brief: dict, root: Path = ROOT) -> dict[str, list[str]]:
    planned = {f"{scene['section']}/{scene['id']}": scene for scene in brief["scenes"]}
    files = {f"{file.parent.name}/{file.stem}" for file in (root / COMPOSITIONS).glob("[!_]*/Scene*.tsx")}
    record, lost = read_record(slug), set(brief["not_found"])
    built = [name for name in planned if name in files]
    return {
        "missing": [name for name in planned if name not in files],
        "changed": [name for name in built if (entry := record.get(planned[name]["id"]))
                    and any(entry[key] != planned[name][key] for key in RECORDED)],
        "unrecorded": [name for name in built if planned[name]["id"] not in record],
        "extra": sorted(name for name in files - planned.keys() if name.split("/")[1] not in lost),
        "lost": sorted(name for name in files - planned.keys() if name.split("/")[1] in lost),
    }
