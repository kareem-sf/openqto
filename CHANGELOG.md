# Changelog

All notable changes to `OpenQTO` are documented in this file.

## [1.0.0] - 2026-12-17

### Added
- **Deterministic 2D CAD & 3D OpenBIM Core (`openqto`)**: Unified `DXFAdapter` (`DWG`/`DXF` via `ODAFileConverter` or `LibreDWG` with streaming `AC1032` DXF byte sanitization, `1 mm` sagitta curve discretization, Mean-Girth double-line wall pairing, `XCLIP` polygon clipping, `*U` dynamic block resolution, and Arabic `cp1256`/SHX/visual-RTL text recovery) and `IFCAdapter` (`IFC2x3`, `IFC4`, `IFC4.3`, and federated multi-model 3D BRep mesh volume/area net of `IfcOpeningElement` voids).
- **Full Drawing Intelligence**: Automated extraction of spot levels, inferred storey deltas, reconstructed multi-column CAD schedules, structural grid intersections, room polygon containment, and `DIMLFAC` scale mismatch detection.
- **Visual Layer Disambiguator & Per-Quantity Visual Proofs**: High-contrast red-highlight overview and zoomed cluster PNG renders with spatial text/block proximity context plus per-quantity annotated visual proof PNGs.
- **Hard Engine Lock Gate & Dual Governance (`STRICT_EITL` / `DELEGATED_BEST_PRACTICES`)**: Cryptographic SHA-256 source/inspection binding, 100% layer accounting, MOM (`POMI`, `NRM2`, `CESMM4`, `CSI`, `LOCAL_EXACT`) opening deduction rules, and anti-hallucination evidence reference enforcement.
- **Pure Basic Black & White Dynamic Single-Sheet Excel Renderer**: Discipline-adaptive `DynamicSheetSpec`, hierarchical `Outline Grouping [+/-]`, live `=ROUND` and `=SUBTOTAL(9,...)` formulas, `#000000` monochrome typography (including hyperlinks), `#E5E5E5` light-grey table headers, zero color bloat, and tight dynamic row heights.
- **Cross-Platform Zero-Admin Bootstrappers & AI Agent Ecosystem**: User-space `scripts/bootstrap.sh` (Linux/macOS) and `scripts/bootstrap.ps1` (Windows), `openqto` CLI, `openqto-mcp` stdio MCP server, Claude Code plugin, and Gemini CLI / Antigravity extension.
