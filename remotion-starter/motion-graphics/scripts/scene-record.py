from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json

from brief import BRIEF, BUILT, COMPOSITIONS, CURRENT, RECORDED, ROOT, compare, own_slug, read_brief, read_record, video_folder

LINES = {"missing": "build", "changed": "build again", "extra": "delete", "unrecorded": "check, no record",
         "lost": "not found in the cut, the owner decides"}


def register() -> None:
    sections = {}
    for file in sorted((ROOT / COMPOSITIONS).glob("[!_]*/Scene*.tsx")):
        sections.setdefault(file.parent, []).append(file.stem)
    for index in (ROOT / COMPOSITIONS).glob("[!_]*/index.tsx"):
        if index.parent not in sections:
            index.unlink()
    for folder, names in sections.items():
        write(folder / "index.tsx", [f'import {{ {name} }} from "./{name}";' for name in names],
              "SCENES: Record<string, FC>", [f"  {name}," for name in names])
    write(ROOT / CURRENT / "CurrentVideo.tsx",
          [f'import {{ SCENES as Scenes{folder.name} }} from "./compositions/{folder.name}";' for folder in sections],
          "SCENES_BY_SECTION: Record<string, Record<string, FC>>",
          [f'  "{folder.name}": Scenes{folder.name},' for folder in sections])


def write(path, imports: list[str], name: str, entries: list[str]) -> None:
    body = "\n".join(["{", *entries, "}"]) if entries else "{}"
    path.write_text("\n".join(['import type { FC } from "react";', *imports, "", f"export const {name} = {body};", ""]),
                    encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="List the scenes to build, or record the built ones.")
    parser.add_argument("slug", nargs="?", help="the folder under videos/; this project's own video by default")
    parser.add_argument("--built", nargs="*", metavar="SCENE_ID", help="register all scene files and record these as built")
    args = parser.parse_args()
    own = own_slug()
    slug = args.slug or own
    if slug != own:
        raise SystemExit(f"this Remotion project belongs to the video {own}; set up a new one for {slug}")
    brief = read_brief(video_folder(slug) / BRIEF)
    if args.built is not None:
        planned = {scene["id"]: scene for scene in brief["scenes"]}
        if unknown := [name for name in args.built if name not in planned]:
            raise SystemExit(f"not in the plan: {', '.join(unknown)}; the plan has {', '.join(planned)}")
        register()
        record = read_record(slug) | {name: {key: planned[name][key] for key in RECORDED} for name in args.built}
        (video_folder(slug) / BUILT).write_text(
            json.dumps({"version": 1, "scenes": record}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    found = compare(slug, brief)
    print("\n".join([f"{label}: {', '.join(found[kind])}" for kind, label in LINES.items() if found[kind]]
                    or ["nothing to do: every planned scene is built and recorded"]))


if __name__ == "__main__":
    main()
