import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";

const folder = "src/videos/current-video/compositions";
const OTHER_SCENE = /from\s+["'](\.["']|\.\/(Scene|index)|\.\.\/(?![._]))/;
const problems = readdirSync(folder, { recursive: true, encoding: "utf8" })
  .filter((file) => /^[^_/][^/]*\/Scene[^/]*\.tsx$/.test(file))
  .flatMap((file) => {
    const text = readFileSync(path.join(folder, file), "utf8");
    const plates = text.match(/<(Stage|OverlayPlate)\b/g) ?? [];
    return [
      ...(plates.length === 1 ? [] : [`${file}: wrap the scene in one <Stage> or one <OverlayPlate>`]),
      ...(OTHER_SCENE.test(text) ? [`${file}: move shared code to src/scenes/ instead of importing another scene`] : []),
    ];
  });
for (const problem of problems) console.error(`✗ ${problem}`);
process.exit(problems.length ? 1 : 0);
