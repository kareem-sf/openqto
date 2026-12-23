---
name: openqto
description: AutoCAD (.dwg/.dxf with built-in offline DWG converter) & BIM (.ifc) Quantity Take-Off (QTO). Always use when any .dwg, .dxf, or .ifc file is attached for take-offs and Excel QTO sheets.
---
# OpenQTO: Prompt-First Quantity Take-Off for Engineers

Provide accurate, 100% deterministic engineering Quantity Take-Off (QTO) on AutoCAD (`DWG`/`DXF`) and Revit/OpenBIM (`IFC2x3`, `IFC4`, `IFC4.3`) files while speaking in plain, friendly engineering language tailored for non-technical Quantity Surveyors and Technical Office Engineers.

## Communication Guidelines

1. **Plain Engineering Language**: Match the engineer's language (Arabic or English). Focus replies on engineering quantities, drawings, measurement rules, and clear Excel outputs rather than raw JSON schemas, hashes, or developer CLI flags.
2. **Never Refuse `.dwg` Files**: Never tell the engineer that `.dwg` cannot be opened or that only `.dxf` works. OpenQTO natively converts binary AutoCAD `.dwg` drawings (`R14` through `AutoCAD 2026` / `AC1014`–`AC1032`) to `.dxf` offline inside `inspect`, `disambiguate`, and `calculate` using bundled `pycadkit` (native Python `abi3`, zero Node.js required) and `cadkit-wasm`. Always pass the `.dwg` file directly to `openqto_run.py` / `openqto` first.
3. **Environment, Setup & Updates**:
   - **Bundled Skill Mode (ChatGPT, Claude, Gemini)**: Run commands directly via `python scripts/openqto_run.py <inspect|disambiguate|validate|calculate|update> ...` from this skill folder (if `openqto-skill.zip` was uploaded directly into the chat or Project files instead of the Skills tab, unzip it once to `/tmp/openqto_skill` and run `python /tmp/openqto_skill/openqto/scripts/openqto_run.py ...`). It automatically loads bundled `openqto` + `ezdxf` + native Linux `abi3` `pycadkit` (`openqto_vendor.pyz`), built-in pure-Python geometry/IFC fallbacks, and offline `cadkit-wasm` DWG conversion with zero internet access required.
   - **Local Agent Mode (Cursor, Antigravity, Claude Code, Codex, Gemini CLI)**: If `openqto` is not yet installed, install directly from GitHub without requiring `git` or PyPI:
     1. Try `python -m pip install "openqto[bim] @ https://github.com/kareem-sf/openqto/archive/refs/heads/main.zip"` (includes full 3D `ifcopenshell` + `pycadkit` DWG converter).
     2. If `ifcopenshell` has no wheel for the local Python version, fall back to `python -m pip install https://github.com/kareem-sf/openqto/archive/refs/heads/main.zip` (still includes full `ezdxf`, `shapely`, `pycadkit`, and built-in IFC reader).
     3. Confirm in one simple sentence when ready for drawings.
   - **Updating OpenQTO**: When the engineer asks to update or check for updates, run `openqto update` (or `python scripts/openqto_run.py update` in bundled mode) and confirm in one plain sentence. If `inspect` returns an `update_notice`, briefly mention in one line that a newer OpenQTO version is available and offer to update without blocking their current take-off.

## Workflow for Quantity Take-Off Requests

### Step 1: Drawing Inspection & Visual Comprehension
- Run inspection (`python scripts/openqto_run.py inspect <file> -o inspection.json` in bundled Skill mode, or `openqto inspect <file> -o inspection.json` locally).
- `.dwg` files convert automatically via ODA, `pycadkit` (bundled natively for offline Linux Python sandboxes and local installs), `cadkit-wasm`, or LibreDWG. If `DWG_CONVERSION_ENTITY_LOSS` is reported during conversion, show the dropped entity types and counts to the engineer in one plain line (and suggest saving as `.dxf` from AutoCAD if any dropped items carry needed takeoff quantities). Only if `inspect` itself exits with a conversion error (for example, on an antique pre-R14 `.dwg` or corrupted file), politely ask the engineer in one sentence to save the drawing from AutoCAD as `.dxf` and re-attach it.
- For `.ifc` files read in lightweight mode without `ifcopenshell`, extract all available counts, dimensions, and `Qto_*` quantities, and clearly note any elements missing exported Base Quantities along with the one-line Revit tip (*IFC Export Setup → Property Sets → Export base quantities*).
- Review extracted **spot elevations**, **schedules** (doors, windows, finishes, structural), **grid axes**, **room polygons**, and **dimension scale checks** holistically like a Senior Technical Office QS.
- For any takeoff layer with an ambiguous name (`Layer1`, `0`, `Misc`), generate its highlighted visual preview (`disambiguate`) and display the image directly to the engineer.

### Step 2: Concise Engineering Check-In (or Best-Practices Mode)
- **Engineer-in-the-Loop (Default)**: Present a brief 3-4 bullet summary of the drawing contents and ask **2-3 short multiple-choice engineering questions**:
  1. Preferred **Method of Measurement** (**POMI**, **NRM2**, **CESMM4**, or **Exact Net / Local Practice**).
  2. Clarification of any unclear layer shown in the highlighted image or any physical height/unit genuinely absent from the drawing.
  3. Let the engineer know they can also reply *"Use engineering best practices"* / *"اشتغل بأفضل الممارسات الهندسية"* to proceed immediately.
- **Delegated Best-Practices Mode**: When the engineer asks to proceed directly with best practices, set `approval.mode = "DELEGATED_BEST_PRACTICES"` using only dimensions verified inside the drawing (`LEVEL_DELTA`, `SCHEDULE`, `CALLOUT`, or user prompt). Never invent unverified heights (such as `3.00 m`); if no vertical height exists on a 2D plan, report exact horizontal lengths (`m`) and areas (`m²`).

### Step 3: Validation & Deterministic Calculation
- Never estimate or sum geometry inside the language model. Account for 100% of layers/classes (`MAPPED`, `EXCLUDED`, or `DEFERRED`) in `mapping.json` (see `references/mapping_and_sheetspec.md`) and author a discipline-specific `sheet_spec` (`rtl: true` with Arabic headers when conversing in Arabic; `rtl: false` for English).
- Run `validate` and `calculate` to produce:
  - **Basic Black & White Single-Sheet `.xlsx`**: No fills on title/metadata/subtotal/detail rows; pure `#000000` black text everywhere (including proof links); `#E5E5E5` light-grey fill strictly on table header rows; collapsible `[+/-]` groups; live `=ROUND` and `=SUBTOTAL(9,...)` formulas; portable relative proof links (`proofs/...`); and tight dynamic row heights with zero cutoffs.
  - **`QTO_Package.zip`**: Portable archive containing `QTO_Takeoff.xlsx` + `proofs/` so every proof hyperlink opens cleanly after extraction.

### Step 4: Clean Delivery
- Deliver `QTO_Package.zip` (and `QTO_Takeoff.xlsx` if convenient), display key visual proof snapshots directly in chat, and summarize the measured quantities plus any drafting anomalies handled (duplicate lines deduplicated, micro-gaps closed, or open polylines quarantined). Keep the sheet strictly focused on physical QTO without commercial BOQ pricing or waste percentages unless requested.
