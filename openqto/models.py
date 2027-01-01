"""Canonical deterministic data models and EITL contracts for QTO Engine."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

DefectSeverity = Literal["BLOCKER", "HIGH", "MEDIUM", "INFO"]
LayerRoleHint = Literal["CANDIDATE_TAKEOFF", "CANDIDATE_ANNOTATION", "XREF_BACKGROUND", "AMBIGUOUS"]
LayerDisposition = Literal["MAPPED", "EXCLUDED", "DEFERRED"]
ViewType = Literal["PLAN", "ELEVATION", "SECTION", "DETAIL", "SCHEDULE", "MODEL_3D", "UNKNOWN"]
QuantityProvenance = Literal["Measured", "Calculated", "Estimated", "Unresolved"]
VALID_QUANTITY_PROVENANCES: tuple[QuantityProvenance, ...] = (
    "Measured",
    "Calculated",
    "Estimated",
    "Unresolved",
)
MeasurementMode = Literal[
    "raw_length",
    "paired_centerline_length",
    "closed_polygon_area",
    "hatch_area",
    "vertical_wall_area",
    "volume_extruded",
    "block_count",
    "entity_count",
    "electrical_device_drop",
    "electrical_section_riser",
    "electrical_circuit_wire",
    "unresolved_quarantine",
    "ifc_net_volume",
    "ifc_net_area",
    "ifc_length",
    "ifc_count",
]
ApprovalMode = Literal["STRICT_EITL", "DELEGATED_BEST_PRACTICES"]
VisualProofMode = Literal["embedded_summary", "per_zone_crops", "links_only"]

_DIRECTLY_MEASURED_MODES = frozenset(
    {
        "raw_length",
        "paired_centerline_length",
        "closed_polygon_area",
        "hatch_area",
        "block_count",
        "entity_count",
        "ifc_net_volume",
        "ifc_net_area",
        "ifc_length",
        "ifc_count",
    }
)
_CALCULATED_MODES = frozenset(
    {
        "vertical_wall_area",
        "volume_extruded",
        "electrical_device_drop",
        "electrical_section_riser",
    }
)


def classify_quantity_provenance(
    measurement_mode: str,
    *,
    is_unresolved: bool = False,
    metadata: dict[str, Any] | None = None,
) -> QuantityProvenance:
    """Deterministically classifies a takeoff item into Measured, Calculated, or Unresolved.

    Hard Policy Invariant (SIG-OQ-003 Decision #1 Option A): The engine NEVER emits 'Estimated'
    rows (Estimated is hard-locked to 0 rows across all OpenQTO outputs).
    """
    meta = metadata or {}
    mode = str(measurement_mode or "").strip()
    if is_unresolved or bool(meta.get("unresolved", False)) or mode == "unresolved_quarantine":
        return "Unresolved"
    if mode in _DIRECTLY_MEASURED_MODES:
        return "Measured"
    if mode in _CALCULATED_MODES:
        return "Calculated"
    if mode == "electrical_circuit_wire":
        cat = str(meta.get("electrical_category") or "").strip()
        fkind = str(meta.get("formula_kind") or "").strip()
        if (
            cat in ("Wire", "CPC / Earth", "Vertical Drops", "Risers")
            or fkind in ("wire_core_expansion", "linked_group_subtotal", "tail_param_ref", "device_drop", "section_riser")
            or bool(meta.get("has_linked_verticals", False))
            or bool(meta.get("include_tail", False))
        ):
            return "Calculated"
        return "Measured"
    return "Calculated"


def assert_zero_estimated_provenance(provenances: Sequence[str]) -> None:
    """Hard engine invariant proving 0 rows carry the 'Estimated' provenance tier."""
    for p in provenances:
        p_norm = str(p or "").strip()
        if p_norm not in VALID_QUANTITY_PROVENANCES:
            raise ValueError(f"Invalid quantity_provenance '{p_norm}'. Expected one of {VALID_QUANTITY_PROVENANCES}.")
        if p_norm == "Estimated":
            raise ValueError(
                "Engine invariant violation: 'Estimated' quantity_provenance is hard-locked to 0 rows "
                "(OpenQTO forbids silent estimation; flag missing geometry as 'Unresolved' with 0.00 quantity)."
            )


def build_quantity_provenance_summary(
    groups: Sequence[QTOGroupSummary],
    ledger_rows: Sequence[QTOEntityRow],
) -> dict[str, Any]:
    """Builds the canonical 4-tier provenance summary and enforces the zero-Estimated engine invariant."""
    assert_zero_estimated_provenance([g.quantity_provenance for g in groups])
    assert_zero_estimated_provenance([r.quantity_provenance for r in ledger_rows])

    summary: dict[str, Any] = {
        tier: {"groups": 0, "rows": 0, "net_qty_by_unit": {}}
        for tier in VALID_QUANTITY_PROVENANCES
    }
    for grp in groups:
        t = grp.quantity_provenance
        entry = summary[t]
        entry["groups"] += 1
        u = str(grp.unit or "").strip()
        if u:
            prev = float(entry["net_qty_by_unit"].get(u, 0.0))
            entry["net_qty_by_unit"][u] = round(prev + float(grp.net_total or 0.0), 4)
    for row in ledger_rows:
        summary[row.quantity_provenance]["rows"] += 1
    return summary


class EITLGateError(RuntimeError):
    """Raised when the deterministic engine blocks execution due to an EITL contract violation."""

    def __init__(self, code: str, message: str, violations: list[str] | None = None) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.violations = violations or []

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "LOCKED",
            "error_code": self.code,
            "message": self.message,
            "violations": self.violations,
        }


@dataclass
class BBox2D:
    min_x: float
    min_y: float
    max_x: float
    max_y: float

    @property
    def width(self) -> float:
        return max(0.0, self.max_x - self.min_x)

    @property
    def height(self) -> float:
        return max(0.0, self.max_y - self.min_y)

    def to_list(self) -> list[float]:
        return [round(self.min_x, 4), round(self.min_y, 4), round(self.max_x, 4), round(self.max_y, 4)]


@dataclass
class DefectItem:
    code: str
    severity: DefectSeverity
    category: str
    message: str
    layer_or_class: str = ""
    entity_ids: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass
class ViewCluster:
    view_id: str
    view_type: ViewType
    title: str
    bbox: list[float]
    entity_count: int
    detected_from: str  # "viewport", "title_frame", "spatial_cluster", "ifc_storey", "pdf_page", "pdf_viewport"
    evidence_texts: list[str] = field(default_factory=list)
    page_index: int | None = None
    source_file: str = ""
    sheet_role: str = ""
    stated_scale: str = ""
    verified_scale_to_m: float | None = None
    is_nts: bool = False
    calibration_evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class SpotLevelItem:
    raw_text: str
    elevation_value: float
    level_tag: str  # FFL, SSL, TOS, BOS, IL, GL, DATUM
    position: list[float]
    view_id: str = ""
    layer: str = ""
    source_file: str = ""
    ref_id: str = ""


@dataclass
class ExtractedSchedule:
    schedule_id: str
    title: str
    schedule_type: str  # DOOR_WINDOW, FINISH, STRUCTURAL, ELECTRICAL_DB, MEP, GENERIC
    headers: list[str]
    rows: list[dict[str, str]]
    bbox: list[float]
    source_kind: str  # ACAD_TABLE, GRID_LINES_TEXT, PDF_VECTOR_GRID, PDF_BORDERLESS_TABLE
    source_file: str = ""
    ref_id: str = ""
    electrical_circuits: list[dict[str, Any]] = field(default_factory=list)
    unparsed_rows: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ReferenceFileRecord:
    ref_id: str
    file_path: str
    file_name: str
    source_format: str
    sha256: str
    views: list[dict[str, Any]] = field(default_factory=list)
    spot_levels_count: int = 0
    level_deltas_count: int = 0
    schedules_count: int = 0
    defects: list[DefectItem] = field(default_factory=list)


@dataclass
class GridAxisSystem:
    vertical_axes: list[dict[str, Any]] = field(default_factory=list)   # [{"label": "A", "x": 0.0}, ...]
    horizontal_axes: list[dict[str, Any]] = field(default_factory=list) # [{"label": "1", "y": 0.0}, ...]


@dataclass
class RoomZoneItem:
    room_id: str
    name: str
    bbox: list[float]
    area_raw: float
    perimeter_raw: float
    centroid: list[float]
    layer: str = ""


@dataclass
class DimensionSanityItem:
    handle: str
    layer: str
    displayed_value: float
    measured_distance: float
    ratio: float
    is_mismatch: bool


@dataclass
class DrawingIntelligence:
    spot_levels: list[SpotLevelItem] = field(default_factory=list)
    inferred_level_deltas: list[dict[str, Any]] = field(default_factory=list)
    schedules: list[ExtractedSchedule] = field(default_factory=list)
    grid_system: GridAxisSystem = field(default_factory=GridAxisSystem)
    rooms: list[RoomZoneItem] = field(default_factory=list)
    inline_callouts: list[dict[str, Any]] = field(default_factory=list)
    dimension_checks: list[DimensionSanityItem] = field(default_factory=list)
    unit_evidence: dict[str, Any] = field(default_factory=dict)
    pdf_calibration: dict[str, Any] = field(default_factory=dict)
    block_attributes: list[dict[str, Any]] = field(default_factory=list)
    electrical_pdf_discovery: dict[str, Any] = field(default_factory=dict)


@dataclass
class LayerOrClassProfile:
    name: str
    source_kind: Literal["DXF_LAYER", "IFC_CLASS_TYPE", "PDF_OCG_LAYER", "PDF_STYLE_CLUSTER", "PDF_RASTER_CLASS"]
    entity_count: int
    entity_types: dict[str, int]
    suggested_role: LayerRoleHint
    is_xref: bool = False
    is_frozen_or_off: bool = False
    closed_polyline_count: int = 0
    open_polyline_count: int = 0
    hatch_count: int = 0
    block_names: dict[str, int] = field(default_factory=dict)
    parallel_pair_ratio: float = 0.0
    estimated_wall_thicknesses_raw: list[float] = field(default_factory=list)
    length_stats_raw: dict[str, float] = field(default_factory=dict)
    area_stats_raw: dict[str, float] = field(default_factory=dict)
    sample_nearby_texts: list[str] = field(default_factory=list)
    storeys: list[str] = field(default_factory=list)
    has_qto_pset: bool = False
    confidence_tier: str = ""
    tolerance_pct: float | None = None
    style_signature: str = ""
    block_attribute_samples: dict[str, list[dict[str, str]]] = field(default_factory=dict)


@dataclass
class CanonicalInspection:
    inspection_id: str
    engine_version: str
    source_format: Literal["DWG", "DXF", "IFC", "IFC_FEDERATED", "PDF", "PDF_PACKET"]
    source_files: list[str]
    source_sha256: str
    conversion_info: dict[str, Any]
    header_units: dict[str, Any]
    extents_bbox: list[float]
    total_entities: int
    views: list[ViewCluster]
    xrefs: list[dict[str, Any]]
    layers_or_classes: list[LayerOrClassProfile]
    defects: list[DefectItem]
    intelligence: DrawingIntelligence
    encoding_stats: dict[str, Any] = field(default_factory=dict)
    reference_files: list[ReferenceFileRecord] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class QTOEntityRow:
    row_id: str
    group_key: str
    group_title: str
    code: str
    discipline: str
    location_storey: str
    grid_ref: str
    room_ref: str
    layer_or_class: str
    entity_handle_or_id: str
    entity_type: str
    measurement_mode: str
    count: float
    length_m: float
    width_or_thk_m: float
    height_m: float
    gross_qty: float
    deduction_qty: float
    net_qty: float
    unit: str
    dimension_source: str
    decision_source: str
    bbox_m: list[float] = field(default_factory=list)
    proof_image_rel: str = ""
    notes: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    quantity_provenance: QuantityProvenance = "Measured"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class QTOGroupSummary:
    group_key: str
    code: str
    title: str
    discipline: str
    location_storey: str
    layer_or_class: str
    measurement_mode: str
    unit: str
    item_count: int
    gross_total: float
    deduction_total: float
    net_total: float
    dimension_source: str
    decision_source: str
    proof_images: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    quantity_provenance: QuantityProvenance = "Measured"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class QTOPlanSection:
    plan_id: str
    title: str
    tab_name: str
    proof_subdir: str = ""
    floor_multiplier: float = 1.0
    view_id: str = ""
    region_bbox: list[float] = field(default_factory=list)
    unit_scale_to_m: float | None = None
    groups: list[QTOGroupSummary] = field(default_factory=list)
    ledger_rows: list[QTOEntityRow] = field(default_factory=list)
    quarantined_defects: list[DefectItem] = field(default_factory=list)
    excluded_layers: list[str] = field(default_factory=list)
    deferred_layers: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class QTOResult:
    calculation_id: str
    source_files: list[str]
    source_sha256: str
    inspection_sha256: str
    mom_standard: str
    mom_rules_applied: dict[str, Any]
    coding_system: str
    approval_mode: ApprovalMode
    unit_scale_to_m: float
    groups: list[QTOGroupSummary]
    ledger_rows: list[QTOEntityRow]
    quarantined_defects: list[DefectItem]
    excluded_layers: list[str]
    deferred_layers: list[str]
    audit_metadata: dict[str, Any] = field(default_factory=dict)
    plan_sections: list[QTOPlanSection] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_inspection_hash(inspection_dict: dict[str, Any]) -> str:
    """Computes a canonical SHA-256 digest of an inspection JSON payload covering layers, views, defects, and intelligence."""
    payload: dict[str, Any] = {
        "inspection_id": inspection_dict.get("inspection_id"),
        "source_sha256": inspection_dict.get("source_sha256"),
        "layers": [layer.get("name") for layer in inspection_dict.get("layers_or_classes", []) if isinstance(layer, dict)],
        "views": inspection_dict.get("views") or [],
        "defects": inspection_dict.get("defects") or [],
        "intelligence": inspection_dict.get("intelligence") or {},
    }
    ref_files = inspection_dict.get("reference_files") or []
    if ref_files:
        payload["reference_sha256s"] = [str(rf.get("sha256", "")) for rf in ref_files if isinstance(rf, dict)]
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
