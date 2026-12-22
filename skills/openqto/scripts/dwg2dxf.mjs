#!/usr/bin/env node
/**
 * Offline DWG -> ASCII DXF converter powered by cadkit-wasm (MIT / Apache-2.0).
 * Usage: node dwg2dxf.mjs <input.dwg> <output.dxf>
 */
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const require = createRequire(import.meta.url);

const [, , inputPath, outputPath] = process.argv;
if (!inputPath || !outputPath) {
  console.error("Usage: node dwg2dxf.mjs <input.dwg> <output.dxf>");
  process.exit(2);
}

const cadkitEntry = path.join(__dirname, "cadkit_wasm", "node", "cadkit_wasm.js");
if (!fs.existsSync(cadkitEntry)) {
  console.error(`cadkit-wasm module not found at ${cadkitEntry}`);
  process.exit(1);
}

const { read } = require(cadkitEntry);
const raw = fs.readFileSync(inputPath);
const doc = read(raw);
try {
  const dxfText = doc.toDxf();
  fs.mkdirSync(path.dirname(path.resolve(outputPath)), { recursive: true });
  fs.writeFileSync(outputPath, dxfText, "utf8");
} finally {
  doc.free();
}
