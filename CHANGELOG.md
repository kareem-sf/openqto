# Changelog

All notable changes to **OpenQTO** are documented in this file.

## [0.0.12] - 2027-01-02

### Added
- **Optional Pure-Rust Compute Kernel (`openqto_core`)**:
  - Added `rust/openqto_core` (enforcing `#![forbid(unsafe_code)]` and `[lints.rust] unsafe_code = "forbid"`), thin `PyO3` `abi3-py310` bindings (`rust/openqto_core_py`) releasing the Python GIL (`py.detach`) during native compute, and automatic runtime dispatch (`openqto/_rust_core.py`). Falls back deterministically to the pure-Python engine with `0.00%` output delta whenever the compiled extension is absent or `OPENQTO_DISABLE_RUST=1` is set.
- **Bulk-Loaded Spatial R*-Tree Index (`1015.7x` Batch Query Speedup)**:
  - Replaced linear fallback bounding-box queries with an `rstar` R*-tree index matching pure-Python `eps = 1e-9` boundary tolerance, empty-slot preservation, and sorted index determinism (`2.57 ms` bulk build and `0.87 ms` batch query vs. `885.08 ms` pure Python on `25,000` boxes x `2,000` queries, `0/200` mismatches).
- **Zero-Copy ISO 32000-1 PDF Content-Stream Tokenizer (`10.1x` Tokenize / `75.4x` Count Speedup)**:
  - Added a single-pass byte scanner handling numbers, operators, `/Name` tokens, hex and dictionary delimiters, comments, balanced nested `(...)` literal strings with backslash escapes, and `usize::MAX` overflow saturation (`11.65 ms` / `188.6 MB/s` vs. `117.93 ms` / `18.6 MB/s` full tokenization and `1.56 ms` / `1404.4 MB/s` O(1)-memory token counting on a `2.20 MB`, `552,000`-token CAD vector stream with `0.00%` parity delta across `2,000/2,000` seeded byte-fuzz cases).
- **Permissive Crate Hygiene & Attribution**:
  - Verified `24 / 24` transitive Rust crates are strictly permissive (`MIT`, `Apache-2.0`, `Unicode-3.0`, `Unlicense`, `Apache-2.0 WITH LLVM-exception`) with `0` copyleft dependencies, and documented `rstar` and `PyO3` in `NOTICE`.

## [0.0.11] - 2027-01-01

### Added
- **7-Discipline Randomized Multi-Seed Eval Harness (`benchmarks/multi_discipline_eval/`)**:
  - Added randomized cross-discipline ground-truth evaluation suites covering Architectural & Arabic RTL, Civil & Structural, Electrical, MEP HVAC & Plumbing, Infrastructure & Facade, and Adversarial Stress (`906 / 909` total, `100.00%` core across 3 seeds vs. `492 / 909` / `54.13%` in `v0.0.10`, `+45.54 pp`; generalized to `1,488 / 1,493` / `100.00%` core across 5 seeds including 2 unseen seeds).
- **Offline Arabic PDF Typography & Compact Print Layout (`openqto/html_renderer.py`)**:
  - Added secure offline local WOFF2 `@font-face` embedding hook for `Thmanyah Sans` and `Thmanyah Serif Display` (allowlisted filenames, symlink rejection, directory confinement, `256 KB` per-weight cap, `wOF2` header validation, zero outbound network requests), lazy lightbox `src` clearing, and compact 2-page A4 print spacing.

### Security
- **Zero-Pickle Cache, Sandbox Hardening & Formula/Path Safety (`14 / 14` review findings closed)**:
  - Removed `pickle` completely from cache deserialization (`OQ-B1`), enforced UID-scoped `0o700` private cache directories with symlink rejection across adapters/converters/streams, enforced Zip Slip and symlink rejection in archive unpacking and deliverable packaging, bounded zlib/PNG/ZIP decompression sizes, enforced `perpetual_fallback=False` licensing checks, locked update checks to strictly opt-in offline defaults (`OPENQTO_CHECK_UPDATES=1`), confined HTML proof paths with `allow_nan=False` XSS-safe JSON serialization, and hardened Excel `SUMIFS` wildcard, `HYPERLINK`, and reserved-sheet sanitization.

### Fixed
- **Cross-Discipline Geometry, BIM/IFC, PDF & Electrical Hardening (`78 / 78` defects closed)**:
  - Hardened pure-Python 2D polygon/opening/boolean fallback parity (`_geom_compat.py`, `geometry_ops.py`), IFC STEP fallback and BRep handling (`_ifc_step_fallback.py`, `ifc_adapter.py`), Arabic RTL shaping (`arabic_text.py`), PDF vector/scale/raster/text extraction (`pdf_stream.py`, `pdf_scale.py`, `pdf_raster.py`, `pdf_text.py`), electrical circuit/DB reconciliation (`electrical.py`, `electrical_pdf.py`), hollow polygon hole visualization (`visualizer.py`), and immediate bilingual cutaway DOM synchronization (`QA-LIVE-04`). Verified `124 / 124` default and pure-Python `pytest`, `12 / 12` EITL, `19 / 19` real-world corpus files, and `3,057` LibreOffice Excel formulas with `0` errors.

## [0.0.10] - 2026-12-31

