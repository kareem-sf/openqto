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

## 2. AI-Authored `sheet_spec.json` (`DynamicSheetSpec`)

Available field keys in `AVAILABLE_FIELD_META`:
`row_id`, `code`, `discipline`, `location_storey`, `grid_ref`, `room_ref`, `group_title`, `layer_or_class`, `entity_handle_or_id`, `entity_type`, `count`, `length_m`, `width_or_thk_m`, `height_m`, `gross_qty`, `deduction_qty`, `net_qty`, `unit`, `dimension_source`, `decision_source`, `notes`, `proof_link`, `proof_preview`.

```json
{
  "sheet_title": "QTO_Architectural",
  "rtl": true,
  "banner_title": "دفتر الحصر الهندسي (QTO) - الدور الأرضي",
  "banner_subtitle": "معيار القياس: POMI | معامل الوحدة: 0.001 (مم إلى متر) | نظام التكويد: CSI MasterFormat",
  "header_cards": [
    {"label": "معيار القياس (MOM)", "value": "POMI"},
    {"label": "نظام التكويد", "value": "CSI MasterFormat"},
    {"label": "وضع الاعتماد", "value": "EITL Approved"},
    {"label": "حالة التدقيق", "value": "100% Live Formulas"}
  ],
  "collapse_detail_rows": false,
  "columns": [
    {"field": "code", "label": "كود البند"},
    {"field": "location_storey", "label": "الدور / المنطقة"},
    {"field": "grid_ref", "label": "المحاور"},
    {"field": "room_ref", "label": "الفراغ / الغرفة"},
    {"field": "group_title", "label": "بيان العنصر المحصور"},
    {"field": "entity_handle_or_id", "label": "معرف الكيان Handle"},
    {"field": "count", "label": "العدد"},
    {"field": "length_m", "label": "الطول (م)"},
    {"field": "height_m", "label": "الارتفاع (م)"},
    {"field": "gross_qty", "label": "الإجمالي Gross"},
    {"field": "deduction_qty", "label": "خصم الفتحات"},
    {"field": "net_qty", "label": "الصافي Net"},
    {"field": "unit", "label": "الوحدة"},
    {"field": "dimension_source", "label": "مصدر البعد والقاعدة"},
    {"field": "proof_link", "label": "رابط الصورة الكاملة"},
    {"field": "proof_preview", "label": "الإثبات البصري"}
  ]
}
```
