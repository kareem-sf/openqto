# Mapping Contract & Dynamic SheetSpec Reference

## 1. Approved `mapping.json` Schema

```json
{
  "inspection_id": "INSP-A1B2C3D4E5F6",
  "source_sha256": "<exact_64_char_sha256_from_inspection>",
  "unit_scale_to_m": 0.001,
  "mom_standard": "POMI",
  "mom_overrides": {
    "min_wall_opening_deduction_m2": 0.50
  },
  "coding_system": "CSI_MASTERFORMAT",
  "visual_proof_mode": "embedded_summary",
  "acknowledge_missing_xrefs": true,
  "active_view_ids": ["MODEL_MAIN"],
  "snap_gap_tolerance_m": 0.005,
  "deduplicate_collinear_overlaps": true,
  "deduplicate_polygon_overlaps": true,
  "overlap_precedence": "compact_first",
  "approval": {
    "status": "APPROVED",
    "mode": "STRICT_EITL",
    "authorized_by": "Lead QS Engineer",
    "confirmation_statement": "APPROVED after reviewing inspection report and MOM rules"
  },
  "opening_schedule": {
    "D1": {"width_m": 0.90, "height_m": 2.20},
    "W1": {"width_m": 1.50, "height_m": 1.20}
  },
  "dispositions": {
    "A-WALL": {
      "status": "MAPPED",
      "code": "04 22 00",
      "title": "200mm CMU Walls",
      "discipline": "Architectural",
      "location": "Ground Floor",
      "measurement_mode": "vertical_wall_area",
      "double_line_wall": true,
      "height_m": 3.40,
      "dimension_source": "Section A-A Spot Levels (+3.85 to +0.45)",
      "dimension_evidence_ref": "LEVEL_DELTA:0.45->3.85",
      "decision_source": "Engineer Confirmed (EITL)"
    },
    "A-DOOR": {
      "status": "MAPPED",
      "code": "08 11 00",
      "title": "Single & Double Doors",
      "discipline": "Architectural",
      "location": "Ground Floor",
      "measurement_mode": "block_count",
      "dimension_source": "Door Schedule SCHED_1"
    },
    "A-DIMS": {
      "status": "EXCLUDED"
    },
    "E-POWR": {
      "status": "DEFERRED"
    }
  }
}
```

## 2. Multi-Plan / Multi-Floor `mapping.json` (`plans` Array)

When a CAD drawing contains multiple floor plans or views in Model Space (detected automatically in `inspection.views`), **NEVER run `calculate` separately into scattered folders**. Instead, define all building plans bottom-up inside ONE `mapping.json` using the `plans` array:

```json
{
  "inspection_id": "INSP-A1B2C3D4E5F6",
  "source_sha256": "<exact_64_char_sha256_from_inspection>",
  "unit_scale_to_m": 1.0,
  "mom_standard": "POMI",
  "coding_system": "CSI_MASTERFORMAT",
  "visual_proof_mode": "embedded_summary",
  "snap_gap_tolerance_m": 0.005,
  "deduplicate_collinear_overlaps": true,
  "deduplicate_polygon_overlaps": true,
  "overlap_precedence": "compact_first",
  "approval": {
    "status": "APPROVED",
    "mode": "DELEGATED_BEST_PRACTICES",
    "authorized_by": "Lead QS Engineer",
    "confirmation_statement": "APPROVED"
  },
  "dispositions": {
    "Axis": {"status": "EXCLUDED"},
    "Text": {"status": "EXCLUDED"},
    "Banda": {"status": "EXCLUDED"}
  },
  "plans": [
    {
      "plan_id": "01_Foundations",
      "title": "الأساسات والسملات",
      "tab_name": "01_الأساسات",
      "view_id": "VIEW_1",
      "floor_multiplier": 1,
      "dispositions": {
        "Column": {"status": "MAPPED", "code": "03 30 01", "title": "رقاب الأعمدة", "discipline": "إنشائي", "measurement_mode": "closed_polygon_area"},
        "Smells": {"status": "MAPPED", "code": "03 30 02", "title": "السملات", "discipline": "إنشائي", "measurement_mode": "paired_centerline_length", "double_line_wall": true},
        "Footing": {"status": "DEFERRED"}
      }
    },
    {
      "plan_id": "02_Ground_Floor",
      "title": "الدور الأرضي",
      "tab_name": "02_الدور_الأرضي",
      "view_id": "VIEW_8",
      "floor_multiplier": 1,
      "dispositions": {
        "Colom": {"status": "MAPPED", "code": "03 30 11", "title": "أعمدة الدور الأرضي", "discipline": "إنشائي", "measurement_mode": "closed_polygon_area"},
        "Wall": {"status": "MAPPED", "code": "04 22 01", "title": "حوائط الدور الأرضي", "discipline": "معماري", "measurement_mode": "paired_centerline_length", "double_line_wall": true}
      }
    },
    {
      "plan_id": "03_Typical_Floor",
      "title": "الدور المتكرر",
      "tab_name": "03_الدور_المتكرر",
      "view_id": "VIEW_7",
      "floor_multiplier": 1,
      "dispositions": {
        "Colom": {"status": "MAPPED", "code": "03 30 12", "title": "أعمدة الدور المتكرر", "discipline": "إنشائي", "measurement_mode": "closed_polygon_area"},
        "Wall": {"status": "MAPPED", "code": "04 22 02", "title": "حوائط الدور المتكرر", "discipline": "معماري", "measurement_mode": "paired_centerline_length", "double_line_wall": true}
      }
    }
  ]
}
```

