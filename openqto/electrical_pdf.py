"""Flattened-PDF Electrical Symbol Discovery, Type-Tag Fusion, Exploded-Dash Stitching & Drawn Circuit Graph Tracing.

Implements OpenQTO Phase 2B on top of v0.0.8's foreground-priority PDF vector stream and 6-check
Pre-Delivery Electrical Validation Gate (zero schema rewrite, zero silent estimation):
- Clean columnar/typed stroke & segment seams (ready for future native Rust extraction)
- Rotation- and translation-invariant flattened-PDF symbol clustering (0 / 90 / +-45 / arbitrary angles)
- Dual-mode discovery: Legend-Anchored (--ref Legend) + Legend-Less numbered visual gallery confirmation
- Co-located fixture type-code text tag fusion (splits identical-geometry variants like D01 vs D02 vs D03)
- Periodic smooth-curvature exploded-dash emergency arc stitching (exact continuous arc length)
- Single-layer drawn circuit graph tracing with crossing separation and AMBIGUOUS_CIRCUIT_ASSIGNMENT quarantine
- Zone-assisted multi-DB short circuit-tag proposals with engineer confirmation & boundary quarantine
- Strict HOMERUN_NOT_DRAWN flag-only policy (0.00 m added, Estimated = 0 rows, zero ESTIMATED_ROUTE column)
"""

from __future__ import annotations

import functools
import math
import re
from array import array
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from ._geom_compat import LineString, Point, box
from .geometry_ops import ExtractedGeomItem
from .intelligence import DecodedTextEntity
from .models import ExtractedSchedule

# ---------------------------------------------------------------------------
# Electrical Tag Patterns (Strictly Anonymized / Generic Engineering Syntax)
# ---------------------------------------------------------------------------

# Explicit <circuit>/<DB> or <DB>/<circuit> tag: "3B/EDB-GF-02", "8R/DB-GF-01", "DB-1/C3", "C-01/DB-GF-01", "1R/EM-DB"
_PANEL_TOK_RE_STR = (
    r"(?:(?:N|E|EM|L|P|S|M|CB)[-_]?(?:L?DB|CBS|SMDB|MDB|PNL|LP|PP)"
    r"|(?:DB|CBS|SMDB|MDB|PNL|LP|PP))(?:[-_]?[A-Z0-9]+)*"
)
EXPLICIT_CKT_DB_RE = re.compile(
    rf"^(?:([A-Z]{{0,3}}[-_]?\d{{1,3}}\s*[RYB]?)\s*/\s*({_PANEL_TOK_RE_STR})"
    rf"|({_PANEL_TOK_RE_STR})\s*/\s*([A-Z]{{0,3}}[-_]?\d{{1,3}}\s*[RYB]?))$",
    re.IGNORECASE,
)

# Short circuit tag: "1R", "4B", "12Y", "C1", "C-04", "CKT-2", "L1-1R"
SHORT_CKT_TAG_RE = re.compile(
    r"^(?:(\d{1,2})\s*([RYB])|(?:CKT|CIR|C)[-_]?(\d{1,2}[RYB]?)|L\d+[-_]C?(\d{1,2}[RYB]?))$",
    re.IGNORECASE,
)

# Standalone DB panel callout: "DB-GF-01", "EDB-GF-01", "EM-DB", "EM-DB-01", "NDB-01", "CBS-01", "LDB-GF-01"
DB_PANEL_CALLOUT_RE = re.compile(
    r"\b("
    r"(?:N|E|EM|L|P|S|M|CB)[-](?:L?DB|LP|PP|PNL)(?:[-][A-Z0-9]+)*"
    r"|(?:N|E|EM|L|P|S|M|C)?(?:L?DB|CBS|SMDB|MDB|PNL|LP|PP)[-][A-Z0-9]+(?:[-][A-Z0-9]+)*"
    r")\b",
    re.IGNORECASE,
)

# Luminaire / electrical fixture type-code tag: "L01", "L02", "D01"-"D04", "HB2", "F01", "SP01", "P01", "PB", "E01", "EM1", "EX1", "W01"
FIXTURE_TYPE_CODE_RE = re.compile(
    r"^(?:L\d{1,2}[A-Z]?|D\d{1,2}[A-Z]?|F\d{1,2}[A-Z]?|HB\d{1,2}[A-Z]?|SP\d{1,2}[A-Z]?|"
    r"P\d{1,2}[A-Z]?|PB\d?|E\d{1,2}[A-Z]?|EM\d{1,2}[A-Z]?|EX\d{1,2}[A-Z]?|"
    r"W\d{1,2}[A-Z]?|B\d{1,2}[A-Z]?|FL\d{1,2}[A-Z]?|DL\d{1,2}[A-Z]?|SL\d{1,2}[A-Z]?|"
    r"T\d{1,2}[A-Z]?|X\d{1,2}[A-Z]?|LT\d{1,2}[A-Z]?)$",
    re.IGNORECASE,
)

# Room / architectural code exclusion (never treat "GR-064", "ST-10", "RM-101" as luminaire tags)
ROOM_CODE_RE = re.compile(
    r"^(?:GR|GF|FF|SF|BF|RF|ST|RM|WC|CL|EL|ME|CH|SH|BR|KT|LV|CR)[-_]?\d{1,4}[A-Z]?$",
    re.IGNORECASE,
)

CONDUIT_STUB_RE = re.compile(
    r"(?:\bCON(?:DUIT|\.?D\.?)?\s*(?:UP|DN|DOWN|TO\s+FLOOR|CONT\.?)\b|\bTO\s+(?:UPPER|LOWER|NEXT)\s+FLOOR\b|ماسورة\s+(?:صاعدة|هابطة))",
    re.IGNORECASE,
)

ELECTRICAL_CUE_RE = re.compile(
    r"(?:\b(?:N|E|EM|L|P|S|M|CB)[-_](?:L?DB|LP|PP|PNL)(?:[-_][A-Z0-9]+)*\b|"
    r"\b(?:E?N?L?DB|EMDB|SMDB|MDB|CBS)[-_][A-Z0-9]+|"
    r"\b\d{1,2}[RYB]\s*/\s*(?:(?:EM|E|N|L)[-_]?DB|CBS)|"
    r"\b(?:LIGHTING|LUMINAIRE|ELECTRICAL|SWITCHBOARD|PANELBOARD|CONDUIT\s+UP)\b|"
    r"إنارة|لوحة\s+توزيع|كهرباء)",
    re.IGNORECASE,
)

_SWITCH_TYPE_CODES = frozenset({"S", "S1", "S2", "S3", "SW", "2W", "PB", "PB1", "PB2", "DIM", "OS", "MS"})
_EMERGENCY_DB_RE = re.compile(
    r"(?:\bE(?:M)?[-_]?(?:L?DB|LP|PNL)\b|^E(?:M)?[-_]?(?:L?DB|LP|PNL)[-_]|EMERGENCY|طوارئ)",
    re.IGNORECASE,
)
_CBS_DB_RE = re.compile(r"(?:\bCBS\b|CENTRAL\s*BATT|بطارية\s*مركزية)", re.IGNORECASE)
_SELF_CONTAINED_RE = re.compile(
    r"(?:self[\s\-]*contained|integral\s+batt|built[\s\-]*in\s+batt|internal\s+batt|battery\s+pack|"
    r"3\s*hr\s*batt|maintained\s+emerg|non[\s\-]*maintained|بطارية\s*مدمجة|ذاتي\s*التغذية)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Columnar & Typed Data Structures (Future Rust FFI Seam)
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class StrokeSegmentTable:
    """Compact columnar representation of foreground line/polyline segments (zero-dict seam for native kernels)."""

    x0: array  # 'd'
    y0: array  # 'd'
    x1: array  # 'd'
    y1: array  # 'd'
    length: array  # 'd'
    lw_mm: array  # 'd'
    item_idx: array  # 'I'
    is_dashed_op: array  # 'B'
    is_dark: array  # 'B'
    color_id: array  # 'I'
    color_table: list[str]

    @property
    def count(self) -> int:
        return len(self.x0)


@dataclass(slots=True)
class SymbolDescriptor:
    """Rotation- and translation-invariant geometric descriptor computed in PCA principal-axis coordinates."""

    major_mm: float
    minor_mm: float
    aspect: float
    stroke_count: int
    closed_loop_count: int
    total_stroke_len_mm: float
    filled_area_mm2: float
    radial_cv: float
    lw_bin_mm: float
    is_solid_filled: bool
    has_cross_diagonals: bool
    angle_deg: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "major_mm": round(self.major_mm, 3),
            "minor_mm": round(self.minor_mm, 3),
            "aspect": round(self.aspect, 3),
            "stroke_count": self.stroke_count,
            "closed_loop_count": self.closed_loop_count,
            "total_stroke_len_mm": round(self.total_stroke_len_mm, 3),
            "filled_area_mm2": round(self.filled_area_mm2, 3),
            "radial_cv": round(self.radial_cv, 3),
            "lw_bin_mm": round(self.lw_bin_mm, 2),
            "is_solid_filled": self.is_solid_filled,
            "has_cross_diagonals": self.has_cross_diagonals,
            "angle_deg": round(self.angle_deg, 1),
        }


@dataclass
class DiscoveredSymbolInstance:
    instance_id: str
    cluster_id: str
    label: str
    type_code: str
    is_switch: bool
    is_panel: bool
    centroid_mm: tuple[float, float]
    bbox_mm: tuple[float, float, float, float]
    rotation_deg: float
    descriptor: SymbolDescriptor
    item_handles: list[str] = field(default_factory=list)
    bound_circuit_id: str = ""
    legend_description: str = ""
    electrical_system_hint: str = ""
    self_contained_emergency: bool = False


@dataclass
class DiscoveredSymbolCluster:
    cluster_id: str
    cluster_no: int
    label: str
    type_code: str
    count: int
    is_switch: bool
    is_panel: bool
    discovery_mode: str  # "LEGEND_ANCHORED" | "VISUAL_GALLERY"
    legend_description: str = ""
    electrical_system_hint: str = ""
    self_contained_emergency: bool = False
    rotation_angles_deg: list[float] = field(default_factory=list)
    representative_descriptor: SymbolDescriptor | None = None
    instance_ids: list[str] = field(default_factory=list)
    sample_bboxes_mm: list[list[float]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "cluster_no": self.cluster_no,
            "label": self.label,
            "type_code": self.type_code,
            "count": self.count,
            "is_switch": self.is_switch,
            "is_panel": self.is_panel,
            "discovery_mode": self.discovery_mode,
            "legend_description": self.legend_description,
            "electrical_system_hint": self.electrical_system_hint,
            "self_contained_emergency": self.self_contained_emergency,
            "rotation_angles_deg": self.rotation_angles_deg,
            "representative_descriptor": self.representative_descriptor.to_dict() if self.representative_descriptor else None,
            "sample_bboxes_mm": self.sample_bboxes_mm[:8],
        }


@dataclass
class HomerunArrowhead:
    arrow_id: str
    tip_mm: tuple[float, float]
    tail_mm: tuple[float, float]
    centroid_mm: tuple[float, float]
    dir_xy: tuple[float, float]
    area_mm2: float
    bbox_mm: tuple[float, float, float, float]
    is_dark_emergency_fill: bool
    item_handle: str
    nearby_tag_text: str = ""
    nearby_tag_pos_mm: tuple[float, float] | None = None


@dataclass
class LogicalWireEdge:
    edge_id: str
    wire_style: str  # "SOLID" | "DASHED"
    points_mm: list[tuple[float, float]]
    length_mm: float
    dash_count: int
    source_handles: list[str]
    layer_name: str
    lw_mm: float = 0.20

    @property
    def start_mm(self) -> tuple[float, float]:
        return self.points_mm[0]

    @property
    def end_mm(self) -> tuple[float, float]:
        return self.points_mm[-1]

    def to_linestring(self) -> LineString:
        return LineString(self.points_mm)


@dataclass
class DBZoneProposal:
    zone_id: str
    label: str
    proposed_normal_db: str
    proposed_emergency_db: str
    proposed_cbs_db: str
    anchor_count: int
    centroid_mm: tuple[float, float]
    bbox_mm: tuple[float, float, float, float]
    confidence: str = "HIGH"

    def to_dict(self) -> dict[str, Any]:
        return {
            "zone_id": self.zone_id,
            "label": self.label,
            "proposed_normal_db": self.proposed_normal_db,
            "proposed_emergency_db": self.proposed_emergency_db,
            "proposed_cbs_db": self.proposed_cbs_db,
            "anchor_count": self.anchor_count,
            "centroid_mm": [round(self.centroid_mm[0], 2), round(self.centroid_mm[1], 2)],
            "bbox_mm": [round(v, 2) for v in self.bbox_mm],
            "confidence": self.confidence,
        }


@dataclass
class TracedCircuitRecord:
    circuit_id: str
    raw_tag: str
    panel_id: str
    circuit_no: str
    zone_id: str
    binding_status: str  # EXPLICIT_DB | ZONE_CONFIRMED | ZONE_PROPOSED_UNCONFIRMED | SINGLE_DB_INFERRED | AMBIGUOUS_BOUNDARY | UNLINKED
    wire_style: str  # SOLID | DASHED | MIXED
    electrical_system_hint: str  # Normal | Emergency | CBS | Uncategorized
    drawn_length_mm: float
    drawn_length_m: float
    fixture_count: int
    switch_count: int
    fixture_ids: list[str] = field(default_factory=list)
    switch_ids: list[str] = field(default_factory=list)
    fixture_type_counts: dict[str, int] = field(default_factory=dict)
    edge_ids: list[str] = field(default_factory=list)
    has_homerun_arrow: bool = False
    homerun_pos_mm: list[float] | None = None
    has_conduit_up_stub: bool = False
    conduit_up_pos_mm: list[float] | None = None
    is_ambiguous: bool = False
    ambiguity_reason: str = ""
    conflicting_tags: list[str] = field(default_factory=list)
    junction_pos_mm: list[float] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "circuit_id": self.circuit_id,
            "raw_tag": self.raw_tag,
            "panel_id": self.panel_id,
            "circuit_no": self.circuit_no,
            "zone_id": self.zone_id,
            "binding_status": self.binding_status,
            "wire_style": self.wire_style,
            "electrical_system_hint": self.electrical_system_hint,
            "drawn_length_mm": round(self.drawn_length_mm, 3),
            "drawn_length_m": round(self.drawn_length_m, 4),
            "fixture_count": self.fixture_count,
            "switch_count": self.switch_count,
            "fixture_type_counts": dict(self.fixture_type_counts),
            "has_homerun_arrow": self.has_homerun_arrow,
            "homerun_pos_mm": [round(v, 2) for v in self.homerun_pos_mm] if self.homerun_pos_mm else None,
            "has_conduit_up_stub": self.has_conduit_up_stub,
            "conduit_up_pos_mm": [round(v, 2) for v in self.conduit_up_pos_mm] if self.conduit_up_pos_mm else None,
            "is_ambiguous": self.is_ambiguous,
            "ambiguity_reason": self.ambiguity_reason,
            "conflicting_tags": list(self.conflicting_tags),
            "junction_pos_mm": [round(v, 2) for v in self.junction_pos_mm] if self.junction_pos_mm else None,
        }


@dataclass
class FlattenedElectricalDiscoveryResult:
    active: bool
    discovery_mode: str  # "LEGEND_ANCHORED" | "VISUAL_GALLERY" | "INACTIVE"
    unit_scale_to_m: float
    symbol_clusters: list[DiscoveredSymbolCluster] = field(default_factory=list)
    symbol_instances: list[DiscoveredSymbolInstance] = field(default_factory=list)
    traced_circuits: list[TracedCircuitRecord] = field(default_factory=list)
    unassigned_symbol_ids: list[str] = field(default_factory=list)
    ambiguous_junctions: list[dict[str, Any]] = field(default_factory=list)
    proposed_db_zones: list[DBZoneProposal] = field(default_factory=list)
    homerun_arrowheads: list[HomerunArrowhead] = field(default_factory=list)
    wire_edges: list[LogicalWireEdge] = field(default_factory=list)
    zone_divider_lines: list[LineString] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "discovery_mode": self.discovery_mode,
            "unit_scale_to_m": round(self.unit_scale_to_m, 6),
            "symbol_clusters": [c.to_dict() for c in self.symbol_clusters],
            "traced_circuits": [c.to_dict() for c in self.traced_circuits],
            "unassigned_symbol_count": len(self.unassigned_symbol_ids),
            "unassigned_symbol_ids": self.unassigned_symbol_ids[:40],
            "ambiguous_junctions": self.ambiguous_junctions[:40],
            "proposed_db_zones": [z.to_dict() for z in self.proposed_db_zones],
            "homerun_arrowhead_count": len(self.homerun_arrowheads),
            "stats": dict(self.stats),
        }


# ---------------------------------------------------------------------------
# Style & Tag Parsing Helpers
# ---------------------------------------------------------------------------

_STYLE_LW_RE = re.compile(r"LW(\d+(?:\.\d+)?)mm", re.IGNORECASE)
_STYLE_COL_RE = re.compile(r"STYLE_([A-Z]+)_", re.IGNORECASE)


@functools.lru_cache(maxsize=256)
def _parse_style_layer_meta(layer_name: str, style_sig: str = "") -> tuple[str, float, bool, bool]:
    """Returns (color_name, line_width_mm, is_filled, is_pdf_dashed) from style cluster name/signature."""
    combined = f"{layer_name} {style_sig}"
    m_col = _STYLE_COL_RE.search(layer_name)
    col = m_col.group(1).upper() if m_col else "BLACK"
    m_lw = _STYLE_LW_RE.search(combined)
    lw = float(m_lw.group(1)) if m_lw else 0.15
    is_filled = ("FILLED" in layer_name.upper()) or ("fill=" in style_sig.lower())
    is_dashed = ("DASHED" in layer_name.upper()) or ("dash=DASHED" in style_sig)
    return col, lw, is_filled, is_dashed


def _is_gray_background_layer(layer_name: str, style_sig: str = "") -> bool:
    col, _lw, _filled, _dashed = _parse_style_layer_meta(layer_name, style_sig)
    return col in ("GRAY", "WHITE")


def normalize_circuit_way(raw: str) -> str:
    """Normalizes circuit way IDs ('3Y' -> '3 Y', '01 R' -> '1 R', '12 B' -> '12 B', 'C-01' -> 'C1')."""
    s = re.sub(r"\s+", " ", (raw or "").strip().upper())
    m = re.fullmatch(r"0*(\d{1,3})\s*([RYB])", s)
    if m:
        return f"{int(m.group(1))} {m.group(2)}"
    m2 = re.fullmatch(r"(?:CKT|CIR|CCT|C)[-_]?\s*0*(\d{1,3})\s*([RYB]?)", s)
    if m2:
        return f"{int(m2.group(1))} {m2.group(2)}" if m2.group(2) else f"C{int(m2.group(1))}"
    m3 = re.fullmatch(r"([A-Z]{1,3})[-_]?0*(\d{1,3})\s*([RYB]?)", s)
    if m3:
        return f"{m3.group(1)}{int(m3.group(2))} {m3.group(3)}".strip()
    return s


