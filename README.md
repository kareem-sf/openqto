<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/svg/logo_horizontal_color_dark.svg">
    <img alt="OpenQTO" src="assets/brand/svg/logo_horizontal_color.svg" width="280">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/kareem-sf/openqto/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/kareem-sf/openqto/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="https://github.com/kareem-sf/openqto/releases/latest"><img alt="Release v0.0.6" src="assets/brand/svg/badge_release.svg"></a>
  <a href="LICENSE"><img alt="License" src="assets/brand/svg/badge_license.svg"></a>
</p>

<p align="center">
  <strong>English</strong> · <a href="README.ar.md">العربية</a> · <a href="https://kareemsafwat.com/openqto"><strong>kareemsafwat.com/openqto</strong></a> · <a href="https://github.com/kareem-sf/openqto/releases/latest/download/openqto-skill.zip"><strong>Download openqto-skill.zip (v0.0.6)</strong></a>
</p>

> **AI chat models guess drawing quantities. OpenQTO measures real `DWG`, `DXF`, `PDF`, and `IFC` geometry deterministically inside ChatGPT, Claude, or Gemini, 100% offline.**

<!-- DEMO_SLOT: replace with zero-CLI ChatGPT/Claude prompt v0.0.5 demo GIF when ready -->
<p align="center">
  <a href="https://kareemsafwat.com/openqto">
    <img src="assets/demo/openqto_v005_preview.png" alt="OpenQTO v0.0.5 deterministic PDF visual proof overlay and live-formula Excel output" width="100%">
  </a>
</p>

### Start with One Prompt (Any AI Agent)

Paste this single line into **ChatGPT, Claude, Gemini, Cursor, or Antigravity** and let your agent handle setup end to end:

```text
Set up OpenQTO from https://github.com/kareem-sf/openqto and read its skill.
```