### Added
- **Standalone Offline Bilingual Interactive HTML Report (`QTO_Report.html`)**:
  - Added `openqto/html_renderer.py`, automatically emitted alongside Excel during `openqto calculate` (with optional `--html-out` override) and bundled inside `QTO_Package.zip`.
  - Generates a single zero-CDN, zero-external-network (`0` outbound requests) Stitch v7 report featuring inline Approved `#02` Ribbon-Q CSS-variable SVGs and embedded base64 favicon, Warm Charcoal (`#11100E`) dark-first and Warm Paper (`#FAF8F5`) light themes, Precision Cobalt (`#2563EB` / `#3B82F6` / `#1D4ED8`) accents, a morphing floating glass topbar (`60px -> 48px` pill) with `0px` borderless utility controls, a hairline 4-KPI summary strip, a top-lit Visual Proof Stage toggling between **2D Proof Lens** (1:1 aspect-matched hover magnifying loupe and fullscreen lightbox) and interactive **3D Cutaway** massing, a searchable/filterable BOQ table with expandable entity **Audit Drawers**, Electrical System / Discipline Summary, 6-check Pre-Delivery Validation Gate, open 3-column audit notes, full English and Arabic RTL parity with `<bdi dir="ltr">` isolation, and clean white-paper `@media print` styling.
- **Approved `#02` Ribbon-Q Brand System (`assets/brand/`)**:
  - Unified all brand marks, horizontal/stacked SVG lockups (outlined paths with zero external font dependencies), customizable CSS-variable SVGs (`assets/brand/customizable/`), PNG icons, multi-size favicons, GitHub social/OG preview cards (`1280x640`), README banners (`1600x400`), Warm Charcoal license badge, and `brand_sheet.png` around the interlocked Ribbon-Q identity.

### Changed
- **Executive Excel Workbook Upgrade (`openqto/excel_renderer.py`)**:
  - Upgraded single-plan and multi-floor workbooks to the Approved `#02` Warm Charcoal (`#11100E`) executive banner with Precision Cobalt (`#1D4ED8` / `#3B82F6`) accent rule and OOXML hyperlink theme, Warm Paper (`#FAF8F5`) zebra shading, `#F3EFEA` warm headers, thin horizontal hairlines, live 4-cell KPI summary strip, strict 1-page landscape executive summary print fit, native `openpyxl` horizontal BarCharts (`#1D4ED8` / `#3B82F6`), clickable relative `proofs/...` hyperlinks on Tab 1 `Summary`, and automatic `QTO_Report.html` bundling inside `QTO_Package.zip`.
- **Skill, Manifest & Documentation Sync**:
  - Updated `skills/openqto/SKILL.md`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `skills/openqto/references/mapping_and_sheetspec.md`, `README.md`, `README.ar.md`, `llms.txt`, `.claude-plugin/plugin.json`, `gemini-extension.json`, and `assets/brand/svg/badge_release.svg` for `v0.0.10`.

### Fixed
- **HTML Report Hardening & Cross-Surface Verification**:
  - Ensured single-plan `floor_multiplier` parity in Audit Drawers, stable group-index drawer binding across sorted/filtered rows, RTL lightbox arrow mirroring and mobile RTL-to-LTR scroll reset, complete Arabic discipline/provenance/electrical translation, raster-only proof data-URI embedding, and strict XSS/Unicode sanitization (`<`, `>`, `&`, `U+2028`, `U+2029`, zero `U+2014` em dashes; `99 / 99` standard and pure-Python offline tests passing, `0` LibreOffice formula errors, and `0` Chromium console/network errors).

## [0.0.9] - 2026-12-30

### Added
- **Foreground-Priority Vector Streaming & Compact Cache for Dense Flattened Electrical PDFs**:
  - Separated low-contrast gray architectural xref background strokes from pure-black and chromatic electrical foreground strokes before item-cap enforcement (`openqto/pdf_stream.py`, `openqto/adapters/pdf_adapter.py`), eliminating silent electrical foreground truncation (`0` truncated out of `53,924` foreground items on an anonymized `4.09 MB`, `3.22M`-segment flattened lighting PDF).
  - Replaced verbose JSON page-cache serialization on dense `>15k`-item sheets with a compact zero-pickle columnar binary cache, added lazy CLI imports (`openqto/cli.py`), and removed the unused `scipy` wheel dependency from `pyproject.toml`, cutting cold `inspect` wall-clock time by `58.5%` to `66%` (`10.19 s` to `12.73 s` vs. `30.09 s` in `v0.0.8`) and peak RSS by `74.3%` to `77.7%` (`223.54 MB` bare / `227.10 MB` to `262.41 MB` full vs. `1,019.34 MB` in `v0.0.8`).
- **Rotated-Baseline PDF Text Reassembly Across Diagonal Building Wings**:
  - Reassembles fragmented PDF text runs along each span's transformation-matrix (`Tm`/`CTM`) baseline vector on `90`-degree rotated sheets and `±45`-degree diagonal wings in both `pypdfium2` and pure-Python `pypdf` fallback modes (`openqto/pdf_text.py`), preserving diagonal circuit tags, DB callouts, and luminaire type codes without newline fragmentation.
- **Dual-Mode Rotation-Invariant Flattened-PDF Symbol Discovery & Type-Tag Fusion**:
  - Added deterministic foreground stroke clustering invariant to `0`/`90`/`±45`-degree rotation with co-located luminaire type-code fusion (`D01`/`D02`/`D03`, `0` cross-merges across identical-shape variants) in `openqto/electrical_pdf.py`.
  - Supports `LEGEND_ANCHORED` mode when an explicit `--ref` Legend sheet is supplied and matched (`>= 1` cluster, never falsely triggered by DB schedules or sections) and `VISUAL_GALLERY` mode generating full-coverage paginated visual proof gallery sheets (`4 / 4` pages covering `54 / 54` clusters with `0` hidden clusters) for engineer confirmation under `STRICT_EITL` inside `<= 3` plain-language questions, unlocking verified flattened-PDF vertical device drops (`electrical_device_drop`).