def parse_circuit_tag_text(raw_text: str) -> tuple[str, str, bool]:
    """Parses a plan circuit label into (panel_id, normalized_circuit_no, is_explicit_db).

    Examples:
        '3B/EDB-GF-02' -> ('EDB-GF-02', '3 B', True)
        '8R/DB-GF-01'  -> ('DB-GF-01', '8 R', True)
        '8Y/ NDB-L1'   -> ('NDB-L1', '8 Y', True)
        'C-01/DB-GF-01'-> ('DB-GF-01', 'C1', True)
        '1R/EM-DB'     -> ('EM-DB', '1 R', True)
        '4B'           -> ('', '4 B', False)
        'C1'           -> ('', 'C1', False)
    """
    s = re.sub(r"\s+", " ", (raw_text or "").strip().upper())
    # Normalize spurious spaces around '/' (e.g., rotated +/-45 deg pypdfium2 spans like '8Y/ NDB-L1')
    s = re.sub(r"\s*/\s*", "/", s)
    # Strip trailing notes like "LIGHT (TYP.)" only when token 0 has non-empty characters on both sides of '/'
    toks = s.split()
    s_head = (
        toks[0]
        if (len(toks) >= 2 and "/" in toks[0] and not toks[0].startswith("/") and not toks[0].endswith("/"))
        else s
    )
    m_exp = EXPLICIT_CKT_DB_RE.match(s_head)
    if m_exp:
        if m_exp.group(1) and m_exp.group(2):
            return m_exp.group(2).upper(), normalize_circuit_way(m_exp.group(1)), True
        if m_exp.group(3) and m_exp.group(4):
            return m_exp.group(3).upper(), normalize_circuit_way(m_exp.group(4)), True
    m_short = SHORT_CKT_TAG_RE.match(s)
    if m_short:
        if m_short.group(1) and m_short.group(2):
            return "", f"{int(m_short.group(1))} {m_short.group(2).upper()}", False
        if m_short.group(3):
            return "", normalize_circuit_way(f"C{m_short.group(3)}"), False
        if m_short.group(4):
            return "", normalize_circuit_way(m_short.group(4)), False
    return "", "", False


def _infer_system_from_panel_and_style(panel_id: str, wire_style: str) -> str:
    if panel_id:
        if _CBS_DB_RE.search(panel_id):
            return "CBS"
        if _EMERGENCY_DB_RE.search(panel_id):
            return "Emergency"
        return "Normal"
    if wire_style == "DASHED":
        return "Emergency"
    if wire_style == "SOLID":
        return "Normal"
    return "Uncategorized"


def _db_family_key(panel_id: str) -> str:
    """Normalizes system prefixes (E/EM/N/L before DB, CBS -> DB) for cross-system zone pairing
    while preserving wing/floor tokens so distinct Normal DBs like DB-N-01 vs DB-S-01 never collide.
    """
    up = re.sub(r"\s+", "", (panel_id or "").upper())
    if not up:
        return ""
    up = re.sub(r"^(?:EM|E|N|L)[-_]?DB(?=[-_0-9]|$)", "DB", up)
    up = re.sub(r"^CBS(?=[-_0-9]|$)", "DB", up)
    parts = [p for p in re.split(r"[-_]+", up) if p]
    norm_parts: list[str] = []
    for idx, part in enumerate(parts):
        m_num = re.fullmatch(r"0*(\d+)([A-Z]?)", part)
        if m_num and idx == len(parts) - 1:
            num_s = str(int(m_num.group(1)))
            suf = m_num.group(2)
            norm_parts.append(num_s if suf in ("", "L") else f"{num_s}{suf}")
        elif m_num and not m_num.group(2):
            norm_parts.append(str(int(m_num.group(1))))
        else:
            norm_parts.append(part)
    return "-".join(norm_parts)


def has_flattened_electrical_cues(
    items: Sequence[ExtractedGeomItem],
    texts: Sequence[DecodedTextEntity],
    schedules: Sequence[ExtractedSchedule] | None = None,
) -> bool:
    """Fast O(N_text) gate: returns True only when a flattened/vector PDF carries clear electrical cues.

    Strictly requires unambiguous electrical evidence (an ELECTRICAL_DB schedule, explicit <ckt>/<DB> tag,
    or electrical/DB cue text) so pure structural/architectural plans with column/beam/footing marks
    (C1-C3, B1-B3, F1-F3, D1-D3) never falsely activate Phase 2B Electrical Discovery.
    """
    if any(getattr(s, "schedule_type", "") == "ELECTRICAL_DB" for s in (schedules or [])):
        return True
    cue_hits = 0
    explicit_ckt_hits = 0
    ckt_hits = 0
    type_hits = 0
    for t in texts:
        if not t.is_readable:
            continue
        txt = (t.text or "").strip()
        if not txt or len(txt) > 64:
            continue
        if ELECTRICAL_CUE_RE.search(txt):
            cue_hits += 1
        _pid, cno, is_exp = parse_circuit_tag_text(txt)
        if is_exp:
            explicit_ckt_hits += 1
            ckt_hits += 1
        elif cno:
            ckt_hits += 1
        elif FIXTURE_TYPE_CODE_RE.match(txt) and not ROOM_CODE_RE.match(txt):
            type_hits += 1
        if (
            explicit_ckt_hits >= 1
            or cue_hits >= 2
            or (cue_hits >= 1 and (ckt_hits >= 2 or type_hits >= 3))
        ):
            return True
    return False


# ---------------------------------------------------------------------------
# Stage 1: Homerun Arrowhead Detection
# ---------------------------------------------------------------------------

def detect_homerun_arrowheads(
    items: Sequence[ExtractedGeomItem],
    texts: Sequence[DecodedTextEntity],
    style_signatures: dict[str, str] | None = None,
) -> tuple[list[HomerunArrowhead], set[str]]:
    """Detects terminal filled (or compact triangular) homerun arrowheads and binds nearby circuit tags."""
    sigs = style_signatures or {}
    arrows: list[HomerunArrowhead] = []
    consumed_handles: set[str] = set()
    seq = 0

    # Collect readable circuit-tag and DB text candidates for fast proximity matching
    tag_texts: list[tuple[float, float, str]] = []
    for t in texts:
        if not t.is_readable:
            continue
        txt = (t.text or "").strip()
        if not txt or len(txt) > 40:
            continue
        _pid, cno, is_exp = parse_circuit_tag_text(txt)
        if is_exp or cno:
            tag_texts.append((float(t.x), float(t.y), txt))

    for it in items:
        if it.geom is None or it.geom.is_empty:
            continue
        if it.layer == "PDF_OUTLINED_TEXT" or _is_gray_background_layer(it.layer, sigs.get(it.layer, "")):
            continue
        g = it.geom
        if g.geom_type != "Polygon":
            continue
        area = float(g.area)
        perim = float(g.length)
        if not (0.22 <= area <= 18.0 and 2.2 <= perim <= 26.0):
            continue
        bx0, by0, bx1, by1 = g.bounds
        bw, bh = bx1 - bx0, by1 - by0
        max_dim = max(bw, bh)
        if not (1.0 <= max_dim <= 8.0):
            continue
        # Circularity rejects circular downlights (circle=1.0, square=0.785, sharp arrowhead=0.22..0.64)
        circ = (4.0 * math.pi * area) / max(perim * perim, 1e-6)
        if circ > 0.72:
            continue

        # Must be a sharp triangular/wedge arrow (convex hull has <= 6 significant corners & one sharp tip <= 65 deg)
        hull = g.convex_hull
        if hull is None or hull.is_empty or hull.geom_type != "Polygon":
            continue
        h_area = float(hull.area)
        if h_area <= 1e-6 or (area / h_area) < 0.65:
            continue
        h_coords = list(hull.exterior.coords)[:-1]
        if len(h_coords) < 3:
            continue

        # Simplify near-collinear hull vertices to locate true corners
        corners: list[tuple[float, float]] = []
        n_hc = len(h_coords)
        for k in range(n_hc):
            p_prev = h_coords[(k - 1) % n_hc]
            p_cur = h_coords[k]
            p_next = h_coords[(k + 1) % n_hc]
            v1x, v1y = p_prev[0] - p_cur[0], p_prev[1] - p_cur[1]
            v2x, v2y = p_next[0] - p_cur[0], p_next[1] - p_cur[1]
            l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
            if l1 <= 1e-4 or l2 <= 1e-4:
                continue
            cos_a = max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (l1 * l2)))
            ang_deg = math.degrees(math.acos(cos_a))
            if ang_deg < 162.0:
                corners.append((float(p_cur[0]), float(p_cur[1])))
        if not (3 <= len(corners) <= 5):
            continue

        # Find sharpest corner (tip)
        best_ang = 180.0
        tip_idx = 0
        nc = len(corners)
        for k in range(nc):
            pp = corners[(k - 1) % nc]
            pc = corners[k]
            pn = corners[(k + 1) % nc]
            v1x, v1y = pp[0] - pc[0], pp[1] - pc[1]
            v2x, v2y = pn[0] - pc[0], pn[1] - pc[1]
            l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
            if l1 > 1e-4 and l2 > 1e-4:
                ang = math.degrees(math.acos(max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (l1 * l2)))))
                if ang < best_ang:
                    best_ang = ang
                    tip_idx = k
        if best_ang > 68.0:
            continue

        tip = corners[tip_idx]
        others = [corners[k] for k in range(nc) if k != tip_idx]
        tail = (sum(p[0] for p in others) / len(others), sum(p[1] for p in others) / len(others))
        dx, dy = tip[0] - tail[0], tip[1] - tail[1]
        dlen = math.hypot(dx, dy)
        if dlen <= 0.5:
            continue
        dir_xy = (dx / dlen, dy / dlen)
        cx, cy = float(g.centroid.x), float(g.centroid.y)

        # Require filled style OR proximity to a circuit tag (guards against stray structural triangles)
        col, _lw, is_filled, _ = _parse_style_layer_meta(it.layer, sigs.get(it.layer, ""))
        near_tag = ""
        near_pos: tuple[float, float] | None = None
        best_td = 14.0
        for tx, ty, ttxt in tag_texts:
            d_t = math.hypot(tx - cx, ty - cy)
            if d_t < best_td:
                best_td = d_t
                near_tag = ttxt
                near_pos = (tx, ty)
        if not is_filled and not near_tag:
            continue

        seq += 1
        arrows.append(
            HomerunArrowhead(
                arrow_id=f"HR_{seq:03d}",
                tip_mm=tip,
                tail_mm=tail,
                centroid_mm=(cx, cy),
                dir_xy=dir_xy,
                area_mm2=round(area, 3),
                bbox_mm=(bx0, by0, bx1, by1),
                is_dark_emergency_fill=(col == "BLACK"),
                item_handle=it.handle,
                nearby_tag_text=near_tag,
                nearby_tag_pos_mm=near_pos,
            )
        )
        consumed_handles.add(it.handle)

    return arrows, consumed_handles


# ---------------------------------------------------------------------------
# Stage 2: Gridline, Border & Room-Tag-Box Filtering
# ---------------------------------------------------------------------------

def _identify_non_electrical_structural_handles(
    items: Sequence[ExtractedGeomItem],
    texts: Sequence[DecodedTextEntity],
    style_signatures: dict[str, str],
    plan_bbox: tuple[float, float, float, float],
) -> tuple[set[str], list[LineString]]:
    """Identifies gridlines, outer borders, grid bubbles, room tag boxes, and thick DB zone dividers.

    Returns (excluded_handles, zone_divider_lines).
    """
    sigs = style_signatures or {}
    px0, py0, px1, py1 = plan_bbox
    plan_span = max(50.0, math.hypot(px1 - px0, py1 - py0))
    excluded: set[str] = set()
    zone_dividers: list[LineString] = []

    # 1. Room-code text positions (for rejecting hollow room-number rectangles like GR-064 / ST-10)
    room_pts: list[tuple[float, float]] = [
        (float(t.x), float(t.y))
        for t in texts
        if t.is_readable and ROOM_CODE_RE.match((t.text or "").strip())
    ]

    # 2. Collect thick divider candidates (lw >= 0.45 mm) & straight-segment collinear buckets for gridlines
    collinear_buckets: dict[tuple[int, int], list[tuple[float, float, str, float, float, float, float]]] = defaultdict(list)
    thick_segs: list[tuple[tuple[float, float], tuple[float, float], str]] = []

    for it in items:
        if it.geom is None or it.geom.is_empty:
            continue
        if it.layer == "PDF_OUTLINED_TEXT" or _is_gray_background_layer(it.layer, sigs.get(it.layer, "")):
            excluded.add(it.handle)
            continue
        _col, lw, is_filled, _ = _parse_style_layer_meta(it.layer, sigs.get(it.layer, ""))
        b = it.geom.bounds
        bw, bh = b[2] - b[0], b[3] - b[1]

        # Outer sheet border or full-span frame lines
        if max(bw, bh) >= 0.62 * max(px1 - px0, py1 - py0):
            excluded.add(it.handle)
            continue

        # Thick DB zone divider segments (lw >= 0.45 mm open straight segments, e.g. 0.50mm purple & 1.00mm orange dividers)
        if not is_filled and lw >= 0.45 and it.geom.geom_type == "LineString" and len(it.geom.coords) == 2:
            c0, c1 = it.geom.coords[0], it.geom.coords[-1]
            thick_segs.append(((float(c0[0]), float(c0[1])), (float(c1[0]), float(c1[1])), it.handle))

        # Hollow room-tag rectangles enclosing room codes (GR-064, ST-10)
        if (
            not is_filled
            and it.geom.geom_type == "Polygon"
            and 7.0 <= bw <= 38.0
            and 2.5 <= bh <= 10.0
            and any((b[0] - 1.5) <= rx <= (b[2] + 1.5) and (b[1] - 1.5) <= ry <= (b[3] + 1.5) for rx, ry in room_pts)
        ):
            excluded.add(it.handle)
            continue

        # Grid bubbles: large hollow circular/octagonal loops near sheet perimeter (dia 6.5..18 mm)
        if not is_filled and it.geom.geom_type == "Polygon" and 6.0 <= bw <= 18.0 and 6.0 <= bh <= 18.0:
            ar = max(bw, bh) / max(min(bw, bh), 1e-3)
            circ = (4.0 * math.pi * float(it.geom.area)) / max(float(it.geom.length) ** 2, 1e-6)
            if ar <= 1.25 and circ >= 0.80 and lw >= 0.22:
                # Check if a short axis label ("A".."Z", "1".."30") or no luminaire code is inside
                cx, cy = (b[0] + b[2]) * 0.5, (b[1] + b[3]) * 0.5
                has_lum_tag = any(
                    math.hypot(float(t.x) - cx, float(t.y) - cy) <= 7.0
                    and FIXTURE_TYPE_CODE_RE.match((t.text or "").strip())
                    for t in texts
                    if t.is_readable
                )
                if not has_lum_tag:
                    excluded.add(it.handle)
                    continue

        # Straight 2-point segments for long collinear gridline detection
        if not is_filled and it.geom.geom_type == "LineString" and len(it.geom.coords) == 2 and lw <= 0.20:
            p0, p1 = it.geom.coords[0], it.geom.coords[1]
            dx, dy = float(p1[0] - p0[0]), float(p1[1] - p0[1])
            slen = math.hypot(dx, dy)
            if slen >= 1.2:
                ang = math.atan2(dy, dx) % math.pi
                if abs(ang - math.pi) < 0.015:
                    ang = 0.0
                ux, uy = math.cos(ang), math.sin(ang)
                rho = -float(p0[0]) * uy + float(p0[1]) * ux
                t0 = float(p0[0]) * ux + float(p0[1]) * uy
                t1 = float(p1[0]) * ux + float(p1[1]) * uy
                tmin, tmax = (t0, t1) if t0 <= t1 else (t1, t0)
                a_bin = round(ang / 0.012)
                r_bin = round(rho / 0.65)
                collinear_buckets[(a_bin, r_bin)].append((tmin, tmax, it.handle, float(p0[0]), float(p0[1]), float(p1[0]), float(p1[1])))

    # 3. Promote long collinear dashed chains (spanning >= max(110 mm, 16% of plan_span) with >= 6 dashes) as structural gridlines
    min_grid_span = max(110.0, plan_span * 0.16)
    for bucket in collinear_buckets.values():
        if len(bucket) < 6:
            continue
        bucket.sort(key=lambda x: x[0])
        # Cluster along t with gap <= 25 mm (gridlines have uniform long+short dashes)
        run: list[tuple[float, float, str, float, float, float, float]] = [bucket[0]]
        run_max = bucket[0][1]

        def _flush_grid_run(r_list: list[tuple[float, float, str, float, float, float, float]]) -> None:
            if len(r_list) < 6:
                return
            span = max(x[1] for x in r_list) - min(x[0] for x in r_list)
            if span >= min_grid_span:
                for x in r_list:
                    excluded.add(x[2])

        for seg in bucket[1:]:
            if seg[0] - run_max <= 35.0:
                run.append(seg)
                run_max = max(run_max, seg[1])
            else:
                _flush_grid_run(run)
                run = [seg]
                run_max = seg[1]
        _flush_grid_run(run)

    # 4. Assemble thick DB zone divider chains (collinear lw >= 0.45mm chains spanning >= 35 mm paper)
    if thick_segs:
        t_buckets: dict[tuple[int, int], list[tuple[float, float, tuple[float, float], tuple[float, float], str]]] = defaultdict(list)
        for p0, p1, h in thick_segs:
            dx, dy = p1[0] - p0[0], p1[1] - p0[1]
            sl = math.hypot(dx, dy)
            if sl <= 0.5:
                continue
            ang = math.atan2(dy, dx) % math.pi
            if abs(ang - math.pi) < 0.02:
                ang = 0.0
            ux, uy = math.cos(ang), math.sin(ang)
            rho = -p0[0] * uy + p0[1] * ux
            s0 = p0[0] * ux + p0[1] * uy
            s1 = p1[0] * ux + p1[1] * uy
            if s0 <= s1:
                t_buckets[(round(ang / 0.025), round(rho / 1.5))].append((s0, s1, p0, p1, h))
            else:
                t_buckets[(round(ang / 0.025), round(rho / 1.5))].append((s1, s0, p1, p0, h))
        for bkt in t_buckets.values():
            bkt.sort(key=lambda x: x[0])
            grp = [bkt[0]]
            g_end = bkt[0][1]

            def _emit_div(g_list: list[tuple[float, float, tuple[float, float], tuple[float, float], str]]) -> None:
                span = max(x[1] for x in g_list) - min(x[0] for x in g_list)
                if span >= 35.0 and (len(g_list) >= 3 or span >= 55.0):
                    p_start = min(g_list, key=lambda x: x[0])[2]
                    p_end = max(g_list, key=lambda x: x[1])[3]
                    zone_dividers.append(LineString([p_start, p_end]))
                    for x in g_list:
                        excluded.add(x[4])

            for entry in bkt[1:]:
                if entry[0] - g_end <= 22.0:
                    grp.append(entry)
                    g_end = max(g_end, entry[1])
                else:
                    _emit_div(grp)
                    grp = [entry]
                    g_end = entry[1]
            _emit_div(grp)

    # Also detect 4-segment hollow open-line room-tag boxes around room_pts
    if room_pts:
        for it in items:
            if it.handle in excluded or it.geom is None or it.geom.is_empty:
                continue
            if it.geom.geom_type != "LineString":
                continue
            b = it.geom.bounds
            bw, bh = b[2] - b[0], b[3] - b[1]
            if max(bw, bh) > 35.0:
                continue
            # Segment strictly horizontal or vertical right along a room-tag box perimeter
            if len(it.geom.coords) == 2 and (bw < 0.25 or bh < 0.25) and 2.5 <= max(bw, bh) <= 32.0:
                cx, cy = (b[0] + b[2]) * 0.5, (b[1] + b[3]) * 0.5
                if any(abs(cx - rx) <= 18.0 and abs(cy - ry) <= 6.0 for rx, ry in room_pts):
                    excluded.add(it.handle)

    return excluded, zone_dividers


