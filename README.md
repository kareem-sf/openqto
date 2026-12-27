<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/svg/logo_horizontal_color_dark.svg">
    <img alt="OpenQTO" src="assets/brand/svg/logo_horizontal_color.svg" width="280">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/kareem-sf/openqto/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/kareem-sf/openqto/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="https://github.com/kareem-sf/openqto/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/kareem-sf/openqto?label=release&color=2563EB"></a>
  <a href="LICENSE"><img alt="License" src="https://img.shields.io/badge/license-PolyForm%20Noncommercial%20%2B%20Commercial-111418"></a>
</p>

<p align="center">
  <strong>English</strong> · <a href="README.ar.md">العربية</a> · <a href="https://kareemsafwat.com/openqto"><strong>kareemsafwat.com/openqto</strong></a> · <a href="https://github.com/kareem-sf/openqto/releases/latest/download/openqto-skill.zip"><strong>Download openqto-skill.zip (v0.0.5)</strong></a>
</p>

> **AI chat models guess drawing quantities. OpenQTO measures real `DWG`, `DXF`, `PDF`, and `IFC` geometry deterministically inside ChatGPT, Claude, or Gemini, 100% offline.**

<!-- DEMO_SLOT: Replace src with assets/demo/openqto_v005_demo.gif once the 20s raw screen-capture GIF is ready -->
<p align="center">
  <a href="https://kareemsafwat.com/openqto">
    <img src="assets/demo/openqto_v005_preview.png" alt="OpenQTO v0.0.5 verified PDF visual proof overlay and live-formula multi-tab Excel quantity take-off output" width="100%">
  </a>
</p>

### Start in 10 Seconds

