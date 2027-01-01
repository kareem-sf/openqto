"""Pluggable Method of Measurement (MOM) rule profiles and QTO Coding System helpers."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class MOMProfile:
    code: str
    name: str
    description: str
    min_wall_opening_deduction_m2: float
    min_slab_void_deduction_m2: float
    deduct_columns_in_walls: bool
    measure_pipes_over_fittings: bool
    rounding_decimals: int
    exclusive_void_threshold: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def should_deduct_void(
    area_m2: float,
    threshold_m2: float,
    *,
    exclusive: bool = False,
    tol: float = 1e-9,
) -> bool:
    """Evaluates whether an opening/void area qualifies for deduction under MOM threshold semantics."""
    if area_m2 <= tol:
        return False
    if threshold_m2 <= 0.0:
        return True
    if exclusive:
        return area_m2 > threshold_m2 + tol
    return area_m2 >= threshold_m2 - tol


MOM_PROFILES: dict[str, MOMProfile] = {
    "POMI": MOMProfile(
        code="POMI",
        name="POMI (Principles of Measurement International)",
        description="Standard international building MOM widely used across MENA/Gulf FIDIC contracts. Openings < 0.50 m² in walls/finishes and voids < 0.50 m² in slabs are not deducted.",
        min_wall_opening_deduction_m2=0.50,
        min_slab_void_deduction_m2=0.50,
        deduct_columns_in_walls=True,
        measure_pipes_over_fittings=True,
        rounding_decimals=2,
    ),
    "NRM2": MOMProfile(
        code="NRM2",
        name="RICS NRM2 (New Rules of Measurement - Detailed Measurement)",
        description="UK/RICS detailed measurement standard. Deducts all wall openings >= 0.10 m² and slab voids >= 0.50 m²; net measured in-place.",
        min_wall_opening_deduction_m2=0.10,
        min_slab_void_deduction_m2=0.50,
        deduct_columns_in_walls=True,
        measure_pipes_over_fittings=True,
        rounding_decimals=2,
    ),
    "CESMM4": MOMProfile(
        code="CESMM4",
        name="CESMM4 (Civil Engineering Standard Method of Measurement)",
        description="ICE standard for civil, infrastructure, utilities, and heavy concrete works. Voids <= 1.00 m² (or 1.00 m³) are generally not deducted unless specified.",
        min_wall_opening_deduction_m2=1.00,
        min_slab_void_deduction_m2=1.00,
        deduct_columns_in_walls=True,
        measure_pipes_over_fittings=True,
        rounding_decimals=2,
        exclusive_void_threshold=True,
    ),
    "CSI": MOMProfile(
        code="CSI",
        name="CSI / North American Detailed QTO Practice",
        description="Trade-oriented detailed takeoff aligned with CSI MasterFormat divisions. Deducts openings >= 0.25 m² (~2.7 sq.ft) in masonry/drywall/finishes.",
        min_wall_opening_deduction_m2=0.25,
        min_slab_void_deduction_m2=0.25,
        deduct_columns_in_walls=True,
        measure_pipes_over_fittings=True,
        rounding_decimals=2,
    ),
    "LOCAL_EXACT": MOMProfile(
        code="LOCAL_EXACT",
        name="Exact Geometric Net (Local Engineering Strict Net / المصري الهندسي الصافي)",
        description="100% geometric net deduction (0.00 m² threshold: deducts all openings regardless of size) while recording Gross, Deducted, and Net side-by-side.",
        min_wall_opening_deduction_m2=0.0,
        min_slab_void_deduction_m2=0.0,
        deduct_columns_in_walls=True,
        measure_pipes_over_fittings=True,
        rounding_decimals=3,
    ),
}


def resolve_mom_rules(mom_standard: str, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolves a named MOM profile merged with any explicit engineer overrides."""
    key = (mom_standard or "").strip().upper()
    if key == "CUSTOM":
        base = asdict(MOM_PROFILES["LOCAL_EXACT"])
        base["code"] = "CUSTOM"
        base["name"] = "Custom Engineer-Defined MOM Rules"
    elif key in MOM_PROFILES:
        base = MOM_PROFILES[key].to_dict()
    else:
        raise ValueError(
            f"Unknown mom_standard '{mom_standard}'. Choose one of: {list(MOM_PROFILES.keys()) + ['CUSTOM']}"
        )

    if overrides:
        for k, v in overrides.items():
            if k in base and v is not None:
                base[k] = v
    return base


CODING_SYSTEM_CATALOG: dict[str, dict[str, str]] = {
    "CSI_MASTERFORMAT": {
        "name": "CSI MasterFormat (50 Divisions)",
        "best_for": "Multi-discipline building construction (Architectural, Structural, MEP trades)",
        "sample_codes": "03 30 00 Cast-in-Place Concrete | 04 22 00 Concrete Unit Masonry | 08 11 00 Doors | 09 91 00 Painting | 22 11 00 Water Distribution",
    },
    "UNIFORMAT_II": {
        "name": "UniFormat II / RICS NRM1 Elemental",
        "best_for": "BIM/IFC elemental takeoff & early-stage building element breakdowns",
        "sample_codes": "A10 Foundations | B10 Superstructure | B20 Exterior Enclosure | C10 Interior Construction | D20 Plumbing",
    },
    "CESMM4": {
        "name": "CESMM4 Civil Classes (A-Z)",
        "best_for": "Infrastructure, site utilities, earthworks, drainage, and civil concrete",
        "sample_codes": "Class F In-situ Concrete | Class I Pipework - Pipes | Class J Pipework - Fittings & Valves",
    },
    "NATIVE_DRAWING": {
        "name": "Native Project / Drawing Element Marks",
        "best_for": "Direct shop-drawing / technical-office takeoff matching structural/architectural marks (C1, B1, F1, D1, W1)",
        "sample_codes": "STR-C1, STR-F1, ARC-W200, ARC-D1, MEP-CW-50",
    },
}
