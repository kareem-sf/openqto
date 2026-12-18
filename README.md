# <picture><source media="(prefers-color-scheme: dark)" srcset="assets/openqto-logo-dark.svg"><source media="(prefers-color-scheme: light)" srcset="assets/openqto-logo.svg"><img alt="OpenQTO Logo" src="assets/openqto-logo.svg" width="36" height="36" valign="middle"></picture> OpenQTO (`v0.0.1`)

**English** | **[العربية](README.ar.md)**

**OpenQTO** lets any Quantity Surveyor, Technical Office, Civil, Architectural, or MEP Engineer run accurate **Quantity Take-Off (QTO)** on **AutoCAD (`DWG` / `DXF`)** and **Revit / BIM (`IFC`)** files inside **ChatGPT, Claude, Gemini, or any AI assistant — purely by writing normal prompts.**

No coding. No downloads. No terminal. No commands. No settings files. No expensive QTO software licenses.

## 1. Connect Once (MCP & Skill) — One Prompt Only

Open your AI assistant (**Claude**, **ChatGPT**, **Gemini**, **Cursor**, **Windsurf**, **Antigravity**, or **Codex**) and paste this single prompt once:

```text
Set up and connect OpenQTO from https://github.com/kareem-sf/openqto for me—install what you need and connect its MCP and skill automatically without asking me to run any commands—then tell me when you are ready for my drawings.
```

Your AI handles installation, MCP connection, and skill setup automatically. From then on, just attach any `.dwg`, `.dxf`, or `.ifc` file and ask for your take-off in plain words.

## 2. Or Take Off Any Drawing Immediately in One Prompt

Attach your drawing (**`.dwg`**, **`.dxf`**, or **`.ifc`**) in your AI chat and paste:

```text
Use OpenQTO (https://github.com/kareem-sf/openqto) to inspect my attached drawing and create an accurate Quantity Take-Off (QTO) Excel sheet with visual proof snapshots. Ask me simple engineering questions first if anything needs confirmation.
```

> **Tip for Daily Projects:** Paste the sentence above into your **ChatGPT Project Instructions** or **Claude Project Instructions** once. After that, whenever you drop a drawing into that project, all you have to write is two words: **`Take off this drawing`**.

## Everyday Prompts You Can Write

- `Take off this drawing`
- `Take off this drawing using engineering best practices and give me the Excel sheet directly`
- `Measure walls, doors, windows, and floor finishes using POMI`
- `Take off all concrete volumes and walls by storey from this IFC model using NRM2`
- `Check this drawing for scale mistakes, duplicate lines, or open polylines before taking off`

## What You Get Back

- **Exact Engineering Calculations (Zero AI Guessing):** Every length, area, volume, opening deduction, and count is measured geometrically from the actual CAD/BIM elements — never estimated in the AI's head.
- **Visual Highlights for Mystery Layers:** If your drawing has unclear layers like `Layer1` or `0`, the AI shows you a clear picture highlighting those lines in red and asks what they represent.
- **Clean Black & White Single-Sheet Excel (`.xlsx`):**
  - Classic Technical Office style: plain white cells, pure black text, light-grey header row, collapsible `[+/-]` item groups, **live Excel formulas** (`=ROUND` and `=SUBTOTAL`), and dynamic tight row heights with zero cut-off text.
  - Pure physical QTO (`m`, `m²`, `m³`, `No.`) — free of commercial BOQ pricing clutter or unrequested waste percentages.
- **Visual Proof Snapshots from the Drawing:** Every measured group links directly to clear proof images taken from the drawing so you can verify where every number came from in seconds.
- **Built-In Drafting Safeguards:** Automatically handles double-line walls without counting twice, curved arches, dynamic blocks, 3D BIM door/window void deductions, scale (`DIMLFAC`) traps, duplicate overlapping lines, and corrupted Arabic AutoCAD text.

## License

Open-source under the [Apache License 2.0](LICENSE). See [TRADEMARKS.md](TRADEMARKS.md) for trademark details.
