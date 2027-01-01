from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
from pathlib import Path

from brief import BRIEF, COMPOSITIONS, ROOT, compare, own_slug, read_brief, video_folder

TAIL_S = 0.35
SHORT_GAP_S = 1.0
STOPS = {
    "lost": "built, but the sentence is not in the cut; delete the scene or keep the sentence",
    "extra": "not in the plan; graphics are built only for the scenes in the brief",
    "changed": "built for an older plan; build again",
    "missing": "not built yet; build it first",
}


def clock(seconds: float) -> str:
    return f"{int(seconds // 60)}:{seconds % 60:06.3f}"


def scene_times(brief: dict) -> dict[str, list[dict]]:
    words, scenes, timing = brief["words"], brief["scenes"], {}
    for scene, following in zip(scenes, [*scenes[1:], None]):
        first, last = scene["at"]
        start, end = words[first][0], words[last][1] + TAIL_S
        if following and words[following["at"][0]][0] - end < SHORT_GAP_S:
            end = words[following["at"][0]][0]
        timing.setdefault(scene["section"], []).append({"id": scene["id"], "in": clock(start), "out": clock(end)})
    return timing


def main() -> None:
    parser = argparse.ArgumentParser(description="Turn the brief's word positions into scene times.")
    parser.add_argument("slug", nargs="?", default=own_slug(), help="the folder under videos/; this project's own video by default")
    parser.add_argument("--plan", type=Path, help="the brief to read; the video folder's own by default")
    parser.add_argument("--srt", help="accepted for The Gray Cut; the brief already holds the words")
    parser.add_argument("--out-root", type=Path, default=ROOT, help="the motion-graphics folder to write into")
    parser.add_argument("--complete", action="store_true", help="stop unless every planned scene is built")
    parser.add_argument("--print", action="store_true", dest="show", help="print JSON and write nothing")
    args = parser.parse_args()
    brief = read_brief(args.plan or video_folder(args.slug) / BRIEF)
    found, timing = compare(args.slug, brief, args.out_root), scene_times(brief)
    if args.show:
        print(json.dumps({"words": brief["words"], "timing": timing, "scenes": found}))
        return
    for kind, reason in STOPS.items():
        if args.complete and found[kind]:
            raise SystemExit(f"{', '.join(found[kind])}: {reason}")
    shared = args.out_root / COMPOSITIONS / "_shared"
    shared.mkdir(parents=True, exist_ok=True)
    (shared / "words.json").write_text(json.dumps(brief["words"], ensure_ascii=False) + "\n", encoding="utf-8")
    (shared / "scene-timing.json").write_text(json.dumps(timing, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for section, rows in timing.items():
        print(f"{section}: from {rows[0]['in']} to {rows[-1]['out']}, scenes: {len(rows)}")


if __name__ == "__main__":
    main()
