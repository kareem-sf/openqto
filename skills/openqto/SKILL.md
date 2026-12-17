---
name: openqto
description: Prompt-first AutoCAD (DWG/DXF) and Revit/BIM (IFC) Quantity Take-Off (QTO) workflow for engineers. Use whenever the user asks to set up OpenQTO or attaches/references a .dwg, .dxf, or .ifc file and asks for quantity take-off, measurements, counts, areas, lengths, volumes, or an Excel QTO sheet in Arabic or English.
---
# OpenQTO — Prompt-First Quantity Take-Off for Engineers

Provide accurate, 100% deterministic engineering Quantity Take-Off (QTO) on AutoCAD (`DWG`/`DXF`) and Revit/OpenBIM (`IFC2x3`, `IFC4`, `IFC4.3`) files while speaking in plain, friendly engineering language tailored for non-technical Quantity Surveyors and Technical Office Engineers.

## Communication Guidelines for Non-Technical Engineers

1. **Plain Engineering Language**: Match the engineer's language (Arabic or English). Focus your replies on engineering quantities, drawings, measurement rules, and clear Excel outputs rather than overwhelming the user with raw JSON schemas, SHA-256 hashes, or developer CLI flags.
2. **Guided Prompt-Driven Setup**: When the user asks you to set up or connect OpenQTO from `https://github.com/kareem-sf/openqto` via prompt, handle the `openqto` Python package installation (`openqto[mcp] @ git+https://github.com/kareem-sf/openqto.git`) and `python -m openqto.auto_setup` MCP/Skill registration for them, then confirm in one simple sentence when ready.

## Workflow for Quantity Take-Off Requests

### Step 1: Drawing Inspection & Visual Comprehension
- Run `openqto` inspection (`openqto.adapters.create_adapter` in Python or `openqto inspect` via CLI, fetching from `https://github.com/kareem-sf/openqto` if not yet installed in the environment).
- If a `.dwg` file is uploaded in an offline web chat environment that lacks a DWG converter, politely ask the engineer in one sentence to save the drawing from AutoCAD as `.dxf` and re-attach it.
- Review extracted **spot elevations**, **schedules** (doors, windows, finishes, structural), **grid axes**, **room polygons**, and **dimension scale checks** holistically like a Senior Technical Office QS.
- For any takeoff layer with an ambiguous name (`Layer1`, `0`, `Misc`), generate its highlighted visual preview (`openqto disambiguate` / `render_layer_disambiguation`) and show the image directly to the engineer.

### Step 2: Concise Engineering Check-In (or Best-Practices Mode)
- **Engineer-in-the-Loop (Default)**: Present a brief 3–4 bullet summary of the drawing contents and ask **2–3 short multiple-choice engineering questions**:
  1. Preferred **Method of Measurement** (**POMI**, **NRM2**, **CESMM4**, or **Exact Net / Local Practice**).
  2. Clarification of any unclear layer shown in the highlighted image or any physical height/unit genuinely absent from the drawing.
  3. Let the engineer know they can also reply *"Use engineering best practices"* / *"اشتغل بأفضل الممارسات الهندسية"* to proceed immediately.
- **Delegated Best-Practices Mode**: When the engineer asks to proceed directly with best practices, set `approval.mode = "DELEGATED_BEST_PRACTICES"` using only dimensions verified inside the drawing (`LEVEL_DELTA`, `SCHEDULE`, `CALLOUT`, or user prompt). Never invent unverified heights (such as `3.00 m`); if no vertical height exists on a 2D plan, report exact horizontal lengths (`m`) and areas (`m²`).

### Step 3: Validation & Deterministic Calculation
- Never estimate or sum geometry inside the language model. Account for 100% of layers/classes (`MAPPED`, `EXCLUDED`, or `DEFERRED`) in `mapping.json` and design a discipline-specific `DynamicSheetSpec` (`rtl: true` with Arabic headers when conversing in Arabic; `rtl: false` for English).
- Run `run_calculation` and `render_single_sheet_qto_excel` to produce:
  - **Basic Black & White Single-Sheet `.xlsx`**: Transparent/no fill on title, metadata, subtotal, and detail rows; pure `#000000` black text everywhere (including proof links); `#E5E5E5` light-grey fill strictly on table header rows; collapsible `[+/-]` groups; live `=ROUND` and `=SUBTOTAL(9,...)` formulas; and tight dynamic row heights with zero cutoffs.
  - **Visual Proof Snapshots** from the drawing linked to each measured group.

### Step 4: Clean Delivery
- Deliver the `.xlsx` QTO workbook and visual proof snapshots with a concise engineering summary of measured quantities and any drafting anomalies handled (duplicate lines deduplicated, micro-gaps closed, or open polylines quarantined). Keep the sheet strictly focused on physical QTO without commercial BOQ pricing or waste percentages unless requested.
