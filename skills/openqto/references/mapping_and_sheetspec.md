# Mapping Contract & Dynamic SheetSpec Reference

## 1. Approved `mapping.json` Schema

```json
{
  "inspection_id": "INSP-A1B2C3D4E5F6",
  "source_sha256": "<exact_64_char_sha256_from_inspection>",
  "unit_scale_to_m": 0.001,
  "mom_standard": "POMI",
  "mom_overrides": {
    "min_wall_opening_deduction_m2": 0.50
  },
  "coding_system": "CSI_MASTERFORMAT",
  "visual_proof_mode": "embedded_summary",
  "acknowledge_missing_xrefs": true,
  "active_view_ids": ["MODEL_MAIN"],
  "snap_gap_tolerance_m": 0.005,
  "deduplicate_collinear_overlaps": true,
  "approval": {
    "status": "APPROVED",
    "mode": "STRICT_EITL",
    "authorized_by": "Lead QS Engineer",
    "confirmation_statement": "APPROVED after reviewing inspection report and MOM rules"
  },
  "opening_schedule": {
    "D1": {"width_m": 0.90, "height_m": 2.20},
    "W1": {"width_m": 1.50, "height_m": 1.20}
  },
  "dispositions": {
    "A-WALL": {
      "status": "MAPPED",
      "code": "04 22 00",
      "title": "200mm CMU Walls",
      "discipline": "Architectural",
      "location": "Ground Floor",
      "measurement_mode": "vertical_wall_area",
      "double_line_wall": true,
      "height_m": 3.40,
      "dimension_source": "Section A-A Spot Levels (+3.85 to +0.45)",
      "dimension_evidence_ref": "LEVEL_DELTA:0.45->3.85",
      "decision_source": "Engineer Confirmed (EITL)"
    },
    "A-DOOR": {
      "status": "MAPPED",
      "code": "08 11 00",
      "title": "Single & Double Doors",
      "discipline": "Architectural",
      "location": "Ground Floor",
      "measurement_mode": "block_count",
      "dimension_source": "Door Schedule SCHED_1"
    },
    "A-DIMS": {
      "status": "EXCLUDED"
    },
    "E-POWR": {
      "status": "DEFERRED"
    }
  }
}
```

## 2. Multi-Plan / Multi-Floor `mapping.json` (`plans` Array)

When a CAD drawing contains multiple floor plans or views in Model Space (detected automatically in `inspection.views`), **NEVER run `calculate` separately into scattered folders**. Instead, define all building plans bottom-up inside ONE `mapping.json` using the `plans` array:

```json
{
  "inspection_id": "INSP-A1B2C3D4E5F6",
  "source_sha256": "<exact_64_char_sha256_from_inspection>",
  "unit_scale_to_m": 1.0,
  "mom_standard": "POMI",
  "coding_system": "CSI_MASTERFORMAT",
  "visual_proof_mode": "embedded_summary",
  "snap_gap_tolerance_m": 0.005,
  "deduplicate_collinear_overlaps": true,
  "approval": {
    "status": "APPROVED",
    "mode": "DELEGATED_BEST_PRACTICES",
    "authorized_by": "Lead QS Engineer",
    "confirmation_statement": "APPROVED"
  },
  "dispositions": {
    "Axis": {"status": "EXCLUDED"},
    "Text": {"status": "EXCLUDED"},
    "Banda": {"status": "EXCLUDED"}
  },
  "plans": [
    {
      "plan_id": "01_Foundations",
      "title": "الأساسات والسملات",
      "tab_name": "01_الأساسات",
      "view_id": "VIEW_1",
      "floor_multiplier": 1,
      "dispositions": {
        "Column": {"status": "MAPPED", "code": "03 30 01", "title": "رقاب الأعمدة", "discipline": "إنشائي", "measurement_mode": "closed_polygon_area"},
        "Smells": {"status": "MAPPED", "code": "03 30 02", "title": "السملات", "discipline": "إنشائي", "measurement_mode": "paired_centerline_length", "double_line_wall": true},
        "Footing": {"status": "DEFERRED"}
      }
    },
    {
      "plan_id": "02_Ground_Floor",
      "title": "الدور الأرضي",
      "tab_name": "02_الدور_الأرضي",
      "view_id": "VIEW_8",
      "floor_multiplier": 1,
      "dispositions": {
        "Colom": {"status": "MAPPED", "code": "03 30 11", "title": "أعمدة الدور الأرضي", "discipline": "إنشائي", "measurement_mode": "closed_polygon_area"},
        "Wall": {"status": "MAPPED", "code": "04 22 01", "title": "حوائط الدور الأرضي", "discipline": "معماري", "measurement_mode": "paired_centerline_length", "double_line_wall": true}
      }
    },
    {
      "plan_id": "03_Typical_Floor",
      "title": "الدور المتكرر",
      "tab_name": "03_الدور_المتكرر",
      "view_id": "VIEW_7",
      "floor_multiplier": 1,
      "dispositions": {
        "Colom": {"status": "MAPPED", "code": "03 30 12", "title": "أعمدة الدور المتكرر", "discipline": "إنشائي", "measurement_mode": "closed_polygon_area"},
        "Wall": {"status": "MAPPED", "code": "04 22 02", "title": "حوائط الدور المتكرر", "discipline": "معماري", "measurement_mode": "paired_centerline_length", "double_line_wall": true}
      }
    }
  ]
}
```

