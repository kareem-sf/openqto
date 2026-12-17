---
name: openqto
description: Deterministic 2D CAD (DWG/DXF) and 3D OpenBIM (IFC2x3/IFC4/IFC4.3) Engineering Quantity Take-Off (QTO) workflow powered by OpenQTO with Engineer-in-the-Loop (EITL) and AI Best-Practices modes. Use whenever the user asks to perform quantity take-off (QTO), measure lengths, areas, volumes, or counts from AutoCAD (.dwg/.dxf) or Revit/BIM (.ifc) files, inspect CAD layers or BIM models for defects, disambiguate unknown layers visually, or generate an audited single-sheet Basic-Style QTO Excel workbook with live formulas and visual proof snapshots.
---
# OpenQTO — Engineer-in-the-Loop Quantity Take-Off

Perform 100% deterministic engineering Quantity Take-Off (QTO) on AutoCAD (`DWG`/`DXF`) and OpenBIM (`IFC2x3`, `IFC4`, `IFC4.3`) files with full drawing intelligence, per-quantity visual proof images, and a clean single-sheet Basic-Style Excel ledger. Never perform geometry math in the LLM and never inject commercial BOQ pricing or waste percentages into QTO.

## Architecture & Responsibility Split

- **OpenQTO Python Engine (`openqto` CLI / `openqto-mcp`)**: Executes 100% of geometric math (`ezdxf`, `shapely`, `ifcopenshell`), extracts holistic drawing intelligence (spot levels, CAD schedules, structural grids, room containment, `DIMLFAC` scale checks, Arabic `cp1256`/SHX/visual-RTL recovery), renders high-contrast disambiguation & proof PNGs, enforces the Hard Engine Lock Gate (`E_EITL_GATE_LOCKED`), and generates a **Pure Basic Black-and-White Single-Sheet Excel** (`#000000` black text, no fill on title/data/subtotal cells, `#E5E5E5` light-grey fill strictly on headers, dynamic compact row heights, zero cutoffs).
- **AI QS Engineer (You, guided by this Skill)**: Self-bootstraps missing dependencies on fresh OS environments (`Windows`, `macOS`, `Linux`) without Admin rights, reads the drawing holistically as a Senior Technical Office QS, consults the engineer on Method of Measurement (`MOM`), optional WBS Coding System, and Visual Proof mode (or executes grounded Best-Practices when delegated), and authors a tailored `DynamicSheetSpec` per project/discipline.

## Mandatory 5-Stage Workflow

### Step 0: Fresh-OS Self-Bootstrap Check

Verify `openqto --help` (or `scripts/openqto --help` on Linux/macOS, `scripts\openqto.cmd --help` on Windows). On a fresh OS without Python or a DWG converter, the launcher automatically executes `bootstrap.sh` / `bootstrap.ps1` in user space (zero Admin/UAC) to provision standalone `uv`, CPython 3.11, CAD/BIM wheels, and portable `LibreDWG`.

### Stage 1: Deterministic Inspect & Holistic Drawing Comprehension

Always run `inspect` first — even if the user supplied units or heights in their prompt:

```bash
openqto inspect "<input_file.dwg|.dxf|.ifc>" -o "<work_dir>/inspection.json"
```

Inspect `inspection.json` holistically:
- **Units & Scale Verification**: Cross-check `header_units.insunits_name` against `heuristic_evidence_unit` and `intelligence.dimension_checks` (`DIMENSION_SCALE_MISMATCH` / `DIMLFAC` traps). Never trust `$INSUNITS` blindly.
- **Views & Sheet Classification**: Check `views` for multi-view Model Space frames (`MULTI_VIEW_MODELSPACE`) or `ELEVATION` / `SECTION` sheets where floor-height extrusion is invalid.
- **Full Drawing Intelligence**: Harvest `intelligence.spot_levels`, `inferred_level_deltas`, `schedules` (reconstructed Door/Window, Finish, and Structural CAD tables), `grid_system`, `rooms`, and `inline_callouts` before asking the engineer for dimensions already written on the sheet.
- **Visual Layer Disambiguation**: For cryptic layers (`0`, `Layer1`, `Misc`) or `suggested_role == "AMBIGUOUS"`, render high-contrast red-highlight overview and zoomed proximity PNGs:

```bash
openqto disambiguate "<input_file.dwg|.dxf>" -l "<layer_name>" -d "<work_dir>/disambiguation"
```

### Stage 2: EITL Consultation (or Grounded Best-Practices Delegation)

Present a concise pre-flight engineering summary and consult the engineer on:
1. **Governance Mode**: `STRICT_EITL` (default: engineer approves mappings & tolerances) vs `DELEGATED_BEST_PRACTICES` (AI applies grounded best practices automatically when explicitly delegated).
2. **Method of Measurement (`MOM`)**: Recommend the best fit (`POMI`, `NRM2`, `CESMM4`, `CSI`, or `LOCAL_EXACT`) and state its opening-deduction threshold impact.
3. **Optional Coding System (`WBS`)**: Recommend `CSI_MASTERFORMAT`, `UNIFORMAT_II`, `CESMM4`, or `NATIVE_DRAWING`.
4. **Visual Proof Strategy**: Offer `links_only` / `embedded_summary` / `per_zone_crops` with file-size & audit-granularity trade-offs (all Excel sheets link directly to high-res proof PNGs while keeping Excel row heights compact and dynamic).
5. **Genuinely Missing Dimensions & Ambiguous Layers**: Ask only about facts absent from or conflicting inside the drawing.

**Strict Anti-Hallucination Rule**: Even in `DELEGATED_BEST_PRACTICES`, every `height_m` or `thickness_m` MUST cite a verified `dimension_evidence_ref` (`LEVEL_DELTA:...`, `SCHEDULE:...`, `CALLOUT:...`, or `USER_EXPLICIT_PROMPT`). Never invent `3.00 m` when no elevation/height evidence exists.

### Stage 3: APPROVE Gate & Dynamic Single-Sheet QTO Design

1. In `STRICT_EITL`, wait for explicit engineer approval (`APPROVE`) before calculation.
2. Author `mapping.json` accounting for **100% of layers/classes** (`MAPPED`, `EXCLUDED`, or `DEFERRED`).
3. Author a project-specific `sheet_spec.json` (`DynamicSheetSpec`) choosing only the columns relevant to the drawing's discipline (`rtl: true` with Arabic headers for Arabic submittals, `rtl: false` for English). Keep Excel styling strictly **Pure Basic Black & White** (no colored fills except `#E5E5E5` light-grey table headers, `#000000` black text everywhere, dynamic tight row heights).
4. Validate against the Hard Engine Lock Gate:

```bash
openqto validate --inspection "<work_dir>/inspection.json" --mapping "<work_dir>/mapping.json" --files "<input_file>"
```

### Stage 4: Deterministic Calculation & Visual QA

Once `openqto validate` returns `"status": "VALID"`, execute:

```bash
openqto calculate "<input_file>" \
  --inspection "<work_dir>/inspection.json" \
  --mapping "<work_dir>/mapping.json" \
  --sheet-spec "<work_dir>/sheet_spec.json" \
  --out-dir "<work_dir>/qto_output" \
  --excel-out "<work_dir>/qto_output/Project_QTO.xlsx"
```

Confirm `"status": "OK"`, `formula_fallbacks == 0`, inspect generated visual proof PNGs, and report results transparently alongside any quarantined geometry defects or deferred layers.

## Key Engineering Gotchas

- **Double-Line 2D Walls**: Check `parallel_pair_ratio`. Never use `raw_length` on double-line walls (200% inflation); use `paired_centerline_length` or `vertical_wall_area` (`double_line_wall: true`).
- **Hatch + Boundary Overlap**: `closed_polygon_area` deduplicates overlapping hatches (`IoU >= 0.90`) automatically; do not map separate duplicate finish layers for the same room polygon.
- **Elevation/Section Guard**: `vertical_wall_area` and `volume_extruded` are hard-blocked on `ELEVATION` and `SECTION` views; measure facade polygons directly with `closed_polygon_area`.
- **IFC 3D BRep Truth**: Rely on `ifc_net_volume`, `ifc_net_area`, `ifc_length`, and `ifc_count` (`ifcopenshell.geom` 3D BRep net of `IfcOpeningElement` voids) rather than trusting stale `Qto_*BaseQuantities`.