- **Bottom-Up Order**: Order `plans` from Foundations -> Ground -> Typical -> Roof/Services. Within each tab, OpenQTO automatically sorts groups by discipline (Structural -> Architectural -> MEP -> General).
- **100% Accounting**: Top-level `dispositions` act as defaults inherited by every plan (ideal for shared excluded/background layers); per-plan `dispositions` override only the layers active on that plan. Every inspected layer must be accounted for across top-level + plans.
- **Floor Multiplier**: Set `floor_multiplier` (`1` by default, or the confirmed count of typical floors). On Tab 1 (`Summary` / `ملخص_الحصر`), OpenQTO writes live cross-sheet links (`='03_الدور_المتكرر'!H5`), an editable Floors column, `=ROUND(PerFloor*Floors,3)` totals, and a `=SUMIFS` consolidated building rollup.
- **Clean Delivery Folder**: Always target ONE clean folder `QTO_<DrawingName>/` (`--out-dir QTO_<DrawingName>`) containing strictly `QTO_Takeoff.xlsx`, `QTO_Report.html`, `QTO_Package.zip`, and `proofs/` (with ordered per-plan subfolders `proofs/01_Foundations/`, `proofs/02_Ground_Floor/`, ... for multi-plan runs, or flat `proofs/` for single-plan runs). Place intermediate `inspection.json`, `mapping.json`, `cache/`, and `previews/` inside `QTO_<DrawingName>/.openqto_work/`.

## 2B. PDF Scale Calibration, Mixed-Scale Packets & Quarantine Fields

PDF drawings use upright paper millimeters (`paper_mm`) as their internal coordinate basis, so scale `1:100` corresponds to `unit_scale_to_m: 0.100`, `1:50` to `0.050`, `1:200` to `0.200`, and Imperial `1/4" = 1'-0"` (`1:48`) to `0.048`.

