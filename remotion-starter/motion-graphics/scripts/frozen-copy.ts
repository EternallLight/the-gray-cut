import { execFileSync } from "node:child_process";
import { mkdirSync, readdirSync, realpathSync, symlinkSync } from "node:fs";
import path from "node:path";

const [source, copy] = process.argv.slice(2);
if (!source || !copy) throw new Error("Usage: frozen-copy.ts <motion-graphics folder> <new folder>");

mkdirSync(path.dirname(copy), { recursive: true });
mkdirSync(copy);
const names = readdirSync(source).filter((name) => !["node_modules", "out"].includes(name));
execFileSync("/bin/cp", ["-cRp", ...names.map((name) => path.join(source, name)), copy]);
symlinkSync(realpathSync(path.join(source, "node_modules")), path.join(copy, "node_modules"));
