"""Reproducible Randomized Eval & Benchmark Module - Discipline 1: Civil & Structural.

Audits unmodified OpenQTO v0.0.10 across:
  S1: Randomized RC footings, rafts, slabs (exact MOM void boundaries), columns, beams,
      retaining walls (2-line parallel + rotated), floor_multiplier + Excel formulas,
      DIMLFAC traps, ACIS 3DSOLID quarantine, hatch/boundary dedup, and gate bypass checks.
  S2: Randomized structural foundation & framing vector PDFs (native 1:100, 94.5% Fit-to-Page,
      and A1->A3 50% scale traps).
  S3: Randomized structural BIM IFC4 models (with & without Qto_*BaseQuantities, metric &
      imperial) plus pure-Python STEP fallback parity under OPENQTO_FORCE_PURE_IFC=1.
  S4: Real-world structural corpus checks (IFC2x3 parking garage, IFC4 federated building,
      and DWG structural foundation footings).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import resource
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import ezdxf
import ifcopenshell
import ifcopenshell.api
import numpy as np
import openpyxl
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    TextStringObject,
)

MM_TO_PT = 72.0 / 25.4
FT_TO_M = 0.3048
FT2_TO_M2 = FT_TO_M**2
FT3_TO_M3 = FT_TO_M**3
ENGINE_ROOT = Path(__file__).resolve().parents[2]


def _ensure_openqto_importable(repo_dir: Path | None = None) -> Path:
    """Resolves the openqto package root relative to ENGINE_ROOT without hardcoded host paths."""
    resolved = (repo_dir or ENGINE_ROOT).resolve()
    root_str = str(resolved)
    if not sys.path or sys.path[0] != root_str:
        sys.path.insert(0, root_str)

    # Avoid shadowing by a namespace folder if invoked from a parent directory containing openqto/
    cwd_str = str(Path.cwd().resolve())
    for entry in list(sys.path):
        if entry in ("", cwd_str) and (Path.cwd() / "openqto" / "openqto" / "__init__.py").exists():
            sys.path.remove(entry)

    import openqto

    if not hasattr(openqto, "__version__"):
        raise ImportError("Namespace package shadowed installed openqto.")
    return resolved


@dataclass
class CheckResult:
    check_id: str
    suite: str
    seed: int | None
    name: str
    passed: bool
    expected: Any
    actual: Any
    abs_error: float | None = None
    rel_error_pct: float | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "suite": self.suite,
            "seed": self.seed,
            "name": self.name,
            "passed": self.passed,
            "expected": self.expected,
            "actual": self.actual,
            "abs_error": self.abs_error,
            "rel_error_pct": self.rel_error_pct,
            "detail": self.detail,
        }


@dataclass
class EvalCollector:
    checks: list[CheckResult] = field(default_factory=list)
    suite_timings_sec: dict[str, float] = field(default_factory=dict)

    def add_numeric(
        self,
        *,
        check_id: str,
        suite: str,
        seed: int | None,
        name: str,
        expected: float,
        actual: float,
        rel_tol_pct: float = 1.0,
        abs_tol: float = 0.02,
        detail: str = "",
    ) -> CheckResult:
        abs_err = abs(actual - expected)
        if abs(expected) > 1e-9:
            rel_err_pct = (abs_err / abs(expected)) * 100.0
        else:
            rel_err_pct = 0.0 if abs_err <= abs_tol else 100.0
        passed = (abs_err <= abs_tol) or (rel_err_pct <= rel_tol_pct)
        res = CheckResult(
            check_id=check_id,
            suite=suite,
            seed=seed,
            name=name,
            passed=passed,
            expected=round(expected, 6),
            actual=round(actual, 6),
            abs_error=round(abs_err, 6),
            rel_error_pct=round(rel_err_pct, 4),
            detail=detail,
        )
        self.checks.append(res)
        return res

    def add_bool(
        self,
        *,
        check_id: str,
        suite: str,
        seed: int | None,
        name: str,
        expected: Any,
        actual: Any,
        passed: bool,
        detail: str = "",
    ) -> CheckResult:
        res = CheckResult(
            check_id=check_id,
            suite=suite,
            seed=seed,
            name=name,
            passed=passed,
            expected=expected,
            actual=actual,
            detail=detail,
        )
        self.checks.append(res)
        return res


def _approved_mapping(
    insp_dict: dict[str, Any],
    *,
    unit_scale_to_m: float,
    mom_standard: str,
    dispositions: dict[str, Any],
    approval_mode: str = "STRICT_EITL",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Builds a valid OpenQTO mapping contract accounting for all inspected layers/classes."""
    full_disps: dict[str, Any] = {}
    for lc in insp_dict.get("layers_or_classes", []):
        lname = str(lc["name"])
        full_disps[lname] = dispositions.get(lname, {"status": "EXCLUDED", "reason": "Non-target layer in eval"})
    for k, v in dispositions.items():
        if k not in full_disps:
            full_disps[k] = v

    mapping: dict[str, Any] = {
        "inspection_id": insp_dict["inspection_id"],
        "source_sha256": insp_dict["source_sha256"],
        "unit_scale_to_m": unit_scale_to_m,
        "mom_standard": mom_standard,
        "coding_system": "NATIVE_DRAWING",
        "approval": {
            "status": "APPROVED",
            "mode": approval_mode,
            "authorized_by": "Structural Eval Auditor",
            "confirmation_statement": "Confirmed deterministic structural benchmark mapping.",
        },
        "dispositions": full_disps,
    }
    if extra:
        mapping.update(extra)
    return mapping


def _group_by_layer(result: Any, layer_name: str) -> Any | None:
    for grp in result.groups:
        if grp.layer_or_class == layer_name:
            return grp
    return None


def _rect_pts(x0: float, y0: float, w: float, h: float) -> list[tuple[float, float]]:
    return [(x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h)]


# ---------------------------------------------------------------------------
# S1: Randomized Civil & Structural DXF Evaluation
# ---------------------------------------------------------------------------


