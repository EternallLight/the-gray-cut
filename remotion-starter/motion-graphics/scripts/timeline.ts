import { bundle } from "@remotion/bundler";
import { selectComposition } from "@remotion/renderer";
import { createHash } from "node:crypto";
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { FPS, placeScenes, type Timing, type Word } from "../src/videos/current-video/timing";

export const ROOT = path.resolve(__dirname, "..");
export const MANIFEST = ".timeline-manifest.json";
export const DRAFT_SCALE = 0.25;

const CURRENT = path.join(ROOT, "src/videos/current-video");
const COMPOSITIONS = path.join(CURRENT, "compositions");
const SHARED = path.join(COMPOSITIONS, "_shared");

export type Segment = { id: string | null; section: string; name: string; from: number; frames: number; missing: boolean; overlay: boolean };
export type Entry = { file: string; size: number; id: string | null; frames: number; print: string };

const readJson = (file: string) => JSON.parse(readFileSync(file, "utf8"));

export const readTiming = (): { timing: Timing; words: Word[] } => ({
  timing: readJson(path.join(SHARED, "scene-timing.json")),
  words: readJson(path.join(SHARED, "words.json")),
});

export const sceneFile = (section: string, name: string) => path.join(COMPOSITIONS, section, `${name}.tsx`);

const isBuilt = (section: string, name: string) => {
  const index = path.join(COMPOSITIONS, section, "index.tsx");
  return existsSync(sceneFile(section, name)) && existsSync(index) && readFileSync(index, "utf8").includes(`"./${name}"`);
};

export const buildSegments = (timing: Timing): Segment[] => {
  const gap = { id: null, section: "", name: "", missing: false, overlay: true };
  let cursor = 0;
  return placeScenes(timing).flatMap(({ section, id: name, from, end }) => {
    if (end <= from || from < cursor) throw new Error(`${section}/${name} has no time of its own`);
    const before = from > cursor ? [{ ...gap, from: cursor, frames: from - cursor }] : [];
    cursor = end;
    const missing = !isBuilt(section, name);
    const overlay = !missing && /<OverlayPlate\b/.test(readFileSync(sceneFile(section, name), "utf8"));
    return [...before, { id: `${section}__${name}`, section, name, from, frames: end - from, missing, overlay }];
  });
};

const walk = (folder: string): string[] =>
  readdirSync(folder, { withFileTypes: true })
    .filter((entry) => !entry.name.startsWith("."))
    .flatMap((entry) => (entry.isDirectory() ? walk(path.join(folder, entry.name)) : [path.join(folder, entry.name)]))
    .sort();

const perVideo = (file: string) => {
  const rel = path.relative(COMPOSITIONS, file);
  return file === path.join(CURRENT, "CurrentVideo.tsx") || /^_shared\/(words|scene-timing)\.json$/.test(rel) || /^[^._][^/]*\/(Scene[^/]*|index)\.tsx$/.test(rel);
};

// ponytail: hashes all of public/ every time; cache by mtime if that gets slow.
export const fingerprints = (segments: Segment[], words: Word[], scale: number): string[] => {
  const shared = createHash("sha256");
  for (const file of [...walk(path.join(ROOT, "src")), ...walk(path.join(ROOT, "public")), path.join(ROOT, "package-lock.json")]) {
    if (!perVideo(file)) shared.update(path.relative(ROOT, file)).update("\0").update(readFileSync(file)).update("\0");
  }
  const base = shared.digest("hex");
  return segments.map(({ id, section, name, from, frames, missing }) => {
    if (!id || missing) return "";
    const spoken = words.map(([start, , text]) => [Math.round(start * FPS) - from, text] as const).filter(([at]) => at >= 0 && at < frames);
    return createHash("sha256").update(base).update(readFileSync(sceneFile(section, name))).update(JSON.stringify({ frames, scale, spoken })).digest("hex");
  });
};

export const readPublished = (folder?: string): Map<string, Entry> => {
  if (!folder) return new Map();
  let entries: Entry[];
  try {
    entries = readJson(path.join(folder, MANIFEST)).segments;
  } catch {
    return new Map();
  }
  return new Map(
    entries
      .filter((entry) => entry.id && statSync(path.join(folder, entry.file), { throwIfNoEntry: false })?.size === entry.size)
      .map((entry) => [entry.id!, entry]),
  );
};

export const openVideo = async () => {
  const serveUrl = await bundle({ entryPoint: path.join(ROOT, "src/index.ts"), rootDir: ROOT, publicDir: path.join(ROOT, "public") });
  return { serveUrl, composition: await selectComposition({ serveUrl, id: "Video" }) };
};
