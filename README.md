# OpenQTO

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-black.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-black.svg)](pyproject.toml)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-black.svg)](scripts/)
[![MCP Ready](https://img.shields.io/badge/MCP-openqto--mcp-black.svg)](openqto/mcp_server.py)

**OpenQTO** is an open-source, 100% deterministic **2D CAD (`DWG`/`DXF`) and 3D OpenBIM (`IFC2x3` / `IFC4` / `IFC4.3`) Quantity Take-Off (QTO) Engine** paired with a strict **Engineer-in-the-Loop (`EITL`) AI Agent Skill** and **MCP Server**.

Built for Technical Office Quantity Surveyors and Cost Engineers who need exact, auditable geometric take-offs from complex drawings and BIM models — completely free of proprietary desktop QTO licensing lock-in, commercial BOQ clutter, or LLM math hallucinations.

## Core Engineering Capabilities

- **100% Deterministic CAD & BIM Math (Zero LLM Calculation)**
  - **2D CAD (`DWG` / `DXF`)**: Native `ODAFileConverter` and portable `LibreDWG` (`dwg2dxf`) integration with streaming `AC1032` DXF sanitization, `1 mm` sagitta arc/circle/ellipse/NURBS spline discretization, Mean-Girth double-line wall pairing (eliminating `2x` corner/perimeter inflation), `XCLIP` polygon clipping, anonymous `*U` dynamic block resolution, non-uniform `(sx, sy)` matrix decomposition, `IoU >= 0.90` hatch/boundary deduplication, and legacy Arabic (`cp1256` / `SHX` / visual-RTL) text recovery.
  - **3D OpenBIM (`IFC2x3`, `IFC4`, `IFC4.3` & Federated Models)**: Exact 3D BRep mesh triangulation via `ifcopenshell.geom` computing net volume and area after subtracting `IfcOpeningElement` voids, plus automatic audit cross-checks against static `Qto_*BaseQuantities`.
- **Full Drawing Intelligence**
  - Reconstructs CAD Door/Window/Finish schedules directly from raw `LINE` + `TEXT`/`MTEXT` grids, extracts spot elevations (`+0.20`, `FFL +3.60`) and inferred storey heights, maps structural grid intersections (`A-B / 1-2`), assigns elements to enclosing room polygons, and flags `DIMLFAC` dimension scale traps.
- **Visual Layer Disambiguation & Per-Quantity Proof Snapshots**
  - Renders high-contrast red-highlight overview and zoomed cluster PNGs over a dimmed drawing canvas with nearby text/block proximity context for cryptic layers (`0`, `Layer1`, `Misc`), plus handle-annotated visual proof PNGs linked directly from every QTO group and item.
- **Hard Engine Lock Gate (`STRICT_EITL` & `DELEGATED_BEST_PRACTICES`)**
  - Cryptographically binds `mapping.json` to the source file and inspection SHA-256 hashes, enforces 100% layer/class accounting (`MAPPED`, `EXCLUDED`, or `DEFERRED`), applies international Methods of Measurement (`POMI`, `NRM2`, `CESMM4`, `CSI`, `LOCAL_EXACT`), and blocks ungrounded 3rd-axis height/thickness assumptions (`E_UNGROUNDED_DIMENSION_HALLUCINATION`).
- **Pure Basic Black-and-White Single-Sheet Excel Output**
  - Generates a clean, Technical-Office-ready single-sheet `.xlsx` ledger with **zero decorative color bloat**: pure `#000000` black text everywhere (including black underlined proof hyperlinks), transparent/no-fill title, metadata, subtotal, and detail rows, `#E5E5E5` light-grey fill strictly on table header rows, native Excel `Outline Grouping [+/-]`, live `=ROUND(...)` and `=SUBTOTAL(9,...)` formulas, repeated print headers, and **true dynamic tight row heights** with zero text truncation.

## Quickstart (Zero-Admin Fresh OS Support)

`OpenQTO` runs across **Windows**, **macOS**, and **Linux** — even on locked corporate machines without pre-installed Python or Administrator privileges.

### Linux & macOS

```bash
git clone https://github.com/kareem-sf/openqto.git
cd openqto
./scripts/openqto --help
```

### Windows (PowerShell / CMD — Zero Admin / Zero UAC)

```powershell
git clone https://github.com/kareem-sf/openqto.git
cd openqto
.\scripts\openqto.cmd --help
```

On first run, the launcher automatically provisions standalone `uv`, isolated Python 3.11, pre-built CAD/BIM wheels, and portable `LibreDWG` (`dwg2dxf`) inside user space (`~/.local/share/openqto` or `%LOCALAPPDATA%\openqto`).

### Standard `pip` / `uv` Installation

```bash
uv pip install -e ".[dev]"
openqto --help
```

## 4-Command Deterministic Workflow

```bash
# 1. Inspect CAD/BIM file(s) -> canonical JSON + drawing intelligence + pre-flight defects
openqto inspect project.dwg -o work/inspection.json

# 2. Render isolated red-highlight visual disambiguation PNGs for cryptic CAD layers
openqto disambiguate project.dwg -l "Layer1" -d work/disambiguation

# 3. Verify mapping.json against the Hard Engine Lock Gate
openqto validate --inspection work/inspection.json --mapping work/mapping.json --files project.dwg

# 4. Execute deterministic QTO math, visual proof renders & Basic-Style single-sheet Excel
openqto calculate project.dwg \
  --inspection work/inspection.json \
  --mapping work/mapping.json \
  --sheet-spec work/sheet_spec.json \
  --out-dir work/output \
  --excel-out work/output/Project_QTO.xlsx
```

## AI Agent & MCP Integration

`OpenQTO` ships ready for **Claude Code**, **Gemini CLI**, **Antigravity**, **Codex**, and any MCP-compatible coding agent:

- **MCP Server (`stdio`)**:
  ```json
  {
    "mcpServers": {
      "openqto": {
        "command": "openqto-mcp",
        "args": []
      }
    }
  }
  ```
- **Agent Skill**: Install or reference [`skills/openqto/SKILL.md`](skills/openqto/SKILL.md) (also exposed via `.claude-plugin/plugin.json`, `gemini-extension.json`, `AGENTS.md`, `CLAUDE.md`, and `GEMINI.md`).

## Verified Benchmark & Evaluation Scorecard

Evaluated across **21 workloads** (**19 real-world public CAD/BIM files** totaling **73.07 MB** across `DWG`, `DXF`, `IFC2x3`, `IFC4`, and `IFC4.3`, plus **1 Federated 3-Model BIM Session** and **1 Calibrated MENA Arabic Ground-Truth DXF** — full URLs in [`benchmarks/DATASET.md`](benchmarks/DATASET.md)):

| Evaluation Suite | Scope | Result |
| :--- | :--- | :--- |
| **Stress Corpus Throughput** | 21 CAD/BIM workloads (up to 21.3 MB / 57,214 entities per DWG) | **21 / 21 Passed** (`0` crashes) |
| **Calibrated Mathematical Ground Truth** | Double-line walls, POMI deductions, `1 mm` sagitta arcs, non-uniform blocks, micro-gaps | **9 / 9 Exact** (`0.0000` error) |
| **Defect Detection Precision / Recall** | Unitless headers, `DIMLFAC` scale traps, overlaps, open polylines | **Precision 1.00 / Recall 1.00 (F1 = 1.00)** |
| **Independent Real-World CAD/BIM Audits** | 6 multi-discipline DWG/DXF/IFC2x3/IFC4/IFC4.3 cross-verifications | **6 / 6 Passed** (`< 0.0008 m³` variance) |
| **Zero-Assumption EITL Behavioral Gate** | 12 adversarial assumption, tamper, scale, and hallucination traps | **12 / 12 Blocked** (`100%` compliance) |

To reproduce the test and benchmark suites locally:

```bash
pytest
python benchmarks/run_eitl_behavioral_evals.py
python benchmarks/fetch_real_world_corpus.py
python benchmarks/run_benchmarks.py v2_local
```

## License

Licensed under the [Apache License, Version 2.0](LICENSE). See [TRADEMARKS.md](TRADEMARKS.md) for trademark guidelines.
