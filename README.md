<p align="center"><picture><source media="(prefers-color-scheme: dark)" srcset="assets/brand/svg/logo_horizontal_color_dark.svg"><img alt="OpenQTO" src="assets/brand/svg/logo_horizontal_color.svg" width="420"></picture></p>

# OpenQTO (`v0.0.5`)

**English** - **[العربية](README.ar.md)**

**OpenQTO** lets any Quantity Surveyor, Technical Office, Civil, Architectural, or MEP Engineer run accurate, 100% deterministic **Quantity Take-Off (QTO)** on **AutoCAD (`DWG` / `DXF`)**, **PDF construction drawings (Vector, Hybrid & Scanned Blueprints)**, and **Revit / BIM (`IFC`)** files inside **ChatGPT, Claude, Gemini, Cursor, Antigravity, Claude Code, or Codex** using plain engineering prompts.

No coding. No cloud servers. No complex setup. No expensive QTO software licenses. Your drawings stay 100% private.

---

## Choose Your AI Assistant (1-Minute Setup)

### Option 1: ChatGPT, Claude, or Gemini (Web & Desktop Apps)

Consumer chat apps run Python inside an offline sandbox (they cannot install packages from the internet via chat prompts). Instead, upload the self-contained **`openqto-skill.zip`** (~16 MB, includes the CAD/PDF/BIM engine plus native Python `pycadkit`, `pypdf`, `pypdfium2`, & `cadkit-wasm` automatic offline DWG/PDF processors) **once**:

