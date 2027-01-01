import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import path from "node:path";
import { parseArgs } from "node:util";
import { VIDEO_SLUG } from "../src/videos/current-video/timing";
import { buildSegments, DRAFT_SCALE, fingerprints, readPublished, ROOT, sceneFile } from "./timeline";

const { values } = parseArgs({
  options: {
    slug: { type: "string", default: VIDEO_SLUG },
    plan: { type: "string" },
    scale: { type: "string", default: "1" },
    cache: { type: "string" },
    drafts: { type: "boolean" },
  },
});

type Problem = { kind: string; message: string; blocking: boolean };

const finish = (problems: Problem[], scenes: unknown[] = []) => console.log(JSON.stringify({ slug: values.slug, active: VIDEO_SLUG, problems, scenes }));

const readPlan = () => {
  const command = [path.join(ROOT, "scripts/scene-timing.py"), values.slug, "--print", ...(values.plan ? ["--plan", values.plan] : [])];
  try {
    return JSON.parse(execFileSync(process.env.GRAYCUT_PYTHON ?? "python3", command, { encoding: "utf8", stdio: "pipe" }));
  } catch (error) {
    const { stderr, message } = error as { stderr?: string; message: string };
    finish([{ kind: "brief", message: stderr?.trim().split("\n").at(-1) || message, blocking: true }]);
  }
};

const main = () => {
  const plan = readPlan();
  if (!plan) return;
  const { timing, words, scenes: found } = plan;
  const segments = buildSegments(timing);
  const factor = Number(values.scale);
  const finals = fingerprints(segments, words, factor);
  const drafts = fingerprints(segments, words, factor * DRAFT_SCALE);
  const published = readPublished(path.join(ROOT, "out", `${values.slug}-timeline`));
  const problems: Problem[] = [
    ["not-in-plan", "Not in the plan", found.extra] as const,
    ["sentence-not-in-cut", "Built, but the sentence is not in the cut", found.lost] as const,
  ].flatMap(([kind, text, names]) => (names.length ? [{ kind, message: `${text}: ${names.join(", ")}.`, blocking: true }] : []));
  const scenes = segments.flatMap((seg, i) => {
    if (!seg.id) return [];
    const entry = published.get(seg.id);
    return [
      {
        id: seg.id,
        section: seg.section,
        name: seg.name,
        start: seg.from,
        end: seg.from + seg.frames - 1,
        source: existsSync(sceneFile(seg.section, seg.name)) ? "present" : "missing",
        media: !entry ? "none" : entry.print === finals[i] ? "fresh" : entry.print === drafts[i] ? "draft" : "stale",
        blocked: found.changed.includes(`${seg.section}/${seg.name}`) ? "built for an older plan; build again" : null,
        file: entry?.file ?? null,
        overlay: seg.overlay,
        hint: false,
        usesWebGL: false,
        preview: `scene=${seg.id}`,
      },
    ];
  });
  finish(problems, scenes);
};

try {
  main();
} catch (error) {
  finish([{ kind: "listing", message: error instanceof Error ? error.message : String(error), blocking: true }]);
}