- **Per-Plan Mixed Scales**: Inside `plans[]`, each plan/viewport may specify its own `unit_scale_to_m` (for example, `0.050` for a `1:50` foundation sheet and `0.100` for a `1:100` floor plan in the same packet or same page).
- **Multi-PDF Packets (`PDF_PACKET`)**: Pass multiple PDFs together to `inspect`, `validate`, and `calculate` (for example, architectural floor plans plus a separate door/window schedule PDF).
- **Scale Mismatch & Anisotropic Drift Safety Gate**:
  - When `inspect` flags `PDF_SCALE_MISMATCH` (such as an A1 `1:100` sheet reduced to A3 = true `1:200`), set `unit_scale_to_m` to the verified scale (from `inspection.intelligence.pdf_calibration.pages[].calibration.verified_scale_to_m`) and include `"acknowledge_scale_mismatch": true` (or `"scale_evidence_ref"` from `verified_evidence_refs`).
  - When orthogonal X-vs-Y dimension scales diverge by `> 2.0%` (`PDF_ANISOTROPIC_SCALE_DRIFT`), `2.0%-5.0%` emits an audit warning while `> 5.0%` (warped scan or unclipped mixed-scale views on one sheet) automatically downgrades that page/viewport to `UNVERIFIED` (`blocked_auto_calibration: true`) and blocks Check 8 (`E_PDF_UNVERIFIED_SCALE`). Under `DELEGATED_BEST_PRACTICES`, you MUST crop a single-scale area via `region_bbox` and supply matching two-point `calibration_anchors` (and `unit_scale_to_m`); under `STRICT_EITL`, explicit engineer confirmation (`acknowledge_scale_mismatch: true` or `acknowledge_unverified_scale: true`) or `calibration_anchors` is required. Clean sibling viewports on a mixed-scale sheet remain independently usable when verified locally.
