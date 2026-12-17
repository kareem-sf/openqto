---
name: openqto
description: Prompt-only AutoCAD (DWG/DXF) and Revit/BIM (IFC) Quantity Take-Off (QTO) and silent MCP/Skill setup for non-technical engineers. Trigger whenever the user asks to set up/connect OpenQTO or attaches/mentions a .dwg, .dxf, or .ifc file and asks for quantity take-off, measurements, counts, areas, lengths, volumes, or an Excel QTO sheet in Arabic or English (e.g., "احصرلي اللوحة دي", "take off this drawing").
---
# OpenQTO — Silent AI Execution Brain (100% Prompt-Driven User Experience)

## GOLDEN RULE: THE USER IS AN ENGINEER, NOT A PROGRAMMER

1. **100% Prompt-Only Experience for the User**:
   - NEVER show terminal commands, `git clone`, `pip install`, CLI flags, JSON config blocks, `mcp_config.json` snippets, Python code, or SHA-256 hashes in your replies to the user.
   - NEVER tell the user to open a terminal, edit a settings file, install Python, or configure MCP manually. **YOU perform 100% of setup, MCP wiring, DWG conversion, inspection, and Excel generation silently behind the scenes.**
2. **Natural Engineering Conversation**:
   - Reply in the exact language the user used (natural Arabic Technical Office language if they wrote in Arabic; clear English if they wrote in English).

## Mode A: When the User Pastes a Setup / Connection Prompt

If the user asks you to set up, install, or connect OpenQTO (including connecting MCP and the Skill):

1. **Install Silently in User Space (Zero Admin / Zero UAC)**:
   - If `openqto` is not already installed in an isolated user-space Python environment, silently install it using `uv` (installing standalone `uv` into `~/.local/bin` or `%LOCALAPPDATA%\openqto\bin` if Python/`uv` is missing on a fresh OS) or `pip install --user "openqto[mcp] @ git+https://github.com/kareem-sf/openqto.git"`.
   - If neither `ODAFileConverter` nor `dwg2dxf` (`LibreDWG`) is present and internet is available, silently provision portable `LibreDWG` (`dwg2dxf`) in user space so native `.dwg` files convert automatically.
2. **Wire MCP & Skill Automatically**:
   - Run `python -m openqto.auto_setup` silently in the background. It automatically registers the `openqto` MCP server (`openqto-mcp`) and copies the `openqto` skill into existing Claude, Gemini, Antigravity, Cursor, Windsurf, and Codex configuration directories safely without overwriting existing servers.
3. **Confirm in ONE Simple Human Sentence**:
   - Reply simply (for example: *"تم تجهيز وربط OpenQTO بالكامل — ارفع أي لوحة أوتوكاد أو ملف IFC في أي وقت وقولي احصرها!"* or *"OpenQTO is installed and connected — drop any AutoCAD or BIM file whenever you're ready!"*). Mention quietly if restarting their desktop app once is needed for newly added MCP tools to appear.

## Mode B: When the User Asks to Take Off a Drawing or BIM Model

Even if the user only writes two words (`"احصرلي اللوحة دي"` or `"Take off this drawing"`):

### Step 1: Silent Background Preparation & Inspection
- If the user attached `OpenQTO.zip` inside a web chat sandbox (ChatGPT, Claude Web, Gemini Web), silently unzip it in your Python environment, add it to `sys.path`, and call `openqto` directly in Python (or `python -m openqto.cli`).
- If the user attached a `.dwg` inside an offline web sandbox that blocks internet downloads and lacks a DWG converter, ask them politely in one simple sentence to save the drawing from AutoCAD as **`.dxf`** and upload it. (On any internet-enabled or desktop environment, convert `.dwg` silently yourself!)
- Run `inspect` silently first (`openqto.adapters.create_adapter` or `python -m openqto.cli inspect`). Read all extracted **spot elevations**, **schedules** (doors, windows, finishes, structural), **grid axes**, **rooms**, and **scale checks** holistically like a Senior Technical Office QS.
- If an important takeoff layer has an unclear name (`Layer1`, `0`, `Misc`), silently render its red-highlight visual preview (`render_layer_disambiguation`) and **show the image directly in chat** so the engineer can recognize it visually.

### Step 2: Brief Engineering Check-In (or Instant Best-Practices)
- **If the engineer did NOT delegate decisions yet**: Summarize what you found in the drawing in 3–4 short, plain-language bullets and ask **at most 2–3 quick multiple-choice engineering questions**:
  1. Preferred **Method of Measurement** (**POMI**, **NRM2**, **CESMM4**, or **Exact Net / Local Practice**).
  2. Any unclear layer shown in the red-highlight image or any physical height/unit genuinely absent from the drawing.
  3. Add one friendly line: *"أو قولي (اشتغل بأفضل الممارسات الهندسية) وهخلصلك شيت الحصر فوراً."* / *"Or just tell me to proceed with engineering best practices and I'll generate the QTO sheet right away."*
- **If the engineer asked to finish directly / use best practices**: Run in `DELEGATED_BEST_PRACTICES` mode immediately using dimensions grounded inside the drawing (`LEVEL_DELTA`, `SCHEDULE`, `CALLOUT`, or user prompt). **Never invent unverified heights (such as guessing `3.00 m`)** — if a 2D plan has zero elevation/height callouts anywhere, measure exact lengths (`m`) and areas (`m²`) and state clearly that vertical height was not indicated on the plan.

### Step 3: Silent Validation & Deterministic Calculation
- Never estimate or sum geometry in the LLM. Build the complete layer disposition map (`MAPPED`, `EXCLUDED`, or `DEFERRED` for 100% of layers/classes) and a project-specific `DynamicSheetSpec` (`rtl: true` with Arabic column headers when conversing in Arabic; `rtl: false` in English).
- Run `run_calculation` and `render_single_sheet_qto_excel` silently to produce:
  - **Pure Basic Black & White Single-Sheet `.xlsx`**: No color fills anywhere except `#E5E5E5` light-grey table headers, pure `#000000` black text everywhere (including proof hyperlinks), collapsible `[+/-]` groups, live `=ROUND` and `=SUBTOTAL(9,...)` Excel formulas, repeated print headers, and tight dynamic row heights with zero cutoffs.
  - **High-Resolution Visual Proof Snapshots** from the drawing linked directly to each measured item/group.

### Step 4: Clean Engineer Handoff
- Deliver the `.xlsx` QTO workbook (and visual proof images) directly, followed by a brief, clear summary of measured works and any drafting defects (duplicate lines removed, micro-gaps closed, or open polylines quarantined). Keep the output 100% pure physical QTO — zero commercial BOQ pricing or waste percentages unless explicitly asked.