# ---------------------------------------------------------------------------
# Stage 3: Exploded-Dash Emergency Arc Stitching (Columnar Seam)
# ---------------------------------------------------------------------------

def build_stroke_segment_table(
    items: Sequence[ExtractedGeomItem],
    excluded_handles: set[str],
    style_signatures: dict[str, str],
) -> StrokeSegmentTable:
    """Packs eligible open foreground 2-point / short polyline strokes into flat columnar arrays."""
    x0 = array("d")
    y0 = array("d")
    x1 = array("d")
    y1 = array("d")
    length = array("d")
    lw_mm = array("d")
    item_idx = array("I")
    is_dashed_op = array("B")
    is_dark = array("B")
    color_id = array("I")
    color_map: dict[str, int] = {}
    color_table: list[str] = []

    for idx, it in enumerate(items):
        if it.handle in excluded_handles or it.geom is None or it.geom.is_empty:
            continue
        if it.geom.geom_type != "LineString" or it.is_closed:
            continue
        col, lw, is_filled, is_d = _parse_style_layer_meta(it.layer, style_signatures.get(it.layer, ""))
        if is_filled:
            continue
        coords = list(it.geom.coords)
        if len(coords) < 2:
            continue
        cid = color_map.get(col)
        if cid is None:
            cid = len(color_table)
            color_map[col] = cid
            color_table.append(col)
        p0, p1 = coords[0], coords[-1]
        x0.append(float(p0[0]))
        y0.append(float(p0[1]))
        x1.append(float(p1[0]))
        y1.append(float(p1[1]))
        length.append(float(it.raw_length or it.geom.length))
        lw_mm.append(lw)
        item_idx.append(idx)
        is_dashed_op.append(1 if is_d else 0)
        is_dark.append(1 if col in ("BLACK", "DARKGRAY") else 0)
        color_id.append(cid)

    return StrokeSegmentTable(
        x0=x0,
        y0=y0,
        x1=x1,
        y1=y1,
        length=length,
        lw_mm=lw_mm,
        item_idx=item_idx,
        is_dashed_op=is_dashed_op,
        is_dark=is_dark,
        color_id=color_id,
        color_table=color_table,
    )