- **Desktop & coding agents (Claude Code, Cursor, Antigravity, Gemini CLI):** Your agent reads [`llms.txt`](llms.txt) and [`skills/openqto/SKILL.md`](skills/openqto/SKILL.md), installs OpenQTO automatically, and invites your first drawing.
- **Browser chat sandboxes (ChatGPT Web, Claude Web, Gemini Web):** If your browser chat runs offline without GitHub access, simply drop [**`openqto-skill.zip`**](https://github.com/kareem-sf/openqto/releases/latest/download/openqto-skill.zip) (`15.96 MB`, do not unzip) + your `.dwg`/`.dxf`/`.pdf`/`.ifc` drawing straight into the chat and write `Take off this drawing` (no nested Settings menus needed).

**Live showcase, verified visual proofs & licensing:** [**kareemsafwat.com/openqto**](https://kareemsafwat.com/openqto)

### What It Does (Zero AI Guessing)

- **2D Electrical Vertical Drops, Section Risers & DB Wire-Core Expansion (`v0.0.6`):** Pair a 2D electrical `DWG`/`DXF` plan with separate section and native `ACAD_TABLE` or PDF DB schedule files; calculates parametric device drops, section-delta risers, single-core conduit + wire + CPC expansion, and locked `1x` multi-core cable lengths with editable blue elevation inputs in Excel, while quarantining ambiguous specs and blocking NTS Single Line Diagrams.
- **Native PDF Take-Off (`v0.0.5`):** Measures layered vector CAD exports, flattened layerless PDFs, multi-page mixed-scale tender packets, and skewed/red-stamped scanned blueprints while automatically blocking `94.5%` Fit-to-Page print shrinks and `>5%` X/Y scale distortion (`0.0%` silent hallucinations across 48 benchmark PDFs).
- **Offline AutoCAD & 3D BIM (`DWG` / `DXF` / `IFC`):** Reads binary `.dwg` (`R14` to `2026`), `.dxf`, and 3D Revit/OpenBIM `.ifc` files locally inside your AI chat with zero cloud uploads, zero telemetry, and automatic opening deductions (`POMI` / `NRM2` / `CESMM4`).
- **Audit-Ready Excel + Visual Proofs (`QTO_Package.zip`):** Delivers clean multi-tab workbooks with live `=ROUND`, `=SUBTOTAL`, and `=SUMIFS` formulas (`0` LibreOffice formula errors), clickable per-item proof overlays, and a built-in tamper-evident audit trail.

---

## 1-Minute Setup (ChatGPT, Claude, or Gemini)

ChatGPT, Claude, and Gemini run everything privately inside their built-in offline workspace. Upload the self-contained **`openqto-skill.zip`** (`~16 MB`, complete offline AutoCAD, PDF, and BIM bundle) **once**:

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

<details>
<summary>For developers & CLI users (Cursor, Claude Code, Codex, Python)</summary>

- **Cursor, Antigravity, Claude Code, Codex, or Gemini CLI (one prompt, no `git` or PyPI needed):**
  ```text
  Set up OpenQTO from https://github.com/kareem-sf/openqto using its SKILL.md instructions so it is ready for my drawings.
  ```
  Local installs include full 3D BRep mesh calculation (`ifcopenshell`), local `.dwg` conversion (`pycadkit` / ODA), and full scanned-blueprint CV + OCR calibration locks.
- **Machine-readable index & skill docs:** [`llms.txt`](llms.txt), [`skills/openqto/SKILL.md`](skills/openqto/SKILL.md), and [`skills/openqto/references/mapping_and_sheetspec.md`](skills/openqto/references/mapping_and_sheetspec.md)
- **Direct Python install (no `git`, no PyPI):**
  - Full (CAD + PDF/CV/OCR + 3D BIM): `python -m pip install "openqto[all] @ https://github.com/kareem-sf/openqto/archive/refs/heads/main.zip"`
  - CAD + PDF/CV: `python -m pip install "openqto[pdf] @ https://github.com/kareem-sf/openqto/archive/refs/heads/main.zip"`
  - Core (CAD + pure-Python vector PDF + lightweight IFC): `python -m pip install https://github.com/kareem-sf/openqto/archive/refs/heads/main.zip`
- **Check or install updates directly from GitHub:** `openqto update` (`openqto update --check` to inspect release status only; `OPENQTO_NO_UPDATE_CHECK=1` disables passive weekly checks), or write `Update OpenQTO to the latest version` inside your local coding agent.
- **Activate, check, or inspect an offline Commercial License:** `openqto license activate openqto-license.json`, `openqto license status`, and `openqto license inspect <file>`
- **Build offline skill archive locally:** `python scripts/build_skill_zip.py` (pass `--license path/to/openqto-license.json` to build a pre-activated commercial archive)

</details>

---

## Platform & Format Matrix

| Platform | Setup & Plan Notes | `.dxf` / `.dwg` | `.pdf` (Vector, Hybrid & Scanned) | `.ifc` (Revit / BIM) |
|---|---|---|---|---|
| **Claude** (Web & Desktop) | Upload `openqto-skill.zip` once *(works end-to-end on **Free**, Pro, Max & Team)* | Full offline engine + automatic `.dwg` conversion | Vector layers, flattened, multi-page & scanned blueprints offline | Full counts, dimensions & `Qto_*` *(enable `Export base quantities` in Revit for 3D volumes)* |
| **ChatGPT** (Web & Desktop) | Upload `openqto-skill.zip` once *(**Plus / Pro / Team** recommended; Free may hit daily analysis limit)* | Full offline engine + automatic `.dwg` conversion | Vector layers, flattened, multi-page & scanned blueprints offline | Full counts, dimensions & `Qto_*` |
| **Gemini** (Web & Apps) | Upload `openqto-skill.zip` once | Full offline engine + automatic `.dwg` conversion | Vector layers, flattened, multi-page & scanned blueprints offline | Full counts, dimensions & `Qto_*` |

---

## Everyday Prompts You Can Write

- `Take off this drawing`
- `Take off this drawing using engineering best practices and give me the Excel package directly`
- `Measure walls, doors, windows, and floor finishes using POMI`
- `Take off this 2D electrical plan with the attached section and DB schedule, including vertical drops and wire cores`
- `Take off all concrete volumes and walls by storey from this IFC model using NRM2`
- `Check this drawing for scale mistakes, duplicate lines, or open polylines before taking off`

## Built-In Engineering Safeguards

- **Visual Layer Disambiguation:** Mystery CAD layers (`Layer1`, `0`) and flattened PDF line groups render in high-contrast red so you confirm what they represent before any quantity is calculated.
- **Scale-Trap & Quarantine Locks:** Independently verifies drawing scale against printed dimension strings and graphic scale bars, blocking AutoCAD `DIMLFAC` traps, PDF paper-reduction print shrinks (`A1 -> A3`, `94.5%` Fit-to-Page), `>5%` X-vs-Y scale distortion, Not-To-Scale details, and blurry/occluded scans until calibrated with two-point anchors.
- **Drafting & Geometry Integrity:** Handles double-line walls without double-counting, prevents gapped-wall opening double-deduction, bridges dashed overhead beams, collapses 4-line cavity walls, deduplicates overlapping lines, clips real PDF viewports, normalizes reversed Arabic CAD/PDF text, and audits pre/post `.dwg` conversion for any dropped elements.
- **Tufte/Few Adaptive Excel Output (`QTO_Package.zip`):** Single sheet for single-plan drawings or unified multi-tab workbook (`Summary` with editable blue Floor Multipliers + bottom-up per-floor tabs), live `=ROUND`/`=SUBTOTAL`/`=SUMIFS` formulas, pure physical quantities (`m`, `m²`, `m³`, `No.`), clickable relative `proofs/...` hyperlinks, and embedded tamper-evident provenance.

## Staying Up to Date

- **Release Notifications:** Click **Watch → Custom → Releases** at the top of [github.com/kareem-sf/openqto](https://github.com/kareem-sf/openqto).
- **ChatGPT, Claude, or Gemini:** Download the latest [`openqto-skill.zip`](https://github.com/kareem-sf/openqto/releases/latest/download/openqto-skill.zip) and replace the old skill in your **Skills** tab (or Project files).

## License & Commercial Use

OpenQTO (`v0.0.2+`) is **Source-Available** and dual-licensed:

- **Free (Personal, Student & Independent Solo Freelancer Use):** Licensed under the [**PolyForm Noncommercial License 1.0.0**](LICENSE), plus an explicit Additional Permission in [**COMMERCIAL.md**](COMMERCIAL.md) making unmodified OpenQTO free for **independent one-person solo freelancers** and granting offices a **14-day free commercial evaluation**.
- **Commercial License Required for Offices & Companies (2+ People):** Any engineering office, consultancy, contracting company, or organization with **2 or more people** (including an employee using OpenQTO for company work after the 14-day evaluation) requires an annual **Commercial License** (with **Perpetual Fallback**, offline Ed25519 license key removing the Free-Edition Excel watermark and proof corner stamp cleanly and embedding your company attribution in print footers and file provenance, official certificate/invoice, and priority support).
- **Tiers & Quote Requests:** See [**COMMERCIAL.md**](COMMERCIAL.md) ([العربية](COMMERCIAL.ar.md)) for **Small Office (≤5)**, **Company (≤20)**, and **Enterprise (20+)** tiers (localized regional pricing available for Egypt), or contact [**kareem@kareemsafwat.com**](mailto:kareem@kareemsafwat.com) / [kareemsafwat.com/openqto](https://kareemsafwat.com/openqto).

See [NOTICE](NOTICE) and [TRADEMARKS.md](TRADEMARKS.md) for third-party attributions and trademark details.
