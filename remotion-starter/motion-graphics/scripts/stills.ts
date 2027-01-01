import { renderStill } from "@remotion/renderer";
import path from "node:path";
import { parseArgs } from "node:util";
import { buildSegments, DRAFT_SCALE, openVideo, readTiming, ROOT } from "./timeline";

const { values, positionals: wanted } = parseArgs({
  allowPositionals: true,
  options: { out: { type: "string", default: path.join(ROOT, "out/stills") } },
});

const main = async () => {
  const scenes = buildSegments(readTiming().timing).filter(({ id, name, missing }) => id && !missing && (!wanted.length || wanted.includes(name)));
  if (!scenes.length) throw new Error("No built scene to draw. Run npm run scene:timing first, and check the scene names.");
  const { serveUrl, composition } = await openVideo();
  for (const { id, from, frames } of scenes) {
    for (const [label, part] of [["middle", 0.4], ["end", 0.85]] as const) {
      const output = path.resolve(values.out, `${id}-${label}.png`);
      await renderStill({ serveUrl, composition, frame: from + Math.floor(frames * part), output, scale: DRAFT_SCALE });
      console.log(output);
    }
  }
};

main().then(
  () => process.exit(0),
  (error) => {
    console.error(error);
    process.exit(1);
  },
);
