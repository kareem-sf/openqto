# Changelog

All notable changes to **OpenQTO** are documented in this file.

## [0.0.2] - 2026-12-22

### Added
- **Self-Contained Offline Agent Skill (`openqto-skill.zip`)**: Built via `scripts/build_skill_zip.py` (<10 files, ~4 MB) bundling `openqto`, pure-Python `ezdxf`/`fontTools`/`pyparsing`, and `cadkit-wasm` so non-technical engineers can upload once and run full QTO inside **ChatGPT, Claude, and Gemini** with zero servers and zero internet access in the code sandbox.
- **Automatic Cross-Platform `.dwg` → `.dxf` Conversion**: Added `pycadkit` (MIT/Apache-2.0 Python wheel) and offline `cadkit-wasm` (Node.js WebAssembly) into the converter chain (`ODAFileConverter` → `pycadkit` → `cadkit-wasm` → `LibreDWG`), removing broken references to deleted bootstrap scripts.
- **Built-In Pure-Python Offline Fallbacks**:
  - `openqto/_geom_compat.py`: Automatic fallback when `shapely` is unavailable in restricted AI sandboxes (full Shapely/GEOS used automatically whenever installed).
  - `openqto/adapters/_ifc_step_fallback.py`: Pure-Python ISO 10303-21 STEP IFC parser extracting storeys, elements, types, counts, dimensions, and `Qto_*` quantities when `ifcopenshell` is unavailable, with clear Revit `Export base quantities` guidance for elements missing 3D quantities.
- **Portable `QTO_Package.zip` Deliverable**: `openqto calculate` now bundles `QTO_Takeoff.xlsx` and `proofs/` into a portable ZIP archive with working relative hyperlinks across Windows, macOS, and Linux.

### Changed
- **Licensing (Source-Available Dual License)**: Relicensed `v0.0.2+` under **PolyForm Noncommercial License 1.0.0** (free strictly for personal/student noncommercial use) with a **Commercial License** required for any work, freelance, company, consulting office, contracting, or multi-user use (`kareem@kareemsafwat.com` / LinkedIn).
- **Skill-First Architecture (Zero MCP Complexity)**: Replaced MCP setup with direct Agent Skill execution (`openqto-skill.zip` for ChatGPT/Claude/Gemini and direct GitHub `main.zip` install requiring neither `git` nor PyPI for Cursor/Antigravity/Claude Code/Codex/Gemini CLI).
- Moved `ifcopenshell` to optional `[bim]` extra (`openqto[bim]`) so core installation never breaks on newer Python versions or constrained machines.
- Shortened `skills/openqto/SKILL.md` description to ≤200 characters for strict Claude/ChatGPT/Gemini Skill uploader compatibility.
- Fixed Excel visual proof `=HYPERLINK(...)` formulas in `openqto/excel_renderer.py` to always emit portable forward-slash relative paths (`proofs/...`) instead of machine-specific absolute paths.
- Rewrote `README.md`, `README.ar.md`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `llms.txt`, `NOTICE`, and `skills/openqto/references/mapping_and_sheetspec.md` for `v0.0.2`.
- Updated GitHub Actions CI & Release workflows to test both full and offline pure-Python modes and automatically publish `openqto-skill.zip` on every release tag.

### Removed
- Removed local stdio MCP server (`openqto/mcp_server.py`), `openqto/auto_setup.py`, `openqto-mcp` console script, and `[mcp]` optional dependency.

## [0.0.1] - 2026-12-17

### Added
- Initial `v0.0.1` open-source release of **OpenQTO**: prompt-first Quantity Take-Off (`QTO`) for AutoCAD (`DWG`/`DXF`) and Revit/OpenBIM (`IFC2x3`, `IFC4`, `IFC4.3`) built for non-technical Quantity Surveyors and Technical Office Engineers.
- Deterministic geometry engine (`openqto`), visual layer highlight images, per-quantity drawing proof snapshots, and clean **Basic Black & White Single-Sheet Excel** output with live formulas and dynamic row heights.
- Bilingual documentation in English ([`README.md`](README.md)) and Arabic ([`README.ar.md`](README.ar.md)).