- **Bottom-Up Order**: Order `plans` from Foundations -> Ground -> Typical -> Roof/Services. Within each tab, OpenQTO automatically sorts groups by discipline (Structural -> Architectural -> MEP -> General).
- **100% Accounting**: Top-level `dispositions` act as defaults inherited by every plan (ideal for shared excluded/background layers); per-plan `dispositions` override only the layers active on that plan. Every inspected layer must be accounted for across top-level + plans.
- **Floor Multiplier**: Set `floor_multiplier` (`1` by default, or the confirmed count of typical floors). On Tab 1 (`Summary` / `ملخص_الحصر`), OpenQTO writes live cross-sheet links (`='03_الدور_المتكرر'!H5`), an editable Floors column, `=ROUND(PerFloor*Floors,3)` totals, and a `=SUMIFS` consolidated building rollup.
- **Clean Delivery Folder**: Always target ONE clean folder `QTO_<DrawingName>/` (`--out-dir QTO_<DrawingName>`) containing strictly `QTO_Takeoff.xlsx`, `QTO_Package.zip`, and `proofs/` (with ordered per-plan subfolders `proofs/01_Foundations/`, `proofs/02_Ground_Floor/`, ... for multi-plan runs, or flat `proofs/` for single-plan runs). Place intermediate `inspection.json`, `mapping.json`, `cache/`, and `previews/` inside `QTO_<DrawingName>/.openqto_work/`.

## 2B. PDF Scale Calibration, Mixed-Scale Packets & Quarantine Fields

PDF drawings use upright paper millimeters (`paper_mm`) as their internal coordinate basis, so scale `1:100` corresponds to `unit_scale_to_m: 0.100`, `1:50` to `0.050`, `1:200` to `0.200`, and Imperial `1/4" = 1'-0"` (`1:48`) to `0.048`.

- **Per-Plan Mixed Scales**: Inside `plans[]`, each plan/viewport may specify its own `unit_scale_to_m` (for example, `0.050` for a `1:50` foundation sheet and `0.100` for a `1:100` floor plan in the same packet or same page).
- **Multi-PDF Packets (`PDF_PACKET`)**: Pass multiple PDFs together to `inspect`, `validate`, and `calculate` (for example, architectural floor plans plus a separate door/window schedule PDF).
- **Scale Mismatch Acknowledgment**: When `inspect` flags `PDF_SCALE_MISMATCH` (such as an A1 `1:100` sheet reduced to A3 = true `1:200`), set `unit_scale_to_m` to the verified scale and include `"acknowledge_scale_mismatch": true` (or `"scale_evidence_ref"` from `inspection.intelligence.pdf_calibration.verified_evidence_refs`).
- **Manual Two-Point Engineer Calibration (`calibration_anchors`)**: For uncalibrated scans or vector PDFs lacking a scale bar or readable dimensions, add `calibration_anchors` at top-level or inside a `plans[]` entry after the engineer confirms one known bay/wall length:

```json
"calibration_anchors": [
  {
    "p1_mm": [45.0, 62.0],
    "p2_mm": [165.0, 62.0],
    "real_length_m": 12.0,
    "label": "Grid A-C Bay (12.00 m)"
  }
]
```

- **Hard Quarantine & NTS Locks**: Views marked `is_nts: true` (`E_PDF_NTS_BLOCKED`) and low-DPI/occluded scans (`E_PDF_RASTER_QUARANTINED`) cannot be mapped for scaled geometric takeoffs; mark them `EXCLUDED` or `DEFERRED`.

## 3. AI-Authored `sheet_spec.json` (`DynamicSheetSpec`)

Available field keys in `AVAILABLE_FIELD_META`:
`row_id`, `code`, `discipline`, `location_storey`, `grid_ref`, `room_ref`, `group_title`, `layer_or_class`, `entity_handle_or_id`, `entity_type`, `count`, `length_m`, `width_or_thk_m`, `height_m`, `gross_qty`, `deduction_qty`, `net_qty`, `unit`, `dimension_source`, `decision_source`, `notes`, `proof_link`.

```json
{
  "sheet_title": "QTO_Architectural",
  "rtl": true,
  "banner_title": "حصر الكميات - الدور الأرضي",
  "collapse_detail_rows": false,
  "columns": [
    {"field": "code", "label": "الكود"},
    {"field": "discipline", "label": "التخصص"},
    {"field": "group_title", "label": "بيان البند"},
    {"field": "count", "label": "العدد"},
    {"field": "length_m", "label": "الطول (م)"},
    {"field": "height_m", "label": "الارتفاع (م)"},
    {"field": "net_qty", "label": "الكمية الصافية"},
    {"field": "unit", "label": "الوحدة"},
    {"field": "proof_link", "label": "الإثبات"}
  ]
}
```

- Keep `banner_title` short and natural (never put metadata strings, vertical pipe separators, or em-dashes in headers or item titles). All measurement standard, unit, and drafting notes are rendered cleanly in the bottom `Notes` / `ملاحظات` section automatically.
