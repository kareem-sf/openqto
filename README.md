# OpenQTO (`v0.0.1`)

**English** | **[العربية](README.ar.md)**

**OpenQTO** lets any Quantity Surveyor, Technical Office, Civil, Architectural, or MEP Engineer run accurate **Quantity Take-Off (QTO)** on **AutoCAD (`DWG` / `DXF`)** and **Revit / BIM (`IFC`)** files inside **ChatGPT, Claude, Gemini, or any AI assistant — 100% by writing normal prompts.**

No coding. No terminal. No commands. No settings files. No expensive QTO software licenses.

## 1. Use Immediately in ChatGPT, Claude, or Gemini (Web & Mobile)

1. Click **[Download OpenQTO.zip](https://github.com/kareem-sf/openqto/releases/latest/download/OpenQTO.zip)** (one click — leave it zipped as is).
2. Attach **`OpenQTO.zip`** + your drawing (**`.dxf`**, **`.ifc`**, or **`.dwg`**) in **ChatGPT**, **Claude**, or **Gemini**.
3. Type **"Take off this drawing"**, or paste:

```text
Use the attached OpenQTO file to take off my drawing and give me a clean Quantity Take-Off (QTO) Excel sheet with visual proof snapshots. Ask me simple engineering questions first if anything needs confirmation.
```

> **Save It Once Forever:** Upload `OpenQTO.zip` once inside a **ChatGPT Project** or **Claude Project**. After that, just drop any drawing whenever you want and write two words: **`Take off this drawing`**.
> *(Tip for Web Chat: If you are using a browser-only chat like ChatGPT Web that has no internet converter for `.dwg`, save your AutoCAD file as `.dxf` first and drop it in.)*

## 2. Connect Permanently (MCP & Skill) in Any AI App — Also Just One Prompt

If you use an AI desktop app (such as **Claude Desktop / Cowork**, **Gemini**, **Cursor**, **Windsurf**, or **Antigravity**), you don't need to edit settings or connect MCP manually either. Just paste this single prompt once:

```text
Set up and connect OpenQTO from https://github.com/kareem-sf/openqto permanently for me—install everything and connect its MCP and skill automatically in the background without asking me to run any commands—then tell me when you are ready for my drawings.
```

Your AI sets up everything silently in the background (including full `.dwg`, `.dxf`, and `.ifc` support). From that moment on, just drop any file in chat and talk naturally.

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
