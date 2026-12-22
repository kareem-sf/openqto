#!/usr/bin/env node
/**
 * Offline DWG -> ASCII DXF converter powered by cadkit-wasm (MIT / Apache-2.0).
 * Counts pre-conversion entities by DXF type so unsupported DWG records are never silently lost.
 * Usage: node dwg2dxf.mjs <input.dwg> <output.dxf> [report.json]
 */
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const require = createRequire(import.meta.url);

const [, , inputPath, outputPath, reportPath] = process.argv;
if (!inputPath || !outputPath) {
  console.error("Usage: node dwg2dxf.mjs <input.dwg> <output.dxf> [report.json]");
  process.exit(2);
}

function findCadkitEntry() {
  const candidates = [
    path.join(__dirname, "cadkit_wasm", "node", "cadkit_wasm.js"),
    process.env.OPENQTO_CADKIT_WASM_JS || "",
  ].filter(Boolean);
  for (const cand of candidates) {
    if (fs.existsSync(cand)) {
      return cand;
    }
  }
  return candidates[0];
}

const SIMPLE_KIND_TO_DXF = {
  point: "POINT",
  line: "LINE",
  circle: "CIRCLE",
  arc: "ARC",
  ellipse: "ELLIPSE",
  spline: "SPLINE",
  text: "TEXT",
  m_text: "MTEXT",
  insert: "INSERT",
  hatch: "HATCH",
  dimension: "DIMENSION",
  polygon: "HATCH",
  leader: "LEADER",
  image: "IMAGE",
  viewport: "VIEWPORT",
};

function mapEntityToDxfTypes(ent) {
  const kind = (ent && ent.kind) || {};
  const ktype = String(kind.type || "");
  const props = (ent && ent.props) || {};

  if (ktype === "group") {
    const out = [];
    for (const child of kind.children || []) {
      out.push(...mapEntityToDxfTypes(child));
    }
    return out;
  }
  if (ktype === "unknown") {
    let tname = String(kind.type_name || "UNKNOWN");
    for (const pfx of ["dwg.", "dxf.", "dgn."]) {
      if (tname.toLowerCase().startsWith(pfx)) {
        tname = tname.slice(pfx.length);
        break;
      }
    }
    return [tname.toUpperCase()];
  }
  if (ktype === "polyline") {
    if (
      props["dwg.polyline_3d"] ||
      props["dwg.polyline_2d"] ||
      props["dxf.polyline_3d"] ||
      props["dxf.polyline_2d"]
    ) {
      return ["POLYLINE"];
    }
    return ["LWPOLYLINE"];
  }
  if (ktype === "mesh") {
    if (
      props["dwg.polyface"] ||
      props["dwg.polygon_mesh"] ||
      props["dxf.polyface"] ||
      props["dxf.polygon_mesh"]
    ) {
      return ["POLYLINE"];
    }
    return ["MESH"];
  }
  if (ktype === "face") {
    const ft = props["dwg.face_type"] || props["dxf.face_type"];
    if (ft) {
      return [String(ft).toUpperCase()];
    }
    return [kind.filled ? "SOLID" : "3DFACE"];
  }
  return [SIMPLE_KIND_TO_DXF[ktype] || (ktype ? ktype.toUpperCase() : "UNKNOWN")];
}

function addEntityCounts(counts, entities) {
  for (const ent of entities || []) {
    for (const dt of mapEntityToDxfTypes(ent)) {
      counts[dt] = (counts[dt] || 0) + 1;
    }
  }
}

function collectPreConversionCounts(doc) {
  const mspCounts = {};
  const blockCounts = {};

  const models = typeof doc.models === "function" ? doc.models() : [];
  const designModel = models.find((m) => m.kind === "model") || models[0];
  if (designModel && typeof doc.entities === "function") {
    let offset = 0;
    const pageLimit = 2500;
    const maxBytes = 64 * 1024 * 1024;
    while (offset !== null && offset !== undefined) {
      const page = doc.entities(designModel.index, {
        offset,
        limit: pageLimit,
        maxOutputBytes: maxBytes,
      });
      addEntityCounts(
        mspCounts,
        (page.entities || []).map((item) => item.entity)
      );
      offset = page.next;
    }
  } else if (typeof doc.toJSON === "function") {
    const full = doc.toJSON();
    const m = (full.models || []).find((x) => x.kind === "model") || (full.models || [])[0];
    if (m) {
      addEntityCounts(mspCounts, m.entities);
    }
  }

  if (typeof doc.blocks === "function" && typeof doc.block === "function") {
    for (const bSum of doc.blocks()) {
      if (!bSum || !bSum.name || String(bSum.name).startsWith("*") || !bSum.entities) {
        continue;
      }
      try {
        const blk = doc.block(bSum.name);
        if (blk && Array.isArray(blk.entities)) {
          addEntityCounts(blockCounts, blk.entities);
        }
      } catch {
        // Ignore oversized individual block metadata copy limits
      }
    }
  }

  return { mspCounts, blockCounts };
}

const cadkitEntry = findCadkitEntry();
if (!fs.existsSync(cadkitEntry)) {
  console.error(`cadkit-wasm module not found at ${cadkitEntry}`);
  process.exit(1);
}

const { read } = require(cadkitEntry);
const raw = fs.readFileSync(inputPath);
const doc = read(raw);
try {
  const { mspCounts, blockCounts } = collectPreConversionCounts(doc);
  let dxfText = "";
  let writeWarnings = [];
  if (typeof doc.toDxfWithReport === "function") {
    const rep = doc.toDxfWithReport();
    dxfText = rep.text;
    writeWarnings = rep.warnings || [];
  } else {
    dxfText = doc.toDxf();
  }

  fs.mkdirSync(path.dirname(path.resolve(outputPath)), { recursive: true });
  fs.writeFileSync(outputPath, dxfText, "utf8");

  const report = {
    pre_entity_counts: mspCounts,
    pre_block_entity_counts: blockCounts,
    write_warnings_count: writeWarnings.length,
  };
  const reportJson = JSON.stringify(report);
  if (reportPath) {
    fs.mkdirSync(path.dirname(path.resolve(reportPath)), { recursive: true });
    fs.writeFileSync(reportPath, reportJson, "utf8");
  }
  process.stdout.write(`${reportJson}\n`);
} finally {
  doc.free();
}