def stitch_exploded_dashed_arcs(
    items: Sequence[ExtractedGeomItem],
    excluded_handles: set[str],
    style_signatures: dict[str, str],
    *,
    anchor_points_mm: Sequence[tuple[float, float]] = (),
    min_dash_mm: float = 0.45,
    max_dash_mm: float = 6.5,
    max_gap_mm: float = 4.8,
) -> tuple[list[LogicalWireEdge], set[str]]:
    """Reconstructs exploded uniform-gap dashed emergency arcs into continuous DASHED LogicalWireEdges.

    Uses smooth-curvature tangent continuation and local gap/dash regularity checks (never bridges
    across unrelated rooms/walls or sharp 90-deg intersections) while preserving exact continuous
    arc length within <= 0.50% of true CAD arc length.
    """
    tbl = build_stroke_segment_table(items, excluded_handles, style_signatures)
    n_all = tbl.count
    if n_all < 3:
        return [], set()

    # Select dash-candidate open strokes (2..6 vertex short segments, lw <= 0.35 mm, len in [min_dash_mm, max_dash_mm])
    cand_indices: list[int] = []
    # For each candidate: (seg_idx, p_start, p_end, tang_start_out, tang_end_out, seg_len, lw, cid)
    cand_meta: dict[int, tuple[tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float], float, float, int]] = {}

    for si in range(n_all):
        sl = tbl.length[si]
        lw = tbl.lw_mm[si]
        if not (min_dash_mm <= sl <= max_dash_mm) or lw > 0.35 or tbl.is_dashed_op[si]:
            continue
        it = items[tbl.item_idx[si]]
        coords = list(it.geom.coords)
        if len(coords) > 8:
            continue
        # Reject bent U-shapes or closed-like hooks (chord / arc length must be >= 0.88 for a dash!)
        p0 = (float(coords[0][0]), float(coords[0][1]))
        p1 = (float(coords[-1][0]), float(coords[-1][1]))
        chord = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
        if chord <= 1e-4 or (chord / max(sl, 1e-6)) < 0.88:
            continue
        # Outward unit tangents at both ends
        s0_dx, s0_dy = float(coords[0][0] - coords[1][0]), float(coords[0][1] - coords[1][1])
        s0_l = math.hypot(s0_dx, s0_dy)
        t0_out = (s0_dx / s0_l, s0_dy / s0_l) if s0_l > 1e-6 else ((p0[0] - p1[0]) / chord, (p0[1] - p1[1]) / chord)

        s1_dx, s1_dy = float(coords[-1][0] - coords[-2][0]), float(coords[-1][1] - coords[-2][1])
        s1_l = math.hypot(s1_dx, s1_dy)
        t1_out = (s1_dx / s1_l, s1_dy / s1_l) if s1_l > 1e-6 else ((p1[0] - p0[0]) / chord, (p1[1] - p0[1]) / chord)

        cand_indices.append(si)
        cand_meta[si] = (p0, p1, t0_out, t1_out, sl, lw, tbl.color_id[si])

    if len(cand_indices) < 3:
        return [], set()

    # Spatial endpoint hash grid (cell = max_gap_mm); filter ultra-dense fixture hatch cells (>24 endpoints)
    cell = max(2.0, max_gap_mm)
    ep_grid: dict[tuple[int, int], list[tuple[int, int, float, float]]] = defaultdict(list)
    for si in cand_indices:
        p0, p1, _, _, _, _, _ = cand_meta[si]
        ep_grid[(int(p0[0] // cell), int(p0[1] // cell))].append((si, 0, p0[0], p0[1]))
        ep_grid[(int(p1[0] // cell), int(p1[1] // cell))].append((si, 1, p1[0], p1[1]))

    # Identify ultra-dense hatch cells (>32 short segment endpoints in a single 4.8mm cell = filled/hatched luminaire body!)
    dense_hatch_cells = {k for k, v in ep_grid.items() if len(v) > 32}

    # Find best aligned forward partner for every endpoint (si, end_i)
    cos_32 = math.cos(math.radians(32.0))
    cos_42 = math.cos(math.radians(42.0))
    best_partner: dict[tuple[int, int], tuple[tuple[int, int], float]] = {}

    for si in cand_indices:
        p0, p1, t0_out, t1_out, sl_i, lw_i, cid_i = cand_meta[si]
        for end_i, p_i, t_i in ((0, p0, t0_out), (1, p1, t1_out)):
            gx, gy = int(p_i[0] // cell), int(p_i[1] // cell)
            if (gx, gy) in dense_hatch_cells:
                continue
            best_key: tuple[int, int] | None = None
            best_score = 1e9
            best_gap = 0.0
            local_max_gap = min(max_gap_mm, max(1.2, sl_i * 2.25))
            local_min_gap = max(0.18, sl_i * 0.14)

            for dx_c in (-1, 0, 1):
                for dy_c in (-1, 0, 1):
                    ck = (gx + dx_c, gy + dy_c)
                    if ck in dense_hatch_cells:
                        continue
                    for sj, end_j, qx, qy in ep_grid.get(ck, ()):
                        if sj == si:
                            continue
                        _, _, tj0, tj1, sl_j, lw_j, cid_j = cand_meta[sj]
                        if cid_j != cid_i or abs(lw_j - lw_i) > 0.08:
                            continue
                        # Dash lengths along a periodic curve stay comparable (allow shorter terminal dash >= 0.35x)
                        if min(sl_i, sl_j) / max(sl_i, sl_j) < 0.35:
                            continue
                        vx, vy = qx - p_i[0], qy - p_i[1]
                        gap = math.hypot(vx, vy)
                        if not (local_min_gap <= gap <= local_max_gap):
                            continue
                        ux, uy = vx / gap, vy / gap
                        t_j_out = tj0 if end_j == 0 else tj1
                        # Outward tangent at i must point toward q; outward tangent at j must point back toward p
                        dot_i = t_i[0] * ux + t_i[1] * uy
                        dot_j = -(t_j_out[0] * ux + t_j_out[1] * uy)
                        if dot_i < cos_32 or dot_j < cos_32:
                            continue
                        # Smooth curvature continuity between consecutive segments: dot(t_i, -t_j_out) >= cos(42 deg)
                        dot_cont = -(t_i[0] * t_j_out[0] + t_i[1] * t_j_out[1])
                        if dot_cont < cos_42:
                            continue
                        # Score favors tight, smooth alignment
                        ang_pen = (2.0 - dot_i - dot_j) * 4.0 + (1.0 - dot_cont) * 3.0
                        score = gap + ang_pen
                        if score < best_score:
                            best_score = score
                            best_key = (sj, end_j)
                            best_gap = gap
            if best_key is not None:
                best_partner[(si, end_i)] = (best_key, best_gap)

    # Keep only MUTUAL best-match links (prevents false T-merges at crossings!)
    mutual_link: dict[tuple[int, int], tuple[tuple[int, int], float]] = {}
    for ep_a, (ep_b, gap) in best_partner.items():
        rev = best_partner.get(ep_b)
        if rev is not None and rev[0] == ep_a:
            mutual_link[ep_a] = (ep_b, gap)

    # Trace maximal chains of mutually linked dashes
    visited_seg: set[int] = set()
    stitched_edges: list[LogicalWireEdge] = []
    consumed_handles: set[str] = set()
    edge_seq = 0

    def _collect_chain(start_si: int, start_exit_end: int) -> tuple[list[tuple[int, int]], list[float]]:
        """Walks forward from (start_si, start_exit_end) returning ordered (seg_idx, enter_end) and gaps."""
        chain_steps: list[tuple[int, int]] = [(start_si, 1 - start_exit_end)]
        gaps: list[float] = []
        cur_si = start_si
        cur_exit = start_exit_end
        seen_local = {start_si}
        while True:
            nxt = mutual_link.get((cur_si, cur_exit))
            if nxt is None:
                break
            (nxt_si, nxt_enter), g = nxt
            if nxt_si in seen_local or nxt_si in visited_seg:
                break
            seen_local.add(nxt_si)
            chain_steps.append((nxt_si, nxt_enter))
            gaps.append(g)
            cur_si = nxt_si
            cur_exit = 1 - nxt_enter
        return chain_steps, gaps

    # Start from chain endpoints (degree 1) first, then remaining closed loops
    ordered_starts = [
        si for si in cand_indices if ((si, 0) in mutual_link) ^ ((si, 1) in mutual_link)
    ] + [
        si for si in cand_indices if ((si, 0) in mutual_link) and ((si, 1) in mutual_link)
    ]

    for si in ordered_starts:
        if si in visited_seg:
            continue
        has0 = (si, 0) in mutual_link
        has1 = (si, 1) in mutual_link
        if not has0 and not has1:
            continue
        exit_end = 1 if has1 and not has0 else 0
        steps, gaps = _collect_chain(si, exit_end)
        for s_idx, _ in steps:
            visited_seg.add(s_idx)

        if len(steps) < 2 or not gaps:
            continue
        if len(steps) == 2:
            # Allow 2-dash homerun stub ONLY when dash/gap proportions match periodic dashes AND near an arrowhead/anchor
            d0 = cand_meta[steps[0][0]][4]
            d1 = cand_meta[steps[1][0]][4]
            g0 = gaps[0]
            if not (min(d0, d1) >= 0.65 and max(d0, d1) <= 3.6 and 0.45 <= g0 <= 2.6):
                continue
            p_a0, p_a1 = cand_meta[steps[0][0]][0], cand_meta[steps[0][0]][1]
            p_b0, p_b1 = cand_meta[steps[1][0]][0], cand_meta[steps[1][0]][1]
            if not anchor_points_mm or not any(
                min(
                    math.hypot(ax - p_a0[0], ay - p_a0[1]),
                    math.hypot(ax - p_a1[0], ay - p_a1[1]),
                    math.hypot(ax - p_b0[0], ay - p_b0[1]),
                    math.hypot(ax - p_b1[0], ay - p_b1[1]),
                )
                <= 6.5
                for ax, ay in anchor_points_mm
            ):
                continue

        # Verify periodic dash & gap regularity (rejects random unrelated collinear strokes)
        # Allow first/last dash to be slightly clipped at a fixture boundary by trimming extremes when >= 5 dashes
        dash_lens = [cand_meta[s_idx][4] for s_idx, _ in steps]
        eval_dashes = sorted(dash_lens)[1:-1] if len(dash_lens) >= 5 else dash_lens
        eval_gaps = sorted(gaps)[1:-1] if len(gaps) >= 5 else gaps
        mean_d = sum(eval_dashes) / max(len(eval_dashes), 1)
        mean_g = sum(eval_gaps) / max(len(eval_gaps), 1)
        if mean_d <= 1e-4 or mean_g <= 1e-4:
            continue
        cv_d = math.sqrt(sum((v - mean_d) ** 2 for v in eval_dashes) / len(eval_dashes)) / mean_d
        cv_g = math.sqrt(sum((v - mean_g) ** 2 for v in eval_gaps) / len(eval_gaps)) / mean_g
        if cv_d > 0.55 or cv_g > 0.55:
            continue

        # Reject ultra-long straight gridlines that escaped Stage 2 (a straight dashed chain > 120 mm with 0 bend)
        pts: list[tuple[float, float]] = []
        src_handles: list[str] = []
        total_len = 0.0
        for _step_pos, (s_idx, enter_end) in enumerate(steps):
            it = items[tbl.item_idx[s_idx]]
            src_handles.append(it.handle)
            c_list = [(float(x), float(y)) for x, y in it.geom.coords]
            if enter_end == 1:
                c_list.reverse()
            if pts:
                total_len += math.hypot(c_list[0][0] - pts[-1][0], c_list[0][1] - pts[-1][1])
            pts.extend(c_list)
            total_len += cand_meta[s_idx][4]

        if len(pts) < 2:
            continue
        end_to_end = math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1])
        # A 150+ mm arrow-straight dashed line (chord/len > 0.999) is almost certainly an architectural/grid axis line
        if total_len >= 130.0 and (end_to_end / max(total_len, 1e-6)) >= 0.9985 and len(steps) >= 12:
            continue

        edge_seq += 1
        first_it = items[tbl.item_idx[steps[0][0]]]
        stitched_edges.append(
            LogicalWireEdge(
                edge_id=f"WD_{edge_seq:04d}",
                wire_style="DASHED",
                points_mm=pts,
                length_mm=total_len,
                dash_count=len(steps),
                source_handles=src_handles,
                layer_name=first_it.layer,
                lw_mm=cand_meta[steps[0][0]][5],
            )
        )
        consumed_handles.update(src_handles)

    return stitched_edges, consumed_handles


# ---------------------------------------------------------------------------
# Stage 4: Rotation-Invariant Symbol Discovery + Type-Tag Fusion (Dual Mode)
# ---------------------------------------------------------------------------

def _is_smooth_wire_arc(geom: LineString) -> bool:
    """Returns True for open curved/long wiring arcs (to keep them out of discrete fixture clustering)."""
    coords = list(geom.coords)
    n = len(coords)
    if n < 2:
        return False
    total_len = float(geom.length)
    gap = math.hypot(coords[-1][0] - coords[0][0], coords[-1][1] - coords[0][1])
    # Single very long straight line (> 15 mm paper) is a wire or architectural wall, not a discrete lighting symbol
    if n == 2 and total_len > 15.0:
        return True
    # Open multi-vertex smooth curve spanning >= 4.5 mm paper between distinct endpoints = wiring arc!
    if n >= 3 and total_len >= 4.5 and gap >= 3.2:
        turns = 0.0
        sharp = False
        for k in range(1, n - 1):
            v1x, v1y = coords[k][0] - coords[k - 1][0], coords[k][1] - coords[k - 1][1]
            v2x, v2y = coords[k + 1][0] - coords[k][0], coords[k + 1][1] - coords[k][1]
            l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
            if l1 > 1e-5 and l2 > 1e-5:
                ang = math.degrees(math.acos(max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (l1 * l2)))))
                if ang > 55.0:
                    sharp = True
                    break
                turns += ang
        if not sharp and (turns <= 175.0) and (gap / max(total_len, 1e-6) >= 0.45):
            return True
    return False


def _convex_hull_2d(pts: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    """Andrew's monotone chain 2D convex hull in pure Python (O(N log N))."""
    uniq = sorted({(round(p[0], 5), round(p[1], 5)) for p in pts})
    if len(uniq) <= 2:
        return uniq

    def _cross(o: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[tuple[float, float]] = []
    for p in uniq:
        while len(lower) >= 2 and _cross(lower[-2], lower[-1], p) <= 0.0:
            lower.pop()
        lower.append(p)
    upper: list[tuple[float, float]] = []
    for p in reversed(uniq):
        while len(upper) >= 2 and _cross(upper[-2], upper[-1], p) <= 0.0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _min_area_obb_axes(
    pts: Sequence[tuple[float, float]],
    cx: float,
    cy: float,
) -> tuple[float, float, float, float, float, float, float]:
    """Computes minimum-area oriented bounding box (exact rotation invariance even for 4-fold squares at 45 deg)."""
    hull = _convex_hull_2d(pts)
    nh = len(hull)
    if nh < 2:
        return 0.2, 0.1, 0.0, 1.0, 0.0, 0.0, 1.0
    if nh == 2:
        dx, dy = hull[1][0] - hull[0][0], hull[1][1] - hull[0][1]
        el = math.hypot(dx, dy)
        if el <= 1e-6:
            return 0.2, 0.1, 0.0, 1.0, 0.0, 0.0, 1.0
        u1x, u1y = dx / el, dy / el
        u2x, u2y = -u1y, u1x
        theta = math.atan2(u1y, u1x) % math.pi
        return max(0.2, el), 0.1, theta, u1x, u1y, u2x, u2y

    best_area = float("inf")
    best_res: tuple[float, float, float, float, float, float, float] | None = None
    for k in range(nh):
        p0 = hull[k]
        p1 = hull[(k + 1) % nh]
        ex, ey = p1[0] - p0[0], p1[1] - p0[1]
        el = math.hypot(ex, ey)
        if el <= 1e-6:
            continue
        u1x, u1y = ex / el, ey / el
        u2x, u2y = -u1y, u1x
        min_u = min_v = float("inf")
        max_u = max_v = float("-inf")
        for hx, hy in hull:
            rx, ry = hx - cx, hy - cy
            u_val = rx * u1x + ry * u1y
            v_val = rx * u2x + ry * u2y
            min_u = min(min_u, u_val)
            max_u = max(max_u, u_val)
            min_v = min(min_v, v_val)
            max_v = max(max_v, v_val)
        su = max_u - min_u
        sv = max_v - min_v
        area = su * sv
        if sv > su + 1e-7:
            su, sv = sv, su
            u1x, u1y, u2x, u2y = u2x, u2y, -u1x, -u1y
        theta = math.atan2(u1y, u1x) % math.pi
        if best_res is None or area < best_area - 1e-6 or (abs(area - best_area) <= 1e-6 and theta < best_res[2]):
            best_area = area
            best_res = (max(0.2, su), max(0.1, sv), theta, u1x, u1y, u2x, u2y)

    if best_res is None:
        return 0.2, 0.1, 0.0, 1.0, 0.0, 0.0, 1.0
    return best_res


def compute_rotation_invariant_descriptor(
    comp_items: Sequence[ExtractedGeomItem],
    style_signatures: dict[str, str],
) -> tuple[SymbolDescriptor, tuple[float, float], tuple[float, float, float, float]]:
    """Computes a rotation- & translation-invariant OBB geometric descriptor for a clustered symbol instance."""
    pts: list[tuple[float, float]] = []
    total_stroke_len = 0.0
    filled_area = 0.0
    closed_loops = 0
    is_solid = False
    lws: list[float] = []
    diag_strokes = 0

    bx0 = by0 = float("inf")
    bx1 = by1 = float("-inf")

    for it in comp_items:
        g = it.geom
        if g is None or g.is_empty:
            continue
        _col, lw, is_f, _ = _parse_style_layer_meta(it.layer, style_signatures.get(it.layer, ""))
        lws.append(lw)
        if is_f:
            is_solid = True
        b = g.bounds
        bx0 = min(bx0, b[0])
        by0 = min(by0, b[1])
        bx1 = max(bx1, b[2])
        by1 = max(by1, b[3])

        if g.geom_type == "Polygon":
            closed_loops += 1
            filled_area += float(g.area)
            total_stroke_len += float(g.length)
            ring = list(g.exterior.coords)
            for k in range(len(ring) - 1):
                p0, p1 = ring[k], ring[k + 1]
                pts.append((float(p0[0]), float(p0[1])))
                pts.append((0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1])))
        elif g.geom_type == "LineString":
            total_stroke_len += float(g.length)
            c = list(g.coords)
            if len(c) >= 4 and math.hypot(c[-1][0] - c[0][0], c[-1][1] - c[0][1]) <= 0.15:
                closed_loops += 1
            for k in range(len(c) - 1):
                p0, p1 = c[k], c[k + 1]
                pts.append((float(p0[0]), float(p0[1])))
                pts.append((0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1])))
            pts.append((float(c[-1][0]), float(c[-1][1])))

    if not pts:
        desc = SymbolDescriptor(0.0, 0.0, 1.0, 0, 0, 0.0, 0.0, 0.0, 0.15, False, False, 0.0)
        return desc, (0.0, 0.0), (0.0, 0.0, 0.0, 0.0)

    n_p = len(pts)
    cx = sum(p[0] for p in pts) / n_p
    cy = sum(p[1] for p in pts) / n_p

    # Minimum-area oriented bounding box on convex hull (exact rotation invariance even for 4-fold squares at 45 deg!)
    major_mm, minor_mm, theta, u1x, u1y, u2x, u2y = _min_area_obb_axes(pts, cx, cy)
    aspect = major_mm / minor_mm

    # Radial CV around centroid: ~0.05 for circles, ~0.18 for squares, >0.35 for elongated linear bars
    radii = [math.hypot(p[0] - cx, p[1] - cy) for p in pts]
    mean_r = sum(radii) / max(len(radii), 1)
    radial_cv = (
        math.sqrt(sum((r - mean_r) ** 2 for r in radii) / len(radii)) / max(mean_r, 1e-4)
        if mean_r > 1e-4
        else 0.0
    )

    # Check for diagonal X-cross strokes inside symbol local frame (e.g. emergency/exit or panel X)
    for it in comp_items:
        if it.geom is not None and it.geom.geom_type == "LineString" and len(it.geom.coords) == 2:
            p0, p1 = it.geom.coords[0], it.geom.coords[1]
            dx, dy = p1[0] - p0[0], p1[1] - p0[1]
            sl = math.hypot(dx, dy)
            if sl >= 0.45 * major_mm:
                du = abs(dx * u1x + dy * u1y) / sl
                dv = abs(dx * u2x + dy * u2y) / sl
                if du > 0.25 and dv > 0.25:
                    diag_strokes += 1

    # Dense hatched fill detection (e.g. closely packed parallel strokes inside a luminaire body)
    if not is_solid and len(comp_items) >= 6 and total_stroke_len >= 4.0 * (major_mm + minor_mm):
        is_solid = True

    lw_med = sorted(lws)[len(lws) // 2] if lws else 0.15
    ang_deg = (math.degrees(theta) % 180.0)
    desc = SymbolDescriptor(
        major_mm=major_mm,
        minor_mm=minor_mm,
        aspect=aspect,
        stroke_count=len(comp_items),
        closed_loop_count=closed_loops,
        total_stroke_len_mm=total_stroke_len,
        filled_area_mm2=filled_area,
        radial_cv=radial_cv,
        lw_bin_mm=lw_med,
        is_solid_filled=is_solid,
        has_cross_diagonals=(diag_strokes >= 2),
        angle_deg=ang_deg,
    )
    return desc, (cx, cy), (bx0, by0, bx1, by1)


def _descriptor_distance(a: SymbolDescriptor, b: SymbolDescriptor) -> float:
    """Normalized rotation-invariant distance between two symbol geometric descriptors (< 0.40 = same family)."""
    d_maj = abs(a.major_mm - b.major_mm) / max(a.major_mm, b.major_mm, 0.5)
    d_min = abs(a.minor_mm - b.minor_mm) / max(a.minor_mm, b.minor_mm, 0.5)
    d_asp = abs(a.aspect - b.aspect) / max(a.aspect, b.aspect, 1.0)
    d_rad = abs(a.radial_cv - b.radial_cv) * 1.5
    d_fill = 0.25 if a.is_solid_filled != b.is_solid_filled else 0.0
    d_cross = 0.20 if a.has_cross_diagonals != b.has_cross_diagonals else 0.0
    d_loop = 0.18 if ((a.closed_loop_count > 0) != (b.closed_loop_count > 0)) else 0.0
    return 1.3 * d_maj + 1.1 * d_min + 0.9 * d_asp + d_rad + d_fill + d_cross + d_loop


_LEGEND_ALLOWED_SCHED_TYPES = frozenset({"", "GENERIC", "MEP", "ELECTRICAL", "LEGEND", "SYMBOL_LEGEND", "LIGHTING_LEGEND"})
_NON_LEGEND_SCHED_RE = re.compile(
    r"(?:\b(?:DISTRIBUTION\s+BOARD|LOAD\s+SCHEDULE|PANEL\s+SCHEDULE|PANELBOARD|SWITCHBOARD|"
    r"BREAKER|MCB|MCCB|RCBO|CIRCUIT\s+NO|CKT\s*NO|FEEDER|DOOR\s+SCHEDULE|WINDOW\s+SCHEDULE|"
    r"FINISH(?:ES)?\s+SCHEDULE|REBAR\s+SCHEDULE|BAR\s+BENDING|COLUMN\s+SCHEDULE|BEAM\s+SCHEDULE|"
    r"FOOTING\s+SCHEDULE|ROOM\s+SCHEDULE|REVISION|DRAWING\s+LIST|SHEET\s+INDEX|"
    r"BUILDING\s+SECTION|CROSS\s+SECTION|ELEVATION)\b|"
    r"لوحة\s+توزيع|جدول\s+الأحمال|جدول\s+الأبواب|جدول\s+الشبابيك|جدول\s+التشطيبات|قائمة\s+اللوحات|قطاع)",
    re.IGNORECASE,
)
_EXPLICIT_LEGEND_CUE_RE = re.compile(
    r"(?:\b(?:LEGEND|SYMBOLS?|LUMINAIRE\s+(?:SCHEDULE|LEGEND|TYPES?|LIST)|"
    r"FIXTURE\s+(?:SCHEDULE|LEGEND|TYPES?|LIST)|LIGHTING\s+(?:LEGEND|FIXTURE|SYMBOL|SCHEDULE)|"
    r"ELECTRICAL\s+(?:LEGEND|SYMBOLS?))\b|"
    r"دليل\s*الرموز|رموز\s*(?:الإنارة|الكهرباء)|جدول\s*(?:الكشافات|الإنارة|الرموز))",
    re.IGNORECASE,
)
_ELEVATION_OR_FLOOR_DESC_RE = re.compile(
    r"(?:[+-]\s*\d+(?:\.\d+)?\s*(?:m|mm|cm)\b|"
    r"\b(?:ground|first|second|third|fourth|fifth|roof|basement|mezzanine|typical|upper|lower)?\s*floor\s+level\b|"
    r"\b(?:ffl|ssl|tos|toc|f\.f\.l|s\.s\.l|el\.|elev\.?|elevation|datum|soffit|slab\s+level|parapet|section\s+[a-z0-9])\b|"
    r"منسوب|سطح|الدور\s+(?:الأرضي|الأول|الثاني|الثالث|المتكرر))",
    re.IGNORECASE,
)
_CIRCUIT_WAY_ONLY_RE = re.compile(r"^\d+[RYB]?$", re.IGNORECASE)
_DB_HEADER_COL_RE = re.compile(r"\b(?:BREAKER|MCB|MCCB|RCBO|PHASE|AMPS|KVA|KW|CKT|CIRCUIT)\b", re.IGNORECASE)


_LEGEND_CROSSREF_RE = re.compile(
    r"(?:\b(?:see|refer(?:\s+to)?|per|as\s+shown\s+(?:on|in)|for\s+details?\s+see|consult|check|general\s+note|note\s*:)\b.*?\b(?:legend|symbols?)\b|"
    r"\b(?:legend|symbols?)\b.*?\b(?:on\s+(?:sheet|dwg|drawing)|dwg\.?\s*no|sheet\s+[a-z0-9]|separate\s+sheet)\b|"
    r"(?:انظر|راجع|حسب)\s*.*?(?:دليل\s*الرموز|الرموز))",
    re.IGNORECASE,
)
_SECTION_SHEET_TITLE_RE = re.compile(
    r"(?:\b(?:building\s+section|cross\s+section|section\s+[a-z0-9]+(?:\s*[-/]\s*[a-z0-9]+)?|"
    r"(?:north|south|east|west|front|rear|side)?\s*elevation)\b|قطاع\s+[أ-يA-Z0-9]|واجهة)",
    re.IGNORECASE,
)
_SWITCH_DESC_POS_RE = re.compile(
    r"(?:\b(?:switch(?:es)?|push\s*button|dimmer|sensor|motion\s*detector|occupancy|photocell|timer)\b|"
    r"مفتاح|مفاتيح|حساس)",
    re.IGNORECASE,
)
_SWITCH_DESC_EXCL_RE = re.compile(
    r"(?:\b(?:socket|outlet|receptacle|spur|switched\s+(?:socket|fused|spur|outlet|fcu|disconnect|isolator)|fcu|fused\s+connection)\b|"
    r"بريزة|براز|مأخذ|ماخذ)",
    re.IGNORECASE,
)


def _is_switch_legend_description(type_code: str, desc: str) -> bool:
    """Deterministically identifies lighting switches/controls while excluding switched power sockets & spurs."""
    if type_code in _SWITCH_TYPE_CODES:
        return True
    if not desc:
        return False
    if _SWITCH_DESC_EXCL_RE.search(desc):
        return False
    return bool(_SWITCH_DESC_POS_RE.search(desc))


def extract_legend_symbol_templates(
    legend_schedules: Sequence[Any] | None = None,
    legend_texts: Sequence[Any] | None = None,
    ref_view_titles: Sequence[str] | None = None,
    ref_view_types: Sequence[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Extracts verified symbol type-code templates from explicit --ref Legend sheets/tables only."""
    templates: dict[str, dict[str, Any]] = {}
    for sched in legend_schedules or []:
        if isinstance(sched, dict):
            s_type = str(sched.get("schedule_type") or "").strip().upper()
            s_ckts = sched.get("electrical_circuits") or []
            s_title = str(sched.get("title") or "")
            s_headers = [str(h) for h in (sched.get("headers") or [])]
            s_rows = sched.get("rows") or []
        else:
            s_type = str(getattr(sched, "schedule_type", "") or "").strip().upper()
            s_ckts = getattr(sched, "electrical_circuits", None) or []
            s_title = str(getattr(sched, "title", "") or "")
            s_headers = [str(h) for h in (getattr(sched, "headers", None) or [])]
            s_rows = getattr(sched, "rows", None) or []
        if s_type not in _LEGEND_ALLOWED_SCHED_TYPES or s_ckts:
            continue
        headers_u = " ".join(s_headers)
        meta_txt = f"{s_title} {headers_u}".strip()
        if _NON_LEGEND_SCHED_RE.search(meta_txt) or _DB_HEADER_COL_RE.search(headers_u):
            continue
        if not _EXPLICIT_LEGEND_CUE_RE.search(meta_txt) or _LEGEND_CROSSREF_RE.search(s_title):
            continue
        code_col = next((h for h in s_headers if any(k in h.upper() for k in ("CODE", "TYPE", "MARK", "TAG", "SYMBOL", "الرمز", "النوع"))), "")
        desc_col = next((h for h in s_headers if any(k in h.upper() for k in ("DESC", "DETAIL", "NAME", "SPEC", "البيان", "الوصف"))), "")
        if not code_col and s_headers:
            code_col = s_headers[0]
        if not desc_col and len(s_headers) >= 2:
            desc_col = s_headers[1]
        for row in s_rows:
            if not isinstance(row, dict):
                continue
            raw_code = str(row.get(code_col, "") or "").strip().upper()
            raw_desc = str(row.get(desc_col, "") or "").strip()
            if not raw_code:
                continue
            tok = raw_code.split()[0]
            if not tok or len(tok) > 12:
                continue
            if ROOM_CODE_RE.match(tok) or _CIRCUIT_WAY_ONLY_RE.match(tok):
                continue
            if not (FIXTURE_TYPE_CODE_RE.match(tok) or tok in _SWITCH_TYPE_CODES):
                continue
            if raw_desc and _ELEVATION_OR_FLOOR_DESC_RE.search(raw_desc):
                continue
            key = tok
            is_sc = bool(_SELF_CONTAINED_RE.search(raw_desc))
            sys_hint = (
                "CBS"
                if _CBS_DB_RE.search(raw_desc)
                else ("Normal" if is_sc else ("Emergency" if _EMERGENCY_DB_RE.search(raw_desc) else ""))
            )
            templates[key] = {
                "type_code": key,
                "description": raw_desc or f"Fixture {key}",
                "electrical_system_hint": sys_hint,
                "self_contained_emergency": is_sc,
                "is_switch": _is_switch_legend_description(key, raw_desc),
                "source": "table",
            }

    # Support plain-text Legend lines ONLY on sheets carrying standalone Legend headings (never Sections/Elevations/DB schedules
    # or notes containing cross-references like "SEE ELECTRICAL LEGEND ON SHEET E-001").
    def _is_standalone_legend_heading(text_s: str) -> bool:
        t_clean = text_s.strip()
        if not t_clean or len(t_clean) > 85:
            return False
        if _NON_LEGEND_SCHED_RE.search(t_clean) or _SECTION_SHEET_TITLE_RE.search(t_clean):
            return False
        if _LEGEND_CROSSREF_RE.search(t_clean):
            return False
        return bool(_EXPLICIT_LEGEND_CUE_RE.search(t_clean))

    has_legend_view_title = any(
        _is_standalone_legend_heading(str(vt or ""))
        for vt in (ref_view_titles or [])
    )
    has_non_legend_view_title = any(
        bool(str(vt or "").strip())
        and (_NON_LEGEND_SCHED_RE.search(str(vt)) or _SECTION_SHEET_TITLE_RE.search(str(vt)))
        for vt in (ref_view_titles or [])
    )
    has_section_view_type = any(
        str(vtype or "").strip().upper() in ("SECTION", "ELEVATION", "DETAIL_SECTION")
        for vtype in (ref_view_types or [])
    )

    if (has_non_legend_view_title or has_section_view_type) and not has_legend_view_title and not templates:
        return templates

    has_sheet_legend_cue = bool(templates) or has_legend_view_title
    has_section_text_header = False
    if not has_sheet_legend_cue and legend_texts:
        for t in legend_texts:
            if isinstance(t, dict):
                if not t.get("is_readable", True):
                    continue
                txt = str(t.get("text") or "").strip()
            else:
                if not getattr(t, "is_readable", True):
                    continue
                txt = str(getattr(t, "text", "") or "").strip()
            if not txt:
                continue
            if _SECTION_SHEET_TITLE_RE.search(txt) or _NON_LEGEND_SCHED_RE.search(txt):
                has_section_text_header = True
            if _is_standalone_legend_heading(txt):
                has_sheet_legend_cue = True
                break

    if has_sheet_legend_cue and not (has_section_text_header and not templates and not has_legend_view_title):
        for t in legend_texts or []:
            if isinstance(t, dict):
                if not t.get("is_readable", True):
                    continue
                txt = str(t.get("text") or "").strip()
            else:
                if not getattr(t, "is_readable", True):
                    continue
                txt = str(getattr(t, "text", "") or "").strip()
            m_ln = re.match(r"^([A-Z]{1,3}\d{1,2}[A-Z]?|PB\d?|S[1-3]?|SW|DIM|OS|MS)\s*[:=\-]\s*(.{4,100})$", txt, re.IGNORECASE)
            if m_ln:
                key = m_ln.group(1).upper()
                desc = m_ln.group(2).strip()
                if ROOM_CODE_RE.match(key) or _CIRCUIT_WAY_ONLY_RE.match(key):
                    continue
                if _ELEVATION_OR_FLOOR_DESC_RE.search(desc):
                    continue
                if key not in templates and (FIXTURE_TYPE_CODE_RE.match(key) or key in _SWITCH_TYPE_CODES):
                    is_sc = bool(_SELF_CONTAINED_RE.search(desc))
                    sys_hint = (
                        "CBS"
                        if _CBS_DB_RE.search(desc)
                        else ("Normal" if is_sc else ("Emergency" if _EMERGENCY_DB_RE.search(desc) else ""))
                    )
                    templates[key] = {
                        "type_code": key,
                        "description": desc,
                        "electrical_system_hint": sys_hint,
                        "self_contained_emergency": is_sc,
                        "is_switch": _is_switch_legend_description(key, desc),
                        "source": "text",
                    }
    return templates


def discover_flattened_symbols(
    items: Sequence[ExtractedGeomItem],
    texts: Sequence[DecodedTextEntity],
    *,
    excluded_handles: set[str],
    wire_consumed_handles: set[str],
    arrowhead_handles: set[str],
    style_signatures: dict[str, str],
    legend_templates: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[DiscoveredSymbolCluster], list[DiscoveredSymbolInstance], set[str]]:
    """Discovers discrete electrical symbol instances invariant to rotation and fuses co-located type tags.

    Supports both Dual-Mode options:
    - Legend-Anchored when ``legend_templates`` is non-empty (--ref Legend supplied)
    - Legend-Less numbered visual proof gallery confirmation when absent
    """
    sigs = style_signatures or {}
    l_tpls = legend_templates or {}
    discovery_mode = "LEGEND_ANCHORED" if l_tpls else "VISUAL_GALLERY"

    # 1. Collect candidate discrete symbol primitives (compact polygons, compact non-wire stroke primitives)
    # Exclude open homerun wire stubs terminating directly at a detected homerun arrowhead!
    arrow_bbs: list[tuple[float, float, float, float]] = []
    if arrowhead_handles:
        for it in items:
            if it.handle in arrowhead_handles and it.geom is not None and not it.geom.is_empty:
                ab = it.geom.bounds
                arrow_bbs.append((ab[0] - 2.2, ab[1] - 2.2, ab[2] + 2.2, ab[3] + 2.2))

    skip_all = excluded_handles | wire_consumed_handles | arrowhead_handles
    sym_prims: list[ExtractedGeomItem] = []
    for it in items:
        if it.handle in skip_all or it.geom is None or it.geom.is_empty:
            continue
        g = it.geom
        b = g.bounds
        bw, bh = b[2] - b[0], b[3] - b[1]
        max_dim = max(bw, bh)
        if max_dim > 22.0 or max_dim < 0.25:
            continue
        if g.geom_type == "LineString":
            if _is_smooth_wire_arc(g):
                continue
            # Reject long open segments that act as inter-fixture straight wires (> 13.5 mm)
            glen = float(g.length)
            if glen > 13.5 and not it.is_closed:
                continue
            # Reject straight homerun wire stubs (>= 3.5 mm) whose endpoint lands on a homerun arrowhead!
            if not it.is_closed and glen >= 3.5 and arrow_bbs:
                coords_ls = list(g.coords)
                if len(coords_ls) >= 2:
                    p_s = (float(coords_ls[0][0]), float(coords_ls[0][1]))
                    p_e = (float(coords_ls[-1][0]), float(coords_ls[-1][1]))
                    if any(
                        (ab[0] <= p_s[0] <= ab[2] and ab[1] <= p_s[1] <= ab[3])
                        or (ab[0] <= p_e[0] <= ab[2] and ab[1] <= p_e[1] <= ab[3])
                        for ab in arrow_bbs
                    ):
                        continue
            sym_prims.append(it)
        elif g.geom_type == "Polygon":
            area = float(g.area)
            if 0.15 <= area <= 350.0:
                sym_prims.append(it)

    if not sym_prims:
        return [], [], set()

    # Fast grid-hash spatial clustering of touching/cohesive symbol primitives (pure-Python bbox overlap, ~20x faster!)
    tol_mm = 0.40
    cell = 2.0
    n_p = len(sym_prims)
    p_boxes: list[tuple[float, float, float, float]] = [it.geom.bounds for it in sym_prims]
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    for i, (x0, y0, x1, y1) in enumerate(p_boxes):
        for gx in range(int((x0 - tol_mm) // cell), int((x1 + tol_mm) // cell) + 1):
            for gy in range(int((y0 - tol_mm) // cell), int((y1 + tol_mm) // cell) + 1):
                grid[(gx, gy)].append(i)

    par = list(range(n_p))
    comp_bbox: list[list[float]] = [[b[0], b[1], b[2], b[3]] for b in p_boxes]

    def _find(x: int) -> int:
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    def _try_union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra == rb:
            return
        ba, bb = comp_bbox[ra], comp_bbox[rb]
        nx0, ny0 = min(ba[0], bb[0]), min(ba[1], bb[1])
        nx1, ny1 = max(ba[2], bb[2]), max(ba[3], bb[3])
        if (nx1 - nx0) > 22.0 or (ny1 - ny0) > 22.0:
            return
        par[rb] = ra
        comp_bbox[ra] = [nx0, ny0, nx1, ny1]

    for bucket in grid.values():
        m = len(bucket)
        if m < 2:
            continue
        # Ultra-dense fixture hatch cell (e.g. hatched rectangular luminaire with 40+ parallel fill strokes):
        # union all tightly co-located tiny strokes in O(m) without quadratic Shapely calls!
        if m > 40:
            anchor = bucket[0]
            for bi in range(1, m):
                ib = bucket[bi]
                ax0, ay0, ax1, ay1 = p_boxes[anchor]
                bx0, by0, bx1, by1 = p_boxes[ib]
                if not (bx0 > ax1 + tol_mm * 2.5 or ax0 > bx1 + tol_mm * 2.5 or by0 > ay1 + tol_mm * 2.5 or ay0 > by1 + tol_mm * 2.5):
                    _try_union(anchor, ib)
            continue
        for bi in range(m):
            ia = bucket[bi]
            ax0, ay0, ax1, ay1 = p_boxes[ia]
            ga = sym_prims[ia].geom
            for bj in range(bi + 1, m):
                ib = bucket[bj]
                if _find(ia) == _find(ib):
                    continue
                bx0, by0, bx1, by1 = p_boxes[ib]
                if bx0 > ax1 + tol_mm or ax0 > bx1 + tol_mm or by0 > ay1 + tol_mm or ay0 > by1 + tol_mm:
                    continue
                # Fast pure-Python accept for tiny overlapping strokes; Shapely distance only for larger diagonal strokes
                if (
                    (ax1 - ax0) <= 2.5 and (ay1 - ay0) <= 2.5 and (bx1 - bx0) <= 2.5 and (by1 - by0) <= 2.5
                ) or ga.distance(sym_prims[ib].geom) <= tol_mm:
                    _try_union(ia, ib)

    raw_comps: dict[int, list[ExtractedGeomItem]] = defaultdict(list)
    for i, it in enumerate(sym_prims):
        raw_comps[_find(i)].append(it)

    # 3. Extract fixture type-code text spans and DB panel callout spans
    type_spans: list[tuple[int, float, float, str]] = []
    panel_spans: list[tuple[float, float, str]] = []
    for idx_t, t in enumerate(texts):
        if not t.is_readable:
            continue
        txt = (t.text or "").strip()
        if not txt or len(txt) > 32:
            continue
        if DB_PANEL_CALLOUT_RE.search(txt) and "/" not in txt:
            panel_spans.append((float(t.x), float(t.y), txt.upper()))
            continue
        _pid, cno, is_exp = parse_circuit_tag_text(txt)
        if is_exp or cno or ROOM_CODE_RE.match(txt):
            continue
        up = txt.upper()
        if FIXTURE_TYPE_CODE_RE.match(up) or up in _SWITCH_TYPE_CODES or up in l_tpls:
            type_spans.append((idx_t, float(t.x), float(t.y), up))

    # 4. Build candidate symbol instances with rotation-invariant descriptors
    cand_instances: list[tuple[list[ExtractedGeomItem], SymbolDescriptor, tuple[float, float], tuple[float, float, float, float]]] = []
    for comp_items in raw_comps.values():
        desc, centroid, bbox = compute_rotation_invariant_descriptor(comp_items, sigs)
        # Filter out single isolated straight ticks (likely stray wiring stubs, not discrete symbols!)
        if desc.stroke_count == 1 and desc.closed_loop_count == 0 and not desc.is_solid_filled:
            continue
        if desc.major_mm < 0.7 or desc.major_mm > 22.0:
            continue
        cand_instances.append((comp_items, desc, centroid, bbox))

    # 5. Greedy 1-to-1 nearest type-code text tag fusion (separates identical-shape D01 vs D02 vs D03 deterministically!)
    pair_cands: list[tuple[float, int, int, str]] = []
    for i_inst, (_citems, desc, (cx, cy), _bb) in enumerate(cand_instances):
        max_r = max(5.8, desc.major_mm * 1.15)
        for ti, tx, ty, tcode in type_spans:
            d = math.hypot(tx - cx, ty - cy)
            if d <= max_r:
                pair_cands.append((d, i_inst, ti, tcode))
    pair_cands.sort(key=lambda x: x[0])

    inst_type_code: dict[int, str] = {}
    used_text_ids: set[int] = set()
    for _d, i_inst, ti, tcode in pair_cands:
        if i_inst in inst_type_code or ti in used_text_ids:
            continue
        inst_type_code[i_inst] = tcode
        used_text_ids.add(ti)

    # 6. Build DiscoveredSymbolInstance list + cluster into rotation-invariant families
    instances: list[DiscoveredSymbolInstance] = []
    consumed_sym_handles: set[str] = set()

    # Keep all type-tagged instances AND recurring/solid/closed untagged fixture/switch instances
    untagged_groups: list[list[int]] = []
    untagged_reps: list[SymbolDescriptor] = []
    untagged_indices: list[int] = []

    for i_inst, (_citems, desc, _centroid, _bbox) in enumerate(cand_instances):
        tcode = inst_type_code.get(i_inst, "")
        if not tcode:
            # Skip tiny unclosed 2-stroke noise unless solid/closed/switch-like
            if desc.closed_loop_count == 0 and not desc.is_solid_filled and desc.stroke_count < 3:
                continue
            untagged_indices.append(i_inst)

    # Cluster untagged instances purely by rotation-invariant descriptor similarity
    for i_inst in untagged_indices:
        desc = cand_instances[i_inst][1]
        best_g = -1
        best_d = 0.42
        for gi, rep in enumerate(untagged_reps):
            d = _descriptor_distance(desc, rep)
            if d < best_d:
                best_d = d
                best_g = gi
        if best_g != -1:
            untagged_groups[best_g].append(i_inst)
        else:
            untagged_reps.append(desc)
            untagged_groups.append([i_inst])

    # Assign final cluster keys:
    # - Tagged: "SYM_<TYPE_CODE>" (0 cross-merges between D01, D02, D03, D04!)
    # - Untagged recurring (>= 2 instances, or panel box near DB callout): "SYM_U<NN>" (or "PANEL_<NN>")
    cluster_members: dict[str, list[int]] = defaultdict(list)
    for i_inst, tcode in inst_type_code.items():
        cluster_members[f"SYM_{tcode}"].append(i_inst)

    u_seq = 0
    for grp in sorted(untagged_groups, key=len, reverse=True):
        rep = cand_instances[grp[0]][1]
        # Check if adjacent to a DB panel callout
        is_panel_grp = any(
            any(math.hypot(px - cand_instances[ii][2][0], py - cand_instances[ii][2][1]) <= 8.5 for px, py, _ in panel_spans)
            for ii in grp
        ) and rep.closed_loop_count >= 1 and rep.major_mm >= 2.2
        if len(grp) < 2 and not is_panel_grp:
            continue
        u_seq += 1
        ckey = f"PANEL_U{u_seq:02d}" if is_panel_grp else f"SYM_U{u_seq:02d}"
        cluster_members[ckey].extend(grp)

    clusters: list[DiscoveredSymbolCluster] = []
    inst_seq = 0
    c_no = 0
    # Order clusters deterministically: type-tagged by descending count, then untagged by descending count
    ordered_ckeys = sorted(
        cluster_members.keys(),
        key=lambda k: (0 if not k.startswith(("SYM_U", "PANEL_U")) else 1, -len(cluster_members[k]), k),
    )

    for ckey in ordered_ckeys:
        m_idxs = cluster_members[ckey]
        if not m_idxs:
            continue
        c_no += 1
        tcode = ckey[4:] if (ckey.startswith("SYM_") and not ckey.startswith("SYM_U")) else ""
        tpl = l_tpls.get(tcode, {})
        rep_desc = cand_instances[m_idxs[0]][1]
        is_panel = ckey.startswith("PANEL_")
        # Detect switch symbols (small circle/dot <= 2.2 mm with 1-3 ticks, or switch type code)
        is_switch = bool(tpl.get("is_switch", False)) or (tcode in _SWITCH_TYPE_CODES) or (
            not tcode
            and not is_panel
            and rep_desc.major_mm <= 2.8
            and rep_desc.minor_mm <= 2.2
            and not rep_desc.is_solid_filled
            and rep_desc.closed_loop_count <= 1
        )
        leg_desc = str(tpl.get("description") or "")
        sys_hint = str(tpl.get("electrical_system_hint") or "")
        is_sc = bool(tpl.get("self_contained_emergency", False))
        if tcode:
            lbl = f"{tcode} - {leg_desc}" if leg_desc else f"Fixture Type {tcode}"
        elif is_panel:
            lbl = f"Distribution Panel Box ({ckey})"
        elif is_switch:
            lbl = f"Untagged Switch/Control ({ckey})"
        else:
            shape_w = "Linear" if rep_desc.aspect >= 2.2 else ("Circular" if rep_desc.radial_cv <= 0.14 else "Rectangular")
            lbl = f"Untagged {shape_w} Luminaire ({ckey})"

        angles_seen = sorted({round(cand_instances[ii][1].angle_deg / 5.0) * 5.0 for ii in m_idxs})
        inst_ids_c: list[str] = []
        sample_bbs: list[list[float]] = []

        for ii in sorted(m_idxs, key=lambda idx_k: (round(cand_instances[idx_k][2][0], 1), round(cand_instances[idx_k][2][1], 1))):
            citems, desc, centroid, bbox = cand_instances[ii]
            inst_seq += 1
            iid = f"SYMI_{inst_seq:04d}"
            handles = [it.handle for it in citems]
            consumed_sym_handles.update(handles)
            inst_ids_c.append(iid)
            if len(sample_bbs) < 8:
                sample_bbs.append([round(v, 2) for v in bbox])
            instances.append(
                DiscoveredSymbolInstance(
                    instance_id=iid,
                    cluster_id=ckey,
                    label=lbl,
                    type_code=tcode,
                    is_switch=is_switch,
                    is_panel=is_panel,
                    centroid_mm=centroid,
                    bbox_mm=bbox,
                    rotation_deg=desc.angle_deg,
                    descriptor=desc,
                    item_handles=handles,
                    legend_description=leg_desc,
                    electrical_system_hint=sys_hint,
                    self_contained_emergency=is_sc,
                )
            )

        clusters.append(
            DiscoveredSymbolCluster(
                cluster_id=ckey,
                cluster_no=c_no,
                label=lbl,
                type_code=tcode,
                count=len(m_idxs),
                is_switch=is_switch,
                is_panel=is_panel,
                discovery_mode=discovery_mode,
                legend_description=leg_desc,
                electrical_system_hint=sys_hint,
                self_contained_emergency=is_sc,
                rotation_angles_deg=angles_seen[:8],
                representative_descriptor=rep_desc,
                instance_ids=inst_ids_c,
                sample_bboxes_mm=sample_bbs,
            )
        )

    matched_legend_clusters = sum(1 for c in clusters if not c.is_panel and bool(c.legend_description))
    eff_mode = "LEGEND_ANCHORED" if matched_legend_clusters >= 1 else "VISUAL_GALLERY"
    for c in clusters:
        c.discovery_mode = eff_mode

    return clusters, instances, consumed_sym_handles


# ---------------------------------------------------------------------------
# Stage 5: Multi-DB Zone Partitioning & Short-Tag Binding (Decision #2 Option A)
# ---------------------------------------------------------------------------

def _collect_schedule_dbs_by_system(schedules: Sequence[Any] | None) -> dict[str, set[str]]:
    """Collects distinct DB panel IDs grouped by Normal / Emergency / CBS from ELECTRICAL_DB schedules."""
    by_sys: dict[str, set[str]] = {"Normal": set(), "Emergency": set(), "CBS": set()}
    for sc in schedules or []:
        if isinstance(sc, dict):
            s_type = str(sc.get("schedule_type") or "")
            s_ckts = sc.get("electrical_circuits") or []
            s_title = str(sc.get("title") or "")
        else:
            s_type = str(getattr(sc, "schedule_type", "") or "")
            s_ckts = getattr(sc, "electrical_circuits", None) or []
            s_title = str(getattr(sc, "title", "") or "")
        if s_type != "ELECTRICAL_DB":
            continue
        for ckt in s_ckts:
            if not isinstance(ckt, dict):
                continue
            pid = str(ckt.get("panel_id") or s_title or "").strip().upper()
            if not pid:
                continue
            if _CBS_DB_RE.search(pid):
                by_sys["CBS"].add(pid)
            elif _EMERGENCY_DB_RE.search(pid):
                by_sys["Emergency"].add(pid)
            else:
                by_sys["Normal"].add(pid)
    return by_sys


def detect_db_zones(
    texts: Sequence[DecodedTextEntity],
    zone_dividers: Sequence[LineString],
    schedules: Sequence[Any] | None = None,
) -> tuple[list[DBZoneProposal], list[tuple[float, float, str, str]]]:
    """Proposes deterministic Zone -> DB bindings from thick zone dividers, DB callouts, and explicit <way>/<DB> tags.

    Returns (proposed_zones, anchor_seeds[(x, y, panel_id, sys_kind)]).
    """
    # Known DB panels from --ref DB schedules
    sched_by_sys = _collect_schedule_dbs_by_system(schedules)
    sched_normal_dbs = sched_by_sys["Normal"]
    sched_emerg_dbs = sched_by_sys["Emergency"]
    sched_cbs_dbs = sched_by_sys["CBS"]

    # Extract DB anchor seeds from plan texts: DB callouts AND explicit <way>/<DB> tags
    seeds: list[tuple[float, float, str, str]] = []
    for t in texts:
        if not t.is_readable:
            continue
        txt = (t.text or "").strip()
        if not txt:
            continue
        pid_e, _cno, is_exp = parse_circuit_tag_text(txt)
        if is_exp and pid_e:
            sys_k = "CBS" if _CBS_DB_RE.search(pid_e) else ("Emergency" if _EMERGENCY_DB_RE.search(pid_e) else "Normal")
            seeds.append((float(t.x), float(t.y), pid_e, sys_k))
            continue
        found_dbs = DB_PANEL_CALLOUT_RE.findall(txt)
        if found_dbs:
            for d_tok in found_dbs:
                du = d_tok.upper()
                sys_k = "CBS" if _CBS_DB_RE.search(du) else ("Emergency" if _EMERGENCY_DB_RE.search(du) else "Normal")
                seeds.append((float(t.x), float(t.y), du, sys_k))

    # Never merge two distinct panels of the SAME system (e.g. distinct Normal panels) into one zone!
    panels_by_fam_sys: dict[tuple[str, str], set[str]] = defaultdict(set)
    for pid in sched_normal_dbs:
        panels_by_fam_sys[(_db_family_key(pid) or pid, "Normal")].add(pid)
    for pid in sched_emerg_dbs:
        panels_by_fam_sys[(_db_family_key(pid) or pid, "Emergency")].add(pid)
    for pid in sched_cbs_dbs:
        panels_by_fam_sys[(_db_family_key(pid) or pid, "CBS")].add(pid)
    for _sx, _sy, pid, sk in seeds:
        panels_by_fam_sys[(_db_family_key(pid) or pid, sk)].add(pid)
    colliding_fams = {fk for (fk, _sk), pset in panels_by_fam_sys.items() if len(pset) > 1}

    def _zone_key(pid: str) -> str:
        fk = _db_family_key(pid) or pid
        return pid if fk in colliding_fams else fk

    paired_families: dict[str, dict[str, str]] = defaultdict(dict)
    for pid in sorted(sched_normal_dbs):
        paired_families[_zone_key(pid)]["Normal"] = pid
    for pid in sorted(sched_emerg_dbs):
        paired_families[_zone_key(pid)]["Emergency"] = pid
    for pid in sorted(sched_cbs_dbs):
        paired_families[_zone_key(pid)]["CBS"] = pid
    for _sx, _sy, pid, sk in seeds:
        zk = _zone_key(pid)
        if sk not in paired_families[zk]:
            paired_families[zk][sk] = pid

    # Group seeds by collision-free zone key to build clean zone proposals
    by_fam: dict[str, list[tuple[float, float, str, str]]] = defaultdict(list)
    for sx, sy, pid, sk in seeds:
        by_fam[_zone_key(pid)].append((sx, sy, pid, sk))

    zones: list[DBZoneProposal] = []
    for z_idx, fk in enumerate(sorted(by_fam.keys()), start=1):
        pts = by_fam[fk]
        fam_map = paired_families.get(fk, {})
        norm_db = fam_map.get("Normal") or next((p[2] for p in pts if p[3] == "Normal"), "")
        emerg_db = fam_map.get("Emergency") or next((p[2] for p in pts if p[3] == "Emergency"), "")
        cbs_db = fam_map.get("CBS") or next((p[2] for p in pts if p[3] == "CBS"), "")
        if not norm_db and not emerg_db and not cbs_db:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
        lbl_parts = [x for x in (norm_db, emerg_db, cbs_db) if x]
        zones.append(
            DBZoneProposal(
                zone_id=f"ZONE_{z_idx}",
                label=" / ".join(lbl_parts),
                proposed_normal_db=norm_db,
                proposed_emergency_db=emerg_db,
                proposed_cbs_db=cbs_db,
                anchor_count=len(pts),
                centroid_mm=(cx, cy),
                bbox_mm=(min(xs), min(ys), max(xs), max(ys)),
                confidence="HIGH" if len(pts) >= 2 else "MEDIUM",
            )
        )

    return zones, seeds


def resolve_short_tag_zone_binding(
    pt_mm: tuple[float, float],
    wire_style: str,
    zones: Sequence[DBZoneProposal],
    seeds: Sequence[tuple[float, float, str, str]],
    zone_dividers: Sequence[LineString],
    confirmed_zone_bindings: dict[str, Any] | None = None,
    boundary_margin_mm: float = 5.5,
    scheduled_dbs: dict[str, set[str]] | Sequence[str] | None = None,
) -> tuple[str, str, str]:
    """Resolves a short <way> circuit tag's parent DB using zone dividers and engineer confirmation.

    Returns (panel_id, zone_id, binding_status):
    - Single DB on entire packet -> (db, zone_id, "SINGLE_DB_INFERRED")
    - Straddles a zone divider separating distinct DBs -> ("", "", "AMBIGUOUS_BOUNDARY")
    - Unambiguous zone with confirmed binding -> (db, zone_id, "ZONE_CONFIRMED")
    - Unambiguous zone without engineer confirmation -> ("", zone_id, "ZONE_PROPOSED_UNCONFIRMED")
    - No zones/seeds or blocked across divider -> ("", "", "UNLINKED")
    """
    if not zones:
        return "", "", "UNLINKED"

    # Bridged dark-emergency homerun stubs on dashed runs may yield "MIXED"; never route DASHED/MIXED to Normal DB!
    want_emerg = wire_style in ("DASHED", "MIXED")
    confirmed = confirmed_zone_bindings or {}

    # Normalize scheduled DB counts per system so multi-DB schedules never falsely trigger SINGLE_DB_INFERRED
    sched_sys_set: set[str] = set()
    sched_all_set: set[str] = set()
    if isinstance(scheduled_dbs, dict):
        sched_sys_set = {
            str(x).strip().upper()
            for x in (scheduled_dbs.get("Emergency" if want_emerg else "Normal") or ())
            if str(x).strip()
        }
        for vs in scheduled_dbs.values():
            sched_all_set.update(str(x).strip().upper() for x in (vs or ()) if str(x).strip())
    elif scheduled_dbs:
        for raw_db in scheduled_dbs:
            du = str(raw_db or "").strip().upper()
            if not du:
                continue
            sched_all_set.add(du)
            if (want_emerg and _EMERGENCY_DB_RE.search(du)) or (
                not want_emerg and not _EMERGENCY_DB_RE.search(du) and not _CBS_DB_RE.search(du)
            ):
                sched_sys_set.add(du)

    # Filter eligible zones by matching electrical system so a stray CBS-only riser callout never hijacks
    # or ambiguates Normal SOLID / Emergency DASHED multi-DB zone resolution!
    if want_emerg and any(z.proposed_emergency_db for z in zones):
        eligible_zones = [z for z in zones if z.proposed_emergency_db]
    elif not want_emerg and any(z.proposed_normal_db for z in zones):
        eligible_zones = [z for z in zones if z.proposed_normal_db]
    else:
        eligible_zones = list(zones)

    def _zone_db(z: DBZoneProposal) -> str:
        if z.zone_id in confirmed:
            entry = confirmed[z.zone_id]
            if isinstance(entry, dict):
                if want_emerg:
                    for k in ("Emergency", "emergency", "EMERGENCY", "emerg", "EMERG", "EDB"):
                        if str(entry.get(k) or "").strip():
                            return str(entry[k]).strip().upper()
                    if z.proposed_emergency_db:
                        return z.proposed_emergency_db
                else:
                    for k in ("Normal", "normal", "NORMAL", "norm", "NORM", "NDB", "DB"):
                        if str(entry.get(k) or "").strip():
                            return str(entry[k]).strip().upper()
                    if z.proposed_normal_db:
                        return z.proposed_normal_db
            else:
                val = str(entry or "").strip().upper()
                if val:
                    val_is_emerg = bool(_EMERGENCY_DB_RE.search(val))
                    val_is_cbs = bool(_CBS_DB_RE.search(val))
                    if want_emerg:
                        # Never let a Normal-only zone string hijack a DASHED/Emergency tag when zone has a paired Emergency DB!
                        if not val_is_emerg and not val_is_cbs and z.proposed_emergency_db:
                            return z.proposed_emergency_db
                        return val
                    if (val_is_emerg or val_is_cbs) and z.proposed_normal_db:
                        return z.proposed_normal_db
                    return val
        if want_emerg and z.proposed_emergency_db:
            return z.proposed_emergency_db
        return z.proposed_normal_db or z.proposed_emergency_db or z.proposed_cbs_db

    def _is_zone_confirmed(z: DBZoneProposal) -> bool:
        if bool(confirmed.get("*")) or bool(confirmed.get("AUTO_CONFIRM_PROPOSED")):
            return True
        if z.zone_id not in confirmed:
            return False
        entry = confirmed[z.zone_id]
        if isinstance(entry, dict):
            keys = (
                ("Emergency", "emergency", "EMERGENCY", "emerg", "EMERG", "EDB")
                if want_emerg
                else ("Normal", "normal", "NORMAL", "norm", "NORM", "NDB", "DB")
            )
            return any(bool(str(entry.get(k) or "").strip()) for k in keys)
        return bool(str(entry or "").strip())

    p_geom = Point(pt_mm[0], pt_mm[1])

    # Score each eligible zone by visible (non-divider-crossing) seeds matched by exact panel ID
    pid_to_zone: dict[str, DBZoneProposal] = {}
    for z in eligible_zones:
        for db in (z.proposed_normal_db, z.proposed_emergency_db, z.proposed_cbs_db):
            if db:
                pid_to_zone[db.upper()] = z

    eligible_seed_count = 0
    visible_dists: dict[str, list[float]] = defaultdict(list)
    for sx, sy, pid, _sk in seeds:
        z_match = pid_to_zone.get(pid.upper())
        if z_match is None:
            continue
        eligible_seed_count += 1
        ray = LineString([pt_mm, (sx, sy)])
        blocked = any(ray.intersects(div) for div in zone_dividers)
        if not blocked:
            visible_dists[z_match.zone_id].append(math.hypot(sx - pt_mm[0], sy - pt_mm[1]))

    straddles_divider = any(div.distance(p_geom) <= boundary_margin_mm for div in zone_dividers)
    divider_blocks_all = bool(zone_dividers) and eligible_seed_count > 0 and not visible_dists

    # Single-zone / single-DB packet: permit SINGLE_DB_INFERRED ONLY when BOTH plan & schedule define <= 1 DB
    # for this system AND no thick zone divider blocks visibility to the DB anchor seeds!
    distinct_dbs = {db for z in eligible_zones if (db := _zone_db(z))}
    total_sys_dbs = distinct_dbs | sched_sys_set
    sched_has_multi = len(total_sys_dbs) > 1 or (
        not sched_sys_set and len(sched_all_set) > 1 and len(distinct_dbs | sched_all_set) > 1
    )
    if (
        len(distinct_dbs) == 1
        and not sched_has_multi
        and not straddles_divider
        and not divider_blocks_all
        and not (zone_dividers and len(zones) > len(eligible_zones) and not visible_dists)
    ):
        z0 = eligible_zones[0]
        return next(iter(distinct_dbs)), z0.zone_id, "SINGLE_DB_INFERRED"

    if straddles_divider:
        return "", "", "AMBIGUOUS_BOUNDARY"

    # Never leak across thick zone dividers when every eligible DB seed lies on the opposite side!
    if divider_blocks_all:
        return "", "", "UNLINKED"

    ranked: list[tuple[float, DBZoneProposal]] = []
    if visible_dists:
        for z in eligible_zones:
            dlist = visible_dists.get(z.zone_id)
            if dlist:
                # Use mean of 3 nearest visible seeds for robustness against outliers
                dlist.sort()
                top_k = dlist[:3]
                ranked.append((sum(top_k) / len(top_k), z))
    else:
        for z in eligible_zones:
            ranked.append((math.hypot(z.centroid_mm[0] - pt_mm[0], z.centroid_mm[1] - pt_mm[1]), z))

    if not ranked:
        return "", "", "UNLINKED"
    ranked.sort(key=lambda x: x[0])
    best_d, best_z = ranked[0]

    # When multiple zones are visible without a separating divider, require a clear distance margin (1.35x)
    if len(ranked) >= 2:
        second_d = ranked[1][0]
        if second_d < best_d * 1.35:
            return "", "", "AMBIGUOUS_BOUNDARY"

    # Locked Decision #2 Option A: short tags across multi-DB zones require engineer zone confirmation
    if _is_zone_confirmed(best_z):
        return _zone_db(best_z), best_z.zone_id, "ZONE_CONFIRMED"
    return "", best_z.zone_id, "ZONE_PROPOSED_UNCONFIRMED"


# ---------------------------------------------------------------------------
# Stage 6: Single-Layer Drawn Circuit Graph Tracing & Shared-Trunk Quarantine
# ---------------------------------------------------------------------------

def trace_drawn_circuit_graph(
    items: Sequence[ExtractedGeomItem],
    texts: Sequence[DecodedTextEntity],
    *,
    symbol_instances: Sequence[DiscoveredSymbolInstance],
    dashed_edges: Sequence[LogicalWireEdge],
    homerun_arrowheads: Sequence[HomerunArrowhead],
    excluded_handles: set[str],
    symbol_handles: set[str],
    dashed_handles: set[str],
    arrowhead_handles: set[str],
    style_signatures: dict[str, str],
    zones: Sequence[DBZoneProposal],
    zone_seeds: Sequence[tuple[float, float, str, str]],
    zone_dividers: Sequence[LineString],
    unit_scale_to_m: float,
    confirmed_zone_bindings: dict[str, Any] | None = None,
    scheduled_dbs: dict[str, set[str]] | Sequence[str] | None = None,
) -> tuple[list[TracedCircuitRecord], list[str], list[dict[str, Any]], list[LogicalWireEdge]]:
    """Traces drawn inter-fixture wiring graphs, resolves crossings, binds circuit tags, and quarantines ambiguity."""
    sigs = style_signatures or {}
    skip_handles = excluded_handles | symbol_handles | dashed_handles | arrowhead_handles

    # 1. Build SOLID logical wire edges from remaining non-symbol, non-dashed foreground open curves/lines
    all_edges: list[LogicalWireEdge] = list(dashed_edges)
    solid_seq = 0
    for it in items:
        if it.handle in skip_handles or it.geom is None or it.geom.is_empty:
            continue
        if it.geom.geom_type != "LineString" or it.is_closed:
            continue
        _col, lw, is_filled, is_pdf_d = _parse_style_layer_meta(it.layer, sigs.get(it.layer, ""))
        if is_filled or lw > 0.40:
            continue
        slen = float(it.raw_length or it.geom.length)
        if slen < 0.35:
            continue
        pts = [(float(x), float(y)) for x, y in it.geom.coords]
        # Reject giant sparse architectural outer-border / building-envelope / matchline polylines
        # (>= 180 mm paper length with >= 150 mm straight span and a >= 65 mm unbroken straight leg)
        if not is_pdf_d and slen >= 180.0 and len(pts) >= 2:
            straight_span = math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1])
            max_seg = max(
                math.hypot(pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1])
                for k in range(len(pts) - 1)
            )
            if straight_span >= 150.0 and max_seg >= 65.0:
                continue
        solid_seq += 1
        all_edges.append(
            LogicalWireEdge(
                edge_id=f"WS_{solid_seq:04d}",
                wire_style="DASHED" if is_pdf_d else "SOLID",
                points_mm=pts,
                length_mm=slen,
                dash_count=1,
                source_handles=[it.handle],
                layer_name=it.layer,
                lw_mm=lw,
            )
        )

    n_edges = len(all_edges)
    if n_edges == 0:
        unassigned_all = [s.instance_id for s in symbol_instances if not s.is_switch and not s.is_panel]
        return [], unassigned_all, [], []

    # 2. Index symbol bounding boxes, homerun arrowheads, circuit tags, and CONDUIT UP stubs
    sym_cell = 8.0
    sym_grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    for si, sym in enumerate(symbol_instances):
        x0, y0, x1, y1 = sym.bbox_mm
        pad = max(2.2, sym.descriptor.major_mm * 0.35)
        for gx in range(int((x0 - pad) // sym_cell), int((x1 + pad) // sym_cell) + 1):
            for gy in range(int((y0 - pad) // sym_cell), int((y1 + pad) // sym_cell) + 1):
                sym_grid[(gx, gy)].append(si)

    # Map each wire edge endpoint (ei, 0|1) to touching symbol(s) and arrowhead(s)
    edge_symbols: dict[int, set[int]] = defaultdict(set)
    sym_edges: dict[int, list[int]] = defaultdict(list)
    edge_arrows: dict[int, set[int]] = defaultdict(set)
    edge_ep_at_sym: set[tuple[int, int]] = set()

    for ei, edge in enumerate(all_edges):
        for end_k, pt in ((0, edge.start_mm), (1, edge.end_mm)):
            gx, gy = int(pt[0] // sym_cell), int(pt[1] // sym_cell)
            best_si = -1
            best_sd = 1e9
            for si in sym_grid.get((gx, gy), ()):
                sym = symbol_instances[si]
                x0, y0, x1, y1 = sym.bbox_mm
                dx_b = max(0.0, x0 - pt[0], pt[0] - x1)
                dy_b = max(0.0, y0 - pt[1], pt[1] - y1)
                d_box = math.hypot(dx_b, dy_b)
                snap_tol = max(2.0, sym.descriptor.major_mm * 0.35)
                if d_box <= snap_tol and d_box < best_sd:
                    best_sd = d_box
                    best_si = si
            if best_si != -1:
                edge_symbols[ei].add(best_si)
                sym_edges[best_si].append(ei)
                edge_ep_at_sym.add((ei, end_k))

            # Check homerun arrowheads near this wire endpoint
            for ai, arr in enumerate(homerun_arrowheads):
                d_tail = math.hypot(pt[0] - arr.tail_mm[0], pt[1] - arr.tail_mm[1])
                d_cen = math.hypot(pt[0] - arr.centroid_mm[0], pt[1] - arr.centroid_mm[1])
                if min(d_tail, d_cen) <= 3.0:
                    edge_arrows[ei].add(ai)

    # Also detect wires passing directly through/touching a fixture interior (for continuous multi-fixture arcs)
    for ei, edge in enumerate(all_edges):
        if edge.length_mm < 3.0:
            continue
        ls = edge.to_linestring()
        eb = ls.bounds
        cand_syms: set[int] = set()
        for gx in range(int((eb[0] - 2.0) // sym_cell), int((eb[2] + 2.0) // sym_cell) + 1):
            for gy in range(int((eb[1] - 2.0) // sym_cell), int((eb[3] + 2.0) // sym_cell) + 1):
                cand_syms.update(sym_grid.get((gx, gy), ()))
        for si in cand_syms:
            if si in edge_symbols[ei]:
                continue
            sym = symbol_instances[si]
            x0, y0, x1, y1 = sym.bbox_mm
            if ls.distance(box(x0, y0, x1, y1)) <= 0.85:
                edge_symbols[ei].add(si)
                sym_edges[si].append(ei)

    # 3. Build wire-to-wire connectivity (Union-Find over edges), preserving SOLID vs DASHED separation
    #    and resolving open-space X-crossings without falsely merging independent circuits!
    ep_tol = 0.90
    ep_cell = 2.0
    ep_clusters: dict[tuple[str, int, int], list[tuple[int, int, float, float]]] = defaultdict(list)
    for ei, edge in enumerate(all_edges):
        for end_k, pt in ((0, edge.start_mm), (1, edge.end_mm)):
            ep_clusters[(edge.wire_style, int(pt[0] // ep_cell), int(pt[1] // ep_cell))].append((ei, end_k, pt[0], pt[1]))

    par = list(range(n_edges))

    def _ufind(x: int) -> int:
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    def _uunion(a: int, b: int) -> None:
        ra, rb = _ufind(a), _ufind(b)
        if ra != rb:
            par[rb] = ra

    # 3A. Connect edges sharing a fixture/switch node (ONLY same wire_style so Normal solid & Emergency dashed
    #     touching adjacent fixtures never bleed across systems!)
    for elist in sym_edges.values():
        by_style: dict[str, list[int]] = defaultdict(list)
        for ei in set(elist):
            by_style[all_edges[ei].wire_style].append(ei)
        for s_list in by_style.values():
            for nxt_e in s_list[1:]:
                _uunion(s_list[0], nxt_e)

    # 3B. Connect same-style wire endpoints meeting in open space; track degree >= 3 non-fixture junctions!
    junction_nodes: list[tuple[tuple[float, float], list[int]]] = []
    visited_ep: set[tuple[int, int]] = set()
    x_crossing_eps: set[tuple[int, int]] = set()
    collinear_pass_eps: dict[tuple[int, int], tuple[float, float]] = {}

    def _edge_end_tangent(ei: int, end_k: int) -> tuple[float, float]:
        pts = all_edges[ei].points_mm
        if end_k == 0:
            dx, dy = pts[1][0] - pts[0][0], pts[1][1] - pts[0][1]
        else:
            dx, dy = pts[-2][0] - pts[-1][0], pts[-2][1] - pts[-1][1]
        l_t = math.hypot(dx, dy)
        return (dx / l_t, dy / l_t) if l_t > 1e-6 else (1.0, 0.0)

    cos_158 = math.cos(math.radians(158.0))  # opposite vectors dot <= -0.927
    cos_25 = math.cos(math.radians(25.0))

    for ei, edge in enumerate(all_edges):
        for end_k, pt in ((0, edge.start_mm), (1, edge.end_mm)):
            if (ei, end_k) in visited_ep:
                continue
            gx, gy = int(pt[0] // ep_cell), int(pt[1] // ep_cell)
            cluster: list[tuple[int, int, float, float]] = [(ei, end_k, pt[0], pt[1])]
            visited_ep.add((ei, end_k))
            for dx_c in (-1, 0, 1):
                for dy_c in (-1, 0, 1):
                    for ej, end_j, qx, qy in ep_clusters.get((edge.wire_style, gx + dx_c, gy + dy_c), ()):
                        if (ej, end_j) in visited_ep:
                            continue
                        if math.hypot(qx - pt[0], qy - pt[1]) <= ep_tol:
                            cluster.append((ej, end_j, qx, qy))
                            visited_ep.add((ej, end_j))
            if len(cluster) < 2:
                continue

            # If exactly 4 edges meet at an open-space non-fixture X-crossing with clean straight-through pairs (<=22 deg),
            # pair opposite edges instead of merging both circuits!
            at_sym = any((ek_i, ek_e) in edge_ep_at_sym for ek_i, ek_e, _, _ in cluster)
            if len(cluster) == 4 and not at_sym:
                tangs = [_edge_end_tangent(c[0], c[1]) for c in cluster]
                paired_x = False
                for p_b in (1, 2, 3):
                    rem = [k for k in (1, 2, 3) if k != p_b]
                    dot1 = tangs[0][0] * tangs[p_b][0] + tangs[0][1] * tangs[p_b][1]
                    dot2 = tangs[rem[0]][0] * tangs[rem[1]][0] + tangs[rem[0]][1] * tangs[rem[1]][1]
                    if dot1 <= cos_158 and dot2 <= cos_158:
                        _uunion(cluster[0][0], cluster[p_b][0])
                        _uunion(cluster[rem[0]][0], cluster[rem[1]][0])
                        for c_item in cluster:
                            x_crossing_eps.add((c_item[0], c_item[1]))
                        paired_x = True
                        break
                if paired_x:
                    continue

            # Detect 2-segment straight-through collinear pass-throughs outside symbols (for 2+1 open-space X-crossing guard!)
            if len(cluster) == 2 and not at_sym:
                t0 = _edge_end_tangent(cluster[0][0], cluster[0][1])
                t1 = _edge_end_tangent(cluster[1][0], cluster[1][1])
                if (t0[0] * t1[0] + t0[1] * t1[1]) <= cos_158:
                    collinear_pass_eps[(cluster[0][0], cluster[0][1])] = t0
                    collinear_pass_eps[(cluster[1][0], cluster[1][1])] = t1

            # Otherwise connect all edges at this node; record degree >= 3 non-fixture junctions for shared-trunk audit
            for c_item in cluster[1:]:
                _uunion(cluster[0][0], c_item[0])
            if len(cluster) >= 3 and not at_sym:
                jx = sum(c[2] for c in cluster) / len(cluster)
                jy = sum(c[3] for c in cluster) / len(cluster)
                junction_nodes.append(((jx, jy), [c[0] for c in cluster]))

    # 3C. Also detect T-junctions where a same-style edge endpoint lands cleanly on the INTERIOR of another edge!
    # Pure-Python point-to-polyline distance + local segment direction (avoids millions of Shapely calls!)
    def _pt_to_polyline_dist_sq_and_dir(
        px: float,
        py: float,
        pts: list[tuple[float, float]],
    ) -> tuple[float, tuple[float, float]]:
        best_d2 = 1e18
        best_dir = (1.0, 0.0)
        for k in range(len(pts) - 1):
            ax, ay = pts[k]
            bx, by = pts[k + 1]
            dx, dy = bx - ax, by - ay
            l2 = dx * dx + dy * dy
            if l2 <= 1e-12:
                d2 = (px - ax) * (px - ax) + (py - ay) * (py - ay)
                seg_dir = best_dir
            else:
                t = ((px - ax) * dx + (py - ay) * dy) / l2
                t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
                qx, qy = ax + t * dx, ay + t * dy
                d2 = (px - qx) * (px - qx) + (py - qy) * (py - qy)
                inv_l = 1.0 / math.sqrt(l2)
                seg_dir = (dx * inv_l, dy * inv_l)
            if d2 < best_d2:
                best_d2 = d2
                best_dir = seg_dir
        return best_d2, best_dir

    def _pt_to_polyline_dist_sq(px: float, py: float, pts: list[tuple[float, float]]) -> float:
        return _pt_to_polyline_dist_sq_and_dir(px, py, pts)[0]

    wire_cell = 6.0
    wire_grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    edge_bbs: list[tuple[float, float, float, float]] = []
    for ei, e in enumerate(all_edges):
        xs = [p[0] for p in e.points_mm]
        ys = [p[1] for p in e.points_mm]
        bb = (min(xs), min(ys), max(xs), max(ys))
        edge_bbs.append(bb)
        for gx in range(int((bb[0] - 1.0) // wire_cell), int((bb[2] + 1.0) // wire_cell) + 1):
            for gy in range(int((bb[1] - 1.0) // wire_cell), int((bb[3] + 1.0) // wire_cell) + 1):
                wire_grid[(gx, gy)].append(ei)

    tj_tol_sq = 0.70 * 0.70
    for ei, edge in enumerate(all_edges):
        for end_k, pt in ((0, edge.start_mm), (1, edge.end_mm)):
            if (ei, end_k) in edge_ep_at_sym or (ei, end_k) in x_crossing_eps:
                continue
            pass_dir = collinear_pass_eps.get((ei, end_k))
            px, py = pt
            gx, gy = int(px // wire_cell), int(py // wire_cell)
            for ej in wire_grid.get((gx, gy), ()):
                if ej == ei or all_edges[ej].wire_style != edge.wire_style:
                    continue
                bx0, by0, bx1, by1 = edge_bbs[ej]
                if px < bx0 - 0.85 or px > bx1 + 0.85 or py < by0 - 0.85 or py > by1 + 0.85:
                    continue
                # Strictly require interior T-junction (endpoint-to-endpoint meetings & X-crossings are resolved in Step 3B)
                ej_s = all_edges[ej].start_mm
                ej_e = all_edges[ej].end_mm
                if math.hypot(px - ej_s[0], py - ej_s[1]) <= ep_tol or math.hypot(px - ej_e[0], py - ej_e[1]) <= ep_tol:
                    continue
                d2, ej_dir = _pt_to_polyline_dist_sq_and_dir(px, py, all_edges[ej].points_mm)
                if d2 <= tj_tol_sq:
                    # 2+1 open-space X-crossing: two opposing collinear segments passing straight across a transverse wire!
                    if pass_dir is not None and abs(pass_dir[0] * ej_dir[0] + pass_dir[1] * ej_dir[1]) < cos_25:
                        continue
                    _uunion(ei, ej)
                    junction_nodes.append((pt, [ei, ej]))

    # 4. Group connected edge subgraphs & bucket junctions by root ONCE in O(J) (never O(S * J)!)
    subgraphs: dict[int, list[int]] = defaultdict(list)
    for ei in range(n_edges):
        subgraphs[_ufind(ei)].append(ei)

    juncs_by_root: dict[int, list[tuple[float, float]]] = defaultdict(list)
    for jpos, je in junction_nodes:
        if je:
            juncs_by_root[_ufind(je[0])].append(jpos)

    # Also bridge isolated 1-edge short dark-emergency homerun arrow stubs (<= 8.0 mm SOLID single-dash leg
    # attached to a dark arrowhead and touching a fixture that has a DASHED emergency circuit) onto that DASHED
    # subgraph. Guard strictly so monochrome BLACK Normal circuits touching a shared fixture NEVER merge with DASHED!
    for ai, arr in enumerate(homerun_arrowheads):
        if not arr.is_dark_emergency_fill:
            continue
        arr_pid, _arr_cno, arr_is_exp = parse_circuit_tag_text(arr.nearby_tag_text or "")
        if arr_is_exp and arr_pid and not _EMERGENCY_DB_RE.search(arr_pid):
            continue
        # Find short isolated SOLID 1-edge stubs touching this dark emergency arrowhead
        arr_e = [ei for ei, aset in edge_arrows.items() if ai in aset]
        if any(all_edges[ei].wire_style == "DASHED" for ei in arr_e):
            continue
        for ei in arr_e:
            if all_edges[ei].wire_style != "SOLID" or all_edges[ei].length_mm > 8.0:
                continue
            if len(subgraphs[_ufind(ei)]) != 1:
                continue
            syms_on_stub = edge_symbols.get(ei, ())
            if len(syms_on_stub) != 1:
                continue
            for si in syms_on_stub:
                dashed_peers = [pe for pe in sym_edges.get(si, ()) if all_edges[pe].wire_style == "DASHED"]
                if dashed_peers:
                    # Preserve DASHED wire_style on the bridged emergency homerun stub so it never flips
                    # the emergency subgraph to MIXED and silently misroutes to Normal DB!
                    all_edges[ei].wire_style = "DASHED"
                    _uunion(ei, dashed_peers[0])
                    break
    # Rebuild subgraphs & juncs_by_root cleanly after emergency stub attachment
    subgraphs = defaultdict(list)
    for ei in range(n_edges):
        subgraphs[_ufind(ei)].append(ei)
    juncs_by_root = defaultdict(list)
    for jpos, je in junction_nodes:
        if je:
            juncs_by_root[_ufind(je[0])].append(jpos)

    # Pre-collect circuit-tag texts & CONDUIT UP stub texts
    ckt_tag_spans: list[tuple[float, float, str, str, str, bool]] = []
    conduit_up_spans: list[tuple[float, float, str]] = []
    for t in texts:
        if not t.is_readable:
            continue
        txt = (t.text or "").strip()
        if not txt or len(txt) > 48:
            continue
        if CONDUIT_STUB_RE.search(txt):
            conduit_up_spans.append((float(t.x), float(t.y), txt))
        pid, cno, is_exp = parse_circuit_tag_text(txt)
        if is_exp or cno:
            ckt_tag_spans.append((float(t.x), float(t.y), txt, pid, cno, is_exp))

    # Exclusive 1-to-1 arrowhead -> circuit_tag binding (prefers matching EDB/Emergency polarity when adjacent!)
    arrow_tag_pairs: list[tuple[float, int, int]] = []
    for ai, arr in enumerate(homerun_arrowheads):
        for ti, (tx, ty, _raw_t, pid, _cno, _is_exp) in enumerate(ckt_tag_spans):
            d = math.hypot(tx - arr.centroid_mm[0], ty - arr.centroid_mm[1])
            if d <= 11.0:
                is_emerg_tag = bool(pid and _EMERGENCY_DB_RE.search(pid))
                pol_pen = 0.0 if (is_emerg_tag == arr.is_dark_emergency_fill) else 2.5
                arrow_tag_pairs.append((d + pol_pen, ai, ti))
    arrow_tag_pairs.sort(key=lambda x: x[0])
    arrow_bound_tag: dict[int, int] = {}
    claimed_tag_indices: set[int] = set()
    for _sc, ai, ti in arrow_tag_pairs:
        if ai in arrow_bound_tag or ti in claimed_tag_indices:
            continue
        arrow_bound_tag[ai] = ti
        claimed_tag_indices.add(ti)

    # Pre-compute per-subgraph open endpoints in O(E) via spatial hashing & bind unclaimed tags 1-to-1 to closest subgraph!
    sub_open_eps: dict[int, list[tuple[float, float]]] = {}
    for root_id, e_idxs in subgraphs.items():
        ep_map: dict[tuple[int, int], list[tuple[float, float]]] = defaultdict(list)
        all_eps: list[tuple[float, float]] = []
        for ei in e_idxs:
            e = all_edges[ei]
            for pt in (e.start_mm, e.end_mm):
                all_eps.append(pt)
                ep_map[(int(pt[0] // 1.5), int(pt[1] // 1.5))].append(pt)
        o_eps: list[tuple[float, float]] = []
        for pa in all_eps:
            gx, gy = int(pa[0] // 1.5), int(pa[1] // 1.5)
            deg = 0
            for dx_c in (-1, 0, 1):
                for dy_c in (-1, 0, 1):
                    for pb in ep_map.get((gx + dx_c, gy + dy_c), ()):
                        if (pa[0] - pb[0]) ** 2 + (pa[1] - pb[1]) ** 2 <= 1.44:
                            deg += 1
                            if deg >= 2:
                                break
                    if deg >= 2:
                        break
                if deg >= 2:
                    break
            if deg == 1:
                o_eps.append(pa)
        sub_open_eps[root_id] = o_eps

    # Precompute which subgraph roots carry electrical fixtures/symbols or arrowheads
    sub_has_sym_or_arr: dict[int, bool] = {}
    for root_id, e_idxs in subgraphs.items():
        sub_has_sym_or_arr[root_id] = any(
            bool(edge_symbols.get(ei)) or bool(edge_arrows.get(ei)) for ei in e_idxs
        )

    # Exclusive nearest-subgraph binding for unclaimed (arrowless) circuit tags (within <= 5.5 mm of open endpoint OR wire polyline)
    # Quarantines equidistant tags across two distinct competing subgraphs as AMBIGUOUS_CIRCUIT_ASSIGNMENT (0.00 m guessed!).
    unclaimed_tag_sub: dict[int, list[int]] = defaultdict(list)
    equidistant_ambig_tags_by_root: dict[int, list[tuple[str, str, str, tuple[float, float], float, float]]] = defaultdict(list)
    unattached_ambig_tags: list[tuple[str, tuple[float, float], float, float]] = []
    for ti, (tx, ty, raw_t, pid_t, cno_t, _is_exp) in enumerate(ckt_tag_spans):
        if ti in claimed_tag_indices:
            continue
        dist_by_root: dict[int, float] = {}
        for root_id, o_eps in sub_open_eps.items():
            for ox, oy in o_eps:
                d = math.hypot(tx - ox, ty - oy)
                if d <= 5.5 and d < dist_by_root.get(root_id, 1e9):
                    dist_by_root[root_id] = d
        # Also check perpendicular distance to nearby wire segments (catches mid-wire labels without arrowheads!)
        tgx, tgy = int(tx // wire_cell), int(ty // wire_cell)
        checked_e: set[int] = set()
        for dcx in (-1, 0, 1):
            for dcy in (-1, 0, 1):
                for ei in wire_grid.get((tgx + dcx, tgy + dcy), ()):
                    if ei in checked_e:
                        continue
                    checked_e.add(ei)
                    bx0, by0, bx1, by1 = edge_bbs[ei]
                    if tx < bx0 - 5.5 or tx > bx1 + 5.5 or ty < by0 - 5.5 or ty > by1 + 5.5:
                        continue
                    d2 = _pt_to_polyline_dist_sq(tx, ty, all_edges[ei].points_mm)
                    if d2 <= 5.5 * 5.5:
                        d_val = math.sqrt(d2)
                        rid = _ufind(ei)
                        if d_val < dist_by_root.get(rid, 1e9):
                            dist_by_root[rid] = d_val
        if not dist_by_root:
            continue
        # Prefer viable electrical subgraphs (touching symbols/arrowheads) over stray architectural fragments
        viable_roots = [(rid, d) for rid, d in dist_by_root.items() if sub_has_sym_or_arr.get(rid, False)]
        cand_roots = viable_roots if viable_roots else list(dist_by_root.items())
        cand_roots.sort(key=lambda kv: (kv[1], kv[0]))
        if len(cand_roots) >= 2:
            r1, d1 = cand_roots[0]
            r2, d2 = cand_roots[1]
            # Nearly equidistant between two distinct wire subgraphs -> quarantine instead of silent iteration-order binding!
            if d2 <= max(d1 * 1.15, d1 + 0.5):
                tag_lbl = f"{pid_t}/{cno_t}" if pid_t else (cno_t or raw_t)
                equidistant_ambig_tags_by_root[r1].append((tag_lbl, pid_t, cno_t, (tx, ty), d1, d2))
                equidistant_ambig_tags_by_root[r2].append((tag_lbl, pid_t, cno_t, (tx, ty), d2, d1))
                unattached_ambig_tags.append((tag_lbl, (tx, ty), d1, d2))
                continue
        unclaimed_tag_sub[cand_roots[0][0]].append(ti)

    # 5. Evaluate every connected subgraph into a TracedCircuitRecord
    circuits: list[TracedCircuitRecord] = []
    ambiguous_junctions: list[dict[str, Any]] = []
    assigned_sym_indices: set[int] = set()
    quarantined_eq_tag_keys: set[tuple[str, float, float]] = set()
    ckt_seq = 0

    for root_id, e_idxs in sorted(subgraphs.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        sub_syms: set[int] = set()
        sub_arrows: set[int] = set()
        styles_seen: set[str] = set()
        total_len_mm = 0.0
        for ei in e_idxs:
            e = all_edges[ei]
            total_len_mm += e.length_mm
            styles_seen.add(e.wire_style)
            sub_syms.update(edge_symbols.get(ei, ()))
            sub_arrows.update(edge_arrows.get(ei, ()))

        open_eps = sub_open_eps.get(root_id, [])

        # Skip tiny stray architectural line fragments with 0 fixtures, 0 arrowheads, and < 5 mm length
        if not sub_syms and not sub_arrows and total_len_mm < 5.0:
            continue

        # Collect circuit tags bound exclusively to this subgraph (via bound homerun arrowheads + unclaimed open-tip tags)
        found_tags: list[tuple[str, str, str, bool, tuple[float, float]]] = []
        seen_tag_norm: set[tuple[str, str]] = set()
        for ai in sub_arrows:
            ti = arrow_bound_tag.get(ai)
            if ti is not None:
                tx, ty, raw_t, pid, cno, is_exp = ckt_tag_spans[ti]
                key = (pid, cno)
                if key not in seen_tag_norm:
                    seen_tag_norm.add(key)
                    found_tags.append((raw_t, pid, cno, is_exp, homerun_arrowheads[ai].centroid_mm))
        for ti in unclaimed_tag_sub.get(root_id, ()):
            tx, ty, raw_t, pid, cno, is_exp = ckt_tag_spans[ti]
            key = (pid, cno)
            if key not in seen_tag_norm:
                seen_tag_norm.add(key)
                found_tags.append((raw_t, pid, cno, is_exp, (tx, ty)))

        # Check CONDUIT UP / sheet-continuation stubs near open terminal tips
        has_conduit_up = False
        conduit_up_pos: list[float] | None = None
        for cx_u, cy_u, _ct in conduit_up_spans:
            if any(math.hypot(cx_u - ox, cy_u - oy) <= 12.5 for ox, oy in open_eps):
                has_conduit_up = True
                conduit_up_pos = [cx_u, cy_u]
                break

        # Skip pure architectural segments with no fixtures AND no circuit tags AND no arrowheads
        if not sub_syms and not found_tags and not sub_arrows:
            continue

        wire_style = next(iter(styles_seen)) if len(styles_seen) == 1 else "MIXED"
        fixtures = [si for si in sorted(sub_syms) if not symbol_instances[si].is_switch and not symbol_instances[si].is_panel]
        switches = [si for si in sorted(sub_syms) if symbol_instances[si].is_switch]

        # Skip orphan 0-fixture, 0-arrow wire scraps unless tagged
        if not fixtures and not found_tags and not sub_arrows:
            continue

        assigned_sym_indices.update(fixtures)
        assigned_sym_indices.update(switches)

        type_counts: dict[str, int] = defaultdict(int)
        for si in fixtures:
            sym = symbol_instances[si]
            type_counts[sym.type_code or sym.cluster_id] += 1

        has_hr = len(sub_arrows) > 0
        hr_pos = list(homerun_arrowheads[next(iter(sub_arrows))].centroid_mm) if has_hr else None

        # Detect shared-trunk multi-tag ambiguity!
        sub_juncs = juncs_by_root.get(root_id, [])
        if len(found_tags) >= 2:
            ckt_seq += 1
            cid = f"TCKT_{ckt_seq:03d}"
            j_pos = list(sub_juncs[0]) if sub_juncs else (hr_pos or list(all_edges[e_idxs[0]].start_mm))
            conflict_list = [f"{p}/{c}" if p else c for _, p, c, _, _ in found_tags]
            reason = (
                f"Shared-trunk or crossing junction connects {len(found_tags)} distinct circuit tags "
                f"({', '.join(conflict_list)}) on one traced wire subgraph; quarantined at 0.00 m guessed."
            )
            ambiguous_junctions.append(
                {
                    "circuit_id": cid,
                    "code": "AMBIGUOUS_CIRCUIT_ASSIGNMENT",
                    "conflicting_tags": conflict_list,
                    "position_mm": [round(j_pos[0], 2), round(j_pos[1], 2)],
                    "wire_style": wire_style,
                    "drawn_length_m_quarantined": round(total_len_mm * unit_scale_to_m, 4),
                    "reason": reason,
                }
            )
            circuits.append(
                TracedCircuitRecord(
                    circuit_id=cid,
                    raw_tag=" / ".join(conflict_list),
                    panel_id="",
                    circuit_no="",
                    zone_id="",
                    binding_status="AMBIGUOUS_BOUNDARY",
                    wire_style=wire_style,
                    electrical_system_hint="Uncategorized",
                    drawn_length_mm=total_len_mm,
                    drawn_length_m=0.0,  # Quarantined strictly at 0.00 m guessed!
                    fixture_count=len(fixtures),
                    switch_count=len(switches),
                    fixture_ids=[symbol_instances[si].instance_id for si in fixtures],
                    switch_ids=[symbol_instances[si].instance_id for si in switches],
                    fixture_type_counts=dict(type_counts),
                    edge_ids=[all_edges[ei].edge_id for ei in e_idxs],
                    has_homerun_arrow=has_hr,
                    homerun_pos_mm=hr_pos,
                    has_conduit_up_stub=has_conduit_up,
                    conduit_up_pos_mm=conduit_up_pos,
                    is_ambiguous=True,
                    ambiguity_reason=reason,
                    conflicting_tags=conflict_list,
                    junction_pos_mm=j_pos,
                )
            )
            continue

        ckt_seq += 1
        cid = f"TCKT_{ckt_seq:03d}"
        eq_ambig_list = equidistant_ambig_tags_by_root.get(root_id, [])
        eq_junc_pos: list[float] | None = None
        eq_conflict_tags: list[str] = []
        if len(found_tags) == 1:
            raw_t, pid, cno, is_exp, tag_pt = found_tags[0]
            if is_exp and pid:
                zone_id = ""
                b_status = "EXPLICIT_DB"
            else:
                pid, zone_id, b_status = resolve_short_tag_zone_binding(
                    tag_pt,
                    wire_style,
                    zones,
                    zone_seeds,
                    zone_dividers,
                    confirmed_zone_bindings=confirmed_zone_bindings,
                    scheduled_dbs=scheduled_dbs,
                )
            sys_hint = _infer_system_from_panel_and_style(pid, wire_style)
            is_ambig = b_status == "AMBIGUOUS_BOUNDARY"
            ambig_reason = (
                f"Short circuit tag '{raw_t}' straddles a multi-DB zone boundary without unambiguous panel ownership."
                if is_ambig
                else ""
            )
            if is_ambig:
                ambiguous_junctions.append(
                    {
                        "circuit_id": cid,
                        "code": "AMBIGUOUS_CIRCUIT_ASSIGNMENT",
                        "conflicting_tags": [raw_t],
                        "position_mm": [round(tag_pt[0], 2), round(tag_pt[1], 2)],
                        "wire_style": wire_style,
                        "drawn_length_m_quarantined": round(total_len_mm * unit_scale_to_m, 4),
                        "reason": ambig_reason,
                    }
                )
        elif eq_ambig_list:
            tag_lbl, _ep, _ec, tag_pt, d_self, d_other = eq_ambig_list[0]
            raw_t = tag_lbl
            pid, cno, zone_id = "", "", ""
            b_status = "AMBIGUOUS_BOUNDARY"
            sys_hint = "Uncategorized"
            is_ambig = True
            eq_junc_pos = [tag_pt[0], tag_pt[1]]
            eq_conflict_tags = [t[0] for t in eq_ambig_list]
            ambig_reason = (
                f"Circuit tag '{tag_lbl}' is nearly equidistant between competing wire subgraphs "
                f"({d_self:.2f} mm vs {d_other:.2f} mm); quarantined at 0.00 m guessed."
            )
            quarantined_eq_tag_keys.add((tag_lbl, round(tag_pt[0], 2), round(tag_pt[1], 2)))
            ambiguous_junctions.append(
                {
                    "circuit_id": cid,
                    "code": "AMBIGUOUS_CIRCUIT_ASSIGNMENT",
                    "conflicting_tags": eq_conflict_tags,
                    "position_mm": [round(tag_pt[0], 2), round(tag_pt[1], 2)],
                    "wire_style": wire_style,
                    "drawn_length_m_quarantined": round(total_len_mm * unit_scale_to_m, 4),
                    "reason": ambig_reason,
                }
            )
        else:
            raw_t, pid, cno, zone_id, b_status = "", "", "", "", "UNLINKED"
            sys_hint = _infer_system_from_panel_and_style("", wire_style)
            is_ambig = False
            ambig_reason = ""

        for si in fixtures:
            symbol_instances[si].bound_circuit_id = cid

        circuits.append(
            TracedCircuitRecord(
                circuit_id=cid,
                raw_tag=raw_t,
                panel_id=pid,
                circuit_no=cno,
                zone_id=zone_id,
                binding_status=b_status,
                wire_style=wire_style,
                electrical_system_hint=sys_hint,
                drawn_length_mm=total_len_mm,
                drawn_length_m=0.0 if is_ambig else round(total_len_mm * unit_scale_to_m, 4),
                fixture_count=len(fixtures),
                switch_count=len(switches),
                fixture_ids=[symbol_instances[si].instance_id for si in fixtures],
                switch_ids=[symbol_instances[si].instance_id for si in switches],
                fixture_type_counts=dict(type_counts),
                edge_ids=[all_edges[ei].edge_id for ei in e_idxs],
                has_homerun_arrow=has_hr,
                homerun_pos_mm=hr_pos,
                has_conduit_up_stub=has_conduit_up,
                conduit_up_pos_mm=conduit_up_pos,
                is_ambiguous=is_ambig,
                ambiguity_reason=ambig_reason,
                conflicting_tags=eq_conflict_tags,
                junction_pos_mm=eq_junc_pos or (list(found_tags[0][4]) if (is_ambig and found_tags) else None),
            )
        )

    # Record any equidistant ambiguous tag whose competing subgraphs already carried other tags
    for tag_lbl, (tx, ty), d1, d2 in unattached_ambig_tags:
        qkey = (tag_lbl, round(tx, 2), round(ty, 2))
        if qkey not in quarantined_eq_tag_keys:
            quarantined_eq_tag_keys.add(qkey)
            ambiguous_junctions.append(
                {
                    "circuit_id": "",
                    "code": "AMBIGUOUS_CIRCUIT_ASSIGNMENT",
                    "conflicting_tags": [tag_lbl],
                    "position_mm": [round(tx, 2), round(ty, 2)],
                    "wire_style": "MIXED",
                    "drawn_length_m_quarantined": 0.0,
                    "reason": (
                        f"Circuit tag '{tag_lbl}' is nearly equidistant between two competing wire subgraphs "
                        f"({d1:.2f} mm vs {d2:.2f} mm); quarantined at 0.00 m guessed."
                    ),
                }
            )

    # 6. Collect unassigned discrete luminaire instances (Check #1 UNASSIGNED_SYMBOL!)
    unassigned_ids = [
        sym.instance_id
        for si, sym in enumerate(symbol_instances)
        if not sym.is_switch and not sym.is_panel and si not in assigned_sym_indices
    ]

    return circuits, unassigned_ids, ambiguous_junctions, all_edges


# ---------------------------------------------------------------------------
# Unified Orchestrator Entry Point
# ---------------------------------------------------------------------------

def analyze_flattened_electrical_pdf(
    *,
    items: Sequence[ExtractedGeomItem],
    texts: Sequence[DecodedTextEntity],
    style_signatures: dict[str, str] | None = None,
    schedules: Sequence[Any] | None = None,
    legend_schedules: Sequence[Any] | None = None,
    legend_texts: Sequence[Any] | None = None,
    legend_templates_override: dict[str, dict[str, Any]] | None = None,
    unit_scale_to_m: float = 0.1,
    confirmed_zone_bindings: dict[str, Any] | None = None,
    force_active: bool = False,
) -> FlattenedElectricalDiscoveryResult:
    """Runs the complete Phase 2B flattened-PDF electrical symbol discovery & circuit graph tracing pipeline."""
    sigs = style_signatures or {}
    if not force_active and not has_flattened_electrical_cues(items, texts, schedules):
        return FlattenedElectricalDiscoveryResult(active=False, discovery_mode="INACTIVE", unit_scale_to_m=unit_scale_to_m)

    # Compute drawing extents in paper mm
    xs0: list[float] = []
    ys0: list[float] = []
    xs1: list[float] = []
    ys1: list[float] = []
    for it in items:
        if it.geom is not None and not it.geom.is_empty:
            b = it.geom.bounds
            xs0.append(b[0])
            ys0.append(b[1])
            xs1.append(b[2])
            ys1.append(b[3])
    if not xs0:
        return FlattenedElectricalDiscoveryResult(active=False, discovery_mode="INACTIVE", unit_scale_to_m=unit_scale_to_m)
    plan_bbox = (min(xs0), min(ys0), max(xs1), max(ys1))

    # Stage 1: Filled/triangular homerun arrowheads
    arrows, arrow_handles = detect_homerun_arrowheads(items, texts, sigs)

    # Stage 2: Structural gridlines, outer borders, grid bubbles, room boxes, and thick DB zone dividers
    excluded_handles, zone_dividers = _identify_non_electrical_structural_handles(items, texts, sigs, plan_bbox)

    # Stage 3: Exploded-dash emergency arc stitching
    arrow_anchors = [a.centroid_mm for a in arrows]
    dashed_edges, dashed_handles = stitch_exploded_dashed_arcs(
        items, excluded_handles | arrow_handles, sigs, anchor_points_mm=arrow_anchors
    )

    # Stage 4: Dual-mode rotation-invariant symbol discovery + co-located type-tag fusion
    legend_templates = extract_legend_symbol_templates(
        legend_schedules=legend_schedules or schedules,
        legend_texts=legend_texts,
    )
    if legend_templates_override:
        for tk, tv in legend_templates_override.items():
            if isinstance(tv, dict):
                legend_templates[str(tk).upper()] = dict(tv)
    clusters, instances, sym_handles = discover_flattened_symbols(
        items,
        texts,
        excluded_handles=excluded_handles,
        wire_consumed_handles=dashed_handles,
        arrowhead_handles=arrow_handles,
        style_signatures=sigs,
        legend_templates=legend_templates,
    )

    # Stage 5: Multi-DB zone partitioning
    scheduled_dbs = _collect_schedule_dbs_by_system(schedules)
    zones, zone_seeds = detect_db_zones(texts, zone_dividers, schedules=schedules)

    # Stage 6: Single-layer drawn circuit graph tracing & shared-trunk quarantine
    traced_circuits, unassigned_ids, ambig_juncs, all_edges = trace_drawn_circuit_graph(
        items,
        texts,
        symbol_instances=instances,
        dashed_edges=dashed_edges,
        homerun_arrowheads=arrows,
        excluded_handles=excluded_handles,
        symbol_handles=sym_handles,
        dashed_handles=dashed_handles,
        arrowhead_handles=arrow_handles,
        style_signatures=sigs,
        zones=zones,
        zone_seeds=zone_seeds,
        zone_dividers=zone_dividers,
        unit_scale_to_m=unit_scale_to_m,
        confirmed_zone_bindings=confirmed_zone_bindings,
        scheduled_dbs=scheduled_dbs,
    )

    solid_count = sum(1 for e in all_edges if e.wire_style == "SOLID")
    dashed_count = sum(1 for e in all_edges if e.wire_style == "DASHED")
    matched_legend_clusters = sum(1 for c in clusters if not c.is_panel and bool(c.legend_description))
    disc_mode = "LEGEND_ANCHORED" if matched_legend_clusters >= 1 else "VISUAL_GALLERY"
    stats = {
        "symbol_cluster_count": len(clusters),
        "symbol_instance_count": len(instances),
        "luminaire_instance_count": sum(1 for s in instances if not s.is_switch and not s.is_panel),
        "switch_instance_count": sum(1 for s in instances if s.is_switch),
        "solid_wire_edges": solid_count,
        "dashed_wire_edges_stitched": dashed_count,
        "traced_circuits_total": len(traced_circuits),
        "traced_circuits_explicit_db": sum(1 for c in traced_circuits if c.binding_status == "EXPLICIT_DB"),
        "traced_circuits_zone_bound": sum(1 for c in traced_circuits if c.binding_status in ("ZONE_CONFIRMED", "SINGLE_DB_INFERRED")),
        "traced_circuits_ambiguous": sum(1 for c in traced_circuits if c.is_ambiguous),
        "homerun_arrowheads_detected": len(arrows),
        "zone_dividers_detected": len(zone_dividers),
        "db_zones_proposed": len(zones),
        "unassigned_symbols": len(unassigned_ids),
    }

    return FlattenedElectricalDiscoveryResult(
        active=True,
        discovery_mode=disc_mode,
        unit_scale_to_m=unit_scale_to_m,
        symbol_clusters=clusters,
        symbol_instances=instances,
        traced_circuits=traced_circuits,
        unassigned_symbol_ids=unassigned_ids,
        ambiguous_junctions=ambig_juncs,
        proposed_db_zones=zones,
        homerun_arrowheads=arrows,
        wire_edges=all_edges,
        zone_divider_lines=zone_dividers,
        stats=stats,
    )