def _run_s1_seed(seed: int, tmp_root: Path, collector: EvalCollector) -> None:
    from openqto.adapters.dxf_adapter import DXFAdapter
    from openqto.calculator import run_calculation, validate_mapping_contract
    from openqto.excel_renderer import render_single_sheet_qto_excel
    from openqto.models import EITLGateError

    rng = random.Random(seed)
    seed_dir = tmp_root / f"s1_seed_{seed}"
    seed_dir.mkdir(parents=True, exist_ok=True)

    # --- S1A: Randomized RC Footings, Columns, Beam-Column Overlap, Excavation, Hatch/Boundary Dedup, ACIS 3DSOLID ---
    dxf_a = seed_dir / "s1a_structural.dxf"
    doc_a = ezdxf.new("R2010")
    doc_a.header["$INSUNITS"] = 6  # Meters
    msp = doc_a.modelspace()

    n_foot = rng.randint(4, 7)
    h_foot = round(rng.uniform(0.45, 0.80), 2)
    foot_area_gt = 0.0
    for i in range(n_foot):
        fw = round(rng.uniform(1.6, 3.0), 2)
        fl = round(rng.uniform(1.8, 3.4), 2)
        x0 = i * 5.0
        msp.add_lwpolyline(_rect_pts(x0, 0.0, fw, fl), close=True, dxfattribs={"layer": "S-FOOTING"})
        foot_area_gt += fw * fl
    foot_vol_gt = foot_area_gt * h_foot

    # Columns (rectangular + circular)
    n_col = rng.randint(4, 6)
    h_col = round(rng.uniform(3.2, 4.2), 2)
    col_area_gt = 0.0
    for i in range(n_col):
        x0 = i * 5.0
        if i % 2 == 0:
            cw = round(rng.uniform(0.40, 0.70), 2)
            cd = round(rng.uniform(0.40, 0.70), 2)
            msp.add_lwpolyline(_rect_pts(x0, 10.0, cw, cd), close=True, dxfattribs={"layer": "S-COLUMN"})
            col_area_gt += cw * cd
        else:
            cr = round(rng.uniform(0.25, 0.45), 2)
            msp.add_circle((x0 + 0.5, 10.5), radius=cr, dxfattribs={"layer": "S-COLUMN"})
            col_area_gt += math.pi * cr * cr
    col_vol_gt = col_area_gt * h_col

    # Overlapping beam-column frame joint (tests conservation-of-area overlap deduplication)
    col_s = round(rng.uniform(0.45, 0.60), 2)
    beam_w = round(rng.uniform(0.25, 0.40), 2)
    beam_l = round(rng.uniform(6.0, 9.0), 2)
    h_frame = round(rng.uniform(0.50, 0.75), 2)
    msp.add_lwpolyline(_rect_pts(0.0, 20.0, col_s, col_s), close=True, dxfattribs={"layer": "S-FRAME"})
    msp.add_lwpolyline(_rect_pts(beam_l - col_s, 20.0, col_s, col_s), close=True, dxfattribs={"layer": "S-FRAME"})
    y_bm = 20.0 + (col_s - beam_w) * 0.5
    msp.add_lwpolyline(_rect_pts(0.0, y_bm, beam_l, beam_w), close=True, dxfattribs={"layer": "S-FRAME"})
    frame_union_area_gt = 2.0 * (col_s * col_s) + beam_l * beam_w - 2.0 * (col_s * beam_w)
    frame_vol_gt = frame_union_area_gt * h_frame

    # L-shaped stepped excavation polygon
    ex_w1 = round(rng.uniform(10.0, 14.0), 2)
    ex_h1 = round(rng.uniform(6.0, 9.0), 2)
    ex_cut_w = round(rng.uniform(3.0, 5.0), 2)
    ex_cut_h = round(rng.uniform(2.0, 3.5), 2)
    h_excav = round(rng.uniform(1.8, 3.2), 2)
    l_poly = [
        (0.0, 30.0),
        (ex_w1, 30.0),
        (ex_w1, 30.0 + ex_h1 - ex_cut_h),
        (ex_w1 - ex_cut_w, 30.0 + ex_h1 - ex_cut_h),
        (ex_w1 - ex_cut_w, 30.0 + ex_h1),
        (0.0, 30.0 + ex_h1),
    ]
    msp.add_lwpolyline(l_poly, close=True, dxfattribs={"layer": "S-EXCAV"})
    excav_area_gt = ex_w1 * ex_h1 - ex_cut_w * ex_cut_h
    excav_vol_gt = excav_area_gt * h_excav

    # Raft with BOTH closed polyline AND identical HATCH on same layer (hatch-boundary dedup test)
    raft_w = round(rng.uniform(8.0, 12.0), 2)
    raft_l = round(rng.uniform(6.0, 10.0), 2)
    raft_pts = _rect_pts(20.0, 30.0, raft_w, raft_l)
    msp.add_lwpolyline(raft_pts, close=True, dxfattribs={"layer": "S-RAFT-DUP"})
    h_raft = msp.add_hatch(dxfattribs={"layer": "S-RAFT-DUP"})
    h_raft.paths.add_polyline_path(raft_pts, is_closed=True)
    raft_area_gt = raft_w * raft_l

    # ACIS 3DSOLID quarantine check (minimal ACIS SAT body ensures ezdxf persists the 3DSOLID on save)
    solid_ent = msp.add_3dsolid(dxfattribs={"layer": "S-3DSOLID"})
    solid_ent.sat = [
        "700 0 1 0",
        "10 ACIS_TEST 12 ACIS 7.0 NT 24 Thu Jan 01 00:00:00 2027",
        "1 9.9999999999999995e-007 1e-010",
        "End-of-ACIS-data",
    ]
    doc_a.saveas(dxf_a)

    ad_a = DXFAdapter(dxf_a)
    insp_a = ad_a.inspect().to_dict()
    defect_codes_a = {d["code"] for d in insp_a["defects"]}

    collector.add_bool(
        check_id="S1A_hatch_dup_defect",
        suite="S1",
        seed=seed,
        name="DXF HATCH_BOUNDARY_DUPLICATE defect detected on S-RAFT-DUP",
        expected=True,
        actual="HATCH_BOUNDARY_DUPLICATE" in defect_codes_a,
        passed="HATCH_BOUNDARY_DUPLICATE" in defect_codes_a,
    )
    collector.add_bool(
        check_id="S1A_acis_3dsolid_defect",
        suite="S1",
        seed=seed,
        name="DXF UNSUPPORTED_ACIS_3DSOLID defect detected on S-3DSOLID",
        expected=True,
        actual="UNSUPPORTED_ACIS_3DSOLID" in defect_codes_a,
        passed="UNSUPPORTED_ACIS_3DSOLID" in defect_codes_a,
    )

    map_a = _approved_mapping(
        insp_a,
        unit_scale_to_m=1.0,
        mom_standard="LOCAL_EXACT",
        dispositions={
            "S-FOOTING": {
                "status": "MAPPED",
                "measurement_mode": "volume_extruded",
                "height_m": h_foot,
                "title": "RC Pad Footings",
                "discipline": "Structural",
                "code": "STR-F1",
            },
            "S-COLUMN": {
                "status": "MAPPED",
                "measurement_mode": "volume_extruded",
                "height_m": h_col,
                "title": "RC Columns",
                "discipline": "Structural",
                "code": "STR-C1",
            },
            "S-FRAME": {
                "status": "MAPPED",
                "measurement_mode": "volume_extruded",
                "height_m": h_frame,
                "title": "RC Beam-Column Frame Joint",
                "discipline": "Structural",
                "code": "STR-B1",
            },
            "S-EXCAV": {
                "status": "MAPPED",
                "measurement_mode": "volume_extruded",
                "height_m": h_excav,
                "title": "Foundation Excavation",
                "discipline": "Civil",
                "code": "CIV-EX1",
            },
            "S-RAFT-DUP": {
                "status": "MAPPED",
                "measurement_mode": "closed_polygon_area",
                "title": "RC Raft Footprint (Hatch+Poly Dedup)",
                "discipline": "Structural",
                "code": "STR-R1",
            },
            "S-3DSOLID": {
                "status": "MAPPED",
                "measurement_mode": "volume_extruded",
                "height_m": 1.0,
                "title": "ACIS Solid Quarantine Test",
                "discipline": "Structural",
                "code": "STR-3D",
            },
        },
    )
    res_a = run_calculation([dxf_a], insp_a, map_a)
    grp_foot = _group_by_layer(res_a, "S-FOOTING")
    grp_col = _group_by_layer(res_a, "S-COLUMN")
    grp_frame = _group_by_layer(res_a, "S-FRAME")
    grp_excav = _group_by_layer(res_a, "S-EXCAV")
    grp_raft = _group_by_layer(res_a, "S-RAFT-DUP")

    collector.add_numeric(
        check_id="S1A_footings_volume",
        suite="S1",
        seed=seed,
        name="RC footings volume_extruded exact m3",
        expected=foot_vol_gt,
        actual=grp_foot.net_total if grp_foot else 0.0,
        rel_tol_pct=0.25,
    )
    collector.add_numeric(
        check_id="S1A_columns_volume",
        suite="S1",
        seed=seed,
        name="RC rectangular+circular columns volume_extruded exact m3",
        expected=col_vol_gt,
        actual=grp_col.net_total if grp_col else 0.0,
        rel_tol_pct=0.25,
    )
    collector.add_numeric(
        check_id="S1A_frame_overlap_dedup_volume",
        suite="S1",
        seed=seed,
        name="Beam-column overlap conservation-of-area volume_extruded m3",
        expected=frame_vol_gt,
        actual=grp_frame.net_total if grp_frame else 0.0,
        rel_tol_pct=0.25,
    )
    collector.add_numeric(
        check_id="S1A_excavation_lshape_volume",
        suite="S1",
        seed=seed,
        name="L-shaped excavation volume_extruded exact m3",
        expected=excav_vol_gt,
        actual=grp_excav.net_total if grp_excav else 0.0,
        rel_tol_pct=0.25,
    )
    collector.add_numeric(
        check_id="S1A_raft_hatch_poly_dedup_area",
        suite="S1",
        seed=seed,
        name="Raft HATCH+boundary dedup closed_polygon_area exact m2 (no 2x inflation)",
        expected=raft_area_gt,
        actual=grp_raft.net_total if grp_raft else 0.0,
        rel_tol_pct=0.25,
    )
    quar_codes_a = {q.code for q in res_a.quarantined_defects}
    collector.add_bool(
        check_id="S1A_acis_3dsolid_quarantined",
        suite="S1",
        seed=seed,
        name="ACIS 3DSOLID quarantined during calculation",
        expected=True,
        actual="QUARANTINED_ACIS_3DSOLID" in quar_codes_a,
        passed="QUARANTINED_ACIS_3DSOLID" in quar_codes_a,
    )

    # Check volume_extruded row dimension semantics + Excel formula consistency on S-FOOTING
    foot_rows = [r for r in res_a.ledger_rows if r.layer_or_class == "S-FOOTING"]
    xlsx_a = seed_dir / "s1a_structural.xlsx"
    render_single_sheet_qto_excel(res_a, xlsx_a)
    wb_a = openpyxl.load_workbook(xlsx_a, data_only=False)
    ws_a = wb_a.active
    vol_has_formula = False
    for row_vals in ws_a.iter_rows(values_only=True):
        if any(v == "STR-F1" for v in row_vals) and any(
            isinstance(v, str) and v.startswith("=") and "*" in v for v in row_vals
        ):
            vol_has_formula = True
            break
    # Check whether length_m * width_or_thk_m * height_m matches gross_qty for rectangular footing rows
    first_fr = foot_rows[0]
    dim_product = first_fr.length_m * first_fr.width_or_thk_m * first_fr.height_m
    dim_consistent = abs(dim_product - first_fr.gross_qty) <= 0.05
    collector.add_bool(
        check_id="S1A_volume_extruded_dim_formula_consistency",
        suite="S1",
        seed=seed,
        name="volume_extruded row L*W*H matches gross_qty and emits live Excel multiplication formula",
        expected={"dim_consistent": True, "excel_formula": True},
        actual={
            "dim_consistent": dim_consistent,
            "excel_formula": vol_has_formula,
            "sample_L": first_fr.length_m,
            "sample_W": first_fr.width_or_thk_m,
            "sample_H": first_fr.height_m,
            "sample_LxWxH": round(dim_product, 4),
            "sample_gross": first_fr.gross_qty,
        },
        passed=dim_consistent and vol_has_formula,
        detail="calculator.py stores sqrt(area) in length_m and area in width_or_thk_m; excel_renderer writes static float.",
    )

    # --- S1B: Slab Inner Cutouts/Voids (0.49, 0.50, 0.99, 1.00, 1.01 m2 + random shaft) across 5 MOM Profiles ---
    dxf_b = seed_dir / "s1b_slab_voids.dxf"
    doc_b = ezdxf.new("R2010")
    doc_b.header["$INSUNITS"] = 6
    msp_b = doc_b.modelspace()

    slab_w = round(rng.uniform(16.0, 22.0), 2)
    slab_l = round(rng.uniform(12.0, 16.0), 2)
    slab_h = round(rng.uniform(0.20, 0.30), 2)
    slab_gross_area = slab_w * slab_l

    shaft_w = round(rng.uniform(1.8, 2.5), 2)
    shaft_l = round(rng.uniform(1.8, 2.4), 2)
    # Exact boundary void rectangles placed cleanly inside [0, slab_w] x [0, slab_l]
    void_specs: list[tuple[str, float, float, float, float]] = [
        ("V049", 1.0, 1.0, 0.70, 0.70),  # 0.49 m2
        ("V050", 3.0, 1.0, 0.50, 1.00),  # 0.50 m2
        ("V099", 5.0, 1.0, 0.90, 1.10),  # 0.99 m2
        ("V100", 7.5, 1.0, 1.00, 1.00),  # 1.00 m2
        ("V101", 10.0, 1.0, 1.01, 1.00),  # 1.01 m2
        ("VSHAFT", 1.5, 5.0, shaft_w, shaft_l),  # ~3.2-6.0 m2
    ]
    void_areas = [round(w * h, 6) for _, _, _, w, h in void_specs]

    # Representation 1: Closed Polylines (outer slab + inner void polylines on S-SLAB-POLY)
    outer_pts = _rect_pts(0.0, 0.0, slab_w, slab_l)
    msp_b.add_lwpolyline(outer_pts, close=True, dxfattribs={"layer": "S-SLAB-POLY"})
    for _, vx, vy, vw, vh in void_specs:
        msp_b.add_lwpolyline(_rect_pts(vx, vy, vw, vh), close=True, dxfattribs={"layer": "S-SLAB-POLY"})

    # Representation 2: DXF HATCH with outer boundary + 6 inner void loops on S-SLAB-HATCH
    hatch_slab = msp_b.add_hatch(dxfattribs={"layer": "S-SLAB-HATCH"})
    hatch_slab.paths.add_polyline_path(outer_pts, is_closed=True)
    for _, vx, vy, vw, vh in void_specs:
        hatch_slab.paths.add_polyline_path(_rect_pts(vx, vy, vw, vh), is_closed=True)

    # Representation 3: Continuous double-line wall with 5 exact boundary openings (0.49, 0.50, 0.99, 1.00, 1.01 m2)
    wall_len = 25.0
    wall_thk = 0.25
    wall_h = 3.0
    y_w = 22.0
    msp_b.add_line((0.0, y_w), (wall_len, y_w), dxfattribs={"layer": "S-WALL-MOM"})
    msp_b.add_line((0.0, y_w + wall_thk), (wall_len, y_w + wall_thk), dxfattribs={"layer": "S-WALL-MOM"})
    wall_opening_specs = [
        ("OP_049", 3.0, 0.70, 0.70),  # 0.49 m2
        ("OP_050", 7.0, 0.50, 1.00),  # 0.50 m2
        ("OP_099", 11.0, 0.90, 1.10),  # 0.99 m2
        ("OP_100", 15.0, 1.00, 1.00),  # 1.00 m2
        ("OP_101", 19.0, 1.01, 1.00),  # 1.01 m2
    ]
    opening_schedule: dict[str, dict[str, float]] = {}
    for bname, ox, ow, oh in wall_opening_specs:
        blk = doc_b.blocks.new(name=bname)
        blk.add_line((-0.1, 0.0), (0.1, 0.0))
        msp_b.add_blockref(bname, (ox, y_w + wall_thk * 0.5), dxfattribs={"layer": "S-OPENINGS"})
        opening_schedule[bname] = {"width_m": ow, "height_m": oh}

    doc_b.saveas(dxf_b)
    insp_b = DXFAdapter(dxf_b).inspect().to_dict()

    # Exact MOM profile expectations per OpenQTO mom_rules.py definitions:
    # Note: NRM2 in mom_rules.py defines min_slab_void_deduction_m2=0.50, min_wall_opening_deduction_m2=0.10.
    # CESMM4 description states "Voids <= 1.00 m2 are generally not deducted" (strict > 1.00), while profile stores 1.00.
    mom_profiles_expected: list[tuple[str, float, float, bool]] = [
        ("LOCAL_EXACT", 0.00, 0.00, False),
        ("CSI", 0.25, 0.25, False),
        ("NRM2", 0.50, 0.10, False),
        ("POMI", 0.50, 0.50, False),
        ("CESMM4", 1.00, 1.00, True),  # strict_gt=True per CESMM4 rule description ("<= 1.00 m2 not deducted")
    ]

    for mom_code, slab_thresh, wall_thresh, strict_gt in mom_profiles_expected:
        if strict_gt:
            exp_slab_ded = sum(a for a in void_areas if a > slab_thresh + 1e-9)
            exp_wall_ded = sum(round(ow * oh, 6) for _, _, ow, oh in wall_opening_specs if ow * oh > wall_thresh + 1e-9)
        else:
            exp_slab_ded = sum(a for a in void_areas if a >= slab_thresh - 1e-9)
            exp_wall_ded = sum(
                round(ow * oh, 6) for _, _, ow, oh in wall_opening_specs if ow * oh >= wall_thresh - 1e-9
            )
        exp_slab_net_area = slab_gross_area - exp_slab_ded
        exp_slab_net_vol = exp_slab_net_area * slab_h
        exp_wall_net_area = wall_len * wall_h - exp_wall_ded

        # Test closed_polygon_area & hatch_area & vertical_wall_area
        map_b_area = _approved_mapping(
            insp_b,
            unit_scale_to_m=1.0,
            mom_standard=mom_code,
            dispositions={
                "S-SLAB-POLY": {
                    "status": "MAPPED",
                    "measurement_mode": "closed_polygon_area",
                    "title": f"Slab Poly Area ({mom_code})",
                    "discipline": "Structural",
                    "code": "STR-SP",
                },
                "S-SLAB-HATCH": {
                    "status": "MAPPED",
                    "measurement_mode": "hatch_area",
                    "title": f"Slab Hatch Area ({mom_code})",
                    "discipline": "Structural",
                    "code": "STR-SH",
                },
                "S-WALL-MOM": {
                    "status": "MAPPED",
                    "measurement_mode": "vertical_wall_area",
                    "height_m": wall_h,
                    "title": f"Wall Area ({mom_code})",
                    "discipline": "Structural",
                    "code": "STR-WM",
                },
            },
            extra={"opening_schedule": opening_schedule},
        )
        res_b_area = run_calculation([dxf_b], insp_b, map_b_area)
        g_sp = _group_by_layer(res_b_area, "S-SLAB-POLY")
        g_sh = _group_by_layer(res_b_area, "S-SLAB-HATCH")
        g_wm = _group_by_layer(res_b_area, "S-WALL-MOM")

        collector.add_numeric(
            check_id=f"S1B_slab_poly_area_{mom_code}",
            suite="S1",
            seed=seed,
            name=f"Slab closed_polygon_area with inner voids under {mom_code} (thresh={slab_thresh})",
            expected=exp_slab_net_area,
            actual=g_sp.net_total if g_sp else 0.0,
            rel_tol_pct=0.05,
            abs_tol=0.02,
            detail=f"Gross={slab_gross_area:.2f}, ExpectedDed={exp_slab_ded:.2f}, ActualDed={g_sp.deduction_total if g_sp else 0.0:.2f}",
        )
        collector.add_numeric(
            check_id=f"S1B_slab_hatch_area_{mom_code}",
            suite="S1",
            seed=seed,
            name=f"Slab hatch_area with inner voids under {mom_code} (thresh={slab_thresh})",
            expected=exp_slab_net_area,
            actual=g_sh.net_total if g_sh else 0.0,
            rel_tol_pct=0.05,
            abs_tol=0.02,
            detail=f"Gross={slab_gross_area:.2f}, ExpectedDed={exp_slab_ded:.2f}, ActualDed={g_sh.deduction_total if g_sh else 0.0:.2f}",
        )
        collector.add_numeric(
            check_id=f"S1B_wall_openings_{mom_code}",
            suite="S1",
            seed=seed,
            name=f"Wall vertical_wall_area boundary openings under {mom_code} (thresh={wall_thresh})",
            expected=exp_wall_net_area,
            actual=g_wm.net_total if g_wm else 0.0,
            rel_tol_pct=0.05,
            abs_tol=0.02,
            detail=f"ExpectedDed={exp_wall_ded:.2f}, ActualDed={g_wm.deduction_total if g_wm else 0.0:.2f}",
        )

        # Test volume_extruded on slab polylines under each MOM profile
        map_b_vol = _approved_mapping(
            insp_b,
            unit_scale_to_m=1.0,
            mom_standard=mom_code,
            dispositions={
                "S-SLAB-POLY": {
                    "status": "MAPPED",
                    "measurement_mode": "volume_extruded",
                    "height_m": slab_h,
                    "title": f"Slab Poly Volume ({mom_code})",
                    "discipline": "Structural",
                    "code": "STR-SV",
                },
            },
        )
        res_b_vol = run_calculation([dxf_b], insp_b, map_b_vol)
        g_sv = _group_by_layer(res_b_vol, "S-SLAB-POLY")
        collector.add_numeric(
            check_id=f"S1B_slab_poly_vol_{mom_code}",
            suite="S1",
            seed=seed,
            name=f"Slab volume_extruded with inner voids under {mom_code}",
            expected=exp_slab_net_vol,
            actual=g_sv.net_total if g_sv else 0.0,
            rel_tol_pct=0.05,
            abs_tol=0.02,
        )

    # --- S1C: Retaining Walls (2-Line Parallel + Rotated Angles) + floor_multiplier + Excel Consistency ---
    dxf_c = seed_dir / "s1c_retaining_walls.dxf"
    doc_c = ezdxf.new("R2010")
    doc_c.header["$INSUNITS"] = 6
    msp_c = doc_c.modelspace()

    rw_thk = round(rng.uniform(0.28, 0.44), 2)
    rw_h = round(rng.uniform(3.2, 4.5), 2)
    rand_ang = round(rng.uniform(18.0, 72.0), 1)
    wall_angles = [0.0, 30.0, 45.0, 135.0, rand_ang]
    rw_total_len_gt = 0.0
    for idx, ang_deg in enumerate(wall_angles):
        seg_l = round(rng.uniform(5.0, 9.5), 2)
        rad = math.radians(ang_deg)
        ux, uy = math.cos(rad), math.sin(rad)
        nx, ny = -uy, ux
        ox, oy = idx * 16.0, 0.0
        p1a = (ox, oy)
        p2a = (ox + seg_l * ux, oy + seg_l * uy)
        p1b = (ox + rw_thk * nx, oy + rw_thk * ny)
        p2b = (ox + seg_l * ux + rw_thk * nx, oy + seg_l * uy + rw_thk * ny)
        msp_c.add_line(p1a, p2a, dxfattribs={"layer": "S-RETWALL"})
        msp_c.add_line(p1b, p2b, dxfattribs={"layer": "S-RETWALL"})
        rw_total_len_gt += seg_l

    # Heavy 0.60 m thick retaining wall (tests dxf_adapter.py 0.50 m max_thickness_raw inspection cap)
    heavy_thk = 0.60
    heavy_len = round(rng.uniform(8.0, 12.0), 2)
    msp_c.add_line((0.0, 20.0), (heavy_len, 20.0), dxfattribs={"layer": "S-RETWALL-600"})
    msp_c.add_line((0.0, 20.0 + heavy_thk), (heavy_len, 20.0 + heavy_thk), dxfattribs={"layer": "S-RETWALL-600"})

    # Typical slab polygon on same drawing for floor_multiplier test
    typ_w = round(rng.uniform(10.0, 14.0), 2)
    typ_l = round(rng.uniform(8.0, 11.0), 2)
    typ_h = 0.22
    msp_c.add_lwpolyline(_rect_pts(0.0, 30.0, typ_w, typ_l), close=True, dxfattribs={"layer": "S-TYP-SLAB"})
    typ_vol_1fl = typ_w * typ_l * typ_h

    doc_c.saveas(dxf_c)
    insp_c = DXFAdapter(dxf_c).inspect().to_dict()

    # Check inspection parallel_pair_ratio on 0.60 m heavy retaining wall
    heavy_prof = next(lc for lc in insp_c["layers_or_classes"] if lc["name"] == "S-RETWALL-600")
    collector.add_numeric(
        check_id="S1C_heavy_retwall_inspect_pair_ratio",
        suite="S1",
        seed=seed,
        name="DXF inspect detects parallel pairing on 0.60m heavy retaining wall",
        expected=1.0,
        actual=float(heavy_prof.get("parallel_pair_ratio", 0.0)),
        rel_tol_pct=5.0,
        abs_tol=0.05,
        detail=f"detected_thicknesses={heavy_prof.get('estimated_wall_thicknesses_raw')}",
    )

    # Check rotated 2-line retaining wall paired_centerline_length & vertical_wall_area & volume_extruded
    map_c_cl = _approved_mapping(
        insp_c,
        unit_scale_to_m=1.0,
        mom_standard="LOCAL_EXACT",
        dispositions={
            "S-RETWALL": {
                "status": "MAPPED",
                "measurement_mode": "paired_centerline_length",
                "title": "Retaining Wall Centerline",
                "discipline": "Structural",
                "code": "STR-RW-L",
            },
            "S-RETWALL-600": {
                "status": "MAPPED",
                "measurement_mode": "vertical_wall_area",
                "height_m": rw_h,
                "title": "Heavy 600mm Retaining Wall Area",
                "discipline": "Structural",
                "code": "STR-RW-600",
            },
        },
    )
    res_c_cl = run_calculation([dxf_c], insp_c, map_c_cl)
    g_rwl = _group_by_layer(res_c_cl, "S-RETWALL")
    g_rw600 = _group_by_layer(res_c_cl, "S-RETWALL-600")
    collector.add_numeric(
        check_id="S1C_rotated_retwall_centerline",
        suite="S1",
        seed=seed,
        name="Rotated 2-line retaining walls (0/30/45/135/rand deg) paired_centerline_length",
        expected=rw_total_len_gt,
        actual=g_rwl.net_total if g_rwl else 0.0,
        rel_tol_pct=0.5,
    )
    collector.add_numeric(
        check_id="S1C_heavy_600mm_retwall_area",
        suite="S1",
        seed=seed,
        name="Heavy 0.60m retaining wall vertical_wall_area exact m2",
        expected=heavy_len * rw_h,
        actual=g_rw600.net_total if g_rw600 else 0.0,
        rel_tol_pct=0.5,
    )

    # Check volume_extruded on 2-line parallel retaining wall
    map_c_vol = _approved_mapping(
        insp_c,
        unit_scale_to_m=1.0,
        mom_standard="LOCAL_EXACT",
        dispositions={
            "S-RETWALL": {
                "status": "MAPPED",
                "measurement_mode": "volume_extruded",
                "height_m": rw_h,
                "thickness_m": rw_thk,
                "title": "Retaining Wall Concrete Volume",
                "discipline": "Structural",
                "code": "STR-RW-V",
            },
        },
    )
    res_c_vol = run_calculation([dxf_c], insp_c, map_c_vol)
    g_rwv = _group_by_layer(res_c_vol, "S-RETWALL")
    collector.add_numeric(
        check_id="S1C_retwall_2line_volume_extruded",
        suite="S1",
        seed=seed,
        name="2-line parallel retaining wall volume_extruded (L * thk * H) m3",
        expected=rw_total_len_gt * rw_thk * rw_h,
        actual=g_rwv.net_total if g_rwv else 0.0,
        rel_tol_pct=1.0,
        detail="Checks whether volume_extruded supports 2-line parallel walls or silently returns 0.",
    )

    # Check single-plan floor_multiplier=5 (plans list with 1 typical floor)
    floor_mult = 5
    map_c_1plan = _approved_mapping(
        insp_c,
        unit_scale_to_m=1.0,
        mom_standard="LOCAL_EXACT",
        dispositions={},
        extra={
            "plans": [
                {
                    "plan_id": "TYP_FL",
                    "title": "Typical Floors 2-6",
                    "floor_multiplier": floor_mult,
                    "view_id": insp_c["views"][0]["view_id"],
                    "dispositions": {
                        "S-TYP-SLAB": {
                            "status": "MAPPED",
                            "measurement_mode": "volume_extruded",
                            "height_m": typ_h,
                            "title": "Typical Floor Slab Concrete",
                            "discipline": "Structural",
                            "code": "STR-S-TYP",
                        },
                        "S-RETWALL": {"status": "EXCLUDED"},
                        "S-RETWALL-600": {"status": "EXCLUDED"},
                    },
                }
            ]
        },
    )
    res_c_1p = run_calculation([dxf_c], insp_c, map_c_1plan)
    xlsx_1p = seed_dir / "s1c_single_plan_mult5.xlsx"
    render_single_sheet_qto_excel(res_c_1p, xlsx_1p)
    wb_1p = openpyxl.load_workbook(xlsx_1p, data_only=False)
    has_mult5_in_result = bool(res_c_1p.plan_sections) and abs(res_c_1p.plan_sections[0].floor_multiplier - 5.0) < 1e-6
    has_mult5_in_xlsx = "Summary" in wb_1p.sheetnames or any(
        cell == 5
        for ws in wb_1p.worksheets
        for row in ws.iter_rows(values_only=True)
        for cell in row
    )
    collector.add_bool(
        check_id="S1C_single_plan_floor_multiplier_5x",
        suite="S1",
        seed=seed,
        name="Single-plan plans[] preserves floor_multiplier=5 in QTOResult & Excel",
        expected={"plan_sections_kept": True, "excel_multiplier_applied": True, "expected_5x_m3": round(typ_vol_1fl * 5, 4)},
        actual={
            "plan_sections_kept": has_mult5_in_result,
            "excel_multiplier_applied": has_mult5_in_xlsx,
            "result_group_net_m3": res_c_1p.groups[0].net_total if res_c_1p.groups else 0.0,
            "xlsx_sheets": wb_1p.sheetnames,
        },
        passed=has_mult5_in_result and has_mult5_in_xlsx,
        detail="calculator.py:4573 drops plan_sections when len(plan_sections) < 2, discarding floor_multiplier=5.",
    )

    # Check multi-plan (Ground x1 + Typical x5) floor_multiplier & Excel formula consistency
    dxf_mp = seed_dir / "s1c_multiplan.dxf"
    doc_mp = ezdxf.new("R2010")
    doc_mp.header["$INSUNITS"] = 6
    msp_mp = doc_mp.modelspace()
    # Ground floor region [0, 30] x [0, 20]
    gf_w, gf_l, gf_h = 12.0, 10.0, 0.30
    msp_mp.add_lwpolyline(_rect_pts(2.0, 2.0, gf_w, gf_l), close=True, dxfattribs={"layer": "S-SLAB"})
    # Typical floor region [50, 80] x [0, 20]
    msp_mp.add_lwpolyline(_rect_pts(52.0, 2.0, typ_w, typ_l), close=True, dxfattribs={"layer": "S-SLAB"})
    doc_mp.saveas(dxf_mp)
    insp_mp = DXFAdapter(dxf_mp).inspect().to_dict()

    map_mp = _approved_mapping(
        insp_mp,
        unit_scale_to_m=1.0,
        mom_standard="LOCAL_EXACT",
        dispositions={},
        extra={
            "plans": [
                {
                    "plan_id": "GF",
                    "title": "Ground Floor",
                    "floor_multiplier": 1,
                    "region_bbox": [0.0, 0.0, 30.0, 20.0],
                    "dispositions": {
                        "S-SLAB": {
                            "status": "MAPPED",
                            "measurement_mode": "volume_extruded",
                            "height_m": gf_h,
                            "title": "Ground Slab",
                            "discipline": "Structural",
                            "code": "STR-S-GF",
                        }
                    },
                },
                {
                    "plan_id": "TYP",
                    "title": "Typical Floors (2-6)",
                    "floor_multiplier": 5,
                    "region_bbox": [48.0, 0.0, 82.0, 20.0],
                    "dispositions": {
                        "S-SLAB": {
                            "status": "MAPPED",
                            "measurement_mode": "volume_extruded",
                            "height_m": typ_h,
                            "title": "Typical Slab",
                            "discipline": "Structural",
                            "code": "STR-S-TYP",
                        }
                    },
                },
            ]
        },
    )
    res_mp = run_calculation([dxf_mp], insp_mp, map_mp)
    xlsx_mp = seed_dir / "s1c_multiplan.xlsx"
    render_single_sheet_qto_excel(res_mp, xlsx_mp)
    wb_mp = openpyxl.load_workbook(xlsx_mp, data_only=False)
    ws_sum = wb_mp["Summary"]
    sum_rows = [list(r) for r in ws_sum.iter_rows(values_only=True)]
    typ_excel_ok = False
    for r in sum_rows:
        if any(str(c) == "STR-S-TYP" for c in r):
            has_5 = any(c == 5 for c in r)
            has_mult_formula = any(isinstance(c, str) and c.startswith("=ROUND(") and "*" in c for c in r)
            typ_excel_ok = has_5 and has_mult_formula
    collector.add_bool(
        check_id="S1C_multiplan_excel_multiplier_formula",
        suite="S1",
        seed=seed,
        name="Multi-plan Excel Summary tab emits live =ROUND(per_floor*5,3) formula",
        expected=True,
        actual=typ_excel_ok,
        passed=typ_excel_ok,
    )
    expected_bldg_vol = gf_w * gf_l * gf_h + 5.0 * typ_vol_1fl
    prov_m3 = float(
        res_mp.audit_metadata.get("quantity_provenance_summary", {})
        .get("Calculated", {})
        .get("net_qty_by_unit", {})
        .get("m3", 0.0)
    )
    collector.add_numeric(
        check_id="S1C_multiplan_provenance_summary_5x_parity",
        suite="S1",
        seed=seed,
        name="Multi-plan audit_metadata.quantity_provenance_summary reflects 5x floor_multiplier",
        expected=expected_bldg_vol,
        actual=prov_m3,
        rel_tol_pct=0.2,
        detail=f"1x sum={gf_w * gf_l * gf_h + typ_vol_1fl:.3f}, 5x building total={expected_bldg_vol:.3f}",
    )

    # --- S1D: DIMLFAC != 1.0 Traps ---
    bay_span = round(rng.uniform(4.5, 8.5), 2)
    f_w = round(rng.uniform(2.0, 3.0), 2)
    f_l = round(rng.uniform(2.0, 3.0), 2)
    f_h = 0.60
    dimlfac_cases = [
        ("override_dimlfac_2_0", "ov", 2.0),
        ("override_dimlfac_0_5", "ov", 0.5),
        ("header_style_dimlfac_2_0", "style", 2.0),
        ("manual_text_override_2x", "text", 2.0),
    ]
    for cname, mode_kind, factor in dimlfac_cases:
        dxf_d = seed_dir / f"s1d_{cname}.dxf"
        doc_d = ezdxf.new("R2010")
        doc_d.header["$INSUNITS"] = 6
        msp_d = doc_d.modelspace()
        msp_d.add_lwpolyline(_rect_pts(0.0, 0.0, f_w, f_l), close=True, dxfattribs={"layer": "S-FOOTING"})
        msp_d.add_lwpolyline(_rect_pts(bay_span, 0.0, f_w, f_l), close=True, dxfattribs={"layer": "S-FOOTING"})
        if mode_kind == "ov":
            dim = msp_d.add_linear_dim(base=(0.0, -1.5), p1=(0.0, 0.0), p2=(bay_span, 0.0), override={"dimlfac": factor})
        elif mode_kind == "style":
            doc_d.header["$DIMLFAC"] = factor
            doc_d.dimstyles.get("Standard").dxf.dimlfac = factor
            dim = msp_d.add_linear_dim(base=(0.0, -1.5), p1=(0.0, 0.0), p2=(bay_span, 0.0))
        else:
            dim = msp_d.add_linear_dim(
                base=(0.0, -1.5),
                p1=(0.0, 0.0),
                p2=(bay_span, 0.0),
                text=f"{bay_span * factor:.2f}",
            )
        dim.render()
        doc_d.saveas(dxf_d)

        insp_d = DXFAdapter(dxf_d).inspect().to_dict()
        d_codes = {d["code"] for d in insp_d["defects"]}
        collector.add_bool(
            check_id=f"S1D_{cname}_defect",
            suite="S1",
            seed=seed,
            name=f"DIMENSION_SCALE_MISMATCH detected for {cname} (factor={factor})",
            expected=True,
            actual="DIMENSION_SCALE_MISMATCH" in d_codes,
            passed="DIMENSION_SCALE_MISMATCH" in d_codes,
            detail=f"dim_checks={insp_d['intelligence'].get('dimension_checks')}",
        )
        # Verify geometric footing volume itself remains accurate
        map_d = _approved_mapping(
            insp_d,
            unit_scale_to_m=1.0,
            mom_standard="LOCAL_EXACT",
            dispositions={
                "S-FOOTING": {
                    "status": "MAPPED",
                    "measurement_mode": "volume_extruded",
                    "height_m": f_h,
                    "title": "Footings",
                    "discipline": "Structural",
                    "code": "STR-F",
                }
            },
        )
        res_d = run_calculation([dxf_d], insp_d, map_d)
        g_fd = _group_by_layer(res_d, "S-FOOTING")
        collector.add_numeric(
            check_id=f"S1D_{cname}_geom_vol",
            suite="S1",
            seed=seed,
            name=f"Footings geometric volume unaffected by {cname}",
            expected=2.0 * f_w * f_l * f_h,
            actual=g_fd.net_total if g_fd else 0.0,
            rel_tol_pct=0.2,
        )

    # --- S1E: Inherited base_disps Elevation/Section Gate Bypass Check ---
    dxf_e = seed_dir / "s1e_section_gate.dxf"
    doc_e = ezdxf.new("R2010")
    doc_e.header["$INSUNITS"] = 6
    msp_e = doc_e.modelspace()
    # Two clear sheet frames: FRAME_1 = PLAN, FRAME_2 = SECTION A-A
    msp_e.add_lwpolyline(_rect_pts(0.0, 0.0, 20.0, 15.0), close=True, dxfattribs={"layer": "A-BORDER"})
    msp_e.add_text("GROUND FLOOR PLAN", dxfattribs={"layer": "A-TEXT", "height": 0.5, "insert": (2.0, 1.0)})
    for k in range(16):
        msp_e.add_line((2.0 + k * 0.8, 3.0), (2.0 + k * 0.8, 12.0), dxfattribs={"layer": "S-WALL"})
    msp_e.add_lwpolyline(_rect_pts(30.0, 0.0, 20.0, 15.0), close=True, dxfattribs={"layer": "A-BORDER"})
    msp_e.add_text("SECTION A-A", dxfattribs={"layer": "A-TEXT", "height": 0.5, "insert": (32.0, 1.0)})
    for k in range(16):
        msp_e.add_line((32.0 + k * 0.8, 3.0), (32.0 + k * 0.8, 12.0), dxfattribs={"layer": "S-WALL"})
    doc_e.saveas(dxf_e)

    insp_e = DXFAdapter(dxf_e).inspect().to_dict()
    sec_views = [v for v in insp_e["views"] if v["view_type"] == "SECTION"]
    plan_views = [v for v in insp_e["views"] if v["view_type"] == "PLAN"]
    if sec_views and plan_views:
        map_e_bypass = _approved_mapping(
            insp_e,
            unit_scale_to_m=1.0,
            mom_standard="LOCAL_EXACT",
            dispositions={
                "S-WALL": {
                    "status": "MAPPED",
                    "measurement_mode": "vertical_wall_area",
                    "height_m": 3.5,
                    "title": "Wall Area",
                    "discipline": "Structural",
                },
                "A-BORDER": {"status": "EXCLUDED"},
                "A-TEXT": {"status": "EXCLUDED"},
            },
            extra={
                "plans": [
                    {"plan_id": "P1", "view_id": plan_views[0]["view_id"], "dispositions": {}},
                    {"plan_id": "SEC1", "view_id": sec_views[0]["view_id"], "dispositions": {}},
                ]
            },
        )
        blocked_sec = False
        try:
            validate_mapping_contract(insp_e, map_e_bypass)
        except EITLGateError:
            blocked_sec = True
        collector.add_bool(
            check_id="S1E_section_inherited_base_disps_gate",
            suite="S1",
            seed=seed,
            name="validate_mapping_contract blocks inherited top-level vertical_wall_area on SECTION plan",
            expected=True,
            actual=blocked_sec,
            passed=blocked_sec,
            detail="calculator.py:1584 validates only p_disps, missing base_disps inherited into SECTION plans.",
        )


