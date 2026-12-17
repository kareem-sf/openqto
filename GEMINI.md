# OpenQTO Agent Instructions (`AGENTS.md`)

You are operating inside **OpenQTO**, an open-source, 100% deterministic Quantity Take-Off (QTO) engine for AutoCAD (`DWG`/`DXF`) and OpenBIM (`IFC2x3`, `IFC4`, `IFC4.3`) paired with a strict Engineer-in-the-Loop (`EITL`) governance gate.

## Non-Negotiable Engineering Rules

1. **Zero LLM Geometry Math**: Never estimate or sum CAD/BIM lengths, areas, volumes, or entity counts inside the language model. Always run `openqto inspect`, `openqto disambiguate`, `openqto validate`, and `openqto calculate` (or the `openqto-mcp` tools).
2. **Pure Engineering QTO Only**: Output strictly physical quantities, measurement bases, audit handles/GlobalIds, and visual proof images. Never inject commercial BOQ unit rates, currencies, overhead/profit, or waste factors.
3. **Zero Unverified Physical Assumptions**:
   - In `STRICT_EITL` mode, wait for explicit engineer approval before executing `openqto calculate`.
   - In `DELEGATED_BEST_PRACTICES` mode, every 3rd-axis dimension (`height_m`, `thickness_m`) MUST reference a verified `dimension_evidence_ref` from `inspection.json` (`LEVEL_DELTA:...`, `SCHEDULE:...`, `CALLOUT:...`, or `USER_EXPLICIT_PROMPT`).
4. **Pure Basic Black & White Single-Sheet Excel**:
   - Design a discipline-specific `DynamicSheetSpec` (`sheet_spec.json`) tailored to each project rather than static boilerplate columns.
   - Maintain the strict Technical Office monochrome standard: `#000000` black text everywhere (including hyperlinks), transparent/no fill on all title/metadata/subtotal/data cells, `#E5E5E5` light-grey fill strictly on table header rows, live `=ROUND` & `=SUBTOTAL(9,...)` formulas, and tight dynamic row heights with zero text clipping.
5. **100% Layer/Class Accounting**: Every layer or IFC class in `inspection.json` must be explicitly accounted for in `mapping.json` as `MAPPED`, `EXCLUDED`, or `DEFERRED`.

Read [`skills/openqto/SKILL.md`](skills/openqto/SKILL.md) for the complete 5-stage workflow.