- **Unverified Scale Rule (`E_PDF_UNVERIFIED_SCALE`)**: When a PDF has no verified scale, NEVER invent one. Under `DELEGATED_BEST_PRACTICES`, you MUST calibrate using `calibration_anchors` (from a known dimension) or stop and ask the engineer. `"acknowledge_unverified_scale": true` is permitted ONLY under `approval.mode = "STRICT_EITL"` after explicit engineer confirmation.
- **Manual Two-Point Engineer Calibration (`calibration_anchors`)**: For uncalibrated scans or vector PDFs lacking a scale bar or readable dimensions, add `calibration_anchors` at top-level or inside a `plans[]` entry after the engineer confirms one known bay/wall length. Coordinates `[x_mm, y_mm]` use **bottom-left origin upright `paper_mm`** (on page 2+ of a multi-page PDF, add the page's `x_offset_mm` from `inspection.intelligence.pdf_calibration.pages[]`). Always keep `unit_scale_to_m` synchronized with the implied scale `real_length_m / hypot(dx_mm, dy_mm)`:

```json
"calibration_anchors": [
  {
    "p1_mm": [45.0, 62.0],
    "p2_mm": [165.0, 62.0],
    "real_length_m": 12.0,
    "label": "Grid A-C Bay (12.00 m)"
  }
]
```

- **Hard Quarantine & NTS Locks (`E_PDF_NTS_BLOCKED` / `E_PDF_RASTER_QUARANTINED`)**: Views marked `is_nts: true` or `sheet_role: "QUARANTINED_SCAN"` cannot be mapped for scaled geometric takeoffs. On multi-page PDFs, **omit their `view_id` from `active_view_ids` or `plans[]`** (do not try to place `view_id` inside `dispositions`); on a single-page quarantined/NTS PDF, mark all layers `DEFERRED` or `EXCLUDED`.
- **Single-Page Multi-Plan Cropping (`view_id` or `region_bbox`)**: When multiple floor plans share one sheet, OpenQTO automatically exposes spatial plan clusters (`PDF_P01_CL1`, `PDF_P01_CL2`). You may also pass an explicit `"region_bbox": [min_x, min_y, max_x, max_y]` (in the same `paper_mm` frame as `inspection.views[].bbox`) inside `plans[]`; OpenQTO strictly clips lines and polygons at the crop boundary.
- **Overlapping Polygon Conservation (`deduplicate_polygon_overlaps`)**: Enabled (`true`) by default. When closed polygons on the same layer overlap (such as structural beams crossing columns on `S OUTLINE`), OpenQTO deducts the overlap from the larger/elongated element (`overlap_precedence: "compact_first"`) so every entity keeps its own row while `sum(net_qty) == Area(Union)` exactly, and renders deducted joints in orange on proof PNGs.
- **Per-Layer Anti-Inflation & Visual Confirmation Flags (Place Inside `dispositions["<LAYER>"]`, NOT Top-Level)**:
  - **Sheet-Border Auto-Filter**: Flattened `STYLE_*` layers automatically filter outer page-margin border strokes during calculation (set `"include_sheet_border": true` inside `dispositions["<LAYER>"]` only if you genuinely need the full sheet border).
  - **Unpaired Wall Contamination Guard (`E_PDF_UNPAIRED_WALL_CONTAMINATION`)**: If a wall layer mapped with `paired_centerline_length` or `vertical_wall_area` (`double_line_wall: true`) has `> 35%` unpaired segments (`parallel_pair_ratio < 0.65`), `validate` locks until you visually inspect via `disambiguate` and set `"paired_only": true` inside `dispositions["<LAYER>"]` (strictly measure paired double-line walls, ignoring hatch/door swings/dimensions), crop cleanly via `region_bbox`, or explicitly set `"allow_unpaired_wall_segments": true` inside `dispositions["<LAYER>"]`.
  - **Ambiguous Sheet Role Extrusion Guard (`E_PDF_AMBIGUOUS_SHEET_ROLE`)**: If a PDF view lacks explicit title/layer proof of being a floor plan (`role_confidence: "AMBIGUOUS"`), `validate` blocks vertical extrusion (`vertical_wall_area` / `volume_extruded`) until you visually verify the sheet and set `"confirmed_view_type": "PLAN"` at top-level or inside `plans[]`.
  - **Gapped-Wall Opening & Dashed Beam Guards**: Double-line walls already physically broken/gapped at door/window jambs automatically skip double-deducting scheduled openings (set `"force_opening_deduction": true` inside `dispositions["<LAYER>"]` only if an explicit override is intended). Periodic collinear dashed double-line beams (such as overhead roof beams) are automatically bridged before centerline pairing while preserving wide doorway gaps. For explicit 0-mapped audit-only multi-view mappings, set top-level `"audit_only": true`.
- **Verified Height Evidence (`DELEGATED_BEST_PRACTICES`)**: Any `height_m` used in `vertical_wall_area` or `volume_extruded` under `DELEGATED_BEST_PRACTICES` MUST include `"dimension_evidence_ref"` using one of four exact prefixes: `LEVEL_DELTA:<from>-><to>`, `SCHEDULE:<schedule_id>`, `CALLOUT:<exact_text>`, or `USER_EXPLICIT_PROMPT`. If no vertical height exists in the drawing, use horizontal `paired_centerline_length` (`m`) or `closed_polygon_area` (`m2`).

## 2C. Canonical `measurement_mode` Reference (Strictly Validated)

Every `MAPPED` layer or IFC class MUST use one of the exact canonical `measurement_mode` strings below (unknown mode strings are strictly blocked by `validate`):

- **CAD & PDF (`DWG` / `DXF` / `PDF` / `PDF_PACKET`):**
  - `raw_length` - Sum of linear lengths (`m`) for single-line beams, pipes, conduits, or `PDF_RASTER_WALLS` centerlines.
  - `paired_centerline_length` - Paired double-line wall centerline length (`m`); set `"double_line_wall": false` for single-line framing with opening deductions.
  - `vertical_wall_area` - Wall centerline length multiplied by verified `height_m` (`m2`), with POMI/NRM2 opening deductions from `opening_schedule` (supports both CAD `INSERT` blocks and PDF opening tags).
  - `closed_polygon_area` - Net horizontal area (`m2`) of closed polygons (footings, rooms, slabs, columns, `PDF_RASTER_ROOMS`, `PDF_RASTER_FOOTPRINT`).
  - `hatch_area` - Net area (`m2`) of filled hatches / `PDF_FILL` regions.
  - `volume_extruded` - Closed polygon or hatch area multiplied by verified `height_m` (`m3`) for columns, footings, or slabs with confirmed thickness.
  - `block_count` - Count (`No.`) of CAD `INSERT` blocks (doors, fixtures, equipment). **CAD (`DWG`/`DXF`) ONLY** - blocked on PDFs; use `entity_count` for PDF discrete symbols/columns.
  - `entity_count` - Count (`No.`) of discrete vector/fill/symbol entities on a layer (e.g., filled steel column symbols `STYLE_BLACK_FILLED` on flattened PDFs).
  - `electrical_device_drop` - Parametric 2D vertical cable/conduit drops (`m`) anchored to counted CAD `INSERT` blocks OR verified discrete vector point symbols on clean vector `PDF` / `PDF_PACKET` layouts (`PDF_OCG_LAYER` closed/filled symbols, OR flattened-PDF discovered `symbol_cluster_id` with `--ref` Legend anchoring or visual proof gallery confirmation `pdf_symbol_count_confirmed: true` under `STRICT_EITL`; scanned rasters and unconfirmed shattered flattened open-stroke layers remain hard-blocked via `E_PDF_SHATTERED_SYMBOL_BLOCKED`): `Count * ABS(routing_elevation_m - mounting_elevation_m)` with verified elevation evidence (`LEVEL_DELTA:...`, `SCHEDULE:<id>`, `CALLOUT:<text>`, or `USER_EXPLICIT_PROMPT`).
  - `electrical_section_riser` - Multi-floor electrical riser (`m`) anchored to CAD riser/panel blocks/markers, summing verified section `inferred_level_deltas` (`floor_deltas_m` or `from_level_m`/`to_level_m`) plus confirmed `termination_height_m`.
  - `electrical_circuit_wire` - Planar drawn horizontal circuit run (`m`) plus optional `linked_drop_layers` / `linked_fixture_layers` / `linked_riser_layers`, bound to a verified DB `schedule_ref` + `circuit_no` and confirmed `conductor_basis`: `single_core_wire` emits Conduit/Circuit Run (`m`), Expanded Single-Core Wire (`(Horiz_m + Vert_m) * Core_Count`), and separate CPC/Earth (`m`) when present; `multicore_cable` strictly enforces `core_multiplier = 1` (linear cable length, never multiplied by core count) plus separate CPC when present.

## 2D. Multi-File `--ref` Inspection, Electrical System Splits & Bidirectional DB QA Contract

- **Multi-File Reference Inspection (`--ref`):** Pass separate building section and DB schedule files (`.dwg`, `.dxf`, or `.pdf`) alongside the primary 2D electrical plan without merging CAD coordinate spaces:
  - `openqto inspect plan.pdf --ref section.pdf --ref db_schedule.pdf -o inspection.json`
  - `openqto validate plan.pdf --ref section.pdf --ref db_schedule.pdf --inspection inspection.json --mapping mapping.json`
  - `openqto calculate plan.pdf --ref section.pdf --ref db_schedule.pdf --inspection inspection.json --mapping mapping.json --out-dir QTO_Electrical`
  - Reference schedules receive prefixed IDs (`REF_1_ACAD_TABLE_1`, `REF_2_PDF_SCHED_1_1`), reference `spot_levels` and `inferred_level_deltas` carry `ref_id` and `source_file`, and every reference file's SHA-256 is recorded in `inspection.reference_files` and re-verified on `validate`/`calculate`.
- **Native `ACAD_TABLE` & Normalized TPN / Single-Line DB Schedules:** OpenQTO parses unexploded AutoCAD `ACAD_TABLE` objects alongside CAD line-grid tables and Excel-exported TPN PDF tables (multi-row merged headers such as `RCBO / WIRE SIZE (mm2) CU/PVC / CONTROLLED BY / LOAD (WATT) [R, Y, B]`, header-inherited single-core wire specs paired with bare `2.5mm2` or `-` `SPARE`/`FUTURE LOAD` cells, 3-phase `Section + Phase` IDs like `1 R`..`12 B` bound to banner panel IDs like `DB-GF-01`, and compound luminaire expressions such as `8 x 1 x 40 + 6 x 1 x 25 = 14`), exposes decoded CAD block `ATTRIB` tags in `inspection.intelligence.block_attributes` and `layers_or_classes[].block_attribute_samples`, and populates `schedules[].electrical_circuits` (`panel_id`, `circuit_no`, `points_count`, `electrical_system`, `conductor_spec_raw`, `conductor_basis`, `core_count`, `core_size_mm2`, `cpc_spec`, `conduit_size`). Ambiguous conductor text (such as bare `3x2.5mm2` under a mixed `Cable / Wire` header) is strictly quarantined as `UNPARSED_CONDUCTOR_SPEC` and blocks `validate` (`E_UNPARSED_CONDUCTOR_SPEC`). If a referenced DB schedule still collapses to `GENERIC` with `0` extracted circuits, the engine emits `DB_SCHEDULE_UNEXTRACTED` and forces `ACTION REQUIRED` / `Unresolved` on Checks #2, #3, and #5 rather than a false `PASS`.
- **Normal / Emergency / CBS System Splits (`=SUMIFS`):** OpenQTO deterministically classifies electrical circuits into `Normal`, `Emergency`, or `CBS` (Central Battery System) from explicit panel prefixes (`NDB`, `LDB-1N`, `EDB`, `EMDB`, `LDB-1E`, `CBS`), circuit tags (`N-L1`, `EM-L2`), layer names, or bilingual EN/AR load descriptions (or explicit `"electrical_system": "Normal" | "Emergency" | "CBS"` in `dispositions`; set `"self_contained_emergency": true` on self-contained battery-pack emergency luminaires fed from Normal lighting circuits, which are permitted by rule under Check #6). When a system split is active (`"electrical_system_split": true` or any Normal/Emergency/CBS circuit is present), any uncategorized electrical layer hard-blocks via `E_UNCATEGORIZED_ELECTRICAL_SYSTEM` (never silently defaulting unknown systems to `Normal`). Exported Excel workbooks automatically include `System` & `Category` columns on Group Subtotal rows and live `=SUMIFS` summary blocks for Normal, Emergency, and CBS.
- **6-Check Pre-Delivery Electrical Validation Soft Gate, 4-Tier Quantity Provenance & Visual QA Overlays:**
  - Every `QTOEntityRow` and `QTOGroupSummary` (architectural, structural, IFC, and electrical) emits a deterministic `quantity_provenance` tag (`Measured`, `Calculated`, `Estimated`, `Unresolved`) in JSON and a dedicated `Provenance` / `مصدر الكمية` column in `QTO_Takeoff.xlsx`:
    - `Measured` (`مقاس`): directly measured geometry (`raw_length`, `paired_centerline_length`, `closed_polygon_area`, `hatch_area`, `block_count`, `entity_count`, pure horizontal drawn conduit/cable, 3D `ifc_*`).
    - `Calculated` (`محسوب`): deterministically derived from measured geometry plus verified rules/schedules (`vertical_wall_area`, `volume_extruded`, `electrical_device_drop`, `electrical_section_riser`, expanded wire/CPC and linked drop/riser runs).
    - `Estimated` (`تقديري`): hard-locked to `0` rows by engine invariant (`assert_zero_estimated_provenance`) to enforce zero silent guessing.
    - `Unresolved` (`غير محلول`): quarantined pre-delivery QA defects surfaced explicitly with `0.00` guessed quantity and clickable `proofs/...` overlays.
  - On electrical runs, OpenQTO automatically evaluates all `6` pre-delivery checks (Check #1 fixture-to-circuit `UNASSIGNED_SYMBOL`; Check #2 circuit-to-DB `UNLINKED_CIRCUIT_TO_DB` / `UNMATCHED_PLAN_CIRCUIT` / `AMBIGUOUS_CIRCUIT_ASSIGNMENT` / `DB_SCHEDULE_UNEXTRACTED`; Check #3 DB circuits on drawing `MISSING_PLAN_CIRCUIT`; Check #4 route completeness `HOMERUN_NOT_DRAWN` / `CONDUIT_UP_STUB` / `BROKEN_DRAWN_ROUTE` with `0.00 m` added and zero `ESTIMATED_ROUTE` column; Check #5 count-vs-schedule match `CIRCUIT_POINT_COUNT_MISMATCH`; Check #6 Normal/Emergency/CBS separation `SYSTEM_TYPE_MIXING` permitting self-contained battery-pack emergency luminaires on Normal circuits), exports a dedicated `Pre-Delivery Validation` / `التحقق_قبل_التسليم` Excel tab with live `=COUNTIFS` / `=SUMIFS` formulas, and renders clickable color-coded `proofs/proof_qa_*.png`, `proofs/proof_symbol_gallery.png`, and `proofs/proof_traced_circuits_overview.png` overlays.
- **Flattened-PDF Electrical Symbol Discovery & Drawn Circuit Graph Tracing (`flattened_pdf_electrical`):**
  - On flattened 0-OCG vector electrical PDFs, `inspect` automatically emits `intelligence.electrical_pdf_discovery` with discovered `symbol_clusters`, `proposed_db_zones`, `traced_circuits`, `unassigned_symbol_ids`, and `ambiguous_junctions`.
  - **Dual-Mode Symbol Discovery:** When a `--ref` Legend PDF/DXF is attached, `discovery_mode` automatically promotes to `"LEGEND_ANCHORED"` (matching `type_code` descriptions, electrical systems, and self-contained flags). When no Legend is attached (`"VISUAL_GALLERY"`), run `openqto disambiguate plan.pdf --electrical-gallery --out-dir previews/` to render `proof_symbol_gallery.png` for visual confirmation before `calculate`.
  - **Multi-DB Zone Bindings & `flattened_pdf_electrical` Block:** Inside `mapping.json` (top-level or per-plan), supply confirmed `zone_db_bindings` (e.g., `{"ZONE_1": "DB-GF-01", "ZONE_2": "DB-GF-02"}` or per-system `{"ZONE_1": {"Normal": "DB-GF-01", "Emergency": "EDB-GF-01"}}`, or top-level `"electrical_pdf_zone_bindings"`), plus `"flattened_pdf_electrical": {"enabled": true, "gallery_confirmed": true, "confirmed_clusters": {...}, "auto_emit_symbol_counts": true, "auto_emit_traced_circuits": true}`. Unconfirmed short tags straddling multi-DB boundaries or shared-trunk wire junctions are strictly quarantined as `AMBIGUOUS_CIRCUIT_ASSIGNMENT` (`0.00 m` guessed). Individual `dispositions` entries on `entity_count` or `electrical_device_drop` may also target a specific cluster directly via `"symbol_cluster_id": "SYM_L01"`.
- **Hard Electrical Safety Locks:**
  - `E_UNGROUNDED_DIMENSION_HALLUCINATION`: Blocks any electrical drop or riser missing explicit finite elevations, citing unverified level deltas/callouts, or setting `termination_tail_m > 0` without `include_termination_tail: true` (tails stay `0.00 m` by default).
  - `E_PDF_SHATTERED_SYMBOL_BLOCKED`: Blocks PDF `electrical_device_drop` on scanned rasters, flattened style clusters with open strokes, or unconfirmed open-stroke layers.
  - `E_UNCATEGORIZED_ELECTRICAL_SYSTEM`: Blocks uncategorized electrical layers under active Normal/Emergency/CBS splits so unknown circuits never silently default to `Normal`.
  - `E_UNPARSED_CONDUCTOR_SPEC`: Blocks referencing quarantined DB circuits or conflicting/missing `conductor_basis`.
  - `E_MULTICORE_MULTIPLIER_VIOLATION`: Blocks any `core_multiplier != 1` on `multicore_cable`.
  - `E_NTS_SLD_BLOCKED` / `E_PDF_NTS_BLOCKED`: Blocks geometric measurement of Not-To-Scale Single Line Diagrams (SLDs) or schematic risers (pass SLDs via `--ref` for schedule metadata only).

```json
"E-LTG-SW": {
  "status": "MAPPED",
  "code": "26 05 01",
  "title": "Lighting Switches - Vertical Drops",
  "discipline": "Electrical",
  "measurement_mode": "electrical_device_drop",
  "block_filter": ["SW_1G"],
  "routing_elevation_m": 3.20,
  "mounting_elevation_m": 1.20,
  "routing_elevation_evidence_ref": "CALLOUT:ROUTING = 3.20m",
  "mounting_elevation_evidence_ref": "CALLOUT:MH = 1.20m",
  "elevation_rule_id": "SW_DROP"
},
"E-LTG-WIRE": {
  "status": "MAPPED",
  "code": "26 05 02",
  "title": "Lighting Circuit L1",
  "discipline": "Electrical",
  "measurement_mode": "electrical_circuit_wire",
  "schedule_ref": "REF_2_ACAD_TABLE_1",
  "circuit_no": "L1",
  "conductor_basis": "single_core_wire",
  "core_count": 3,
  "linked_drop_layers": ["E-LTG-SW"]
},
"E-RISER": {
  "status": "MAPPED",
  "code": "26 05 10",
  "title": "SMDB Feeder Riser",
  "discipline": "Electrical",
  "measurement_mode": "electrical_section_riser",
  "block_filter": ["RISER_SMDB"],
  "from_level_m": 0.0,
  "to_level_m": 7.0,
  "termination_height_m": 1.80,
  "section_evidence_ref": "LEVEL_DELTA:0.0->7.0",
  "termination_evidence_ref": "USER_EXPLICIT_PROMPT",
  "elevation_rule_id": "SMDB_RISER"
},
"E-FDR-CABLE": {
  "status": "MAPPED",
  "code": "26 05 11",
  "title": "SMDB Feeder F1",
  "discipline": "Electrical",
  "measurement_mode": "electrical_circuit_wire",
  "schedule_ref": "REF_2_ACAD_TABLE_1",
  "circuit_no": "F1",
  "conductor_basis": "multicore_cable",
  "core_multiplier": 1,
  "linked_riser_layers": ["E-RISER"]
}
```

Quick PDF Layer -> Mode Guide:
- Double-line vector walls (`A-WALL`, `STYLE_BLACK_LW0.25mm_SOLID`) -> `paired_centerline_length` (with `"double_line_wall": true`, and `"paired_only": true` if `parallel_pair_ratio < 0.65`) or `vertical_wall_area` (with verified `height_m`).
- Single-line centerlines / MEP ducts / `PDF_RASTER_WALLS` -> `raw_length`.
- Closed structural/room outlines (`S OUTLINE`, `PDF_RASTER_ROOMS`, `PDF_RASTER_FOOTPRINT`) -> `closed_polygon_area` (or `volume_extruded` with verified `height_m`).
- Solid fills / hatches (`STYLE_*_FILLED`, `HATCH`) -> `hatch_area` (for slabs/finishes) or `entity_count` (for discrete column/fixture symbols).
- Outlined text (`PDF_OUTLINED_TEXT`), dims, grids, titleblocks -> `EXCLUDED`.
- **BIM (`IFC`):**
  - `ifc_net_volume` (`m3`), `ifc_net_area` (`m2`), `ifc_length` (`m`), `ifc_count` (`No.`).

## 3. AI-Authored `sheet_spec.json` (`DynamicSheetSpec`)

Available field keys in `AVAILABLE_FIELD_META`:
`row_id`, `code`, `discipline`, `location_storey`, `grid_ref`, `room_ref`, `group_title`, `layer_or_class`, `entity_handle_or_id`, `entity_type`, `electrical_system`, `electrical_category`, `count`, `length_m`, `width_or_thk_m`, `height_m`, `gross_qty`, `deduction_qty`, `net_qty`, `unit`, `quantity_provenance`, `dimension_source`, `decision_source`, `notes`, `proof_link`.

```json
{
  "sheet_title": "QTO_Architectural",
  "rtl": true,
  "banner_title": "حصر الكميات - الدور الأرضي",
  "collapse_detail_rows": false,
  "columns": [
    {"field": "code", "label": "الكود"},
    {"field": "discipline", "label": "التخصص"},
    {"field": "group_title", "label": "بيان البند"},
    {"field": "count", "label": "العدد"},
    {"field": "length_m", "label": "الطول (م)"},
    {"field": "height_m", "label": "الارتفاع (م)"},
    {"field": "net_qty", "label": "الكمية الصافية"},
    {"field": "unit", "label": "الوحدة"},
    {"field": "proof_link", "label": "الإثبات"}
  ]
}
```

- Keep `banner_title` short and natural (never put metadata strings, vertical pipe separators, or em-dashes in headers or item titles). All measurement standard, unit, and drafting notes are rendered cleanly in the bottom `Notes` / `ملاحظات` section automatically.