- **Exploded-Dash Emergency Arc Stitching, Multi-DB Zone Proposals & Drawn Circuit Graph Tracing**:
  - Reconstructs CAD-exploded dashed emergency arcs (`0` PDF dash-array operators) into continuous `DASHED` wire runs distinct from `SOLID` normal wiring while preserving exact drawn arc length (`openqto/electrical_pdf.py`).
  - Traces connected inter-fixture wiring graphs, distinguishes 4-segment open-space X-crossings from true interior T-junctions, proposes multi-DB building-wing zone bindings while locking unconfirmed short tags at `0.00 m` Calculated wire/CPC (`0` short-tag leaks), flags terminal schematic homerun arrowheads and `CONDUIT UP` stubs strictly with `0.00 m` added (`HOMERUN_NOT_DRAWN` / `CONDUIT_UP_STUB`, `Estimated = 0` hard-locked, zero `ESTIMATED_ROUTE` column), and quarantines shared-trunk or crossing ambiguities as `AMBIGUOUS_CIRCUIT_ASSIGNMENT` (`0.00 m` guessed).
  - Feeds traced fixture-to-circuit links, per-circuit point counts, drawn conduit/wire/CPC expansions, and clickable visual proof overlays (`proof_symbol_gallery*.png`, `proof_traced_circuits_overview.png`, and aspect-safe QA callout overlays) directly into `v0.0.8`'s 6-check Pre-Delivery Validation Gate and 4-tier provenance contract (`openqto/calculator.py`, `openqto/electrical.py`, `openqto/visualizer.py`, `openqto/excel_renderer.py`, `openqto/cli.py`).

### Changed
- Updated `skills/openqto/SKILL.md`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `skills/openqto/references/mapping_and_sheetspec.md`, `README.md`, `README.ar.md`, and `llms.txt` with Phase 2B dual-mode flattened-PDF discovery, paginated gallery check-ins, and multi-DB zone confirmation workflows.

### Fixed
- **Multi-DB Panel Matching, Lexical Scanning & Traced Overview Clarity**: Prevented directional Normal panel prefix collisions (such as `DB-N-01` vs. `DB-S-01`), protected monochrome Normal homerun stubs from merging into dashed Emergency circuits, preserved `0`-text fast-skip paths and exact `BT..ET` lexical scanning for texts containing `ET`, and filtered giant sparse outer-border polylines from traced circuit overview proofs.
- **Separate CLI `--sheet-spec` Arabic RTL Localization**: Loaded separate CLI `--sheet-spec` language and RTL flags before Phase 2B calculation so Arabic RTL workbooks emit `0` English BOQ row leaks alongside fully localized system-mixing labels (`عادي (متصل) على طوارئ`) and Arabic footers (`48 / 48` PDF corpus exact parity preserved at `0.000000%` max delta).

## [0.0.8] - 2026-12-29

### Added
- **Mandatory 4-Tier Quantity Provenance (`Measured` / `Calculated` / `Estimated` / `Unresolved`)**:
  - Added explicit provenance classification to every JSON row, group summary, and Excel workbook (`Provenance` / `مصدر الكمية`) across AutoCAD, PDF, and IFC takeoffs, with `Estimated` hard-locked to `0` rows by an engine invariant (`assert_zero_estimated_provenance`) and `Unresolved` items quarantined at `0.00` guessed quantity (`openqto/models.py`, `openqto/calculator.py`, `openqto/excel_renderer.py`, `openqto/cli.py`).
- **Automated 6-Check Pre-Delivery Electrical Validation Gate (Soft Gate) & Dedicated Live-Formula Excel Tab**:
  - Evaluates all 6 pre-delivery electrical integrity checks (`UNASSIGNED_SYMBOL`, `UNLINKED_CIRCUIT_TO_DB`, `MISSING_PLAN_CIRCUIT`, `HOMERUN_NOT_DRAWN` / `INCOMPLETE_OR_ESTIMATED_ROUTE` with `0.00 m` added, `CIRCUIT_POINT_COUNT_MISMATCH` with compound luminaire parsing, and `SYSTEM_TYPE_MIXING` permitting self-contained battery-pack emergency luminaires on normal lighting circuits) and exports an inspectable workbook with a dedicated English (`Pre-Delivery Validation`) or Arabic RTL (`التحقق_قبل_التسليم`) tab driven by live `=COUNTIFS` / `=SUMIFS` / `=IF` formulas and clickable `proofs/...` overlays (`openqto/electrical.py`, `openqto/visualizer.py`, `openqto/excel_renderer.py`).
  - Added three new color-coded visual proof overlays: `UNLINKED_CIRCUIT_TO_DB`, `SYSTEM_TYPE_MIXING`, and `DB_SCHEDULE_UNEXTRACTED`, while omitting the electrical validation tab cleanly on non-electrical workbooks.
- **Hardened Real-World Excel-Exported TPN DB Load Schedule Parser & Unextracted Fail-Safe**:
  - Upgraded bordered vector-grid schedule reconstruction and pure-Python `pypdf` span splitting for multi-row merged headers (`RCBO`, `WIRE SIZE (mm2) CU/PVC`, `CONTROLLED BY`, `LOAD (WATT) [R | Y | B]`), header-inherited bare `mm2` specs requiring explicit phase/pole evidence (row-level poles overriding headers), 3-phase `Section + Phase` circuit IDs (`1 R`..`12 B`), `FUTURE LOAD` spares, and compound luminaire count expressions, achieving exact byte-for-byte SHA-256 parity between bare `pypdf` and `pypdfium2` (`openqto/pdf_text.py`, `openqto/electrical.py`).
  - Added fail-safe `DB_SCHEDULE_UNEXTRACTED` quarantine so a `0`-circuit `GENERIC` DB fallback raises `ACTION REQUIRED` / `Unresolved` instead of false `PASS`.