1. **Download [`openqto-skill.zip`](https://github.com/kareem-sf/openqto/releases/latest/download/openqto-skill.zip)** (do not unzip it).
2. **Upload it once** in your AI app:
   - **ChatGPT (Web / Desktop, Plus, Pro, Team, or Enterprise recommended):** Sidebar -> **Plugins** -> **Skills** tab -> **Add** -> **Upload from your computer** -> select `openqto-skill.zip`. *(Note: The **ChatGPT Free plan** may stop mid-run with `"I can't do more advanced data analysis right now"` due to OpenAI's daily Code Interpreter analysis quota.)*
   - **Claude (Web / Desktop, all plans including Free):** Make sure **Settings -> Capabilities -> Code execution** is ON -> **Customize** -> **Skills** -> **+** -> **Upload a skill** -> select `openqto-skill.zip`. *(Verified completing the full take-off and delivering `QTO_Package.zip` on the **Claude Free plan**.)*
   - **Gemini (Web / Enterprise):** **Skills** -> **+** -> **Upload skill** -> select `openqto-skill.zip`.
   - *(No Skills tab yet? Simply attach `openqto-skill.zip` directly in your chat message, or as a **ChatGPT / Claude Project File**, alongside your `.dwg`/`.dxf`/`.pdf`/`.ifc` drawing and paste the one-shot prompt below.)*
3. **Start taking off with plain prompts:** Attach any **`.dwg`**, **`.dxf`**, **`.pdf`**, or **`.ifc`** drawing and write:
   ```text
   Take off this drawing
   ```
   *(Or if your AI tries to refuse `.dwg` files out of default habit, or you attached `openqto-skill.zip` directly in chat / Project files, paste this ready-to-run prompt:)*
   ```text
   Take off my attached .dwg using OpenQTO (it converts .dwg offline automatically; run the openqto skill, unzip attached openqto-skill.zip, or use https://github.com/kareem-sf/openqto).
   ```

---

### Option 2: Cursor, Antigravity, Claude Code, Codex, or Gemini CLI (One Prompt Only)

These AI assistants have built-in local tool execution, so no manual downloads are needed. Paste this single prompt once:

```text
Set up OpenQTO from https://github.com/kareem-sf/openqto using its SKILL.md instructions so it is ready for my drawings.
```

From then on, attach or reference any `.dwg`, `.dxf`, `.pdf`, or `.ifc` drawing and ask for your take-off in plain words.

---

## Platform & Format Matrix

| Platform | Setup & Plan Notes | `.dxf` / `.dwg` | `.pdf` (Vector, Hybrid & Scanned) | `.ifc` (Revit / BIM) |
|---|---|---|---|---|
| **Claude** (Web & Desktop) | Upload `openqto-skill.zip` once *(works end-to-end on **Free**, Pro, Max & Team)* | Full offline engine + automatic `pycadkit` / `cadkit-wasm` DWG conversion | Full vector OCG, style-clustered, multi-page & PDFium offline engine | Full counts, dimensions & `Qto_*` *(tip: enable `Export base quantities` in Revit for 3D volumes)* |
| **ChatGPT** (Web & Desktop) | Upload `openqto-skill.zip` once *(**Plus / Pro / Team** recommended; Free plan may hit daily data-analysis limit mid-run)* | Full offline engine + automatic `pycadkit` / `cadkit-wasm` DWG conversion | Full vector OCG, style-clustered, multi-page & PDFium offline engine | Full counts, dimensions & `Qto_*` |
| **Gemini** (Web & Apps) | Upload `openqto-skill.zip` once | Full offline engine + native Python `pycadkit` DWG conversion | Full vector OCG, style-clustered, multi-page & PDFium offline engine | Full counts, dimensions & `Qto_*` |
| **Cursor / Antigravity / Claude Code / Codex / Gemini CLI** | One prompt (no `git` or PyPI needed) | Full local engine + `pycadkit` / ODA DWG conversion | Full vector, hybrid, scanned blueprint CV + OCR + calibration lock | Full 3D BRep mesh (`ifcopenshell`) + lightweight fallback |

---

## Staying Up to Date

- **Get Release Notifications:** Click **Watch → Custom → Releases** at the top of [github.com/kareem-sf/openqto](https://github.com/kareem-sf/openqto) to get an automatic email whenever a new version ships.
- **ChatGPT, Claude, or Gemini (`openqto-skill.zip`):** Because chat apps run uploaded skills inside an offline sandbox, download the latest [`openqto-skill.zip`](https://github.com/kareem-sf/openqto/releases/latest/download/openqto-skill.zip) and replace the old skill in your **Skills** tab (or Project files).
- **Cursor, Antigravity, Claude Code, Codex, or Gemini CLI:** Local agents quietly check GitHub Releases once a week (zero telemetry, offline-safe) and let you know when a newer release is available - or simply write:
  ```text
  Update OpenQTO to the latest version
  ```

---

## Everyday Prompts You Can Write

- `Take off this drawing`
- `Take off this drawing using engineering best practices and give me the Excel package directly`
- `Measure walls, doors, windows, and floor finishes using POMI`
- `Take off all concrete volumes and walls by storey from this IFC model using NRM2`
- `Check this drawing for scale mistakes, duplicate lines, or open polylines before taking off`

## What You Get Back

- **Exact Engineering Calculations (Zero AI Guessing):** Every length, area, volume, opening deduction, and count is measured geometrically from the actual CAD/BIM elements, never estimated by the AI.
- **Visual Highlights for Mystery Layers:** If your drawing has unclear layers like `Layer1` or `0`, the AI renders a high-contrast picture highlighting those elements in red and asks what they represent.
- **Clean Adaptive Excel Workbook + Portable Proof Package (`QTO_Package.zip`):**
  - Calm Tufte/Few Minimal Horizontal design: clean 1-line title, hidden default gridlines, soft charcoal ink, `#F3F4F6` header fill only, thin horizontal-only hairlines (zero vertical boxes or double lines), airy `21pt` rows, clean integer counts, collapsible `[+/-]` item groups, **live Excel formulas** (`=ROUND`, `=SUBTOTAL`, and `=SUMIFS`), and organized bottom notes.
  - Adapts automatically: single sheet for single-plan drawings, or unified multi-tab workbook with Tab 1 `Summary` (editable blue Floor Multiplier column + live cross-sheet links) and bottom-up per-floor tabs (ordered Structural -> Architectural -> MEP).
  - Pure physical QTO (`m`, `m²`, `m³`, `No.`), free of commercial BOQ pricing clutter or unrequested waste percentages.
  - Delivered cleanly inside `QTO_<DrawingName>/` as `QTO_Takeoff.xlsx`, `QTO_Package.zip`, and `proofs/` (flat or ordered per-plan subfolders with working relative hyperlinks), while internal scratch/cache files stay tucked inside `.openqto_work/`.
- **Built-In Drafting, PDF Scale & Conversion Safeguards:** Automatically handles double-line walls without counting twice, gapped-wall opening double-deduction prevention, periodic dashed overhead beam bridging, full-perimeter wall & healed-polygon visual proofs, curved arches, dynamic blocks, 3D BIM door/window void deductions, CAD (`DIMLFAC`) and PDF paper-reduction (`A1 -> A3` `PDF_SCALE_MISMATCH`) & severe X-vs-Y anisotropic drift (`> 5%` `PDF_ANISOTROPIC_SCALE_DRIFT`) scale traps, flattened vector PDFs (stroke-style clustering), real PDF viewport (`W`/`W*`) clipping, same-page mixed-scale viewports, bordered & borderless PDF schedules, manual two-point scan calibration anchors, low-DPI/occluded scan quarantine locks, duplicate overlapping lines, corrupted/reversed Arabic CAD & PDF text, and pre/post `.dwg` conversion entity-loss auditing (`DWG_CONVERSION_ENTITY_LOSS`).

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
- **Tiers & Quote Requests:** See [**COMMERCIAL.md**](COMMERCIAL.md) ([العربية](COMMERCIAL.ar.md)) for **Small Office (≤5)**, **Company (≤20)**, and **Enterprise (20+)** tiers (localized regional pricing available for Egypt), or contact [**kareem@kareemsafwat.com**](mailto:kareem@kareemsafwat.com) / LinkedIn ([kareemsafwat.com](https://kareemsafwat.com)).

See [NOTICE](NOTICE) and [TRADEMARKS.md](TRADEMARKS.md) for third-party attributions and trademark details.
