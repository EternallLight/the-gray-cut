import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";

const folder = "src/videos/current-video/compositions";
const wrong = readdirSync(folder, { recursive: true, encoding: "utf8" })
  .filter((file) => /^[^_/][^/]*\/Scene[^/]*\.tsx$/.test(file))
  .filter((file) => (readFileSync(path.join(folder, file), "utf8").match(/<(Stage|OverlayPlate)\b/g) ?? []).length !== 1);
for (const file of wrong) console.error(`✗ ${file}: wrap the scene in one <Stage> or one <OverlayPlate>`);
process.exit(wrong.length ? 1 : 0);