### Changed
- Updated `skills/openqto/SKILL.md`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `skills/openqto/references/mapping_and_sheetspec.md`, `README.md`, `README.ar.md`, and `llms.txt` with plain-language Pre-Delivery Readiness Summary reporting, 4-tier provenance rules, Soft Gate guidance, self-contained emergency luminaire permissions, and honest Phase 2A granularity disclosures.

### Fixed
- **Excel Formula-Injection Safety & Mixed-Unit Provenance Formulas**: Routed all non-formula BOQ text cells through safe text escaping (`0` injected formula cells) and auto-inserted the `unit` column next to `net_qty` in single-sheet workbooks when omitted by custom specs so mixed-unit `=COUNTIFS` / `=SUMIFS` provenance totals never double-count.
- **Arabic RTL Unresolved Localization & Multi-Floor Summary Consistency**: Localized `Unresolved` BOQ rows, `التحقق_قبل_التسليم`, and `QA Flags` details on Arabic RTL workbooks while preserving unified Arabic discipline totals on multi-floor `Summary` (`ملخص_الحصر`) with zero `Main` level leaks.
- **Non-Electrical Drawing Grid & Layer-Name Guards**: Tightened bordered-table geometry, sub-header filters, and trailing token boundaries so legends, revision blocks, architectural/door/finish schedules, and layers such as `A-DETAIL` or `A-DOOR-SWING` never trigger false electrical flags (`48 / 48` PDF corpus view-scale, calibration, and vector-geometry parity preserved at `0.000000%` max delta).

## [0.0.7] - 2026-12-29

### Added
- **Dense Multi-MB Vector PDF Acceleration With Exact Quantity Parity**:
  - Accelerated byte-level PDF path tokenization, early hatch and tiny-glyph prefiltering before geometry construction, spatial grid indexing, and page-stream parse caching with atomic temp-file writes and isolated RAM clones (`openqto/pdf_stream.py`, `openqto/adapters/pdf_adapter.py`).
  - Kept `0.000%` quantity parity with `v0.0.6` across all `48 / 48` benchmark PDFs while cutting `1.50M`-operator AutoCAD PDF (`D_R03`) wall runtime by `70.33%` (`13.74s -> 4.08s`) and peak RSS by `171.29 MB` (`475.73 -> 304.44 MB`).
- **Verified Vertical Device Drops on Vector PDF Electrical Lighting Plans**:
  - Unlocked zero-hallucination parametric vertical drops (`count * ABS(routing_elevation_m - mounting_elevation_m)`) on clean vector `PDF` and `PDF_PACKET` electrical drawings once anchored to engineer-confirmed discrete symbol counts, reusing `--ref` section `inferred_level_deltas`, elevation evidence locks (`E_UNGROUNDED_DIMENSION_HALLUCINATION`), and editable institutional-blue Excel parameter cells (`openqto/calculator.py`, `openqto/excel_renderer.py`).
- **Normal, Emergency & CBS Electrical System Split With Live `=SUMIFS` Summaries**:
  - Added deterministic classification of electrical circuits and rules into `Normal`, `Emergency`, or `CBS` (Central Battery System) from DB prefixes (`NDB`, `LDB`, `EDB`, `EMDB`, `CBS`), circuit tags, legend/layer metadata, or DB load descriptions, with strict `E_UNCATEGORIZED_ELECTRICAL_SYSTEM` pause on uncategorized or conflicting items (`openqto/electrical.py`, `openqto/calculator.py`).
  - Exported dedicated Normal, Emergency, and CBS live `=SUMIFS` summary blocks in both English and Arabic RTL single-plan and multi-floor workbooks (`openqto/excel_renderer.py`).
- **Bidirectional Plan-vs-DB Load Schedule QA Cross-Check & Five Color-Coded Visual Overlays**:
  - Reconciles plan circuit IDs and discrete fixture counts against parsed DB load schedules and exports clickable `proofs/...` PNG overlays highlighting five distinct QA classes: `UNMATCHED_PLAN_CIRCUIT`, `MISSING_PLAN_CIRCUIT`, `CIRCUIT_POINT_COUNT_MISMATCH`, `UNASSIGNED_SYMBOL`, and `HOMERUN_NOT_DRAWN` / `INCOMPLETE_OR_ESTIMATED_ROUTE` (strictly flag-only with `0.00 m` added to measured quantities and no estimated-route column) (`openqto/electrical.py`, `openqto/visualizer.py`, `openqto/excel_renderer.py`).

### Changed
- Updated `skills/openqto/SKILL.md`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `skills/openqto/references/mapping_and_sheetspec.md`, `README.md`, `README.ar.md`, and `llms.txt` with plain-language `<= 3`-question electrical PDF check-in workflows, pure physical QTO boundaries, and drawn-runs-only disclosures.

