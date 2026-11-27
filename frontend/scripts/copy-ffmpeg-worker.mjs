// Copies @ffmpeg/ffmpeg's worker (and the modules it imports) into public/ so
// it is served unbundled. The bundler otherwise rewrites the worker's dynamic
// `import(coreURL)`, which breaks loading ffmpeg-core from a blob URL.
import { copyFileSync, mkdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const src = join(root, "node_modules/@ffmpeg/ffmpeg/dist/esm");
const dest = join(root, "public/ffmpeg");

mkdirSync(dest, { recursive: true });
for (const name of ["worker.js", "const.js", "errors.js"]) {
  copyFileSync(join(src, name), join(dest, name));
}