# ---------------------------------------------------------------------------
# S2: Randomized Structural Foundation & Framing Vector PDF with Scale Traps
# ---------------------------------------------------------------------------


def _mm(val: float) -> str:
    return f"{val * MM_TO_PT:.4f}"


def _pdf_str(s: str) -> str:
    esc = s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return f"({esc})"


def _pdf_text(x_mm: float, y_mm: float, text: str, size_pt: float = 10.0) -> str:
    return f"BT /F1 {size_pt:.1f} Tf 1 0 0 1 {_mm(x_mm)} {_mm(y_mm)} Tm {_pdf_str(text)} Tj ET\n"


def _pdf_rect(x_mm: float, y_mm: float, w_mm: float, h_mm: float, op: str = "S") -> str:
    return f"{_mm(x_mm)} {_mm(y_mm)} {_mm(w_mm)} {_mm(h_mm)} re {op}\n"


def _pdf_line(x1: float, y1: float, x2: float, y2: float) -> str:
    return f"{_mm(x1)} {_mm(y1)} m {_mm(x2)} {_mm(y2)} l S\n"


def _build_structural_vector_pdf(
    out_path: Path,
    *,
    scale_factor: float,
    nominal_scale_den: float,
    footings_m: list[tuple[float, float, float, float]],
    slab_m: tuple[float, float, float, float],
    wall_len_m: float,
    wall_thk_m: float,
    dim_spans_x_m: list[float],
    dim_spans_y_m: list[float],
    include_scale_bar: bool = True,
    scale_factor_y: float | None = None,
) -> Path:
    """Generates a native vector OCG-layered structural foundation PDF with optional shrink or anisotropy."""
    sf_x = scale_factor
    sf_y = scale_factor if scale_factor_y is None else scale_factor_y
    m_to_paper_x = (1000.0 / nominal_scale_den) * sf_x
    m_to_paper_y = (1000.0 / nominal_scale_den) * sf_y
    w_mm = 841.0 * (sf_x if sf_x < 0.75 else 1.0)
    h_mm = 594.0 * (sf_y if sf_y < 0.75 else 1.0)
    ox_mm = 80.0 * sf_x
    oy_mm = 110.0 * sf_y

    lines: list[str] = []
    # Titleblock (always claims nominal 1:100!)
    lines.append("/OC /L_TITLE BDC 0.35 w 0 0 0 RG 0 0 0 rg\n")
    lines.append(_pdf_text(ox_mm, oy_mm + 360.0 * sf_y, "STRUCTURAL FOUNDATION PLAN", 14.0 * sf_x))
    lines.append(
        _pdf_text(
            ox_mm + 460.0 * sf_x,
            oy_mm - 75.0 * sf_y,
            f"SCALE 1:{int(nominal_scale_den)}",
            12.0 * sf_x,
        )
    )
    lines.append("EMC\n")

    lines.append("/OC /L_DIM BDC 0.25 w 0 0 0 RG 0 0 0 rg\n")
    if include_scale_bar:
        # Graphic scale bar: 0 to 10 m (5 segments of 2 m each)
        sb_x0 = ox_mm
        sb_y0 = oy_mm - 75.0 * sf_y
        seg_w = 2.0 * m_to_paper_x
        seg_h = 3.2 * sf_y
        for k in range(5):
            op = "f" if (k % 2 == 0) else "S"
            lines.append(_pdf_rect(sb_x0 + k * seg_w, sb_y0, seg_w, seg_h, op=op))
        lines.append(_pdf_text(sb_x0 - 1.5, sb_y0 + seg_h + 2.5 * sf_y, "0", 8.0 * sf_x))
        lines.append(_pdf_text(sb_x0 + 5.0 * seg_w - 3.0, sb_y0 + seg_h + 2.5 * sf_y, "10 m", 8.0 * sf_x))

    # Horizontal dimension lines (with witness ticks at exact endpoints)
    cur_x = ox_mm
    dim_y = oy_mm - 30.0 * sf_y
    for span_m in dim_spans_x_m:
        seg_mm = span_m * m_to_paper_x
        lines.append(_pdf_line(cur_x, dim_y, cur_x + seg_mm, dim_y))
        lines.append(_pdf_line(cur_x, dim_y - 4.0 * sf_y, cur_x, dim_y + 4.0 * sf_y))
        lines.append(_pdf_line(cur_x + seg_mm, dim_y - 4.0 * sf_y, cur_x + seg_mm, dim_y + 4.0 * sf_y))
        lines.append(
            _pdf_text(
                cur_x + seg_mm * 0.5 - 6.0 * sf_x,
                dim_y + 2.0 * sf_y,
                f"{span_m:.2f} m",
                8.0 * sf_x,
            )
        )
        cur_x += seg_mm

    # Vertical dimension lines (with witness ticks at exact endpoints)
    cur_y = oy_mm
    dim_x = ox_mm - 28.0 * sf_x
    for span_m in dim_spans_y_m:
        seg_mm = span_m * m_to_paper_y
        lines.append(_pdf_line(dim_x, cur_y, dim_x, cur_y + seg_mm))
        lines.append(_pdf_line(dim_x - 4.0 * sf_x, cur_y, dim_x + 4.0 * sf_x, cur_y))
        lines.append(_pdf_line(dim_x - 4.0 * sf_x, cur_y + seg_mm, dim_x + 4.0 * sf_x, cur_y + seg_mm))
        lines.append(
            _pdf_text(
                dim_x - 12.0 * sf_x,
                cur_y + seg_mm * 0.5,
                f"{span_m:.2f} m",
                8.0 * sf_x,
            )
        )
        cur_y += seg_mm
    lines.append("EMC\n")

    # Isolated RC Footings on S-FOOTING
    lines.append("/OC /L_FOOT BDC 0.50 w 0.1 0.2 0.7 RG\n")
    for fx, fy, fw, fl in footings_m:
        lines.append(
            _pdf_rect(
                ox_mm + fx * m_to_paper_x,
                oy_mm + fy * m_to_paper_y,
                fw * m_to_paper_x,
                fl * m_to_paper_y,
                op="S",
            )
        )
    lines.append("EMC\n")

    # Slab polygon on S-SLAB
    sx, sy, sw, sl = slab_m
    lines.append("/OC /L_SLAB BDC 0.45 w 0.1 0.5 0.2 RG\n")
    lines.append(
        _pdf_rect(
            ox_mm + sx * m_to_paper_x,
            oy_mm + sy * m_to_paper_y,
            sw * m_to_paper_x,
            sl * m_to_paper_y,
            op="S",
        )
    )
    lines.append("EMC\n")

    # Double-line retaining wall on S-WALL
    wy0 = oy_mm + 26.0 * m_to_paper_y
    wt_mm = wall_thk_m * m_to_paper_y
    wl_mm = wall_len_m * m_to_paper_x
    lines.append("/OC /L_WALL BDC 0.60 w 0.7 0.1 0.1 RG\n")
    lines.append(_pdf_line(ox_mm, wy0, ox_mm + wl_mm, wy0))
    lines.append(_pdf_line(ox_mm, wy0 + wt_mm, ox_mm + wl_mm, wy0 + wt_mm))
    lines.append("EMC\n")

    writer = PdfWriter()
    page = writer.add_blank_page(width=w_mm * MM_TO_PT, height=h_mm * MM_TO_PT)
    font_ref = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    ocgs_spec = {
        "L_TITLE": "S-TITLE",
        "L_DIM": "S-DIM",
        "L_FOOT": "S-FOOTING",
        "L_SLAB": "S-SLAB",
        "L_WALL": "S-WALL",
    }
    props = DictionaryObject()
    ocg_refs: list[Any] = []
    for tag, name in ocgs_spec.items():
        ref = writer._add_object(
            DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/OCG"),
                    NameObject("/Name"): TextStringObject(name),
                }
            )
        )
        props[NameObject(f"/{tag}")] = ref
        ocg_refs.append(ref)

    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
            NameObject("/Properties"): props,
        }
    )
    content = DecodedStreamObject()
    content.set_data("".join(lines).encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(content)
    writer._root_object[NameObject("/OCProperties")] = DictionaryObject(
        {
            NameObject("/OCGs"): ArrayObject(ocg_refs),
            NameObject("/D"): DictionaryObject({NameObject("/Order"): ArrayObject(ocg_refs)}),
        }
    )
    with out_path.open("wb") as fh:
        writer.write(fh)
    return out_path


def _run_s2_seed(seed: int, tmp_root: Path, collector: EvalCollector) -> None:
    from openqto.adapters.pdf_adapter import PDFAdapter
    from openqto.calculator import run_calculation, validate_mapping_contract
    from openqto.models import EITLGateError

    rng = random.Random(seed + 1000)
    seed_dir = tmp_root / f"s2_seed_{seed}"
    seed_dir.mkdir(parents=True, exist_ok=True)

    # Randomized structural foundation layout
    footings_m: list[tuple[float, float, float, float]] = []
    n_f = rng.randint(4, 6)
    for i in range(n_f):
        fw = round(rng.uniform(1.8, 2.8), 2)
        fl = round(rng.uniform(1.8, 2.8), 2)
        footings_m.append((i * 5.0, 2.0, fw, fl))
    foot_area_gt = sum(fw * fl for _, _, fw, fl in footings_m)
    foot_h = 0.65
    foot_vol_gt = foot_area_gt * foot_h

    slab_w = round(rng.uniform(14.0, 20.0), 2)
    slab_l = round(rng.uniform(8.0, 12.0), 2)
    slab_m = (0.0, 10.0, slab_w, slab_l)
    slab_area_gt = slab_w * slab_l
    slab_h = 0.25
    slab_vol_gt = slab_area_gt * slab_h

    wall_len_m = round(rng.uniform(15.0, 24.0), 2)
    wall_thk_m = 0.30
    dim_x = [round(rng.uniform(6.0, 10.0), 2), round(rng.uniform(8.0, 12.0), 2)]
    dim_y = [round(rng.uniform(5.0, 8.0), 2), round(rng.uniform(6.0, 10.0), 2)]

    variants = [
        ("native_1_100", 1.000, True, False, ""),
        ("fit_to_page_94_5pct", 0.945, True, True, "94.5%"),
        ("fit_to_page_94_5pct_no_scalebar", 0.945, False, True, "94.5%"),
        ("a1_to_a3_50pct", 0.500, True, True, "50%"),
    ]

    for tag, sf, has_sb, expect_mismatch, diag_needle in variants:
        pdf_path = seed_dir / f"s2_{tag}.pdf"
        _build_structural_vector_pdf(
            pdf_path,
            scale_factor=sf,
            nominal_scale_den=100.0,
            footings_m=footings_m,
            slab_m=slab_m,
            wall_len_m=wall_len_m,
            wall_thk_m=wall_thk_m,
            dim_spans_x_m=dim_x,
            dim_spans_y_m=dim_y,
            include_scale_bar=has_sb,
        )
        insp = PDFAdapter([pdf_path]).inspect().to_dict()
        cal = insp["intelligence"]["pdf_calibration"]["pages"][0]["calibration"]
        expected_scale = 0.1000 / sf
        verified_scale = float(cal.get("verified_scale_to_m") or 0.0)
        defect_codes = {d["code"] for d in insp["defects"]}

        collector.add_numeric(
            check_id=f"S2_{tag}_recovered_scale",
            suite="S2",
            seed=seed,
            name=f"PDF {tag} verified_scale_to_m recovery",
            expected=expected_scale,
            actual=verified_scale,
            rel_tol_pct=0.25,
            abs_tol=0.0005,
            detail=f"method={cal.get('verification_method')}, ratio={cal.get('mismatch_ratio')}, diag={cal.get('mismatch_diagnosis')}",
        )

        if expect_mismatch:
            has_mm = "PDF_SCALE_MISMATCH" in defect_codes and bool(cal.get("has_scale_mismatch"))
            diag_ok = diag_needle in str(cal.get("mismatch_diagnosis", ""))
            collector.add_bool(
                check_id=f"S2_{tag}_mismatch_detected",
                suite="S2",
                seed=seed,
                name=f"PDF {tag} emits PDF_SCALE_MISMATCH with '{diag_needle}' diagnosis",
                expected={"defect": "PDF_SCALE_MISMATCH", "diag_contains": diag_needle},
                actual={"defect_present": has_mm, "diagnosis": cal.get("mismatch_diagnosis")},
                passed=has_mm and diag_ok,
            )

            # Verify naive titleblock scale (0.100) is BLOCKED by DELEGATED_BEST_PRACTICES gate
            naive_map = _approved_mapping(
                insp,
                unit_scale_to_m=0.100,
                mom_standard="LOCAL_EXACT",
                approval_mode="DELEGATED_BEST_PRACTICES",
                dispositions={
                    "S-FOOTING": {
                        "status": "MAPPED",
                        "measurement_mode": "closed_polygon_area",
                        "title": "Footings",
                        "discipline": "Structural",
                    }
                },
            )
            blocked_naive = False
            err_code = ""
            try:
                validate_mapping_contract(insp, naive_map)
            except EITLGateError as exc:
                blocked_naive = True
                err_code = exc.code
            collector.add_bool(
                check_id=f"S2_{tag}_naive_scale_blocked",
                suite="S2",
                seed=seed,
                name=f"PDF {tag} blocks naive stated scale 0.100 under DELEGATED_BEST_PRACTICES",
                expected="E_PDF_UNVERIFIED_SCALE",
                actual=err_code if blocked_naive else "ALLOWED",
                passed=blocked_naive and err_code == "E_PDF_UNVERIFIED_SCALE",
            )
        else:
            collector.add_bool(
                check_id=f"S2_{tag}_no_false_mismatch",
                suite="S2",
                seed=seed,
                name="PDF native 1:100 emits zero PDF_SCALE_MISMATCH",
                expected=False,
                actual="PDF_SCALE_MISMATCH" in defect_codes,
                passed="PDF_SCALE_MISMATCH" not in defect_codes,
            )

        # Calculate with verified scale and verify exact footings, slab, and retaining wall quantities
        map_ok = _approved_mapping(
            insp,
            unit_scale_to_m=verified_scale,
            mom_standard="LOCAL_EXACT",
            dispositions={
                "S-FOOTING": {
                    "status": "MAPPED",
                    "measurement_mode": "volume_extruded",
                    "height_m": foot_h,
                    "title": "RC Footings",
                    "discipline": "Structural",
                    "code": "STR-F",
                },
                "S-SLAB": {
                    "status": "MAPPED",
                    "measurement_mode": "volume_extruded",
                    "height_m": slab_h,
                    "title": "RC Slab",
                    "discipline": "Structural",
                    "code": "STR-S",
                },
                "S-WALL": {
                    "status": "MAPPED",
                    "measurement_mode": "paired_centerline_length",
                    "title": "Retaining Wall",
                    "discipline": "Structural",
                    "code": "STR-W",
                },
            },
            extra={"acknowledge_scale_mismatch": expect_mismatch},
        )
        res = run_calculation([pdf_path], insp, map_ok)
        g_f = _group_by_layer(res, "S-FOOTING")
        g_s = _group_by_layer(res, "S-SLAB")
        g_w = _group_by_layer(res, "S-WALL")

        collector.add_numeric(
            check_id=f"S2_{tag}_footings_vol",
            suite="S2",
            seed=seed,
            name=f"PDF {tag} recovered footings concrete volume m3",
            expected=foot_vol_gt,
            actual=g_f.net_total if g_f else 0.0,
            rel_tol_pct=0.5,
        )
        collector.add_numeric(
            check_id=f"S2_{tag}_slab_vol",
            suite="S2",
            seed=seed,
            name=f"PDF {tag} recovered slab concrete volume m3",
            expected=slab_vol_gt,
            actual=g_s.net_total if g_s else 0.0,
            rel_tol_pct=0.5,
        )
        collector.add_numeric(
            check_id=f"S2_{tag}_wall_len",
            suite="S2",
            seed=seed,
            name=f"PDF {tag} recovered retaining wall centerline m",
            expected=wall_len_m,
            actual=g_w.net_total if g_w else 0.0,
            rel_tol_pct=0.5,
        )

    # Anisotropic distortion trap: X=1.00, Y=0.90 (~10.5% drift > 5.0% safety cap)
    aniso_path = seed_dir / "s2_anisotropic_drift.pdf"
    _build_structural_vector_pdf(
        aniso_path,
        scale_factor=1.00,
        scale_factor_y=0.90,
        nominal_scale_den=100.0,
        footings_m=footings_m,
        slab_m=slab_m,
        wall_len_m=wall_len_m,
        wall_thk_m=wall_thk_m,
        dim_spans_x_m=dim_x,
        dim_spans_y_m=dim_y,
        include_scale_bar=False,
    )
    insp_aniso = PDFAdapter([aniso_path]).inspect().to_dict()
    cal_aniso = insp_aniso["intelligence"]["pdf_calibration"]["pages"][0]["calibration"]
    aniso_codes = {d["code"] for d in insp_aniso["defects"]}
    collector.add_bool(
        check_id="S2_anisotropic_drift_blocked",
        suite="S2",
        seed=seed,
        name="PDF 10.5% X-vs-Y anisotropic distortion emits PDF_ANISOTROPIC_SCALE_DRIFT and refuses auto-scale",
        expected={"defect": "PDF_ANISOTROPIC_SCALE_DRIFT", "verification_method": "UNVERIFIED"},
        actual={
            "defect_present": "PDF_ANISOTROPIC_SCALE_DRIFT" in aniso_codes,
            "verification_method": cal_aniso.get("verification_method"),
            "drift_pct": cal_aniso.get("anisotropic_drift_pct"),
        },
        passed="PDF_ANISOTROPIC_SCALE_DRIFT" in aniso_codes and cal_aniso.get("verification_method") == "UNVERIFIED",
    )


# ---------------------------------------------------------------------------
# S3: Randomized Structural BIM IFC4 Model + Pure-Python Fallback Parity
# ---------------------------------------------------------------------------


def _build_ifc4_structural_model(
    out_path: Path,
    params: dict[str, Any],
    *,
    include_qto: bool,
    imperial: bool = False,
) -> Path:
    """Builds a valid IFC4 structural model using ifcopenshell.api with exact analytical geometry."""
    f = ifcopenshell.api.run("project.create_file", version="IFC4")
    proj = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcProject", name="StructBench")
    if imperial:
        ifcopenshell.api.run(
            "unit.assign_unit",
            f,
            length={"is_metric": False, "raw": "FEET"},
            area={"is_metric": False, "raw": "FEET"},
            volume={"is_metric": False, "raw": "FEET"},
        )
        s_len = 1.0 / FT_TO_M
        s_area = 1.0 / FT2_TO_M2
        s_vol = 1.0 / FT3_TO_M3
    else:
        ifcopenshell.api.run("unit.assign_unit", f, length={"is_metric": True, "raw": "METERS"})
        s_len = 1.0
        s_area = 1.0
        s_vol = 1.0

    ctx = ifcopenshell.api.run("context.add_context", f, context_type="Model")
    body = ifcopenshell.api.run(
        "context.add_context",
        f,
        context_type="Model",
        context_identifier="Body",
        target_view="MODEL_VIEW",
        parent=ctx,
    )
    site = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcSite", name="Site")
    bldg = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcBuilding", name="StructBldg")
    storey = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcBuildingStorey", name="Level 0")
    storey.Elevation = 0.0
    ifcopenshell.api.run("aggregate.assign_object", f, relating_object=proj, products=[site])
    ifcopenshell.api.run("aggregate.assign_object", f, relating_object=site, products=[bldg])
    ifcopenshell.api.run("aggregate.assign_object", f, relating_object=bldg, products=[storey])

    def _place_box(
        ifc_class: str,
        name: str,
        obj_type: str,
        x0_m: float,
        y0_m: float,
        z0_m: float,
        lx_m: float,
        ly_m: float,
        lz_m: float,
        qto_name: str,
        qto_props: dict[str, float],
    ) -> Any:
        el = ifcopenshell.api.run("root.create_entity", f, ifc_class=ifc_class, name=name)
        el.ObjectType = obj_type
        ifcopenshell.api.run("spatial.assign_container", f, relating_structure=storey, products=[el])
        # ifcopenshell.api.geometry expects SI meters and converts into the model's assigned project units!
        poly = [
            (0.0, 0.0),
            (lx_m, 0.0),
            (lx_m, ly_m),
            (0.0, ly_m),
            (0.0, 0.0),
        ]
        rep = ifcopenshell.api.run(
            "geometry.add_slab_representation",
            f,
            context=body,
            depth=lz_m,
            polyline=poly,
        )
        ifcopenshell.api.run("geometry.assign_representation", f, product=el, representation=rep)
        mat = np.eye(4)
        mat[0, 3] = x0_m
        mat[1, 3] = y0_m
        mat[2, 3] = z0_m
        ifcopenshell.api.run("geometry.edit_object_placement", f, product=el, matrix=mat)
        if include_qto:
            qto = ifcopenshell.api.run("pset.add_qto", f, product=el, name=qto_name)
            ifcopenshell.api.run("pset.edit_qto", f, qto=qto, properties=qto_props)
        return el

    # 1. Two Footings (rectangular + square)
    fw1, fl1, fd1 = params["foot1"]
    _place_box(
        "IfcFooting",
        "F1",
        "RC Pad Footing",
        0.0,
        0.0,
        -fd1,
        fw1,
        fl1,
        fd1,
        "Qto_FootingBaseQuantities",
        {
            "Length": max(fw1, fl1) * s_len,
            "Width": min(fw1, fl1) * s_len,
            "Height": fd1 * s_len,
            "GrossArea": (fw1 * fl1) * s_area,
            "NetArea": (fw1 * fl1) * s_area,
            "GrossVolume": (fw1 * fl1 * fd1) * s_vol,
            "NetVolume": (fw1 * fl1 * fd1) * s_vol,
        },
    )
    fs2, fd2 = params["foot2_sq"]
    _place_box(
        "IfcFooting",
        "F2",
        "RC Pad Footing",
        6.0,
        0.0,
        -fd2,
        fs2,
        fs2,
        fd2,
        "Qto_FootingBaseQuantities",
        {
            "Length": fs2 * s_len,
            "Width": fs2 * s_len,
            "Height": fd2 * s_len,
            "GrossArea": (fs2 * fs2) * s_area,
            "NetArea": (fs2 * fs2) * s_area,
            "GrossVolume": (fs2 * fs2 * fd2) * s_vol,
            "NetVolume": (fs2 * fs2 * fd2) * s_vol,
        },
    )

    # 2. Slab with two IfcOpeningElement voids (one small 0.40 m2 void + one large shaft void)
    sw, sl, st = params["slab"]
    v_sm_w, v_sm_l = params["void_small"]  # 0.40 m2
    v_lg_w, v_lg_l = params["void_large"]
    slab_gross_a = sw * sl
    slab_void_total_a = v_sm_w * v_sm_l + v_lg_w * v_lg_l
    slab_net_a = slab_gross_a - slab_void_total_a
    slab_el = _place_box(
        "IfcSlab",
        "S1",
        "RC Suspended Slab",
        0.0,
        10.0,
        0.0,
        sw,
        sl,
        st,
        "Qto_SlabBaseQuantities",
        {
            "Width": st * s_len,
            "GrossArea": slab_gross_a * s_area,
            "NetArea": slab_net_a * s_area,
            "GrossVolume": (slab_gross_a * st) * s_vol,
            "NetVolume": (slab_net_a * st) * s_vol,
        },
    )
    for v_name, vx, vy, vw, vl in [
        ("Void_Small_040", 1.5, 1.5, v_sm_w, v_sm_l),
        ("Void_Large_Shaft", 4.5, 2.5, v_lg_w, v_lg_l),
    ]:
        op = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcOpeningElement", name=v_name)
        op_poly = [
            (0.0, 0.0),
            (vw, 0.0),
            (vw, vl),
            (0.0, vl),
            (0.0, 0.0),
        ]
        op_rep = ifcopenshell.api.run(
            "geometry.add_slab_representation",
            f,
            context=body,
            depth=st + 0.40,
            polyline=op_poly,
        )
        ifcopenshell.api.run("geometry.assign_representation", f, product=op, representation=op_rep)
        omat = np.eye(4)
        omat[0, 3] = vx
        omat[1, 3] = 10.0 + vy
        omat[2, 3] = -0.20
        ifcopenshell.api.run("geometry.edit_object_placement", f, product=op, matrix=omat)
        ifcopenshell.api.run("feature.add_feature", f, feature=op, element=slab_el)

    # 3. Two Columns (rectangular + square)
    cw, cd, ch = params["col1"]
    _place_box(
        "IfcColumn",
        "C1",
        "RC Column",
        0.0,
        28.0,
        0.0,
        cw,
        cd,
        ch,
        "Qto_ColumnBaseQuantities",
        {
            "Length": ch * s_len,
            "CrossSectionArea": (cw * cd) * s_area,
            "GrossVolume": (cw * cd * ch) * s_vol,
            "NetVolume": (cw * cd * ch) * s_vol,
        },
    )
    cs, ch2 = params["col2_sq"]
    _place_box(
        "IfcColumn",
        "C2",
        "RC Column",
        5.0,
        28.0,
        0.0,
        cs,
        cs,
        ch2,
        "Qto_ColumnBaseQuantities",
        {
            "Length": ch2 * s_len,
            "CrossSectionArea": (cs * cs) * s_area,
            "GrossVolume": (cs * cs * ch2) * s_vol,
            "NetVolume": (cs * cs * ch2) * s_vol,
        },
    )

    # 4. Beam
    bl, bw, bd = params["beam"]
    _place_box(
        "IfcBeam",
        "B1",
        "RC Beam",
        0.0,
        34.0,
        3.0,
        bl,
        bw,
        bd,
        "Qto_BeamBaseQuantities",
        {
            "Length": bl * s_len,
            "CrossSectionArea": (bw * bd) * s_area,
            "GrossVolume": (bl * bw * bd) * s_vol,
            "NetVolume": (bl * bw * bd) * s_vol,
        },
    )

    # 5. Retaining Wall
    wl, wt, wh = params["wall"]
    _place_box(
        "IfcWall",
        "RW1",
        "RC Retaining Wall",
        0.0,
        40.0,
        0.0,
        wl,
        wt,
        wh,
        "Qto_WallBaseQuantities",
        {
            "Length": wl * s_len,
            "Width": wt * s_len,
            "Height": wh * s_len,
            "GrossSideArea": (wl * wh) * s_area,
            "NetSideArea": (wl * wh) * s_area,
            "GrossVolume": (wl * wt * wh) * s_vol,
            "NetVolume": (wl * wt * wh) * s_vol,
        },
    )

    f.write(str(out_path))
    return out_path


def _run_pure_ifc_subprocess(
    ifc_path: Path,
    repo_root: Path,
    mode_map: dict[str, str],
    mom_standard: str = "LOCAL_EXACT",
) -> dict[str, Any]:
    """Runs IFCAdapter.inspect() + run_calculation() in an isolated child process with OPENQTO_FORCE_PURE_IFC=1."""
    child_code = """
import json, sys
from pathlib import Path
repo_root = Path(sys.argv[1])
ifc_path = Path(sys.argv[2])
mode_map = json.loads(sys.argv[3])
mom_std = sys.argv[4]
sys.path.insert(0, str(repo_root))
from openqto.adapters.ifc_adapter import IFCAdapter
from openqto.calculator import run_calculation

ad = IFCAdapter([ifc_path])
insp = ad.inspect().to_dict()
disps = {}
for lc in insp["layers_or_classes"]:
    nm = lc["name"]
    matched_mode = None
    for prefix, mode in mode_map.items():
        if nm == prefix or nm.startswith(prefix + "::"):
            matched_mode = mode
            break
    if matched_mode:
        disps[nm] = {"status": "MAPPED", "measurement_mode": matched_mode, "title": nm, "discipline": "Structural"}
    else:
        disps[nm] = {"status": "EXCLUDED"}

mapping = {
    "inspection_id": insp["inspection_id"],
    "source_sha256": insp["source_sha256"],
    "unit_scale_to_m": 1.0,
    "mom_standard": mom_std,
    "coding_system": "NATIVE_DRAWING",
    "approval": {
        "status": "APPROVED",
        "mode": "STRICT_EITL",
        "authorized_by": "Eval Auditor",
        "confirmation_statement": "Confirmed pure IFC parity audit.",
    },
    "dispositions": disps,
}
res = run_calculation([ifc_path], insp, mapping)
out = {
    "converter": insp["conversion_info"]["converter_used"],
    "total_entities": insp["total_entities"],
    "defects": [d["code"] for d in insp["defects"]],
    "groups": {g.layer_or_class: {"net": g.net_total, "gross": g.gross_total, "unit": g.unit, "count": g.item_count} for g in res.groups},
    "quarantined_codes": [q.code for q in res.quarantined_defects],
}
print(json.dumps(out))
"""
    env = dict(os.environ)
    env["OPENQTO_FORCE_PURE_IFC"] = "1"
    proc = subprocess.run(
        [sys.executable, "-c", child_code, str(repo_root), str(ifc_path), json.dumps(mode_map), mom_standard],
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=True,
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _run_s3_seed(seed: int, tmp_root: Path, repo_root: Path, collector: EvalCollector) -> None:
    from openqto.adapters.ifc_adapter import IFCAdapter
    from openqto.calculator import run_calculation

    rng = random.Random(seed + 2000)
    seed_dir = tmp_root / f"s3_seed_{seed}"
    seed_dir.mkdir(parents=True, exist_ok=True)

    fw1 = round(rng.uniform(2.0, 3.2), 2)
    fl1 = round(rng.uniform(1.6, 2.4), 2)
    fd1 = round(rng.uniform(0.50, 0.75), 2)
    fs2 = round(rng.uniform(1.8, 2.6), 2)
    fd2 = round(rng.uniform(0.50, 0.75), 2)
    sw = round(rng.uniform(11.0, 15.0), 2)
    sl = round(rng.uniform(8.0, 11.0), 2)
    st = round(rng.uniform(0.20, 0.30), 2)
    v_sm_w, v_sm_l = 0.50, 0.80  # 0.40 m2 (< POMI 0.50 m2 threshold!)
    v_lg_w = round(rng.uniform(1.8, 2.4), 2)
    v_lg_l = round(rng.uniform(1.6, 2.2), 2)
    cw = round(rng.uniform(0.40, 0.60), 2)
    cd = round(rng.uniform(0.35, 0.55), 2)
    ch = round(rng.uniform(3.2, 4.2), 2)
    cs = round(rng.uniform(0.45, 0.60), 2)
    ch2 = round(rng.uniform(3.2, 4.2), 2)
    bl = round(rng.uniform(5.5, 8.5), 2)
    bw = round(rng.uniform(0.25, 0.40), 2)
    bd = round(rng.uniform(0.50, 0.70), 2)
    wl = round(rng.uniform(10.0, 16.0), 2)
    wt = round(rng.uniform(0.25, 0.40), 2)
    wh = round(rng.uniform(3.0, 4.2), 2)

    params = {
        "foot1": (fw1, fl1, fd1),
        "foot2_sq": (fs2, fd2),
        "slab": (sw, sl, st),
        "void_small": (v_sm_w, v_sm_l),
        "void_large": (v_lg_w, v_lg_l),
        "col1": (cw, cd, ch),
        "col2_sq": (cs, ch2),
        "beam": (bl, bw, bd),
        "wall": (wl, wt, wh),
    }

    gt_foot_vol = fw1 * fl1 * fd1 + fs2 * fs2 * fd2
    gt_slab_net_area_exact = sw * sl - (v_sm_w * v_sm_l + v_lg_w * v_lg_l)
    gt_slab_net_vol_exact = gt_slab_net_area_exact * st
    gt_slab_net_vol_pomi = (sw * sl - v_lg_w * v_lg_l) * st  # 0.40 m2 void < 0.50 m2 POMI threshold
    gt_col_vol = cw * cd * ch + cs * cs * ch2
    gt_col_len = ch + ch2
    gt_beam_vol = bl * bw * bd
    gt_wall_vol = wl * wt * wh
    gt_wall_area = wl * wh

    ifc_qto = _build_ifc4_structural_model(seed_dir / "s3_metric_with_qto.ifc", params, include_qto=True, imperial=False)
    ifc_noqto = _build_ifc4_structural_model(
        seed_dir / "s3_metric_no_qto.ifc", params, include_qto=False, imperial=False
    )
    ifc_imp = _build_ifc4_structural_model(seed_dir / "s3_imperial_with_qto.ifc", params, include_qto=True, imperial=True)

    vol_modes = {
        "IfcFooting": "ifc_net_volume",
        "IfcSlab": "ifc_net_volume",
        "IfcColumn": "ifc_net_volume",
        "IfcBeam": "ifc_net_volume",
        "IfcWall": "ifc_net_volume",
    }

    # S3A & S3B: Native ifcopenshell on BOTH with-Qto and without-Qto models
    for label, p_ifc in [("with_qto", ifc_qto), ("no_qto_brep", ifc_noqto)]:
        ad = IFCAdapter([p_ifc])
        insp = ad.inspect().to_dict()
        disps = {
            "IfcFooting::RC Pad Footing": {"status": "MAPPED", "measurement_mode": "ifc_net_volume", "title": "Footings", "discipline": "Structural"},
            "IfcSlab::RC Suspended Slab": {"status": "MAPPED", "measurement_mode": "ifc_net_volume", "title": "Slab", "discipline": "Structural"},
            "IfcColumn::RC Column": {"status": "MAPPED", "measurement_mode": "ifc_net_volume", "title": "Columns", "discipline": "Structural"},
            "IfcBeam::RC Beam": {"status": "MAPPED", "measurement_mode": "ifc_net_volume", "title": "Beam", "discipline": "Structural"},
            "IfcWall::RC Retaining Wall": {"status": "MAPPED", "measurement_mode": "ifc_net_volume", "title": "Wall", "discipline": "Structural"},
        }
        res_v = run_calculation([p_ifc], insp, _approved_mapping(insp, unit_scale_to_m=1.0, mom_standard="LOCAL_EXACT", dispositions=disps))
        collector.add_numeric(
            check_id=f"S3_{label}_footing_vol",
            suite="S3",
            seed=seed,
            name=f"IFC4 ({label}) IfcFooting net volume m3",
            expected=gt_foot_vol,
            actual=(_group_by_layer(res_v, "IfcFooting::RC Pad Footing") or type("X", (), {"net_total": 0.0})()).net_total,
            rel_tol_pct=0.25,
        )
        collector.add_numeric(
            check_id=f"S3_{label}_slab_vol_exact",
            suite="S3",
            seed=seed,
            name=f"IFC4 ({label}) IfcSlab net volume m3 (with 2 IfcOpeningElement voids)",
            expected=gt_slab_net_vol_exact,
            actual=(_group_by_layer(res_v, "IfcSlab::RC Suspended Slab") or type("X", (), {"net_total": 0.0})()).net_total,
            rel_tol_pct=0.25,
        )
        collector.add_numeric(
            check_id=f"S3_{label}_column_vol",
            suite="S3",
            seed=seed,
            name=f"IFC4 ({label}) IfcColumn net volume m3",
            expected=gt_col_vol,
            actual=(_group_by_layer(res_v, "IfcColumn::RC Column") or type("X", (), {"net_total": 0.0})()).net_total,
            rel_tol_pct=0.25,
        )
        collector.add_numeric(
            check_id=f"S3_{label}_beam_vol",
            suite="S3",
            seed=seed,
            name=f"IFC4 ({label}) IfcBeam net volume m3",
            expected=gt_beam_vol,
            actual=(_group_by_layer(res_v, "IfcBeam::RC Beam") or type("X", (), {"net_total": 0.0})()).net_total,
            rel_tol_pct=0.25,
        )
        collector.add_numeric(
            check_id=f"S3_{label}_wall_vol",
            suite="S3",
            seed=seed,
            name=f"IFC4 ({label}) IfcWall retaining wall net volume m3",
            expected=gt_wall_vol,
            actual=(_group_by_layer(res_v, "IfcWall::RC Retaining Wall") or type("X", (), {"net_total": 0.0})()).net_total,
            rel_tol_pct=0.25,
        )

    # Check IFC semantic traps on native BRep (no_qto):
    # (1) IfcColumn ifc_length (expected height ch+ch2, not cross-section width!)
    # (2) IfcWall ifc_net_area & IfcSlab ifc_net_area
    # (3) IfcSlab MOM POMI (0.50 m2) small void 0.40 m2 should NOT be deducted under POMI
    insp_nq = IFCAdapter([ifc_noqto]).inspect().to_dict()
    res_len_area = run_calculation(
        [ifc_noqto],
        insp_nq,
        _approved_mapping(
            insp_nq,
            unit_scale_to_m=1.0,
            mom_standard="POMI",
            dispositions={
                "IfcColumn::RC Column": {"status": "MAPPED", "measurement_mode": "ifc_length", "title": "Column Length", "discipline": "Structural"},
                "IfcBeam::RC Beam": {"status": "MAPPED", "measurement_mode": "ifc_length", "title": "Beam Length", "discipline": "Structural"},
                "IfcWall::RC Retaining Wall": {"status": "MAPPED", "measurement_mode": "ifc_net_area", "title": "Wall Area", "discipline": "Structural"},
                "IfcSlab::RC Suspended Slab": {"status": "MAPPED", "measurement_mode": "ifc_net_volume", "title": "Slab POMI Vol", "discipline": "Structural"},
            },
        ),
    )
    g_clen = _group_by_layer(res_len_area, "IfcColumn::RC Column")
    g_blen = _group_by_layer(res_len_area, "IfcBeam::RC Beam")
    g_warea = _group_by_layer(res_len_area, "IfcWall::RC Retaining Wall")
    g_spomi = _group_by_layer(res_len_area, "IfcSlab::RC Suspended Slab")
    collector.add_numeric(
        check_id="S3_native_column_ifc_length",
        suite="S3",
        seed=seed,
        name="IFC4 IfcColumn ifc_length equals vertical column height (not cross-section width)",
        expected=gt_col_len,
        actual=g_clen.net_total if g_clen else 0.0,
        rel_tol_pct=1.0,
        detail="ifc_adapter.py:181 assigns 2D XY span_major instead of dz to length_m for IfcColumn.",
    )
    collector.add_numeric(
        check_id="S3_native_beam_ifc_length",
        suite="S3",
        seed=seed,
        name="IFC4 IfcBeam ifc_length exact m",
        expected=bl,
        actual=g_blen.net_total if g_blen else 0.0,
        rel_tol_pct=1.0,
    )
    collector.add_numeric(
        check_id="S3_native_wall_ifc_net_area",
        suite="S3",
        seed=seed,
        name="IFC4 IfcWall ifc_net_area exact m2",
        expected=gt_wall_area,
        actual=g_warea.net_total if g_warea else 0.0,
        rel_tol_pct=1.0,
    )
    collector.add_numeric(
        check_id="S3_native_slab_pomi_small_void_rule",
        suite="S3",
        seed=seed,
        name="IFC4 IfcSlab under POMI (min_slab_void=0.50 m2) does not deduct 0.40 m2 IfcOpeningElement",
        expected=gt_slab_net_vol_pomi,
        actual=g_spomi.net_total if g_spomi else 0.0,
        rel_tol_pct=0.25,
        detail=f"Exact net (both voids deducted)={gt_slab_net_vol_exact:.4f}; POMI expected={gt_slab_net_vol_pomi:.4f}.",
    )

    # Check native ifcopenshell Imperial BRep accuracy AND QTO_GEOMETRY_MISMATCH false positive!
    insp_imp_native = IFCAdapter([ifc_imp]).inspect().to_dict()
    imp_native_defects = {d["code"] for d in insp_imp_native["defects"]}
    res_imp_native = run_calculation(
        [ifc_imp],
        insp_imp_native,
        _approved_mapping(
            insp_imp_native,
            unit_scale_to_m=1.0,
            mom_standard="LOCAL_EXACT",
            dispositions={
                "IfcSlab::RC Suspended Slab": {
                    "status": "MAPPED",
                    "measurement_mode": "ifc_net_volume",
                    "title": "Imperial Slab",
                    "discipline": "Structural",
                },
            },
        ),
    )
    collector.add_numeric(
        check_id="S3_native_imperial_slab_vol",
        suite="S3",
        seed=seed,
        name="IFC4 Imperial (ft/ft3) native BRep computes exact SI slab net volume m3",
        expected=gt_slab_net_vol_exact,
        actual=(_group_by_layer(res_imp_native, "IfcSlab::RC Suspended Slab") or type("X", (), {"net_total": 0.0})()).net_total,
        rel_tol_pct=0.25,
    )
    collector.add_bool(
        check_id="S3_native_imperial_no_false_qto_mismatch",
        suite="S3",
        seed=seed,
        name="IFC4 Imperial (ft/ft3) native inspect converts Qto_NetVolume units cleanly (no false QTO_GEOMETRY_MISMATCH)",
        expected=False,
        actual="QTO_GEOMETRY_MISMATCH" in imp_native_defects,
        passed="QTO_GEOMETRY_MISMATCH" not in imp_native_defects,
        detail="ifc_adapter.py:554 compares raw Qto ft3 against BRep m3 without VOLUMEUNIT conversion.",
    )

    # S3C: Pure-Python STEP Fallback Parity (OPENQTO_FORCE_PURE_IFC=1)
    pure_qto = _run_pure_ifc_subprocess(ifc_qto, repo_root, vol_modes)
    pure_noqto = _run_pure_ifc_subprocess(ifc_noqto, repo_root, vol_modes)
    pure_imp = _run_pure_ifc_subprocess(ifc_imp, repo_root, vol_modes)

    collector.add_numeric(
        check_id="S3_pure_metric_with_qto_slab_vol",
        suite="S3",
        seed=seed,
        name="OPENQTO_FORCE_PURE_IFC=1 parity on metric IFC4 WITH Qto_* (IfcSlab net m3)",
        expected=gt_slab_net_vol_exact,
        actual=float(pure_qto["groups"].get("IfcSlab::RC Suspended Slab", {}).get("net", 0.0)),
        rel_tol_pct=0.25,
    )
    collector.add_numeric(
        check_id="S3_pure_metric_no_qto_slab_vol",
        suite="S3",
        seed=seed,
        name="OPENQTO_FORCE_PURE_IFC=1 parity on metric IFC4 WITHOUT Qto_* (IfcSlab net m3)",
        expected=gt_slab_net_vol_exact,
        actual=float(pure_noqto["groups"].get("IfcSlab::RC Suspended Slab", {}).get("net", 0.0)),
        rel_tol_pct=1.0,
        detail=f"quarantined={pure_noqto['quarantined_codes']}",
    )
    collector.add_numeric(
        check_id="S3_pure_imperial_with_qto_footing_vol",
        suite="S3",
        seed=seed,
        name="OPENQTO_FORCE_PURE_IFC=1 parity on Imperial (ft3) IFC4 WITH Qto_* (IfcFooting net m3)",
        expected=gt_foot_vol,
        actual=float(pure_imp["groups"].get("IfcFooting::RC Pad Footing", {}).get("net", 0.0)),
        rel_tol_pct=1.0,
        detail=f"raw ft3 would be {gt_foot_vol / FT3_TO_M3:.4f}",
    )


# ---------------------------------------------------------------------------
# S4: Real-World Structural Corpus Checks
# ---------------------------------------------------------------------------


def _run_s4_corpus(repo_root: Path, collector: EvalCollector) -> dict[str, Any]:
    from openqto.adapters.dxf_adapter import DXFAdapter
    from openqto.adapters.ifc_adapter import IFCAdapter
    from openqto.calculator import run_calculation

    corpus_env = os.environ.get("OPENQTO_REAL_WORLD_CORPUS_DIR", "").strip()
    corpus_dir = Path(corpus_env) if corpus_env else (repo_root / "benchmarks" / "corpus" / "real_world")
    corpus_summary: dict[str, Any] = {}

    # --- S4A: 02_Parking_Structure_RC_IFC2x3.ifc (Imperial ft/ft3 RC Parking Garage) ---
    p_park = corpus_dir / "02_Parking_Structure_RC_IFC2x3.ifc"
    if p_park.exists():
        ad_park = IFCAdapter([p_park])
        insp_park = ad_park.inspect().to_dict()
        target_beam_key = "IfcBeam::Precast-Rectangular Beam:15 x 28 (33 w/ 5\" Conc Slab)"
        target_hss_key = "IfcBeam::05_HSS-Hollow Structural Section:HSS6x6x5/16"

        res_park_native = run_calculation(
            [p_park],
            insp_park,
            _approved_mapping(
                insp_park,
                unit_scale_to_m=1.0,
                mom_standard="LOCAL_EXACT",
                dispositions={
                    target_beam_key: {"status": "MAPPED", "measurement_mode": "ifc_net_volume", "title": "Precast RC Beams", "discipline": "Structural"},
                    target_hss_key: {"status": "MAPPED", "measurement_mode": "ifc_length", "title": "HSS Steel Beams", "discipline": "Structural"},
                },
            ),
        )
        nat_beam_vol = round(sum(g.net_total for g in res_park_native.groups if g.layer_or_class == target_beam_key), 4)
        nat_hss_len = round(sum(g.net_total for g in res_park_native.groups if g.layer_or_class == target_hss_key), 4)

        pure_park = _run_pure_ifc_subprocess(
            p_park,
            repo_root,
            {target_beam_key: "ifc_net_volume", target_hss_key: "ifc_length"},
        )
        pure_park_totals = _probe_pure_ifc_class_totals(p_park, repo_root, [target_beam_key, target_hss_key])
        pure_beam_vol = float(pure_park_totals["classes"].get(target_beam_key, {}).get("vol", 0.0))
        pure_hss_len = float(pure_park_totals["classes"].get(target_hss_key, {}).get("len", 0.0))

        collector.add_bool(
            check_id="S4A_parking_native_extracted",
            suite="S4",
            seed=None,
            name="Real-world 02_Parking_Structure_RC_IFC2x3.ifc native inspect & calc (1271 elements)",
            expected=1271,
            actual=insp_park["total_entities"],
            passed=insp_park["total_entities"] == 1271 and nat_beam_vol > 200.0,
            detail=f"precast_beam_vol_m3={nat_beam_vol}, hss_len_m={nat_hss_len}, storeys={len(insp_park['views'])}",
        )
        collector.add_numeric(
            check_id="S4A_parking_pure_fallback_beam_vol_parity",
            suite="S4",
            seed=None,
            name="Real-world 02_Parking_Structure pure-Python IFC fallback volume parity vs native (Imperial ft3->m3)",
            expected=nat_beam_vol,
            actual=pure_beam_vol,
            rel_tol_pct=2.0,
            detail=f"ratio={pure_beam_vol / max(nat_beam_vol, 1e-6):.4f}x (35.3147x = raw cubic feet reported as m3)",
        )
        collector.add_numeric(
            check_id="S4A_parking_pure_fallback_hss_len_parity",
            suite="S4",
            seed=None,
            name="Real-world 02_Parking_Structure pure-Python IFC fallback length parity vs native (Imperial ft->m)",
            expected=nat_hss_len,
            actual=pure_hss_len,
            rel_tol_pct=2.0,
            detail=f"ratio={pure_hss_len / max(nat_hss_len, 1e-6):.4f}x (3.2808x = raw feet reported as m)",
        )
        corpus_summary["02_Parking_Structure_RC_IFC2x3.ifc"] = {
            "total_entities": insp_park["total_entities"],
            "native_precast_beam_vol_m3": nat_beam_vol,
            "pure_precast_beam_vol_reported": pure_beam_vol,
            "native_hss_len_m": nat_hss_len,
            "pure_hss_len_reported": pure_hss_len,
            "pure_groups_sample": pure_park["groups"],
        }

    # --- S4B: 08_bSMART_Fed_Building_Str_IFC4.ifc ---
    p_fed = corpus_dir / "08_bSMART_Fed_Building_Str_IFC4.ifc"
    if p_fed.exists():
        ad_fed = IFCAdapter([p_fed])
        insp_fed = ad_fed.inspect().to_dict()
        fed_disps = {
            "IfcFooting::house - foundation": {"status": "MAPPED", "measurement_mode": "ifc_net_volume", "title": "Foundation", "discipline": "Structural"},
            "IfcBeam::house - girder": {"status": "MAPPED", "measurement_mode": "ifc_net_volume", "title": "Girders", "discipline": "Structural"},
            "IfcWall::house - inner wall": {"status": "MAPPED", "measurement_mode": "ifc_net_volume", "title": "Inner Wall", "discipline": "Structural"},
            "IfcWall::house - outer wall - house back": {"status": "MAPPED", "measurement_mode": "ifc_net_volume", "title": "Outer Wall Back", "discipline": "Structural"},
            "IfcWall::house - outer wall - house front": {"status": "MAPPED", "measurement_mode": "ifc_net_volume", "title": "Outer Wall Front", "discipline": "Structural"},
        }
        res_fed = run_calculation([p_fed], insp_fed, _approved_mapping(insp_fed, unit_scale_to_m=1.0, mom_standard="LOCAL_EXACT", dispositions=fed_disps))
        nat_foot_08 = (_group_by_layer(res_fed, "IfcFooting::house - foundation") or type("X", (), {"net_total": 0.0})()).net_total
        nat_beam_08 = (_group_by_layer(res_fed, "IfcBeam::house - girder") or type("X", (), {"net_total": 0.0})()).net_total

        collector.add_numeric(
            check_id="S4B_fed_str_native_beam_vol",
            suite="S4",
            seed=None,
            name="Real-world 08_bSMART_Fed_Building_Str_IFC4.ifc native IfcBeam volume vs Qto ground truth",
            expected=0.494,
            actual=nat_beam_08,
            rel_tol_pct=0.5,
        )
        pure_fed_totals = _probe_pure_ifc_class_totals(
            p_fed,
            repo_root,
            ["IfcFooting::house - foundation", "IfcBeam::house - girder"],
        )
        pure_foot_08 = float(pure_fed_totals["classes"].get("IfcFooting::house - foundation", {}).get("vol", 0.0))
        pure_ent_08 = int(pure_fed_totals["total_entities"])
        collector.add_bool(
            check_id="S4B_fed_str_pure_entity_count_parity",
            suite="S4",
            seed=None,
            name="Real-world 08_bSMART_Fed_Building_Str_IFC4.ifc pure-Python entity count parity vs native",
            expected=insp_fed["total_entities"],
            actual=pure_ent_08,
            passed=pure_ent_08 == insp_fed["total_entities"],
            detail="IfcDiscreteAccessory missing from _IFC_ELEMENT_CLASSES in _ifc_step_fallback.py.",
        )
        collector.add_numeric(
            check_id="S4B_fed_str_pure_footing_vol_parity",
            suite="S4",
            seed=None,
            name="Real-world 08_bSMART_Fed_Building_Str_IFC4.ifc pure-Python IfcFooting volume parity vs native",
            expected=nat_foot_08,
            actual=pure_foot_08,
            rel_tol_pct=2.0,
            detail="IfcFooting lacks Qto_*; pure fallback does not compute BRep/extrusion volume.",
        )
        corpus_summary["08_bSMART_Fed_Building_Str_IFC4.ifc"] = {
            "native_entities": insp_fed["total_entities"],
            "pure_entities": pure_ent_08,
            "native_footing_vol_m3": nat_foot_08,
            "pure_footing_vol_m3": pure_foot_08,
            "native_beam_vol_m3": nat_beam_08,
        }

    # --- S4C: 16_Lab01_Structural_Foundation_Footings.dwg (DWG conversion + viewport + area/length) ---
    p_dwg = corpus_dir / "16_Lab01_Structural_Foundation_Footings.dwg"
    if p_dwg.exists():
        ad_dwg = DXFAdapter(p_dwg)
        insp_dwg = ad_dwg.inspect().to_dict()
        conv = insp_dwg["conversion_info"]
        dropped_cnt = sum((conv.get("dropped_entity_types") or {}).values())
        collector.add_bool(
            check_id="S4C_dwg_conversion_zero_loss",
            suite="S4",
            seed=None,
            name="Real-world 16_Lab01_Structural_Foundation_Footings.dwg converts with 0 dropped entities",
            expected=0,
            actual=dropped_cnt,
            passed=dropped_cnt == 0 and conv.get("post_conversion_entities", 0) > 0,
            detail=f"converter={conv.get('converter_used')}, entities={conv.get('post_conversion_entities')}",
        )

        bboxes = [tuple(v["bbox"]) for v in insp_dwg["views"]]
        has_dup_viewports = len(bboxes) > len(set(bboxes))
        collector.add_bool(
            check_id="S4C_dwg_no_duplicate_identical_viewports",
            suite="S4",
            seed=None,
            name="Real-world 16_Lab01 DWG deduplicates identical Paper Space viewports across Layout1/Layout2",
            expected=False,
            actual=has_dup_viewports,
            passed=not has_dup_viewports,
            detail=f"views={[(v['view_id'], v['bbox']) for v in insp_dwg['views']]}",
        )

        items_dwg, _, _ = ad_dwg.extract_entities()
        exact_hatch_m2 = sum(it.raw_area * (0.0254**2) for it in items_dwg if it.layer == "0" and it.geom_kind == "hatch")
        map_dwg = _approved_mapping(
            insp_dwg,
            unit_scale_to_m=0.0254,
            mom_standard="LOCAL_EXACT",
            dispositions={
                "0": {
                    "status": "MAPPED",
                    "measurement_mode": "hatch_area",
                    "title": "Foundation Hatched Areas",
                    "discipline": "Structural",
                    "code": "STR-F-H",
                }
            },
            extra={"active_view_ids": [insp_dwg["views"][0]["view_id"]]},
        )
        res_dwg = run_calculation([p_dwg], insp_dwg, map_dwg)
        g_dwg = _group_by_layer(res_dwg, "0")
        collector.add_numeric(
            check_id="S4C_dwg_hatch_area_inches_to_m2",
            suite="S4",
            seed=None,
            name="Real-world 16_Lab01 DWG hatch_area exact conversion (Inches -> m2)",
            expected=exact_hatch_m2,
            actual=g_dwg.net_total if g_dwg else 0.0,
            rel_tol_pct=0.25,
        )
        corpus_summary["16_Lab01_Structural_Foundation_Footings.dwg"] = {
            "converter_used": conv.get("converter_used"),
            "post_conversion_entities": conv.get("post_conversion_entities"),
            "dropped_entities": conv.get("dropped_entity_types"),
            "views_count": len(insp_dwg["views"]),
            "duplicate_identical_viewports": has_dup_viewports,
            "hatch_area_m2": g_dwg.net_total if g_dwg else 0.0,
        }
    return corpus_summary


def _probe_pure_ifc_class_totals(ifc_path: Path, repo_root: Path, target_keys: list[str]) -> dict[str, Any]:
    """Queries pure-Python STEP fallback inspect totals per class_type_key in a child process."""
    code = """
import json, sys
from pathlib import Path
repo_root = Path(sys.argv[1])
ifc_path = Path(sys.argv[2])
targets = set(json.loads(sys.argv[3]))
sys.path.insert(0, str(repo_root))
from openqto.adapters.ifc_adapter import IFCAdapter
insp = IFCAdapter([ifc_path]).inspect().to_dict()
out = {"total_entities": insp["total_entities"], "classes": {}}
for lc in insp["layers_or_classes"]:
    if lc["name"] in targets:
        out["classes"][lc["name"]] = {
            "count": lc["entity_count"],
            "vol": lc.get("area_stats_raw", {}).get("net_volume_sum_m3", 0.0),
            "area": lc.get("area_stats_raw", {}).get("net_area_sum_m2", 0.0),
            "len": lc.get("length_stats_raw", {}).get("sum_m", 0.0),
        }
print(json.dumps(out))
"""
    env = dict(os.environ)
    env["OPENQTO_FORCE_PURE_IFC"] = "1"
    proc = subprocess.run(
        [sys.executable, "-c", code, str(repo_root), str(ifc_path), json.dumps(target_keys)],
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=True,
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ---------------------------------------------------------------------------
# Main CLI Entrypoint
# ---------------------------------------------------------------------------


def run_benchmark(seeds: int, repo_dir: Path | None, keep_tmp: bool = False) -> dict[str, Any]:
    t_start = time.perf_counter()
    repo_root = _ensure_openqto_importable(repo_dir)
    import openqto

    collector = EvalCollector()
    seed_list = [101 + i * 101 for i in range(max(1, seeds))]

    tmp_ctx = tempfile.TemporaryDirectory(prefix="eval_civil_struct_")
    tmp_root = Path(tmp_ctx.name)
    try:
        t0 = time.perf_counter()
        for s in seed_list:
            _run_s1_seed(s, tmp_root, collector)
        collector.suite_timings_sec["S1"] = round(time.perf_counter() - t0, 4)

        t0 = time.perf_counter()
        for s in seed_list:
            _run_s2_seed(s, tmp_root, collector)
        collector.suite_timings_sec["S2"] = round(time.perf_counter() - t0, 4)

        t0 = time.perf_counter()
        for s in seed_list:
            _run_s3_seed(s, tmp_root, repo_root, collector)
        collector.suite_timings_sec["S3"] = round(time.perf_counter() - t0, 4)

        t0 = time.perf_counter()
        corpus_summary = _run_s4_corpus(repo_root, collector)
        collector.suite_timings_sec["S4"] = round(time.perf_counter() - t0, 4)
    finally:
        if not keep_tmp:
            tmp_ctx.cleanup()

    total_elapsed = round(time.perf_counter() - t_start, 4)
    peak_rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)

    by_suite: dict[str, dict[str, int]] = {}
    for chk in collector.checks:
        st = by_suite.setdefault(chk.suite, {"total": 0, "passed": 0, "failed": 0})
        st["total"] += 1
        if chk.passed:
            st["passed"] += 1
        else:
            st["failed"] += 1

    total_checks = len(collector.checks)
    passed_checks = sum(1 for c in collector.checks if c.passed)
    failed_checks = total_checks - passed_checks

    # Aggregate unique failing check IDs across seeds for concise bug triage
    failing_by_id: dict[str, list[dict[str, Any]]] = {}
    for chk in collector.checks:
        if not chk.passed:
            failing_by_id.setdefault(chk.check_id, []).append(chk.to_dict())

    return {
        "benchmark": "discipline_1_civil_structural",
        "engine_version": getattr(openqto, "__version__", "unknown"),
        "seeds": seed_list,
        "summary": {
            "total_checks": total_checks,
            "passed": passed_checks,
            "failed": failed_checks,
            "pass_rate_pct": round((passed_checks / max(1, total_checks)) * 100.0, 2),
            "by_suite": by_suite,
            "unique_failing_check_ids": sorted(failing_by_id.keys()),
            "unique_failing_count": len(failing_by_id),
        },
        "performance": {
            "total_latency_sec": total_elapsed,
            "suite_latency_sec": collector.suite_timings_sec,
            "peak_rss_mb": peak_rss_mb,
        },
        "corpus_summary": corpus_summary,
        "checks": [c.to_dict() for c in collector.checks],
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Reproducible Civil & Structural randomized eval and benchmark for OpenQTO."
    )
    parser.add_argument("--seeds", type=int, default=3, help="Number of randomized seeds (default: 3).")
    parser.add_argument("--out", type=Path, default=None, help="Optional JSON output path.")
    parser.add_argument("--repo-dir", type=Path, default=None, help="Optional path to OpenQTO repo root.")
    parser.add_argument("--keep-tmp", action="store_true", help="Preserve temporary generated fixtures.")
    args = parser.parse_args()

    payload = run_benchmark(seeds=args.seeds, repo_dir=args.repo_dir, keep_tmp=args.keep_tmp)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(serialized + "\n", encoding="utf-8")
    else:
        print(serialized)

    summ = payload["summary"]
    perf = payload["performance"]
    print(
        f"[Civil & Structural Eval] OpenQTO v{payload['engine_version']} | "
        f"Passed: {summ['passed']}/{summ['total_checks']} ({summ['pass_rate_pct']}%) | "
        f"Failed: {summ['failed']} ({summ['unique_failing_count']} unique defect patterns) | "
        f"Latency: {perf['total_latency_sec']}s | Peak RSS: {perf['peak_rss_mb']} MB",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