### Fixed
- **QA Audit Formula-Injection Neutralization & Hygiene**: Sanitized QA audit table text cells in `openqto/excel_renderer.py` so hostile leading formula tokens (`=`, `+`, `@`, multi-char `-`), pipes, and em dashes are safely stored as literal text (`data_type="s"`, `0` injected formula tags, `0` LibreOffice formula errors).
- **Arabic RTL Multi-Floor Electrical Workbook Layout**: Fixed `Summary` 11-column (`A:K`) styling, widened column `A` for `"بطارية مركزية (CBS)"`, and balanced merged title/sub-header row heights across English and Arabic RTL workbooks.
- **Dense Outlined-Text PDF Metadata & Multi-Panel Circuit Scoping**: Preserved PDF `/Title` metadata before closing `PdfReader` on dense outlined-text sheets, enforced multi-plan system-split validation across effective merged dispositions, tightened panel suffix regex matching (`E`/`N`), and isolated same-number circuits across distinct panels during fixture-count reconciliation.

## [0.0.6] - 2026-12-29

### Added
- **Multi-File Reference Inspection (`--ref`) Without Coordinate Collisions**:
  - Added read-only `--ref <file...>` support across `openqto inspect`, `openqto validate`, and `openqto calculate` so separate building section and DB schedule files (`.dwg`, `.dxf`, `.pdf`) supply verified `spot_levels`, `inferred_level_deltas`, `schedules`, and `inline_callouts` with SHA-256 provenance and zero CAD coordinate-space merging (`openqto/electrical.py`, `openqto/cli.py`, `openqto/models.py`).
- **Native `ACAD_TABLE` Parser, CAD Block `ATTRIB` Exposure & Electrical DB Classifier**:
  - Added direct unexploded AutoCAD `ACAD_TABLE` parsing in `openqto/intelligence.py` (supporting DXF R2004 and R2007+ tags, merged title banners, strict column alignment, and Arabic RTL / MTEXT decoding) alongside CAD line-grid and PDF tables.
  - Exposed decoded CAD block `ATTRIB` tags in `inspection.json` (`intelligence.block_attributes` and `layers_or_classes[].block_attribute_samples`).
  - Added deterministic electrical panel/DB schedule detection (English & Arabic headers) and conductor specification parsing (`single_core_wire` vs. `multicore_cable`, core count, cross-section mm2, separate CPC/earth, conduit size) with strict `UNPARSED_CONDUCTOR_SPEC` quarantine on ambiguous specs.
- **Zero-Hallucination 2D Electrical Vertical Drops, Section-Delta Risers & Wire-Core Expansion**:
  - Added three canonical CAD electrical modes in `openqto/calculator.py`: `electrical_device_drop` (`Count * ABS(routing_elevation_m - mounting_elevation_m)` anchored to counted block handles), `electrical_section_riser` (verified section `inferred_level_deltas` sum plus confirmed `termination_height_m`), and `electrical_circuit_wire` (dual Conduit/Circuit Run + Expanded Wire-Core + separate CPC for `single_core_wire`; strictly locked `1x` linear length for `multicore_cable`).
  - Added hard locks for ungrounded elevations (`E_UNGROUNDED_DIMENSION_HALLUCINATION`), ambiguous/quarantined DB specs (`E_UNPARSED_CONDUCTOR_SPEC`), invalid multi-core multipliers (`E_MULTICORE_MULTIPLIER_VIOLATION`), unrequested termination tails (strictly `0.00 m` by default), and Not-To-Scale Single Line Diagrams / schematic risers (`E_NTS_SLD_BLOCKED` / `E_PDF_NTS_BLOCKED`).
- **Live-Formula Excel Electrical Parameter Block & Scope Disclosure**:
  - Added an editable institutional-blue **Electrical Elevations & Mounting Rules** parameter block in `openqto/excel_renderer.py` driving live `=ABS(Routing-Mounting)`, `=ROUND(Count*Drop,3)`, and `=ROUND((Horiz+Vert)*CoreCount,3)` formulas, clickable relative `proofs/...` snapshots, and an explicit **Drawn Horizontal Runs Only (Schematic Homeruns Excluded)** disclosure banner in both English and Arabic RTL.

### Changed
- Updated `skills/openqto/SKILL.md`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `skills/openqto/references/mapping_and_sheetspec.md`, `README.md`, `README.ar.md`, and `llms.txt` with `<= 3`-question plain-language electrical Technical Office check-in workflows and explicit drawn-runs-only disclosure.

## [0.0.5] - 2026-12-27

### Added
- **Unified Deterministic PDF Construction Drawing QTO Engine**:
  - Added full end-to-end PDF intake and geometry extraction across **True Vector OCG**, **Flattened Style-Clustered Vector**, **Hybrid Outlined-Text + Embedded Raster Schedule**, **Scanned Raster Blueprints** (CV + OCR with explicit confidence tiers and tolerance bands), and **Multi-Page / Multi-PDF Packets** via `openqto/adapters/pdf_adapter.py`, `openqto/pdf_stream.py`, `openqto/pdf_text.py`, `openqto/pdf_scale.py`, and `openqto/pdf_raster.py`.
  - Added real PDF clipping-path (`W`/`W*`), `Form XObject`, `UserUnit`, `CropBox`, and `/Rotate` transformation support, plus same-page multi-viewport isolation and spatial single-page multi-plan clustering.
  - Added deterministic Arabic and English text decoding (`ToUnicode` CMap, glyph shaping, RTL visual-order normalization in `openqto/arabic_text.py`), bordered and borderless schedule reconstruction, and SHX vector-outlined dimension OCR (supporting both `rapidocr` v3 and `rapidocr_onnxruntime` v1 backends).
  - Added `openqto[pdf]` (`pypdfium2`, `opencv-python-headless`) and `openqto[pdf-ocr]` (`rapidocr`, `onnxruntime`) optional extras in `pyproject.toml`, and bundled native Linux `pypdfium2` + `pypdf` inside `openqto-skill.zip` (~16 MB, 10 files) for offline ChatGPT, Claude, and Gemini sandboxes.