- **ChatGPT, Claude, or Gemini:** Download [**`openqto-skill.zip`**](https://github.com/kareem-sf/openqto/releases/latest/download/openqto-skill.zip) (`16 MB`, offline CAD + PDF + BIM bundle), upload once in **Skills** (or attach directly in chat), drop any `.dwg`, `.dxf`, `.pdf`, or `.ifc`, and write `Take off this drawing`.
- **Cursor, Claude Code, Codex, Antigravity, or Gemini CLI:** Paste once (no `git` or PyPI needed):
  ```text
  Set up OpenQTO from https://github.com/kareem-sf/openqto using its SKILL.md, then take off my attached drawing.
  ```
- **Live showcase, verified proofs & licensing:** [**kareemsafwat.com/openqto**](https://kareemsafwat.com/openqto)

### What It Does (Zero AI Guessing)

- **Native PDF Take-Off (`v0.0.5`):** Measures vector OCG layers, flattened layerless PDFs, multi-page mixed-scale packets, and skewed/red-stamped scanned blueprints while automatically blocking `94.5%` Fit-to-Page shrinks and `>5%` anisotropic scale drift (`0.0%` silent hallucinations across 48 benchmark PDFs).
- **Offline AutoCAD & 3D BIM (`DWG` / `DXF` / `IFC`):** Converts binary `.dwg` (`R14` to `2026`) and reads 3D `IFC2x3`/`IFC4`/`IFC4.3` locally with zero cloud uploads, zero telemetry, and automatic opening deductions (`POMI` / `NRM2` / `CESMM4`).
- **Audit-Ready Excel + Visual Proofs (`QTO_Package.zip`):** Generates clean multi-tab workbooks with live `=ROUND`, `=SUBTOTAL`, and `=SUMIFS` formulas (`0` LibreOffice formula errors), clickable per-item proof overlays, and SHA-256 tamper-evident provenance.

---

## 1-Minute Setup by AI Platform

### Option 1: ChatGPT, Claude, or Gemini (Web & Desktop Apps)

Consumer chat apps run Python inside an offline sandbox. Upload the self-contained **`openqto-skill.zip`** (`~16 MB`, bundling `openqto`, `ezdxf`, `pypdf`, native Linux `pycadkit` & `pypdfium2`, and `cadkit-wasm`) **once**:

1. **Download [`openqto-skill.zip`](https://github.com/kareem-sf/openqto/releases/latest/download/openqto-skill.zip)** (do not unzip it).
2. **Upload it once** in your AI app:
   - **Claude (Web / Desktop, all plans including Free):** Enable **Settings -> Capabilities -> Code execution** -> **Customize** -> **Skills** -> **+** -> **Upload a skill** -> select `openqto-skill.zip`. *(Verified completing full take-offs and delivering `QTO_Package.zip` on the **Claude Free plan**.)*
   - **ChatGPT (Web / Desktop, Plus / Pro / Team / Enterprise recommended):** Sidebar -> **Plugins** -> **Skills** -> **Add** -> **Upload from your computer** -> select `openqto-skill.zip`. *(Note: **ChatGPT Free** may stop mid-run due to OpenAI's daily Code Interpreter analysis quota.)*
   - **Gemini (Web / Enterprise):** **Skills** -> **+** -> **Upload skill** -> select `openqto-skill.zip`.
   - *(No Skills tab yet? Attach `openqto-skill.zip` directly in chat, or as a **ChatGPT / Claude Project File**, alongside your `.dwg`/`.dxf`/`.pdf`/`.ifc` drawing.)*
3. **Take off with plain prompts:** Attach any `.dwg`, `.dxf`, `.pdf`, or `.ifc` drawing and write:
   ```text
   Take off this drawing
   ```
   *(If your AI tries to refuse `.dwg` out of habit, or you attached `openqto-skill.zip` directly in chat/Project files, paste this:)*
   ```text
   Take off my attached .dwg using OpenQTO (it converts .dwg offline automatically; run the openqto skill, unzip attached openqto-skill.zip, or use https://github.com/kareem-sf/openqto).
   ```

### Option 2: Cursor, Antigravity, Claude Code, Codex, or Gemini CLI

Local coding agents install directly from GitHub with one prompt (no manual download needed):

```text
Set up OpenQTO from https://github.com/kareem-sf/openqto using its SKILL.md instructions so it is ready for my drawings.
```

---

## Platform & Format Matrix

| Platform | Setup & Plan Notes | `.dxf` / `.dwg` | `.pdf` (Vector, Hybrid & Scanned) | `.ifc` (Revit / BIM) |
|---|---|---|---|---|
| **Claude** (Web & Desktop) | Upload `openqto-skill.zip` once *(works end-to-end on **Free**, Pro, Max & Team)* | Full offline engine + automatic `pycadkit` / `cadkit-wasm` DWG conversion | Full vector OCG, style-clustered, multi-page & PDFium offline engine | Full counts, dimensions & `Qto_*` *(enable `Export base quantities` in Revit for 3D volumes)* |
| **ChatGPT** (Web & Desktop) | Upload `openqto-skill.zip` once *(**Plus / Pro / Team** recommended; Free may hit daily analysis limit)* | Full offline engine + automatic `pycadkit` / `cadkit-wasm` DWG conversion | Full vector OCG, style-clustered, multi-page & PDFium offline engine | Full counts, dimensions & `Qto_*` |
| **Gemini** (Web & Apps) | Upload `openqto-skill.zip` once | Full offline engine + native Python `pycadkit` DWG conversion | Full vector OCG, style-clustered, multi-page & PDFium offline engine | Full counts, dimensions & `Qto_*` |
| **Cursor / Antigravity / Claude Code / Codex / Gemini CLI** | One prompt (no `git` or PyPI needed) | Full local engine + `pycadkit` / ODA DWG conversion | Full vector, hybrid, scanned blueprint CV + OCR + calibration lock | Full 3D BRep mesh (`ifcopenshell`) + lightweight fallback |

---

## Everyday Prompts You Can Write

- `Take off this drawing`
- `Take off this drawing using engineering best practices and give me the Excel package directly`
- `Measure walls, doors, windows, and floor finishes using POMI`
- `Take off all concrete volumes and walls by storey from this IFC model using NRM2`
- `Check this drawing for scale mistakes, duplicate lines, or open polylines before taking off`

## Built-In Engineering Safeguards

- **Visual Layer Disambiguation:** Mystery CAD layers (`Layer1`, `0`) and flattened PDF stroke styles render in high-contrast red so you confirm what they represent before any quantity is calculated.
- **Scale-Trap & Quarantine Locks:** Independently verifies scale against printed dimension strings and graphic scale bars, blocking CAD `DIMLFAC` traps, PDF paper-reduction shrinks (`A1 -> A3`, `94.5%` Fit-to-Page `PDF_SCALE_MISMATCH`), `>5%` anisotropic X-vs-Y drift (`PDF_ANISOTROPIC_SCALE_DRIFT`), Not-To-Scale details, and blurry/occluded scans until calibrated with two-point anchors.
- **Drafting & Geometry Integrity:** Handles double-line walls without double-counting, prevents gapped-wall opening double-deduction, bridges periodic dashed overhead beams, collapses 4-line cavity walls, deduplicates overlapping collinear lines, clips real PDF viewports (`W`/`W*`), normalizes reversed Arabic CAD/PDF text, and audits pre/post `.dwg` conversion entity loss (`DWG_CONVERSION_ENTITY_LOSS`).
- **Tufte/Few Adaptive Excel Output (`QTO_Package.zip`):** Single sheet for single-plan drawings or unified multi-tab workbook (`Summary` with editable blue Floor Multipliers + bottom-up per-floor tabs), live `=ROUND`/`=SUBTOTAL`/`=SUMIFS` formulas, pure physical quantities (`m`, `m²`, `m³`, `No.`), clickable relative `proofs/...` hyperlinks, and embedded SHA-256 provenance.

## Staying Up to Date

- **Release Notifications:** Click **Watch → Custom → Releases** at the top of [github.com/kareem-sf/openqto](https://github.com/kareem-sf/openqto).
- **ChatGPT, Claude, or Gemini:** Download the latest [`openqto-skill.zip`](https://github.com/kareem-sf/openqto/releases/latest/download/openqto-skill.zip) and replace the old skill in your **Skills** tab (or Project files).
- **Cursor, Antigravity, Claude Code, Codex, or Gemini CLI:** Local agents check GitHub Releases once a week (zero telemetry, offline-safe) - or simply write `Update OpenQTO to the latest version`.

<details>
<summary>For AI Assistants & Maintainers</summary>

- **Machine-readable index:** [`llms.txt`](llms.txt)
- **Skill instructions & schema:** [`skills/openqto/SKILL.md`](skills/openqto/SKILL.md) and [`skills/openqto/references/mapping_and_sheetspec.md`](skills/openqto/references/mapping_and_sheetspec.md)
- **Direct Python install (no `git`, no PyPI):**
  - Full (CAD + PDF/CV/OCR + 3D BIM): `python -m pip install "openqto[all] @ https://github.com/kareem-sf/openqto/archive/refs/heads/main.zip"`
  - CAD + PDF/CV: `python -m pip install "openqto[pdf] @ https://github.com/kareem-sf/openqto/archive/refs/heads/main.zip"`
  - Core (CAD + pure-Python vector PDF + lightweight IFC): `python -m pip install https://github.com/kareem-sf/openqto/archive/refs/heads/main.zip`
- **Check or install updates directly from GitHub:** `openqto update` (`openqto update --check` to inspect release status only; `OPENQTO_NO_UPDATE_CHECK=1` disables passive weekly checks)
- **Activate, check, or inspect an offline Commercial License:** `openqto license activate openqto-license.json`, `openqto license status`, and `openqto license inspect <file>`
- **Build offline skill archive locally:** `python scripts/build_skill_zip.py` (pass `--license path/to/openqto-license.json` to build a pre-activated commercial archive)

</details>

## License & Commercial Use

OpenQTO (`v0.0.2+`) is **Source-Available** and dual-licensed:

- **Free (Personal, Student & Independent Solo Freelancer Use):** Licensed under the [**PolyForm Noncommercial License 1.0.0**](LICENSE), plus an explicit Additional Permission in [**COMMERCIAL.md**](COMMERCIAL.md) making unmodified OpenQTO free for **independent one-person solo freelancers** and granting offices a **14-day free commercial evaluation**.
- **Commercial License Required for Offices & Companies (2+ People):** Any engineering office, consultancy, contracting company, or organization with **2 or more people** (including an employee using OpenQTO for company work after the 14-day evaluation) requires an annual **Commercial License** (with **Perpetual Fallback**, offline Ed25519 license key removing the Free-Edition Excel watermark and proof corner stamp cleanly and embedding your company attribution in print footers and file provenance, official certificate/invoice, and priority support).
- **Tiers & Quote Requests:** See [**COMMERCIAL.md**](COMMERCIAL.md) ([العربية](COMMERCIAL.ar.md)) for **Small Office (≤5)**, **Company (≤20)**, and **Enterprise (20+)** tiers (localized regional pricing available for Egypt), or contact [**kareem@kareemsafwat.com**](mailto:kareem@kareemsafwat.com) / [kareemsafwat.com/openqto](https://kareemsafwat.com/openqto).

See [NOTICE](NOTICE) and [TRADEMARKS.md](TRADEMARKS.md) for third-party attributions and trademark details.
