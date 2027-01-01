import { renderMedia } from "@remotion/renderer";
import { execFileSync } from "node:child_process";
import { mkdirSync, statSync, writeFileSync } from "node:fs";
import path from "node:path";
import { parseArgs } from "node:util";
import { buildSegments, DRAFT_SCALE, type Entry, fingerprints, MANIFEST, openVideo, readPublished, readTiming, type Segment } from "./timeline";

const USAGE = "Usage: render-timeline.ts --out <new folder> [--frozen] [--draft] [--reuse <folder>] [--only <Section__Scene> --placed <ids>] [--scale <0-1>]";

const refuse = (message: string): never => {
  console.error(`✗ ${message}`);
  process.exit(2);
};

const { values } = parseArgs({
  options: {
    out: { type: "string" },
    frozen: { type: "boolean" },
    draft: { type: "boolean", default: false },
    reuse: { type: "string" },
    only: { type: "string" },
    placed: { type: "string", default: "" },
    scale: { type: "string", default: "1" },
  },
});

const main = async () => {
  const { draft, only, reuse } = values;
  const out = path.resolve(values.out ?? refuse(USAGE));
  const factor = Number(values.scale);
  const { timing, words } = readTiming();
  const segments = buildSegments(timing);
  const scale = factor * (draft ? DRAFT_SCALE : 1);
  const finals = fingerprints(segments, words, factor);
  const prints = draft ? fingerprints(segments, words, scale) : finals;
  const published = readPublished(reuse);
  const placed = new Set(values.placed.split(","));
  if (only && !segments.some(({ id }) => id === only)) refuse(`${only} is not a scene of this video.`);

  const jobs = segments.map((seg, i): { seg: Segment; kind: "gap" | "render" | "reuse"; file: string; print: string; old?: Entry } => {
    const number = String(i + 1).padStart(3, "0");
    const gap = { seg, kind: "gap" as const, file: `${number}__gap.mov`, print: "" };
    if (!seg.id) return gap;
    const file = `${number}__${seg.id}.${seg.overlay ? "mov" : "mp4"}`;
    const old = published.get(seg.id);
    const fresh = old && [finals[i], prints[i]].includes(old.print);
    if (only && seg.id !== only) {
      if (old?.frames === seg.frames) return { seg, kind: "reuse", file: `${number}__${seg.id}${path.extname(old.file)}`, print: old.print, old };
      if (placed.has(seg.id)) refuse(`${seg.section}/${seg.name} changed its length, so one scene cannot be rendered alone. Render all scenes.`);
      return gap;
    }
    if (seg.missing) refuse(`${seg.section}/${seg.name} is not built yet. Write its file, then run npm run scene:built.`);
    return fresh && !(only && !draft) ? { seg, kind: "reuse", file, print: old.print, old } : { seg, kind: "render", file, print: prints[i] };
  });

  const toRender = jobs.filter(({ kind }) => kind === "render");
  console.log(`${toRender.length} to render, ${jobs.filter(({ kind }) => kind === "reuse").length} reused, ${jobs.length} segments`);
  mkdirSync(out, { recursive: true });
  for (const { seg, kind, file, old } of jobs) {
    const target = path.join(out, file);
    if (kind === "reuse") execFileSync("/bin/cp", ["-cp", path.join(reuse!, old!.file), target]);
    if (kind === "gap") {
      execFileSync("ffmpeg", ["-v", "error", "-f", "lavfi", "-i", "color=black@0:s=96x54:r=60,format=yuva444p10le", "-frames:v", String(seg.frames), "-c:v", "prores_ks", "-profile:v", "4444", target]);
    }
  }
  if (toRender.length > 0) {
    const { serveUrl, composition } = await openVideo();
    for (const { seg, file } of toRender) {
      const last = seg.from + seg.frames - 1;
      await renderMedia({
        composition,
        serveUrl,
        scale,
        frameRange: [seg.from, last],
        outputLocation: path.join(out, file),
        ...(seg.overlay ? { codec: "prores", proResProfile: "4444", pixelFormat: "yuva444p10le", imageFormat: "png" } : { codec: "h264", crf: 18 }),
      });
      console.log(`✓ [${jobs.findIndex((job) => job.file === file) + 1}/${jobs.length}] frames ${seg.from}-${last} → ${file}`);
    }
  }
  const entries: Entry[] = jobs.map(({ seg, kind, file, print }) => ({ file, size: statSync(path.join(out, file)).size, id: kind === "gap" ? null : seg.id, frames: seg.frames, print }));
  writeFileSync(path.join(out, MANIFEST), `${JSON.stringify({ version: 2, segments: entries }, null, 2)}\n`);
  console.log(`Done. ${toRender.length} clips → ${out}`);
};

main().then(
  () => process.exit(0),
  (error) => {
    console.error(error);
    process.exit(1);
  },
);