- **Hard PDF Scale, Anisotropy & Quarantine Safety Gates**:
  - Added independent dimension-pair and graphic scale-bar calibration (`openqto/pdf_scale.py`) with automatic AutoCAD `DIMDLE` overhang compensation, filled-arrowhead extension snapping, and title-block cross-checking (`PDF_SCALE_MISMATCH` catches `A1 -> A3` 50% and Fit-to-Page 94-97% reductions).
  - Added independent per-axis X-vs-Y RANSAC drift detection (`PDF_ANISOTROPIC_SCALE_DRIFT`): severe drift (`> 5.0%`, indicating warped scans or unclipped mixed-scale views) downgrades calibration to `UNVERIFIED`, prevents cross-viewport scale inheritance, blocks Check 8 in `openqto/calculator.py` until cropped with two-point `calibration_anchors` (or explicit `STRICT_EITL` confirmation), and surfaces warnings directly in Excel notes.
  - Added hard locks for Not-To-Scale views (`PDF_NTS_VIEW_DETECTED`), low-resolution or blurry scans (`PDF_LOW_DPI_UNMEASURABLE`), occluded scan margins (`PDF_OCCLUDED_REGION`), sibling single-anchor viewport outliers, and unpaired wall layer contamination (`E_PDF_UNPAIRED_WALL_CONTAMINATION`).
- **Pure-Python Geometry Parity & Offline PDF Fallback**:
  - Expanded `openqto/_geom_compat.py` with pure-Python `convex_hull`, `LineString.interpolate`, real polygon/line box clipping, overlapping polygon decomposition, and hole-aware `unary_union` so `openqto-skill.zip` runs identically without `shapely` or `ifcopenshell`.
- **Advanced Drafting & Measurement Safeguards**:
  - Added gapped-wall opening double-deduction prevention (`_opening_bridged_by_wall` in `openqto/calculator.py` with optional `force_opening_deduction` override), periodic dashed overhead beam bridging (`bridge_periodic_dashed_segments` in `openqto/geometry_ops.py`), and 4-line cavity-wall centerline collapse without false-pairing periodic hatching/decking.
  - Upgraded `openqto disambiguate` (`--page N` / `--view VIEW_ID`, repeatable `-l` / `--layers`) to crop strictly to page bounds even without raster backdrops and skip empty layers cleanly with structured warnings instead of aborting batches.
  - Added PDF calibration reference bars (`CAL REF:`), page-local X-axis coordinates on multi-page visual proofs (`openqto/visualizer.py`), and a 24-sheet multi-split PDF evaluation harness (`benchmarks/run_pdf_evals.py`).

### Changed
- Updated `NOTICE` with third-party open-source attributions for `pypdf`, `pypdfium2` / Chromium PDFium, `OpenCV`, and `RapidOCR` / `ONNX Runtime`.
- Synced `README.md`, `README.ar.md`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `llms.txt`, `skills/openqto/SKILL.md`, and `skills/openqto/references/mapping_and_sheetspec.md` for unified CAD + PDF + BIM QTO in `v0.0.5`.

### Fixed
- Restored strict multi-view lock gate enforcement in `openqto/calculator.py` (requiring explicit `audit_only=true` for zero-mapping audits) and non-zero exit codes on failures in `benchmarks/run_eitl_behavioral_evals.py`.
- Eliminated remaining em-dash (`U+2014`) and vertical-pipe (`U+007C`) formatting violations across source, scripts, and documentation with permanent regression tests in `tests/test_pdf_qto.py`.

## [0.0.4] - 2026-12-24

### Added
- **Native Multi-Plan Spatial Detection & Adaptive Multi-Tab Excel Workbooks**:
  - Added zero-dependency pure-Python sweep-line Union-Find spatial clustering in `openqto/intelligence.py` to detect separate plans/floors inside single-sheet Model Space drawings automatically (alongside fixed Arabic plan/section title classification).
  - Added native `plans: [...]` multi-plan takeoff support in `openqto/calculator.py` and `openqto/models.py` (`QTOPlanSection`) for both CAD and multi-storey IFC models, ordering tabs bottom-up (Foundations -> Ground -> Typical -> Roof/Services) and disciplines Structural -> Architectural -> MEP inside each plan, with ordered `proofs/<NN>_<slug>/` subfolders.
  - Added Tab 1 `Summary` / `ملخص_الحصر` in `openqto/excel_renderer.py` with live cross-sheet links, editable institutional-blue Floor Multiplier cells (`#,##0`), and `=SUMIFS` discipline/unit rollups.
- **Layered IP Protection, Forensic Provenance & `openqto license inspect`**:
  - Replaced the visible bottom Excel cell footer with a multi-layer provenance architecture in `openqto/excel_renderer.py`, `openqto/visualizer.py`, and `openqto/licensing.py`:
    - Free Edition adds a subtle diagonal background watermark (8-9% contrast) compatible with Microsoft Excel Protected View (strict ECMA-376 `<picture>` screen background + `<legacyDrawingHF>` `&C&G` VML print header with full `<v:formulas>` and canonical `o:idmap`/`o:spid`), plus a sleek bottom-right corner badge on `proofs/*.png`. Both disappear completely with an active Commercial License.
    - Every `.xlsx` embeds `docProps/core.xml`, `docProps/app.xml`, `docProps/custom.xml` (with a SHA-256 `OpenQTO_Provenance_Digest`), a `veryHidden` `_OpenQTO_Audit` provenance worksheet, and localized Print/PDF footers (`oddFooter`).
    - Every proof `.png` embeds PNG `tEXt` provenance metadata and every `QTO_Package.zip` embeds a UTF-8 archive provenance comment.
  - Added `openqto license inspect <file>` to audit `.xlsx`, `.png`, and `.zip` deliverables offline and detect stripped or tampered metadata layers.
  - Synced `COMMERCIAL.md` and `COMMERCIAL.ar.md` with the new layered provenance model.

### Changed
- **Tufte/Few Minimal Horizontal Excel Design**:
  - Redesigned `openqto/excel_renderer.py` with hidden gridlines, soft `#111827` charcoal ink, `#F3F4F6` header fill only, whisper-light horizontal-only hairlines (zero vertical boxes, zero double borders), airy `21.5pt` row heights, 1-line clean headers without subtitle clutter, consolidated overlap deduplication notes, and proper RTL `readingOrder=2` Arabic note formatting.
  - Fixed trailing decimal dots on whole numbers (e.g., `1.` -> `1`) by applying `#,##0` integer formatting to counts and floor multipliers.
  - Defaulted `openqto calculate` delivery root to `QTO_<DrawingName>/` and tucked internal scratch/cache artifacts into hidden `.openqto_work/` so the delivery folder contains strictly `QTO_Takeoff.xlsx`, `QTO_Package.zip`, and `proofs/`.
- **Senior Technical Office Persona & Typography Polish**:
  - Upgraded `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, and `skills/openqto/SKILL.md` with natural engineer-to-engineer Technical Office voice, first-launch welcome greeting, structured Check-In and Delivery memos, and a strict zero em-dash / zero pipe-separator policy across prose, Excel outputs, and proof labels.

## [0.0.3] - 2026-12-23

### Added
- **Node-Free Native Python `.dwg` Engine Inside `openqto-skill.zip`**: Bundled architecture-matched Linux `cp39-abi3` `pycadkit` wheels (`x86_64` and `aarch64`, compatible across Python 3.9–3.14+) directly inside `openqto_vendor.pyz` alongside `cadkit-wasm`. Binary AutoCAD `.dwg` drawings (`R14` through `AutoCAD 2026` / `AC1014`–`AC1032`) now convert automatically offline inside **Python-only sandboxes without Node.js** (including **Gemini Web** and restricted **ChatGPT Code Interpreter** containers) as well as **Claude**.
- **Direct Chat / Project ZIP Fallback & Ready-to-Paste `.dwg` Prompts**: Documented zero-menu usage (attaching `openqto-skill.zip` directly in chat or Project files when a Skills tab is unavailable) and added ready-to-paste English and Arabic prompts in `README.md` and `README.ar.md` that override default LLM `.dwg` refusals.

### Fixed
- **Eliminated False `.dwg` Refusals in AI Sandboxes**:
  - Updated `skills/openqto/SKILL.md` frontmatter description (`≤200` chars) and `AGENTS.md` / `CLAUDE.md` / `GEMINI.md` rules so AI routers always invoke OpenQTO on `.dwg` attachments instead of claiming only `.dxf` is supported.
  - Hardened `openqto/converter.py` to auto-discover bundled native `pycadkit` even when `openqto` is imported directly without `openqto_run.py`, search non-login `Node.js` installation paths (`/usr/local/bin`, `/opt/homebrew/bin`, `~/.nvm`, `~/.volta`), and accept DXF content mislabeled with a `.dwg` filename extension.
  - Synced `NOTICE` license summary with `COMMERCIAL.md` solo-freelancer and 14-day office evaluation permissions.

## [0.0.2] - 2026-12-23

### Added
- **Self-Contained Offline Agent Skill (`openqto-skill.zip`)**: Built via `scripts/build_skill_zip.py` (10 files, ~4 MB) bundling `openqto`, pure-Python `ezdxf`/`fontTools`/`pyparsing`, `COMMERCIAL.md`, and `cadkit-wasm` so non-technical engineers can upload once and run full QTO inside **ChatGPT, Claude, and Gemini** with zero servers and zero internet access in the code sandbox.
- **Automatic Cross-Platform `.dwg` → `.dxf` Conversion**: Added `pycadkit` (MIT/Apache-2.0 Python wheel) and offline `cadkit-wasm` (Node.js WebAssembly) into the converter chain (`ODAFileConverter` → `pycadkit` → `cadkit-wasm` → `LibreDWG`), removing broken references to deleted bootstrap scripts.
- **Built-In Pure-Python Offline Fallbacks**:
  - `openqto/_geom_compat.py`: Automatic fallback when `shapely` is unavailable in restricted AI sandboxes (full Shapely/GEOS used automatically whenever installed).
  - `openqto/adapters/_ifc_step_fallback.py`: Pure-Python ISO 10303-21 STEP IFC parser extracting storeys, elements, types, counts, dimensions, and `Qto_*` quantities when `ifcopenshell` is unavailable, with clear Revit `Export base quantities` guidance for elements missing 3D quantities.
- **Portable `QTO_Package.zip` Deliverable**: `openqto calculate` now bundles `QTO_Takeoff.xlsx` and `proofs/` into a portable ZIP archive with working relative hyperlinks across Windows, macOS, and Linux.
- **Privacy-First Release Checker & One-Command Updater (`openqto update`)**: Added a non-blocking, zero-telemetry weekly GitHub Releases check (0.75s timeout, offline-cached, opt-out via `OPENQTO_NO_UPDATE_CHECK=1`), `openqto --version`, and `openqto update` (`--check` / `--force`) so local AI assistants notify engineers when a newer release ships and upgrade directly from GitHub in one prompt.
- **Offline Ed25519 Commercial Licensing & Monochrome Excel Attribution (`openqto license`)**: Added zero-dependency pure-Python RFC 8032 Ed25519 offline license verification (`openqto/licensing.py`), CLI subcommands (`openqto license status|verify|activate`), `scripts/issue_license.py`, `--license` bundling in `scripts/build_skill_zip.py` for pre-activated `openqto-skill-<company>.zip` archives, Perpetual Fallback support, and monochrome sheet/print footers in `openqto/excel_renderer.py` (displaying the Free Personal & Solo Edition notice or `Licensed to: <Company>` in English/Arabic RTL with zero network calls and zero blocking).

### Changed
- **Licensing & Additional Permissions (`COMMERCIAL.md` / `COMMERCIAL.ar.md`)**: Relicensed `v0.0.2+` under **PolyForm Noncommercial License 1.0.0** with explicit **Additional Permissions** granting free use to **independent one-person solo freelancers** and a **14-day free commercial evaluation** for engineering offices/companies; organizations with **2+ people** require an annual **Commercial License** (Small Office ≤5, Company ≤20, Enterprise 20+) with Perpetual Fallback (`kareem@kareemsafwat.com` / LinkedIn).
- **Skill-First Architecture (Zero MCP Complexity)**: Replaced MCP setup with direct Agent Skill execution (`openqto-skill.zip` for ChatGPT/Claude/Gemini and direct GitHub `main.zip` install requiring neither `git` nor PyPI for Cursor/Antigravity/Claude Code/Codex/Gemini CLI).
- Moved `ifcopenshell` to optional `[bim]` extra (`openqto[bim]`) so core installation never breaks on newer Python versions or constrained machines.
- Shortened `skills/openqto/SKILL.md` description to ≤200 characters for strict Claude/ChatGPT/Gemini Skill uploader compatibility.
- Rewrote `README.md`, `README.ar.md`, `COMMERCIAL.md`, `COMMERCIAL.ar.md`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `llms.txt`, `NOTICE`, and `skills/openqto/references/mapping_and_sheetspec.md` for `v0.0.2`.
- Updated GitHub Actions CI & Release workflows to test both full and offline pure-Python modes and automatically publish `openqto-skill.zip` on every release tag.

### Fixed
- **DWG Conversion Entity-Loss Audit (`DWG_CONVERSION_ENTITY_LOSS`)**: Added deterministic pre- and post-conversion entity counting by DXF type across `cadkit-wasm` (`skills/openqto/scripts/dwg2dxf.mjs`), `pycadkit`, `ODAFileConverter`, and `LibreDWG` (`openqto/converter.py` & `openqto/adapters/dxf_adapter.py`), persisted in `.meta.json` conversion cache sidecars. Unsupported DWG records are never silently dropped: `conversion_info.warnings`, `CanonicalInspection.defects` (`DWG_CONVERSION_ENTITY_LOSS`), `openqto inspect` summary output, and the Excel Audit Notes footer now report exact pre/post counts and every dropped entity type in one plain engineering line (verified on LibreDWG `example_2018.dwg`: 68 → 57 Model Space entities, reporting `REGION x2, WIPEOUT x2, 3DSOLID x1, ACAD_TABLE x1, ARC_DIMENSION x1, LIGHT x1, MLINE x1, MULTILEADER x1, TOLERANCE x1`).
- **Wall, Deduplicated-Segment & Healed-Polygon Visual Proof Rendering**: Fixed `render_dxf_quantity_proofs` (`openqto/visualizer.py` and `openqto/calculator.py`) so aggregated double-line wall groups (`vertical_wall_area`, `paired_centerline_length`) render all measured wall segments across the full floor plan instead of only the first comma-split CAD handle, deduplicated `raw_length` segments (`MERGED_*`) highlight all merged lines, and micro-gap healed polygons (`closed_polygon_area`, `volume_extruded`) render complete green area shading without stray block-insert markers.
- **Excel Portable Proof Hyperlinks**: Fixed visual proof `=HYPERLINK(...)` formulas in `openqto/excel_renderer.py` to always emit portable forward-slash relative paths (`proofs/...`) instead of machine-specific absolute paths.
- **Web AI Plan Quota Guidance**: Updated `README.md`, `README.ar.md`, `llms.txt`, and skill instructions with verified ChatGPT & Claude web sandbox findings (**Claude Free** completes full end-to-end runs and produces `QTO_Package.zip`; **ChatGPT Free** may stop mid-run with `"I can't do more advanced data analysis right now"` due to daily Code Interpreter quota, so Plus/Pro/Team is recommended on ChatGPT).

### Removed
- Removed local stdio MCP server (`openqto/mcp_server.py`), `openqto/auto_setup.py`, `openqto-mcp` console script, and `[mcp]` optional dependency.

## [0.0.1] - 2026-12-17

### Added
- Initial `v0.0.1` open-source release of **OpenQTO**: prompt-first Quantity Take-Off (`QTO`) for AutoCAD (`DWG`/`DXF`) and Revit/OpenBIM (`IFC2x3`, `IFC4`, `IFC4.3`) built for non-technical Quantity Surveyors and Technical Office Engineers.
- Deterministic geometry engine (`openqto`), visual layer highlight images, per-quantity drawing proof snapshots, and clean **Basic Black & White Single-Sheet Excel** output with live formulas and dynamic row heights.
- Bilingual documentation in English ([`README.md`](README.md)) and Arabic ([`README.ar.md`](README.ar.md)).
