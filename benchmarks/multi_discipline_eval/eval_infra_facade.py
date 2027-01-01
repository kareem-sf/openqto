"""Reproducible Randomized Eval & Benchmark Module - Discipline 6: Infrastructure, Site Works, Landscape & Facade.

Evaluates unmodified OpenQTO v0.0.10 against exact analytical ground truth across four suites:
  - I1: Randomized roadways, kerbstones (LWPOLYLINE bulges, ARC, ELLIPSE, SPLINE), asphalt polygons
        with interior roundabout/median islands (DXF & PDF), UTM geodetic coordinates, pure-Python
        geometry fallback precision, and visual proof rendering (UTM + 1500m corridor + interior holes).
  - I2: Stormwater manholes with ATTRIB metadata, branching/overlapping pipe trenches (local & UTM),
        perimeter fencing with gate openings, and landscape layer role classification.
  - I3: Facade / curtain-wall elevations (DXF, PDF, and IFC4 with native vs pure-STEP parity) plus
        IFC4.3 infrastructure classes (IfcPavement, IfcCourse, IfcKerb, large mm-unit highway deck).
  - I4: Real-world corpus verification on 05_bSMART_Infra_Bridge_IFC43.ifc and
        13_Commercial_Front_Elevation.dwg.

Usage:
  python eval_infra_facade.py --seeds 3 --out results_infra_facade.json
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import ezdxf
import ifcopenshell
import ifcopenshell.api
import numpy as np
from PIL import Image
from reportlab.lib.pagesizes import A3, landscape
from reportlab.pdfgen import canvas as rl_canvas

ENGINE_ROOT = Path(__file__).resolve().parents[2]
if not sys.path or sys.path[0] != str(ENGINE_ROOT):
    sys.path.insert(0, str(ENGINE_ROOT))

import openqto
from openqto.adapters.dxf_adapter import DXFAdapter, classify_layer_role_hint
from openqto.adapters.ifc_adapter import IFCAdapter
from openqto.adapters.pdf_adapter import PDFAdapter
from openqto.calculator import run_calculation, validate_mapping_contract
from openqto.geometry_ops import analyze_and_deduplicate_lines, compute_paired_wall_centerlines
from openqto.models import EITLGateError

PT_PER_MM = 72.0 / 25.4
UTM_BASE_X = 315000.0
UTM_BASE_Y = 3320000.0
_GL32_NODES, _GL32_WEIGHTS = np.polynomial.legendre.leggauss(32)


def _gauss_legendre_quad(fn: Any, a: float, b: float, panels: int = 4) -> float:
    """Composite 32-point Gauss-Legendre quadrature using NumPy."""
    total = 0.0
    step = (b - a) / panels
    for idx in range(panels):
        lo = a + idx * step
        hi = lo + step
        half = 0.5 * (hi - lo)
        mid = 0.5 * (lo + hi)
        total += half * sum(
            float(w) * float(fn(mid + half * float(x))) for x, w in zip(_GL32_NODES, _GL32_WEIGHTS, strict=True)
        )
    return float(total)


@dataclass
class CheckResult:
    check_id: str
    suite: str
    seed: int | None
    metric: str
    expected: float | int | str | bool
    actual: float | int | str | bool
    abs_err: float | None
    rel_err_pct: float | None
    tolerance_pct: float | None
    passed: bool
    severity_if_fail: str = "HIGH"
    details: dict[str, Any] = field(default_factory=dict)


def _num_check(
    *,
    check_id: str,
    suite: str,
    seed: int | None,
    metric: str,
    expected: float,
    actual: float,
    tolerance_pct: float = 0.5,
    abs_tol: float = 1e-4,
    severity_if_fail: str = "HIGH",
    details: dict[str, Any] | None = None,
) -> CheckResult:
    abs_err = round(actual - expected, 6)
    rel_err_pct = (
        round((abs_err / expected) * 100.0, 4) if abs(expected) > 1e-12 else (0.0 if abs(actual) <= abs_tol else 100.0)
    )
    passed = abs(abs_err) <= abs_tol or abs(rel_err_pct) <= tolerance_pct
    return CheckResult(
        check_id=check_id,
        suite=suite,
        seed=seed,
        metric=metric,
        expected=round(expected, 6),
        actual=round(actual, 6),
        abs_err=abs_err,
        rel_err_pct=rel_err_pct,
        tolerance_pct=tolerance_pct,
        passed=passed,
        severity_if_fail=severity_if_fail,
        details=details or {},
    )


def _bool_check(
    *,
    check_id: str,
    suite: str,
    seed: int | None,
    metric: str,
    expected: bool | int | str,
    actual: bool | int | str,
    passed: bool,
    severity_if_fail: str = "HIGH",
    details: dict[str, Any] | None = None,
) -> CheckResult:
    return CheckResult(
        check_id=check_id,
        suite=suite,
        seed=seed,
        metric=metric,
        expected=expected,
        actual=actual,
        abs_err=None,
        rel_err_pct=None,
        tolerance_pct=None,
        passed=passed,
        severity_if_fail=severity_if_fail,
        details=details or {},
    )


def _base_mapping(
    insp_dict: dict[str, Any],
    *,
    unit_scale_to_m: float,
    mom_standard: str,
    dispositions: dict[str, dict[str, Any]],
    approval_mode: str = "STRICT_EITL",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    all_layers = {str(lp["name"]) for lp in insp_dict.get("layers_or_classes", [])}
    full_disps: dict[str, dict[str, Any]] = {
        lname: {"status": "EXCLUDED"} for lname in sorted(all_layers) if lname not in dispositions
    }
    full_disps.update(dispositions)
    payload: dict[str, Any] = {
        "inspection_id": insp_dict["inspection_id"],
        "source_sha256": insp_dict["source_sha256"],
        "unit_scale_to_m": unit_scale_to_m,
        "mom_standard": mom_standard,
        "approval": {
            "status": "APPROVED",
            "mode": approval_mode,
            "authorized_by": "Benchmark QA Engineer",
            "confirmation_statement": "Confirmed deterministic benchmark ground truth mapping.",
        },
        "dispositions": full_disps,
    }
    if extra:
        payload.update(extra)
    return payload


def _group_net_by_layer(res: Any) -> dict[str, float]:
    out: dict[str, float] = {}
    for g in res.groups:
        out[g.layer_or_class] = round(out.get(g.layer_or_class, 0.0) + float(g.net_total), 6)
    return out


def _cubic_bezier_length(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
) -> float:
    def _speed(t: float) -> float:
        dx = (
            3.0 * (1.0 - t) ** 2 * (p1[0] - p0[0])
            + 6.0 * (1.0 - t) * t * (p2[0] - p1[0])
            + 3.0 * t**2 * (p3[0] - p2[0])
        )
        dy = (
            3.0 * (1.0 - t) ** 2 * (p1[1] - p0[1])
            + 6.0 * (1.0 - t) * t * (p2[1] - p1[1])
            + 3.0 * t**2 * (p3[1] - p2[1])
        )
        return math.hypot(dx, dy)

    return _gauss_legendre_quad(_speed, 0.0, 1.0)


def _ellipse_arc_length(a: float, b: float, t0: float, t1: float) -> float:
    return _gauss_legendre_quad(lambda t: math.hypot(-a * math.sin(t), b * math.cos(t)), t0, t1)


def _regular_ngon_pts(cx: float, cy: float, radius: float, sides: int = 36) -> list[tuple[float, float]]:
    return [
        (cx + radius * math.cos(2.0 * math.pi * k / sides), cy + radius * math.sin(2.0 * math.pi * k / sides))
        for k in range(sides)
    ]


def _regular_ngon_area(radius: float, sides: int = 36) -> float:
    return 0.5 * sides * radius * radius * math.sin(2.0 * math.pi / sides)


def _run_pure_python_geom_utm_probe(x0: float, y0: float, radii: list[float]) -> list[dict[str, Any]]:
    code = (
        "import json, math, os\n"
        "os.environ['OPENQTO_FORCE_PURE_GEOM'] = '1'\n"
        "from openqto._geom_compat import HAS_SHAPELY, Polygon\n"
        f"x0, y0 = {x0!r}, {y0!r}\n"
        f"radii = {radii!r}\n"
        "out = []\n"
        "for r in radii:\n"
        "    pts = [\n"
        "        (x0 + r * math.cos(2 * math.pi * k / 32), y0 + r * math.sin(2 * math.pi * k / 32))\n"
        "        for k in range(32)\n"
        "    ]\n"
        "    p = Polygon(pts)\n"
        "    exact_a = 0.5 * 32 * r * r * math.sin(2 * math.pi / 32)\n"
        "    c = p.centroid\n"
        "    err_c = math.hypot(c.x - x0, c.y - y0)\n"
        "    out.append({'radius_m': r, 'has_shapely': HAS_SHAPELY, 'exact_area': exact_a, 'actual_area': p.area, "
        "'centroid_err_m': err_c, 'contains_centroid': bool(p.contains(c))})\n"
        "print(json.dumps(out))\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ENGINE_ROOT)
    raw = subprocess.check_output([sys.executable, "-c", code], cwd=tempfile.gettempdir(), env=env, text=True)
    return list(json.loads(raw))


def _run_pure_step_ifc_probe(ifc_path: Path) -> dict[str, Any]:
    code = (
        "import json, os\n"
        "os.environ['OPENQTO_FORCE_PURE_IFC'] = '1'\n"
        "from pathlib import Path\n"
        "from openqto.adapters.ifc_adapter import HAS_IFCOPENSHELL, IFCAdapter\n"
        f"ad = IFCAdapter([Path({str(ifc_path)!r})])\n"
        "insp = ad.inspect()\n"
        "els = ad.extract_elements()\n"
        "payload = {\n"
        "    'has_ifcopenshell': HAS_IFCOPENSHELL,\n"
        "    'total_entities': insp.total_entities,\n"
        "    'views': [(v.view_id, v.title, v.entity_count) for v in insp.views],\n"
        "    'elements': [\n"
        "        {\n"
        "            'global_id': e.global_id,\n"
        "            'ifc_class': e.ifc_class,\n"
        "            'name': e.name,\n"
        "            'storey': e.storey,\n"
        "            'net_area_m2': e.net_area_m2,\n"
        "            'net_volume_m3': e.net_volume_m3,\n"
        "            'length_m': e.length_m,\n"
        "            'width_or_thk_m': e.width_or_thk_m,\n"
        "            'has_geometry': e.has_geometry,\n"
        "        }\n"
        "        for e in els\n"
        "    ],\n"
        "}\n"
        "print(json.dumps(payload))\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ENGINE_ROOT)
    raw = subprocess.check_output([sys.executable, "-c", code], cwd=tempfile.gettempdir(), env=env, text=True)
    return dict(json.loads(raw))


def run_suite_i1(seed: int, tmp_dir: Path) -> list[CheckResult]:
    """Suite I1: Roadways with interior islands, curved kerbstones, UTM precision, and visual proofs."""
    rng = random.Random(seed)
    checks: list[CheckResult] = []

    # --- I1.1: Roadway Asphalt Polygons with 1-3 Randomized Interior Islands (Local & UTM) ---
    road_len = round(rng.uniform(90.0, 150.0), 2)
    road_w = round(rng.uniform(16.0, 22.0), 2)
    n_islands = rng.choice([2, 3])
    dx_utm = round(rng.uniform(100.0, 900.0), 2)
    dy_utm = round(rng.uniform(100.0, 900.0), 2)

    local_outer = [(0.0, 0.0), (road_len, 0.0), (road_len, road_w), (0.0, road_w)]
    gross_road_area = road_len * road_w

    island_rings_local: list[list[tuple[float, float]]] = []
    island_areas: list[float] = []
    slot_w = road_len / n_islands
    for idx in range(n_islands):
        cx = (idx + 0.5) * slot_w
        cy = road_w * 0.5
        if idx == 0:
            # Circular roundabout island (36-gon polygon so exact area is closed-form)
            rad = round(rng.uniform(2.5, min(4.5, road_w * 0.30)), 2)
            ring = _regular_ngon_pts(cx, cy, rad, sides=36)
            island_rings_local.append(ring)
            island_areas.append(_regular_ngon_area(rad, sides=36))
        else:
            iw = round(rng.uniform(8.0, min(16.0, slot_w * 0.45)), 2)
            ih = round(rng.uniform(2.5, min(5.0, road_w * 0.35)), 2)
            ring = [
                (cx - iw * 0.5, cy - ih * 0.5),
                (cx + iw * 0.5, cy - ih * 0.5),
                (cx + iw * 0.5, cy + ih * 0.5),
                (cx - iw * 0.5, cy + ih * 0.5),
            ]
            island_rings_local.append(ring)
            island_areas.append(iw * ih)

    true_net_asphalt = gross_road_area - sum(island_areas)

    for coord_tag, ox, oy in (("LOCAL", 0.0, 0.0), ("UTM", UTM_BASE_X + dx_utm, UTM_BASE_Y + dy_utm)):
        dxf_path = tmp_dir / f"i1_road_{coord_tag.lower()}_s{seed}.dxf"
        doc = ezdxf.new("R2010")
        doc.header["$INSUNITS"] = 6
        msp = doc.modelspace()

        outer_pts = [(ox + x, oy + y) for x, y in local_outer]
        islands_pts = [[(ox + x, oy + y) for x, y in ring] for ring in island_rings_local]

        # Layer A: HATCH with outer boundary + interior islands
        h_ent = msp.add_hatch(dxfattribs={"layer": "C-ROAD-ASPH-HATCH"})
        h_ent.paths.add_polyline_path(outer_pts, is_closed=True)
        for isl in islands_pts:
            h_ent.paths.add_polyline_path(isl, is_closed=True)

        # Layer B: Closed polylines (outer + interior islands on same layer)
        msp.add_lwpolyline(outer_pts, close=True, dxfattribs={"layer": "C-ROAD-ASPH-POLY"})
        for isl in islands_pts:
            msp.add_lwpolyline(isl, close=True, dxfattribs={"layer": "C-ROAD-ASPH-POLY"})

        doc.saveas(dxf_path)
        insp_d = DXFAdapter(dxf_path).inspect().to_dict()
        mapping = _base_mapping(
            insp_d,
            unit_scale_to_m=1.0,
            mom_standard="CESMM4",
            dispositions={
                "C-ROAD-ASPH-HATCH": {
                    "status": "MAPPED",
                    "measurement_mode": "hatch_area",
                    "title": f"Asphalt Hatch ({coord_tag})",
                    "discipline": "Infrastructure",
                },
                "C-ROAD-ASPH-POLY": {
                    "status": "MAPPED",
                    "measurement_mode": "closed_polygon_area",
                    "title": f"Asphalt Polygons ({coord_tag})",
                    "discipline": "Infrastructure",
                },
            },
        )
        res = run_calculation([dxf_path], insp_d, mapping)
        nets = _group_net_by_layer(res)

        checks.append(
            _num_check(
                check_id=f"I1.1_{coord_tag}_HATCH_HOLES",
                suite="I1",
                seed=seed,
                metric="net_asphalt_area_m2",
                expected=true_net_asphalt,
                actual=nets.get("C-ROAD-ASPH-HATCH", 0.0),
                tolerance_pct=0.25,
                severity_if_fail="BLOCKER",
                details={
                    "gross_area_m2": round(gross_road_area, 3),
                    "island_area_m2": round(sum(island_areas), 3),
                    "n_islands": n_islands,
                },
            )
        )
        checks.append(
            _num_check(
                check_id=f"I1.1_{coord_tag}_CLOSED_POLY_HOLES",
                suite="I1",
                seed=seed,
                metric="net_asphalt_area_m2",
                expected=true_net_asphalt,
                actual=nets.get("C-ROAD-ASPH-POLY", 0.0),
                tolerance_pct=0.25,
                severity_if_fail="BLOCKER",
                details={
                    "gross_area_m2": round(gross_road_area, 3),
                    "island_area_m2": round(sum(island_areas), 3),
                    "n_islands": n_islands,
                    "note": (
                        "Tests whether closed_polygon_area subtracts interior islands "
                        "vs returning Area(Union)=gross_area."
                    ),
                },
            )
        )

    # --- I1.1b: Parking Lot HATCH with > 25 Interior Tree-Pit Cutouts ---
    n_pits = rng.randint(28, 34)
    dxf_pits = tmp_dir / f"i1_hatch_many_holes_s{seed}.dxf"
    doc_p = ezdxf.new("R2010")
    doc_p.header["$INSUNITS"] = 6
    msp_p = doc_p.modelspace()
    hp = msp_p.add_hatch(dxfattribs={"layer": "C-PARK-ASPH"})
    hp.paths.add_polyline_path([(0, 0), (120, 0), (120, 120), (0, 120)], is_closed=True)
    pit_w = 2.0
    for k in range(n_pits):
        row, col = divmod(k, 7)
        px0, py0 = 6.0 + col * 16.0, 6.0 + row * 20.0
        hp.paths.add_polyline_path(
            [(px0, py0), (px0 + pit_w, py0), (px0 + pit_w, py0 + pit_w), (px0, py0 + pit_w)], is_closed=True
        )
    doc_p.saveas(dxf_pits)
    insp_p = DXFAdapter(dxf_pits).inspect().to_dict()
    res_p = run_calculation(
        [dxf_pits],
        insp_p,
        _base_mapping(
            insp_p,
            unit_scale_to_m=1.0,
            mom_standard="CESMM4",
            dispositions={
                "C-PARK-ASPH": {"status": "MAPPED", "measurement_mode": "hatch_area", "title": "Parking Asphalt"}
            },
        ),
    )
    true_park_area = 120.0 * 120.0 - n_pits * (pit_w * pit_w)
    checks.append(
        _num_check(
            check_id="I1.1_HATCH_GT25_ISLANDS",
            suite="I1",
            seed=seed,
            metric="net_parking_area_m2",
            expected=true_park_area,
            actual=_group_net_by_layer(res_p).get("C-PARK-ASPH", 0.0),
            tolerance_pct=0.05,
            severity_if_fail="HIGH",
            details={"n_tree_pits": n_pits, "dropped_pits_expected_if_capped_at_24": max(0, n_pits - 24)},
        )
    )

    # --- I1.2: PDF Roadway Asphalt with Interior Islands (Compound Fill f* vs Stroked Polygons) ---
    pdf_road = tmp_dir / f"i1_road_islands_s{seed}.pdf"
    scale_den = 200.0
    scale_to_m = scale_den / 1000.0  # 0.2 m/mm
    pdf_rw_m = round(rng.uniform(52.0, 64.0), 1)
    pdf_rh_m = round(rng.uniform(14.0, 18.0), 1)
    isl1_w, isl1_h = round(rng.uniform(10.0, 14.0), 1), round(rng.uniform(3.5, 5.0), 1)
    isl2_w, isl2_h = round(rng.uniform(8.0, 12.0), 1), round(rng.uniform(3.5, 5.0), 1)
    true_pdf_asphalt = pdf_rw_m * pdf_rh_m - (isl1_w * isl1_h + isl2_w * isl2_h)

    c = rl_canvas.Canvas(str(pdf_road), pagesize=landscape(A3))
    c.setFont("Helvetica-Bold", 14)
    c.drawString(20 * PT_PER_MM, 275 * PT_PER_MM, "SITE ROADWAY PLAN - ASPHALT PAVING")
    c.setFont("Helvetica", 10)
    c.drawString(20 * PT_PER_MM, 265 * PT_PER_MM, "SCALE 1:200")

    rw_mm, rh_mm = pdf_rw_m / scale_to_m, pdf_rh_m / scale_to_m
    i1w_mm, i1h_mm = isl1_w / scale_to_m, isl1_h / scale_to_m
    i2w_mm, i2h_mm = isl2_w / scale_to_m, isl2_h / scale_to_m
    x_org, y_org = 40.0, 100.0

    path = c.beginPath()
    path.rect(x_org * PT_PER_MM, y_org * PT_PER_MM, rw_mm * PT_PER_MM, rh_mm * PT_PER_MM)
    path.rect(
        (x_org + rw_mm * 0.22) * PT_PER_MM,
        (y_org + (rh_mm - i1h_mm) * 0.5) * PT_PER_MM,
        i1w_mm * PT_PER_MM,
        i1h_mm * PT_PER_MM,
    )
    path.rect(
        (x_org + rw_mm * 0.62) * PT_PER_MM,
        (y_org + (rh_mm - i2h_mm) * 0.5) * PT_PER_MM,
        i2w_mm * PT_PER_MM,
        i2h_mm * PT_PER_MM,
    )
    c.setFillColorRGB(0.25, 0.25, 0.30)
    c.drawPath(path, stroke=0, fill=1, fillMode=0)

    c.setStrokeColorRGB(0.0, 0.2, 0.8)
    c.setLineWidth(1.5)
    c.rect(x_org * PT_PER_MM, y_org * PT_PER_MM, rw_mm * PT_PER_MM, rh_mm * PT_PER_MM, stroke=1, fill=0)
    c.rect(
        (x_org + rw_mm * 0.22) * PT_PER_MM,
        (y_org + (rh_mm - i1h_mm) * 0.5) * PT_PER_MM,
        i1w_mm * PT_PER_MM,
        i1h_mm * PT_PER_MM,
        stroke=1,
        fill=0,
    )
    c.rect(
        (x_org + rw_mm * 0.62) * PT_PER_MM,
        (y_org + (rh_mm - i2h_mm) * 0.5) * PT_PER_MM,
        i2w_mm * PT_PER_MM,
        i2h_mm * PT_PER_MM,
        stroke=1,
        fill=0,
    )

    c.setStrokeColorRGB(0.0, 0.0, 0.0)
    c.setLineWidth(0.5)
    c.line(x_org * PT_PER_MM, (y_org - 15.0) * PT_PER_MM, (x_org + rw_mm) * PT_PER_MM, (y_org - 15.0) * PT_PER_MM)
    c.drawCentredString((x_org + rw_mm * 0.5) * PT_PER_MM, (y_org - 13.0) * PT_PER_MM, f"{pdf_rw_m:.2f} m")
    c.line((x_org - 12.0) * PT_PER_MM, y_org * PT_PER_MM, (x_org - 12.0) * PT_PER_MM, (y_org + rh_mm) * PT_PER_MM)
    c.drawString((x_org - 28.0) * PT_PER_MM, (y_org + rh_mm * 0.5) * PT_PER_MM, f"{pdf_rh_m:.2f} m")
    c.save()

    insp_pdf = PDFAdapter([pdf_road]).inspect().to_dict()
    fill_layer = next((lp["name"] for lp in insp_pdf["layers_or_classes"] if lp["hatch_count"] > 0), "")
    stroke_layer = next((lp["name"] for lp in insp_pdf["layers_or_classes"] if lp["closed_polyline_count"] >= 3), "")
    pdf_disps: dict[str, dict[str, Any]] = {}
    if fill_layer:
        pdf_disps[fill_layer] = {
            "status": "MAPPED",
            "measurement_mode": "hatch_area",
            "title": "PDF Asphalt Compound Fill",
        }
    if stroke_layer:
        pdf_disps[stroke_layer] = {
            "status": "MAPPED",
            "measurement_mode": "closed_polygon_area",
            "title": "PDF Asphalt Stroked Polys",
        }
    res_pdf = run_calculation(
        [pdf_road],
        insp_pdf,
        _base_mapping(insp_pdf, unit_scale_to_m=scale_to_m, mom_standard="CESMM4", dispositions=pdf_disps),
    )
    pdf_nets = _group_net_by_layer(res_pdf)

    checks.append(
        _num_check(
            check_id="I1.2_PDF_COMPOUND_FILL_HOLES",
            suite="I1",
            seed=seed,
            metric="pdf_net_asphalt_area_m2",
            expected=true_pdf_asphalt,
            actual=pdf_nets.get(fill_layer, 0.0),
            tolerance_pct=0.25,
            severity_if_fail="HIGH",
            details={"fill_layer": fill_layer, "verified_scale_to_m": insp_pdf["views"][0].get("verified_scale_to_m")},
        )
    )
    checks.append(
        _num_check(
            check_id="I1.2_PDF_STROKED_POLY_HOLES",
            suite="I1",
            seed=seed,
            metric="pdf_net_asphalt_area_m2",
            expected=true_pdf_asphalt,
            actual=pdf_nets.get(stroke_layer, 0.0),
            tolerance_pct=0.25,
            severity_if_fail="BLOCKER",
            details={"stroke_layer": stroke_layer, "gross_area_m2": round(pdf_rw_m * pdf_rh_m, 3)},
        )
    )

    # --- I1.3: Curved Kerbstone Alignments (LWPOLYLINE bulges, ARC, ELLIPSE, SPLINE) ---
    dxf_curv = tmp_dir / f"i1_curved_kerbs_s{seed}.dxf"
    doc_c = ezdxf.new("R2010")
    doc_c.header["$INSUNITS"] = 6
    msp_c = doc_c.modelspace()

    straight_run = round(rng.uniform(500.0, 1100.0), 1)
    fillet_r = round(rng.uniform(4.5, 9.0), 2)
    tail_run = round(rng.uniform(60.0, 120.0), 1)
    b90 = math.tan(math.pi / 8.0)
    msp_c.add_lwpolyline(
        [
            (0.0, 0.0, 0.0, 0.0, 0.0),
            (straight_run, 0.0, 0.0, 0.0, b90),
            (straight_run + fillet_r, fillet_r, 0.0, 0.0, 0.0),
            (straight_run + fillet_r, fillet_r + tail_run, 0.0, 0.0, 0.0),
        ],
        dxfattribs={"layer": "C-KERB-BULGE"},
    )
    true_bulge_arc = fillet_r * (math.pi / 2.0)
    true_bulge_total = straight_run + true_bulge_arc + tail_run

    arc_r = round(rng.uniform(12.0, 26.0), 2)
    arc_sweep_deg = round(rng.uniform(75.0, 195.0), 1)
    msp_c.add_arc(
        center=(0.0, 200.0),
        radius=arc_r,
        start_angle=10.0,
        end_angle=10.0 + arc_sweep_deg,
        dxfattribs={"layer": "C-KERB-ARC"},
    )
    true_arc_len = arc_r * math.radians(arc_sweep_deg)

    ell_a = round(rng.uniform(15.0, 25.0), 2)
    ell_b = round(rng.uniform(8.0, 13.0), 2)
    msp_c.add_ellipse(
        center=(100.0, 200.0),
        major_axis=(ell_a, 0.0),
        ratio=ell_b / ell_a,
        start_param=0.0,
        end_param=2.0 * math.pi,
        dxfattribs={"layer": "C-PLAZA-ELLIPSE"},
    )
    true_ell_len = _ellipse_arc_length(ell_a, ell_b, 0.0, 2.0 * math.pi)
    true_ell_area = math.pi * ell_a * ell_b

    sp_w = round(rng.uniform(50.0, 90.0), 2)
    sp_h = round(rng.uniform(18.0, 34.0), 2)
    p0, p1, p2, p3 = (0.0, 300.0), (sp_w * 0.5, 300.0), (sp_w * 0.5, 300.0 + sp_h), (sp_w, 300.0 + sp_h)
    msp_c.add_open_spline(control_points=[p0, p1, p2, p3], degree=3, dxfattribs={"layer": "C-KERB-SPLINE"})
    true_spline_len = _cubic_bezier_length(p0, p1, p2, p3)

    # ARC + unrelated overlapping straight line on same layer (checks if ARC analytic length degrades)
    msp_c.add_arc(
        center=(0.0, 400.0), radius=arc_r, start_angle=0.0, end_angle=90.0, dxfattribs={"layer": "C-KERB-ARC-OV"}
    )
    msp_c.add_line((50.0, 400.0), (100.0, 400.0), dxfattribs={"layer": "C-KERB-ARC-OV"})
    msp_c.add_line((70.0, 400.0), (120.0, 400.0), dxfattribs={"layer": "C-KERB-ARC-OV"})
    true_arc_ov_len = arc_r * (math.pi / 2.0) + 70.0

    doc_c.saveas(dxf_curv)
    insp_c = DXFAdapter(dxf_curv).inspect().to_dict()
    res_c = run_calculation(
        [dxf_curv],
        insp_c,
        _base_mapping(
            insp_c,
            unit_scale_to_m=1.0,
            mom_standard="CESMM4",
            dispositions={
                "C-KERB-BULGE": {
                    "status": "MAPPED",
                    "measurement_mode": "raw_length",
                    "title": "Curved Kerb LWPOLYLINE",
                },
                "C-KERB-ARC": {"status": "MAPPED", "measurement_mode": "raw_length", "title": "Curved Kerb ARC"},
                "C-PLAZA-ELLIPSE": {
                    "status": "MAPPED",
                    "measurement_mode": "closed_polygon_area",
                    "title": "Elliptical Plaza",
                },
                "C-KERB-SPLINE": {"status": "MAPPED", "measurement_mode": "raw_length", "title": "Curved Kerb SPLINE"},
                "C-KERB-ARC-OV": {
                    "status": "MAPPED",
                    "measurement_mode": "raw_length",
                    "title": "Curved Kerb ARC + Overlap",
                },
            },
        ),
    )
    nets_c = _group_net_by_layer(res_c)
    bulge_actual_total = nets_c.get("C-KERB-BULGE", 0.0)
    bulge_actual_arc = bulge_actual_total - straight_run - tail_run

    checks.append(
        _num_check(
            check_id="I1.3_LWPOLYLINE_BULGE_ARC_PORTION",
            suite="I1",
            seed=seed,
            metric="bulge_arc_length_m",
            expected=true_bulge_arc,
            actual=bulge_actual_arc,
            tolerance_pct=0.25,
            severity_if_fail="MEDIUM",
            details={
                "total_expected_m": round(true_bulge_total, 4),
                "total_actual_m": bulge_actual_total,
                "span_m": straight_run,
            },
        )
    )
    checks.append(
        _num_check(
            check_id="I1.3_ARC_ANALYTIC_LENGTH",
            suite="I1",
            seed=seed,
            metric="arc_length_m",
            expected=true_arc_len,
            actual=nets_c.get("C-KERB-ARC", 0.0),
            tolerance_pct=0.05,
            severity_if_fail="MEDIUM",
        )
    )
    checks.append(
        _num_check(
            check_id="I1.3_ELLIPSE_AREA",
            suite="I1",
            seed=seed,
            metric="ellipse_area_m2",
            expected=true_ell_area,
            actual=nets_c.get("C-PLAZA-ELLIPSE", 0.0),
            tolerance_pct=0.25,
            severity_if_fail="MEDIUM",
            details={"ellipse_perimeter_true_m": round(true_ell_len, 4)},
        )
    )
    checks.append(
        _num_check(
            check_id="I1.3_SPLINE_ARC_LENGTH",
            suite="I1",
            seed=seed,
            metric="spline_length_m",
            expected=true_spline_len,
            actual=nets_c.get("C-KERB-SPLINE", 0.0),
            tolerance_pct=0.25,
            severity_if_fail="MEDIUM",
        )
    )
    checks.append(
        _num_check(
            check_id="I1.3_ARC_WITH_OVERLAP_DEGRADATION",
            suite="I1",
            seed=seed,
            metric="arc_plus_line_length_m",
            expected=true_arc_ov_len,
            actual=nets_c.get("C-KERB-ARC-OV", 0.0),
            tolerance_pct=0.05,
            severity_if_fail="LOW",
            details={"row_count": sum(1 for r in res_c.ledger_rows if r.layer_or_class == "C-KERB-ARC-OV")},
        )
    )

    # --- I1.4: UTM Angled Double-Line Wall/Trench Pairing & Pure-Python _geom_compat UTM Precision ---
    wall_ang = math.radians(rng.uniform(22.0, 68.0))
    # Standard 1 mm (3-decimal) civil survey precision on identical local vs UTM angled double-line walls
    wall_len = round(rng.uniform(12.0, 30.0), 2)
    wall_thk = round(rng.uniform(0.25, 0.45), 2)
    ca, sa = math.cos(wall_ang), math.sin(wall_ang)
    nx, ny = -sa, ca

    dxf_utm_w = tmp_dir / f"i1_utm_wall_s{seed}.dxf"
    doc_w = ezdxf.new("R2010")
    doc_w.header["$INSUNITS"] = 6
    mw = doc_w.modelspace()
    for lname, ox, oy in (("WALL_LOCAL", 0.0, 0.0), ("WALL_UTM", UTM_BASE_X + dx_utm, UTM_BASE_Y + dy_utm)):
        mw.add_line(
            (round(ox, 3), round(oy, 3)),
            (round(ox + wall_len * ca, 3), round(oy + wall_len * sa, 3)),
            dxfattribs={"layer": lname},
        )
        mw.add_line(
            (round(ox + wall_thk * nx, 3), round(oy + wall_thk * ny, 3)),
            (round(ox + wall_len * ca + wall_thk * nx, 3), round(oy + wall_len * sa + wall_thk * ny, 3)),
            dxfattribs={"layer": lname},
        )
    doc_w.saveas(dxf_utm_w)
    items_w, _, _ = DXFAdapter(dxf_utm_w).extract_entities()
    pw_loc = compute_paired_wall_centerlines([i.geom for i in items_w if i.layer == "WALL_LOCAL"], 0.06, 0.85)
    pw_utm = compute_paired_wall_centerlines([i.geom for i in items_w if i.layer == "WALL_UTM"], 0.06, 0.85)

    checks.append(
        _num_check(
            check_id="I1.4_PAIRED_WALL_LOCAL_BASELINE",
            suite="I1",
            seed=seed,
            metric="paired_centerline_m",
            expected=wall_len,
            actual=pw_loc.centerline_length,
            tolerance_pct=0.5,
            severity_if_fail="HIGH",
            details={"pair_ratio": pw_loc.pair_ratio, "angle_deg": round(math.degrees(wall_ang), 2)},
        )
    )
    checks.append(
        _num_check(
            check_id="I1.4_PAIRED_WALL_UTM_ANGLED",
            suite="I1",
            seed=seed,
            metric="paired_centerline_m",
            expected=wall_len,
            actual=pw_utm.centerline_length,
            tolerance_pct=0.5,
            severity_if_fail="BLOCKER",
            details={"pair_ratio": pw_utm.pair_ratio, "angle_deg": round(math.degrees(wall_ang), 2)},
        )
    )

    pure_utm = _run_pure_python_geom_utm_probe(500000.0 + dx_utm, UTM_BASE_Y + dy_utm, [1.0, 0.5, 0.3])
    max_cen_err = max(item["centroid_err_m"] for item in pure_utm)
    checks.append(
        _num_check(
            check_id="I1.4_PURE_GEOM_UTM_CENTROID_DRIFT",
            suite="I1",
            seed=seed,
            metric="max_centroid_error_m",
            expected=0.0,
            actual=max_cen_err,
            tolerance_pct=0.0,
            abs_tol=0.01,
            severity_if_fail="HIGH",
            details={"radii_results": pure_utm},
        )
    )

    # --- I1.5: Visualizer on UTM 1500m Corridor Strip + Interior Hole Fill Check + 3.5km Unit Heuristic ---
    dxf_cor = tmp_dir / f"i1_utm_corridor_1500m_s{seed}.dxf"
    doc_cor = ezdxf.new("R2010")
    doc_cor.header["$INSUNITS"] = 6
    mcor = doc_cor.modelspace()
    ox_c, oy_c = UTM_BASE_X + dx_utm, UTM_BASE_Y + dy_utm
    h_cor = mcor.add_hatch(dxfattribs={"layer": "C-HWY-ASPH"})
    h_cor.paths.add_polyline_path(
        [(ox_c, oy_c), (ox_c + 1500.0, oy_c), (ox_c + 1500.0, oy_c + 14.0), (ox_c, oy_c + 14.0)], is_closed=True
    )
    h_cor.paths.add_polyline_path(
        [
            (ox_c + 300.0, oy_c + 5.0),
            (ox_c + 420.0, oy_c + 5.0),
            (ox_c + 420.0, oy_c + 9.0),
            (ox_c + 300.0, oy_c + 9.0),
        ],
        is_closed=True,
    )
    doc_cor.saveas(dxf_cor)
    insp_cor = DXFAdapter(dxf_cor).inspect().to_dict()
    proofs_cor = tmp_dir / f"proofs_cor_s{seed}"
    res_cor = run_calculation(
        [dxf_cor],
        insp_cor,
        _base_mapping(
            insp_cor,
            unit_scale_to_m=1.0,
            mom_standard="CESMM4",
            dispositions={
                "C-HWY-ASPH": {"status": "MAPPED", "measurement_mode": "hatch_area", "title": "1500m UTM Highway"}
            },
        ),
        proofs_dir=proofs_cor,
    )
    cor_png_path = (
        Path(res_cor.groups[0].proof_images[0]) if res_cor.groups and res_cor.groups[0].proof_images else None
    )
    cor_ok = False
    cor_non_white_pct = 0.0
    cor_size = (0, 0)
    if cor_png_path and cor_png_path.exists():
        im = Image.open(cor_png_path).convert("RGB")
        cor_size = im.size
        arr = np.asarray(im, dtype=np.int16)
        cor_non_white_pct = round(float((arr.min(axis=2) < 245).mean()) * 100.0, 3)
        cor_ok = cor_size[0] >= 800 and cor_size[1] >= 600 and cor_non_white_pct > 0.5
    checks.append(
        _bool_check(
            check_id="I1.5_VISUALIZER_UTM_1500M_RENDERS",
            suite="I1",
            seed=seed,
            metric="png_rendered_non_blank",
            expected=True,
            actual=cor_ok,
            passed=cor_ok,
            severity_if_fail="HIGH",
            details={"png_size": list(cor_size), "non_white_pct": cor_non_white_pct},
        )
    )

    # Roundabout visual proof: verify center of 30x30m island hole is NOT green-filled over
    dxf_rb = tmp_dir / f"i1_roundabout_viz_s{seed}.dxf"
    doc_rb = ezdxf.new("R2010")
    doc_rb.header["$INSUNITS"] = 6
    mrb = doc_rb.modelspace()
    h_rb = mrb.add_hatch(dxfattribs={"layer": "C-ROAD-RB"})
    h_rb.paths.add_polyline_path([(0.0, 0.0), (60.0, 0.0), (60.0, 60.0), (0.0, 60.0)], is_closed=True)
    h_rb.paths.add_polyline_path([(15.0, 15.0), (45.0, 15.0), (45.0, 45.0), (15.0, 45.0)], is_closed=True)
    doc_rb.saveas(dxf_rb)
    insp_rb = DXFAdapter(dxf_rb).inspect().to_dict()
    res_rb = run_calculation(
        [dxf_rb],
        insp_rb,
        _base_mapping(
            insp_rb,
            unit_scale_to_m=1.0,
            mom_standard="CESMM4",
            dispositions={
                "C-ROAD-RB": {"status": "MAPPED", "measurement_mode": "hatch_area", "title": "Roundabout Asphalt"}
            },
        ),
        proofs_dir=tmp_dir / f"proofs_rb_s{seed}",
    )
    rb_im = Image.open(res_rb.groups[0].proof_images[0]).convert("RGB")
    rb_arr = np.asarray(rb_im, dtype=np.int16)
    rh, rw, _ = rb_arr.shape
    hole_patch = rb_arr[rh // 2 - 80 : rh // 2 - 40, rw // 2 - 40 : rw // 2 + 40]
    hole_mean = [round(float(v), 1) for v in hole_patch.mean(axis=(0, 1))]
    hole_is_unfilled = hole_mean[0] >= 240.0 and hole_mean[1] >= 240.0 and hole_mean[2] >= 240.0
    checks.append(
        _bool_check(
            check_id="I1.5_VISUALIZER_INTERIOR_HOLE_UNFILLED",
            suite="I1",
            seed=seed,
            metric="island_hole_center_unfilled_white",
            expected=True,
            actual=hole_is_unfilled,
            passed=hole_is_unfilled,
            severity_if_fail="MEDIUM",
            details={"sampled_center_hole_rgb": hole_mean, "green_minus_red": round(hole_mean[1] - hole_mean[0], 1)},
        )
    )

    # 3.5 km civil highway in Meters ($INSUNITS=6) with standard 1:2000 5m labels -> should NOT flag unit mismatch
    dxf_3500 = tmp_dir / f"i1_hwy_3500m_s{seed}.dxf"
    doc_3500 = ezdxf.new("R2010")
    doc_3500.header["$INSUNITS"] = 6
    m35 = doc_3500.modelspace()
    hwy_len = round(rng.uniform(3200.0, 4200.0), 1)
    m35.add_lwpolyline(
        [(0.0, 0.0), (hwy_len, 0.0), (hwy_len, 24.0), (0.0, 24.0)], close=True, dxfattribs={"layer": "C-HWY"}
    )
    m35.add_text("CH 0+000", dxfattribs={"layer": "C-ANNO", "height": 5.0, "insert": (10.0, 30.0)})
    m35.add_text(
        f"CH {int(hwy_len // 1000)}+{int(hwy_len % 1000):03d}",
        dxfattribs={"layer": "C-ANNO", "height": 5.0, "insert": (hwy_len - 50.0, 30.0)},
    )
    doc_3500.saveas(dxf_3500)
    insp_3500 = DXFAdapter(dxf_3500).inspect()
    has_false_mismatch = any(d.code == "SUSPECTED_UNIT_MISMATCH" for d in insp_3500.defects)
    checks.append(
        _bool_check(
            check_id="I1.5_CIVIL_3500M_NO_FALSE_UNIT_MISMATCH",
            suite="I1",
            seed=seed,
            metric="suspected_unit_mismatch_false_positive",
            expected=False,
            actual=has_false_mismatch,
            passed=not has_false_mismatch,
            severity_if_fail="MEDIUM",
            details={"highway_len_m": hwy_len, "unit_evidence": insp_3500.header_units},
        )
    )

    return checks


def run_suite_i2(seed: int, tmp_dir: Path) -> list[CheckResult]:
    """Suite I2: Stormwater manholes with ATTRIB, branching/overlapping pipe trenches, perimeter fencing & landscape."""
    rng = random.Random(seed)
    checks: list[CheckResult] = []

    dxf_path = tmp_dir / f"i2_storm_fence_s{seed}.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    msp = doc.modelspace()

    # Define manhole block with ATTDEFs (MH_ID, COVER_LEVEL, INVERT_LEVEL, DEPTH_M)
    mh_blk = doc.blocks.new(name="SW_MANHOLE_DN1200")
    mh_blk.add_circle((0.0, 0.0), radius=0.6, dxfattribs={"layer": "C-STRM-MH"})
    for tag, dy in (("MH_ID", 0.9), ("COVER_LEVEL", 0.5), ("INVERT_LEVEL", 0.1), ("DEPTH_M", -0.3)):
        mh_blk.add_attdef(tag=tag, insert=(0.8, dy), dxfattribs={"height": 0.25, "layer": "C-STRM-MH"})

    n_mh = rng.randint(5, 9)
    expected_attrs: dict[str, dict[str, str]] = {}
    for idx in range(1, n_mh + 1):
        cl = round(rng.uniform(10.0, 14.0), 2)
        depth = round(rng.uniform(1.1, 3.8), 2)
        il = round(cl - depth, 2)
        mh_id = f"MH-{idx:02d}"
        ins = msp.add_blockref("SW_MANHOLE_DN1200", (idx * 25.0, 0.0), dxfattribs={"layer": "C-STRM-MH"})
        avals = {
            "MH_ID": mh_id,
            "COVER_LEVEL": f"{cl:.2f}",
            "INVERT_LEVEL": f"{il:.2f}",
            "DEPTH_M": f"{depth:.2f}",
        }
        ins.add_auto_attribs(avals)
        expected_attrs[mh_id] = avals

    # Branching pipe trench runs (local origin) + collinear overlap trap
    trunk_len = round(rng.uniform(100.0, 160.0), 2)
    ov_start = round(trunk_len * 0.20, 2)
    ov_end = round(trunk_len * 0.55, 2)
    branch1 = round(rng.uniform(18.0, 35.0), 2)
    branch2 = round(rng.uniform(15.0, 30.0), 2)
    msp.add_line((0.0, 0.0), (trunk_len, 0.0), dxfattribs={"layer": "C-STRM-TRENCH-LOCAL"})
    msp.add_line((ov_start, 0.0), (ov_end, 0.0), dxfattribs={"layer": "C-STRM-TRENCH-LOCAL"})  # collinear overlap
    msp.add_line((trunk_len * 0.3, 0.0), (trunk_len * 0.3, branch1), dxfattribs={"layer": "C-STRM-TRENCH-LOCAL"})
    msp.add_line((trunk_len * 0.7, 0.0), (trunk_len * 0.7, -branch2), dxfattribs={"layer": "C-STRM-TRENCH-LOCAL"})
    true_local_trench = trunk_len + branch1 + branch2

    # Perimeter fencing compound with 2 physically gapped gate openings
    comp_w = round(rng.uniform(70.0, 110.0), 2)
    comp_h = round(rng.uniform(45.0, 75.0), 2)
    gate_veh = round(rng.uniform(4.5, 6.5), 2)
    gate_ped = round(rng.uniform(1.2, 1.8), 2)
    # South edge split by vehicle gate
    msp.add_line((0.0, 40.0), (20.0, 40.0), dxfattribs={"layer": "C-SITE-FENCE"})
    msp.add_line((20.0 + gate_veh, 40.0), (comp_w, 40.0), dxfattribs={"layer": "C-SITE-FENCE"})
    # East edge continuous
    msp.add_line((comp_w, 40.0), (comp_w, 40.0 + comp_h), dxfattribs={"layer": "C-SITE-FENCE"})
    # North edge split by pedestrian gate
    msp.add_line(
        (comp_w, 40.0 + comp_h), (comp_w * 0.5 + gate_ped * 0.5, 40.0 + comp_h), dxfattribs={"layer": "C-SITE-FENCE"}
    )
    msp.add_line(
        (comp_w * 0.5 - gate_ped * 0.5, 40.0 + comp_h), (0.0, 40.0 + comp_h), dxfattribs={"layer": "C-SITE-FENCE"}
    )
    # West edge continuous
    msp.add_line((0.0, 40.0 + comp_h), (0.0, 40.0), dxfattribs={"layer": "C-SITE-FENCE"})
    true_fence_len = 2.0 * (comp_w + comp_h) - gate_veh - gate_ped

    # Landscape planting layer (trees) to check role classification heuristic
    msp.add_circle((10.0, 60.0), radius=1.5, dxfattribs={"layer": "L-PLANT-TREES"})
    msp.add_circle((20.0, 60.0), radius=1.5, dxfattribs={"layer": "L-PLANT-TREES"})

    doc.saveas(dxf_path)
    insp_obj = DXFAdapter(dxf_path).inspect()
    insp_d = insp_obj.to_dict()

    # Check inspection captured all ATTRIB records accurately
    insp_blk_attrs = insp_d.get("intelligence", {}).get("block_attributes") or []
    matched_mh = 0
    for rec in insp_blk_attrs:
        attrs = rec.get("attributes") or {}
        mid = attrs.get("MH_ID", "")
        if mid in expected_attrs and attrs == expected_attrs[mid]:
            matched_mh += 1

    checks.append(
        _bool_check(
            check_id="I2.1_MANHOLE_ATTRIB_INSPECTION",
            suite="I2",
            seed=seed,
            metric="manhole_attribs_exact_match_count",
            expected=n_mh,
            actual=matched_mh,
            passed=matched_mh == n_mh,
            severity_if_fail="HIGH",
            details={"expected_manholes": n_mh, "matched_records": matched_mh},
        )
    )

    res = run_calculation(
        [dxf_path],
        insp_d,
        _base_mapping(
            insp_d,
            unit_scale_to_m=1.0,
            mom_standard="CESMM4",
            dispositions={
                "C-STRM-MH": {"status": "MAPPED", "measurement_mode": "block_count", "title": "Stormwater Manholes"},
                "C-STRM-TRENCH-LOCAL": {
                    "status": "MAPPED",
                    "measurement_mode": "raw_length",
                    "title": "Stormwater Pipe Trench",
                },
                "C-SITE-FENCE": {"status": "MAPPED", "measurement_mode": "raw_length", "title": "Perimeter Fencing"},
            },
        ),
    )
    nets = _group_net_by_layer(res)

    checks.append(
        _num_check(
            check_id="I2.1_MANHOLE_BLOCK_COUNT",
            suite="I2",
            seed=seed,
            metric="manhole_count",
            expected=float(n_mh),
            actual=nets.get("C-STRM-MH", 0.0),
            tolerance_pct=0.0,
            abs_tol=1e-6,
            severity_if_fail="HIGH",
        )
    )

    # Check whether block_count QTOEntityRow preserves ATTRIB depth/ID metadata
    mh_rows = [r for r in res.ledger_rows if r.layer_or_class == "C-STRM-MH"]
    rows_with_attrib = sum(
        1 for r in mh_rows if ("DEPTH_M" in r.notes or "MH-" in r.notes or bool(r.metadata.get("attributes")))
    )
    checks.append(
        _bool_check(
            check_id="I2.1_MANHOLE_ATTRIB_IN_LEDGER",
            suite="I2",
            seed=seed,
            metric="ledger_rows_preserving_attrib",
            expected=n_mh,
            actual=rows_with_attrib,
            passed=rows_with_attrib == n_mh,
            severity_if_fail="MEDIUM",
            details={
                "sample_notes": mh_rows[0].notes if mh_rows else "",
                "sample_metadata": mh_rows[0].metadata if mh_rows else {},
            },
        )
    )

    checks.append(
        _num_check(
            check_id="I2.2_TRENCH_LOCAL_OVERLAP_DEDUP",
            suite="I2",
            seed=seed,
            metric="trench_dedup_length_m",
            expected=true_local_trench,
            actual=nets.get("C-STRM-TRENCH-LOCAL", 0.0),
            tolerance_pct=0.1,
            severity_if_fail="HIGH",
            details={"overlap_removed_expected_m": round(ov_end - ov_start, 2)},
        )
    )

    # --- I2.2b: Angled Trench Collinear Overlap at UTM Coordinates (4-decimal CAD rounding) ---
    ang_t = math.radians(rng.uniform(25.0, 65.0))
    ca, sa = math.cos(ang_t), math.sin(ang_t)
    t_len = round(rng.uniform(45.0, 85.0), 2)
    t_ov_s, t_ov_e = round(t_len * 0.2, 2), round(t_len * 0.75, 2)
    ox_u = UTM_BASE_X + round(rng.uniform(100.0, 900.0), 2)
    oy_u = UTM_BASE_Y + round(rng.uniform(100.0, 900.0), 2)

    dxf_utm_t = tmp_dir / f"i2_trench_utm_s{seed}.dxf"
    doc_ut = ezdxf.new("R2010")
    doc_ut.header["$INSUNITS"] = 6
    mut = doc_ut.modelspace()
    for lname, bx, by in (("TRENCH_ANG_LOCAL", 0.0, 0.0), ("TRENCH_ANG_UTM", ox_u, oy_u)):
        mut.add_line(
            (round(bx, 4), round(by, 4)),
            (round(bx + t_len * ca, 4), round(by + t_len * sa, 4)),
            dxfattribs={"layer": lname},
        )
        mut.add_line(
            (round(bx + t_ov_s * ca, 4), round(by + t_ov_s * sa, 4)),
            (round(bx + t_ov_e * ca, 4), round(by + t_ov_e * sa, 4)),
            dxfattribs={"layer": lname},
        )
    doc_ut.saveas(dxf_utm_t)
    items_ut, _, _ = DXFAdapter(dxf_utm_t).extract_entities()
    ov_ang_loc = analyze_and_deduplicate_lines(
        [i for i in items_ut if i.layer == "TRENCH_ANG_LOCAL"], collinear_tol=1e-3
    )
    ov_ang_utm = analyze_and_deduplicate_lines([i for i in items_ut if i.layer == "TRENCH_ANG_UTM"], collinear_tol=1e-3)

    checks.append(
        _num_check(
            check_id="I2.2_TRENCH_ANGLED_LOCAL_DEDUP",
            suite="I2",
            seed=seed,
            metric="trench_dedup_length_m",
            expected=t_len,
            actual=ov_ang_loc.deduplicated_length,
            tolerance_pct=0.1,
            severity_if_fail="HIGH",
            details={
                "angle_deg": round(math.degrees(ang_t), 2),
                "excess_removed_m": round(ov_ang_loc.overlap_excess_length, 4),
            },
        )
    )
    checks.append(
        _num_check(
            check_id="I2.2_TRENCH_ANGLED_UTM_DEDUP",
            suite="I2",
            seed=seed,
            metric="trench_dedup_length_m",
            expected=t_len,
            actual=ov_ang_utm.deduplicated_length,
            tolerance_pct=0.1,
            severity_if_fail="BLOCKER",
            details={
                "angle_deg": round(math.degrees(ang_t), 2),
                "raw_length_m": round(ov_ang_utm.raw_total_length, 4),
                "excess_removed_m": round(ov_ang_utm.overlap_excess_length, 4),
            },
        )
    )

    checks.append(
        _num_check(
            check_id="I2.3_PERIMETER_FENCE_WITH_GATES",
            suite="I2",
            seed=seed,
            metric="net_fence_length_m",
            expected=true_fence_len,
            actual=nets.get("C-SITE-FENCE", 0.0),
            tolerance_pct=0.05,
            severity_if_fail="HIGH",
            details={"gate_deduction_m": round(gate_veh + gate_ped, 2)},
        )
    )

    land_role = classify_layer_role_hint("L-PLANT-TREES", False, {"CIRCLE": 2}, 2)
    checks.append(
        _bool_check(
            check_id="I2.4_LANDSCAPE_LAYER_ROLE_HINT",
            suite="I2",
            seed=seed,
            metric="suggested_role_for_L_PLANT_TREES",
            expected="CANDIDATE_TAKEOFF",
            actual=land_role,
            passed=land_role == "CANDIDATE_TAKEOFF",
            severity_if_fail="MEDIUM",
        )
    )

    return checks


def _add_ifc_box_rep(
    model: Any,
    body_ctx: Any,
    el: Any,
    dx: float,
    dy: float,
    dz: float,
    x0: float,
    y0: float,
    z0: float,
) -> None:
    prof = model.create_entity(
        "IfcRectangleProfileDef",
        ProfileType="AREA",
        Position=model.create_entity(
            "IfcAxis2Placement2D",
            Location=model.create_entity("IfcCartesianPoint", Coordinates=(dx * 0.5, dy * 0.5)),
        ),
        XDim=dx,
        YDim=dy,
    )
    solid = model.create_entity(
        "IfcExtrudedAreaSolid",
        SweptArea=prof,
        Position=model.create_entity(
            "IfcAxis2Placement3D",
            Location=model.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0, 0.0)),
        ),
        ExtrudedDirection=model.create_entity("IfcDirection", DirectionRatios=(0.0, 0.0, 1.0)),
        Depth=dz,
    )
    rep = model.create_entity(
        "IfcShapeRepresentation",
        ContextOfItems=body_ctx,
        RepresentationIdentifier="Body",
        RepresentationType="SweptSolid",
        Items=[solid],
    )
    el.Representation = model.create_entity("IfcProductDefinitionShape", Representations=[rep])
    el.ObjectPlacement = model.create_entity(
        "IfcLocalPlacement",
        RelativePlacement=model.create_entity(
            "IfcAxis2Placement3D",
            Location=model.create_entity("IfcCartesianPoint", Coordinates=(x0, y0, z0)),
        ),
    )


def run_suite_i3(seed: int, tmp_dir: Path) -> list[CheckResult]:
    """Suite I3: Facade / curtain-wall elevations (DXF, PDF, IFC4) + IFC4.3 infrastructure classes."""
    rng = random.Random(seed)
    checks: list[CheckResult] = []

    n_bays = rng.randint(4, 7)
    n_floors = rng.randint(2, 4)
    bay_w = round(rng.uniform(1.8, 2.8), 2)
    h_vis = round(rng.uniform(2.0, 2.6), 2)
    h_spand = round(rng.uniform(0.8, 1.2), 2)
    fl_h = round(h_vis + h_spand, 2)
    total_w = n_bays * bay_w
    total_h = n_floors * fl_h

    true_vis_area = n_bays * n_floors * bay_w * h_vis
    true_spand_area = n_bays * n_floors * bay_w * h_spand
    # Vertical mullions: (n_bays + 1) * total_h
    # Horizontal transoms at 0, h_vis, fl_h per floor: (2 * n_floors + 1) * total_w
    true_mullion_len = (n_bays + 1) * total_h + (2 * n_floors + 1) * total_w

    # --- I3.1: Facade Elevation DXF ("SOUTH ELEVATION - CURTAIN WALL") ---
    dxf_fac = tmp_dir / f"i3_facade_elev_s{seed}.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    msp = doc.modelspace()
    msp.add_text(
        "SOUTH ELEVATION - CURTAIN WALL",
        dxfattribs={"layer": "A-ANNO-TITLE", "height": 0.6, "insert": (0.0, total_h + 2.0)},
    )

    for fl in range(n_floors):
        y_base = fl * fl_h
        for b in range(n_bays):
            x0 = b * bay_w
            msp.add_lwpolyline(
                [(x0, y_base), (x0 + bay_w, y_base), (x0 + bay_w, y_base + h_vis), (x0, y_base + h_vis)],
                close=True,
                dxfattribs={"layer": "A-ELEV-GLAZ-VISION"},
            )
            msp.add_lwpolyline(
                [(x0, y_base + h_vis), (x0 + bay_w, y_base + h_vis), (x0 + bay_w, y_base + fl_h), (x0, y_base + fl_h)],
                close=True,
                dxfattribs={"layer": "A-ELEV-SPANDREL"},
            )

    # Vertical mullions (plus deliberate collinear overlap on bay 0 & bay 1)
    for b in range(n_bays + 1):
        xm = b * bay_w
        msp.add_line((xm, 0.0), (xm, total_h), dxfattribs={"layer": "A-ELEV-MULLION"})
    msp.add_line((0.0, 0.0), (0.0, fl_h), dxfattribs={"layer": "A-ELEV-MULLION"})  # duplicate overlap
    msp.add_line((bay_w, h_vis), (bay_w, total_h), dxfattribs={"layer": "A-ELEV-MULLION"})  # duplicate overlap
    # Horizontal transoms (plus deliberate overlap on ground transom)
    transom_ys = sorted({round(fl * fl_h + off, 4) for fl in range(n_floors) for off in (0.0, h_vis, fl_h)})
    for ty in transom_ys:
        msp.add_line((0.0, ty), (total_w, ty), dxfattribs={"layer": "A-ELEV-MULLION"})
    msp.add_line((0.0, 0.0), (bay_w * 2.0, 0.0), dxfattribs={"layer": "A-ELEV-MULLION"})  # duplicate overlap

    doc.saveas(dxf_fac)
    insp_fac = DXFAdapter(dxf_fac).inspect().to_dict()
    has_non_plan_dxf = any(d["code"] == "NON_PLAN_VIEW_DETECTED" for d in insp_fac["defects"])
    checks.append(
        _bool_check(
            check_id="I3.1_DXF_NON_PLAN_VIEW_DETECTED",
            suite="I3",
            seed=seed,
            metric="non_plan_defect_emitted",
            expected=True,
            actual=has_non_plan_dxf,
            passed=has_non_plan_dxf,
            severity_if_fail="HIGH",
            details={"views": [(v["view_id"], v["view_type"], v["title"]) for v in insp_fac["views"]]},
        )
    )

    # Verify vertical_wall_area is BLOCKED on ELEVATION view
    blocked_ext = False
    try:
        validate_mapping_contract(
            insp_fac,
            _base_mapping(
                insp_fac,
                unit_scale_to_m=1.0,
                mom_standard="POMI",
                dispositions={
                    "A-ELEV-MULLION": {"status": "MAPPED", "measurement_mode": "vertical_wall_area", "height_m": 3.5}
                },
            ),
            actual_source_paths=[dxf_fac],
        )
    except EITLGateError:
        blocked_ext = True
    checks.append(
        _bool_check(
            check_id="I3.1_DXF_ELEVATION_EXTRUSION_LOCK",
            suite="I3",
            seed=seed,
            metric="vertical_wall_area_blocked",
            expected=True,
            actual=blocked_ext,
            passed=blocked_ext,
            severity_if_fail="BLOCKER",
        )
    )

    # Verify facade layer role classification on A-ELEV-GLAZ-VISION
    glaz_prof = next((lp for lp in insp_fac["layers_or_classes"] if lp["name"] == "A-ELEV-GLAZ-VISION"), None)
    glaz_role = glaz_prof["suggested_role"] if glaz_prof else "MISSING"
    checks.append(
        _bool_check(
            check_id="I3.1_DXF_FACADE_LAYER_ROLE_HINT",
            suite="I3",
            seed=seed,
            metric="suggested_role_for_A_ELEV_GLAZ_VISION",
            expected="CANDIDATE_TAKEOFF",
            actual=glaz_role,
            passed=glaz_role == "CANDIDATE_TAKEOFF",
            severity_if_fail="MEDIUM",
        )
    )

    # Run valid elevation takeoff: glazing closed_polygon_area + spandrel closed_polygon_area + mullion raw_length
    res_fac = run_calculation(
        [dxf_fac],
        insp_fac,
        _base_mapping(
            insp_fac,
            unit_scale_to_m=1.0,
            mom_standard="POMI",
            dispositions={
                "A-ELEV-GLAZ-VISION": {
                    "status": "MAPPED",
                    "measurement_mode": "closed_polygon_area",
                    "title": "Vision Glass",
                },
                "A-ELEV-SPANDREL": {
                    "status": "MAPPED",
                    "measurement_mode": "closed_polygon_area",
                    "title": "Spandrel Panels",
                },
                "A-ELEV-MULLION": {
                    "status": "MAPPED",
                    "measurement_mode": "raw_length",
                    "title": "Aluminum Mullions & Transoms",
                },
            },
        ),
    )
    fac_nets = _group_net_by_layer(res_fac)
    checks.append(
        _num_check(
            check_id="I3.1_DXF_VISION_GLASS_AREA",
            suite="I3",
            seed=seed,
            metric="vision_glass_m2",
            expected=true_vis_area,
            actual=fac_nets.get("A-ELEV-GLAZ-VISION", 0.0),
            tolerance_pct=0.1,
        )
    )
    checks.append(
        _num_check(
            check_id="I3.1_DXF_SPANDREL_AREA",
            suite="I3",
            seed=seed,
            metric="spandrel_area_m2",
            expected=true_spand_area,
            actual=fac_nets.get("A-ELEV-SPANDREL", 0.0),
            tolerance_pct=0.1,
        )
    )
    checks.append(
        _num_check(
            check_id="I3.1_DXF_MULLION_DEDUP_LENGTH",
            suite="I3",
            seed=seed,
            metric="mullion_length_m",
            expected=true_mullion_len,
            actual=fac_nets.get("A-ELEV-MULLION", 0.0),
            tolerance_pct=0.1,
        )
    )

    # --- I3.2: Facade Curtain-Wall Elevation PDF (Scale 1:100) ---
    pdf_fac = tmp_dir / f"i3_facade_elev_s{seed}.pdf"
    p_scale = 0.1  # 1:100 -> 1 mm = 0.1 m
    pdf_bays = min(n_bays, 5)
    pdf_floors = min(n_floors, 3)
    pdf_vis_true = pdf_bays * pdf_floors * bay_w * h_vis
    pdf_spand_true = pdf_bays * pdf_floors * bay_w * h_spand

    c2 = rl_canvas.Canvas(str(pdf_fac), pagesize=landscape(A3))
    c2.setFont("Helvetica-Bold", 14)
    c2.drawString(20 * PT_PER_MM, 275 * PT_PER_MM, "SOUTH ELEVATION - CURTAIN WALL")
    c2.setFont("Helvetica", 10)
    c2.drawString(20 * PT_PER_MM, 265 * PT_PER_MM, "SCALE 1:100")

    x_st, y_st = 60.0, 80.0
    bw_mm, hv_mm, hs_mm = bay_w / p_scale, h_vis / p_scale, h_spand / p_scale
    fl_mm = hv_mm + hs_mm
    c2.setStrokeColorRGB(0.0, 0.45, 0.85)
    c2.setLineWidth(1.2)
    for fl in range(pdf_floors):
        for b in range(pdf_bays):
            c2.rect(
                (x_st + b * bw_mm) * PT_PER_MM,
                (y_st + fl * fl_mm) * PT_PER_MM,
                bw_mm * PT_PER_MM,
                hv_mm * PT_PER_MM,
                stroke=1,
                fill=0,
            )
    c2.setFillColorRGB(0.35, 0.38, 0.42)
    for fl in range(pdf_floors):
        for b in range(pdf_bays):
            c2.rect(
                (x_st + b * bw_mm) * PT_PER_MM,
                (y_st + fl * fl_mm + hv_mm) * PT_PER_MM,
                bw_mm * PT_PER_MM,
                hs_mm * PT_PER_MM,
                stroke=0,
                fill=1,
            )
    c2.setStrokeColorRGB(0.0, 0.0, 0.0)
    c2.setLineWidth(0.5)
    tot_w_mm = pdf_bays * bw_mm
    c2.line(x_st * PT_PER_MM, (y_st - 15.0) * PT_PER_MM, (x_st + tot_w_mm) * PT_PER_MM, (y_st - 15.0) * PT_PER_MM)
    c2.drawCentredString((x_st + tot_w_mm * 0.5) * PT_PER_MM, (y_st - 13.0) * PT_PER_MM, f"{pdf_bays * bay_w:.2f} m")
    c2.save()

    insp_pf = PDFAdapter([pdf_fac]).inspect().to_dict()
    has_non_plan_pdf = any(d["code"] == "NON_PLAN_VIEW_DETECTED" for d in insp_pf["defects"])
    checks.append(
        _bool_check(
            check_id="I3.2_PDF_NON_PLAN_VIEW_DETECTED",
            suite="I3",
            seed=seed,
            metric="non_plan_defect_emitted",
            expected=True,
            actual=has_non_plan_pdf,
            passed=has_non_plan_pdf,
            severity_if_fail="HIGH",
        )
    )
    vis_l = next(
        (lp["name"] for lp in insp_pf["layers_or_classes"] if lp["closed_polyline_count"] == pdf_bays * pdf_floors), ""
    )
    sp_l = next((lp["name"] for lp in insp_pf["layers_or_classes"] if lp["hatch_count"] == pdf_bays * pdf_floors), "")
    pf_disps: dict[str, dict[str, Any]] = {}
    if vis_l:
        pf_disps[vis_l] = {"status": "MAPPED", "measurement_mode": "closed_polygon_area", "title": "PDF Vision Glass"}
    if sp_l:
        pf_disps[sp_l] = {"status": "MAPPED", "measurement_mode": "hatch_area", "title": "PDF Spandrel Panels"}
    res_pf = run_calculation(
        [pdf_fac], insp_pf, _base_mapping(insp_pf, unit_scale_to_m=p_scale, mom_standard="POMI", dispositions=pf_disps)
    )
    pf_nets = _group_net_by_layer(res_pf)
    checks.append(
        _num_check(
            check_id="I3.2_PDF_VISION_GLASS_AREA",
            suite="I3",
            seed=seed,
            metric="pdf_vision_glass_m2",
            expected=pdf_vis_true,
            actual=pf_nets.get(vis_l, 0.0),
            tolerance_pct=0.25,
        )
    )
    checks.append(
        _num_check(
            check_id="I3.2_PDF_SPANDREL_AREA",
            suite="I3",
            seed=seed,
            metric="pdf_spandrel_area_m2",
            expected=pdf_spand_true,
            actual=pf_nets.get(sp_l, 0.0),
            tolerance_pct=0.25,
        )
    )

    # --- I3.3a: Programmatic IFC4 Curtain Wall (IfcCurtainWall -> IfcPlate + IfcMember) Native vs Pure STEP ---
    ifc_cw = tmp_dir / f"i3_curtain_wall_s{seed}.ifc"
    cw_bays = rng.randint(3, 6)
    cw_w = round(rng.uniform(1.2, 2.0), 2)
    cw_h = round(rng.uniform(2.6, 3.4), 2)
    cw_thk = round(rng.uniform(0.024, 0.032), 3)
    true_ifc_glass_area = cw_bays * cw_w * cw_h
    true_ifc_mull_len = (cw_bays + 1) * cw_h

    m_cw = ifcopenshell.api.run("project.create_file", version="IFC4")
    proj = ifcopenshell.api.run("root.create_entity", m_cw, ifc_class="IfcProject", name="Facade CW")
    ifcopenshell.api.run("unit.assign_unit", m_cw, length={"is_metric": True, "raw": "METERS"})
    ctx = ifcopenshell.api.run("context.add_context", m_cw, context_type="Model")
    body = ifcopenshell.api.run(
        "context.add_context",
        m_cw,
        context_type="Model",
        context_identifier="Body",
        target_view="MODEL_VIEW",
        parent=ctx,
    )
    site = ifcopenshell.api.run("root.create_entity", m_cw, ifc_class="IfcSite", name="Site")
    bldg = ifcopenshell.api.run("root.create_entity", m_cw, ifc_class="IfcBuilding", name="Tower")
    storey = ifcopenshell.api.run("root.create_entity", m_cw, ifc_class="IfcBuildingStorey", name="Level 01")
    storey.Elevation = 0.0
    ifcopenshell.api.run("aggregate.assign_object", m_cw, relating_object=proj, products=[site])
    ifcopenshell.api.run("aggregate.assign_object", m_cw, relating_object=site, products=[bldg])
    ifcopenshell.api.run("aggregate.assign_object", m_cw, relating_object=bldg, products=[storey])

    cw = ifcopenshell.api.run("root.create_entity", m_cw, ifc_class="IfcCurtainWall", name="CW-South")
    ifcopenshell.api.run("spatial.assign_container", m_cw, relating_structure=storey, products=[cw])
    pl_type = ifcopenshell.api.run("root.create_entity", m_cw, ifc_class="IfcPlateType", name="DGU-Vision")
    ml_type = ifcopenshell.api.run("root.create_entity", m_cw, ifc_class="IfcMemberType", name="AL-Mullion")

    cw_parts = []
    for i in range(cw_bays):
        pl = ifcopenshell.api.run("root.create_entity", m_cw, ifc_class="IfcPlate", name=f"Glass-{i + 1}")
        ifcopenshell.api.run("type.assign_type", m_cw, related_objects=[pl], relating_type=pl_type)
        _add_ifc_box_rep(m_cw, body, pl, cw_w, cw_thk, cw_h, i * cw_w, 0.0, 0.0)
        qset = ifcopenshell.api.run("pset.add_qto", m_cw, product=pl, name="Qto_PlateBaseQuantities")
        ifcopenshell.api.run(
            "pset.edit_qto",
            m_cw,
            qto=qset,
            properties={
                "NetArea": cw_w * cw_h,
                "GrossArea": cw_w * cw_h,
                "NetVolume": cw_w * cw_h * cw_thk,
                "Width": cw_thk,
            },
        )
        cw_parts.append(pl)
    for i in range(cw_bays + 1):
        ml = ifcopenshell.api.run("root.create_entity", m_cw, ifc_class="IfcMember", name=f"Mullion-{i + 1}")
        ifcopenshell.api.run("type.assign_type", m_cw, related_objects=[ml], relating_type=ml_type)
        _add_ifc_box_rep(m_cw, body, ml, 0.06, 0.15, cw_h, i * cw_w - 0.03, -0.06, 0.0)
        qset = ifcopenshell.api.run("pset.add_qto", m_cw, product=ml, name="Qto_MemberBaseQuantities")
        ifcopenshell.api.run(
            "pset.edit_qto", m_cw, qto=qset, properties={"Length": cw_h, "NetVolume": 0.06 * 0.15 * cw_h}
        )
        cw_parts.append(ml)
    ifcopenshell.api.run("aggregate.assign_object", m_cw, relating_object=cw, products=cw_parts)
    m_cw.write(str(ifc_cw))

    ad_cw = IFCAdapter([ifc_cw])
    insp_cw = ad_cw.inspect().to_dict()
    res_cw = run_calculation(
        [ifc_cw],
        insp_cw,
        _base_mapping(
            insp_cw,
            unit_scale_to_m=1.0,
            mom_standard="POMI",
            dispositions={
                "IfcPlate::DGU-Vision": {
                    "status": "MAPPED",
                    "measurement_mode": "ifc_net_area",
                    "title": "Curtain Wall Vision Glass",
                },
                "IfcMember::AL-Mullion": {
                    "status": "MAPPED",
                    "measurement_mode": "ifc_length",
                    "title": "Curtain Wall Mullions",
                },
            },
        ),
    )
    cw_nets = _group_net_by_layer(res_cw)
    step_cw = _run_pure_step_ifc_probe(ifc_cw)
    step_plates = [e for e in step_cw["elements"] if e["ifc_class"] == "IfcPlate"]
    step_mulls = [e for e in step_cw["elements"] if e["ifc_class"] == "IfcMember"]
    step_glass_area = sum(float(e["net_area_m2"]) for e in step_plates)
    step_mull_len = sum(float(e["length_m"]) for e in step_mulls)
    step_storeys_ok = all(e["storey"] == "Level 01" for e in step_plates + step_mulls)

    checks.append(
        _num_check(
            check_id="I3.3_IFC4_NATIVE_VERTICAL_PLATE_AREA",
            suite="I3",
            seed=seed,
            metric="ifc_glazing_net_area_m2",
            expected=true_ifc_glass_area,
            actual=cw_nets.get("IfcPlate::DGU-Vision", 0.0),
            tolerance_pct=1.0,
            severity_if_fail="BLOCKER",
            details={"panel_dims_m": [cw_w, cw_thk, cw_h], "n_panels": cw_bays},
        )
    )
    checks.append(
        _num_check(
            check_id="I3.3_IFC4_NATIVE_MULLION_LENGTH",
            suite="I3",
            seed=seed,
            metric="ifc_mullion_length_m",
            expected=true_ifc_mull_len,
            actual=cw_nets.get("IfcMember::AL-Mullion", 0.0),
            tolerance_pct=0.5,
            severity_if_fail="HIGH",
        )
    )
    checks.append(
        _num_check(
            check_id="I3.3_IFC4_PURE_STEP_PLATE_AREA",
            suite="I3",
            seed=seed,
            metric="step_glazing_net_area_m2",
            expected=true_ifc_glass_area,
            actual=step_glass_area,
            tolerance_pct=0.5,
            severity_if_fail="HIGH",
        )
    )
    checks.append(
        _num_check(
            check_id="I3.3_IFC4_PURE_STEP_MULLION_LENGTH",
            suite="I3",
            seed=seed,
            metric="step_mullion_length_m",
            expected=true_ifc_mull_len,
            actual=step_mull_len,
            tolerance_pct=0.5,
            severity_if_fail="HIGH",
        )
    )
    checks.append(
        _bool_check(
            check_id="I3.3_IFC4_PURE_STEP_AGGREGATE_STOREY",
            suite="I3",
            seed=seed,
            metric="aggregated_children_inherit_storey",
            expected=True,
            actual=step_storeys_ok,
            passed=step_storeys_ok,
            severity_if_fail="HIGH",
            details={"sample_plate_storey": step_plates[0]["storey"] if step_plates else "NONE"},
        )
    )

    # --- I3.3b: IFC4.3 Infrastructure Model (mm length unit, m2 area unit) Native vs Pure STEP ---
    ifc_inf = tmp_dir / f"i3_infra43_mm_s{seed}.ifc"
    m_in = ifcopenshell.api.run("project.create_file", version="IFC4X3")
    proj_i = ifcopenshell.api.run("root.create_entity", m_in, ifc_class="IfcProject", name="Infra Highway")
    u_len = m_in.create_entity("IfcSIUnit", UnitType="LENGTHUNIT", Prefix="MILLI", Name="METRE")
    u_area = m_in.create_entity("IfcSIUnit", UnitType="AREAUNIT", Name="SQUARE_METRE")
    u_vol = m_in.create_entity("IfcSIUnit", UnitType="VOLUMEUNIT", Name="CUBIC_METRE")
    proj_i.UnitsInContext = m_in.create_entity("IfcUnitAssignment", Units=[u_len, u_area, u_vol])
    ctx_i = ifcopenshell.api.run("context.add_context", m_in, context_type="Model")
    body_i = ifcopenshell.api.run(
        "context.add_context",
        m_in,
        context_type="Model",
        context_identifier="Body",
        target_view="MODEL_VIEW",
        parent=ctx_i,
    )
    site_i = ifcopenshell.api.run("root.create_entity", m_in, ifc_class="IfcSite", name="Highway Site")
    road_i = ifcopenshell.api.run("root.create_entity", m_in, ifc_class="IfcRoad", name="Highway R1")
    rpart_i = ifcopenshell.api.run("root.create_entity", m_in, ifc_class="IfcRoadPart", name="Carriageway 01")
    ifcopenshell.api.run("aggregate.assign_object", m_in, relating_object=proj_i, products=[site_i])
    ifcopenshell.api.run("aggregate.assign_object", m_in, relating_object=site_i, products=[road_i])
    ifcopenshell.api.run("aggregate.assign_object", m_in, relating_object=road_i, products=[rpart_i])

    pave_l_m = round(rng.uniform(80.0, 140.0), 1)
    pave_w_m = round(rng.uniform(10.0, 14.0), 1)
    deck_area_m2 = round(rng.uniform(12000.0, 18000.0), 1)
    deck_l_m = round(deck_area_m2 / 10.0, 1)

    pave_el = ifcopenshell.api.run("root.create_entity", m_in, ifc_class="IfcPavement", name="Asphalt-Wearing")
    _add_ifc_box_rep(m_in, body_i, pave_el, pave_l_m * 1000.0, pave_w_m * 1000.0, 80.0, 0.0, 0.0, 0.0)
    course_el = ifcopenshell.api.run("root.create_entity", m_in, ifc_class="IfcCourse", name="Road-Base")
    _add_ifc_box_rep(m_in, body_i, course_el, pave_l_m * 1000.0, pave_w_m * 1000.0, 250.0, 0.0, 0.0, -250.0)
    kerb_el = ifcopenshell.api.run("root.create_entity", m_in, ifc_class="IfcKerb", name="Concrete-Kerb")
    _add_ifc_box_rep(m_in, body_i, kerb_el, pave_l_m * 1000.0, 150.0, 300.0, 0.0, pave_w_m * 1000.0, 0.0)
    slab_el = ifcopenshell.api.run("root.create_entity", m_in, ifc_class="IfcSlab", name="Highway-Deck")
    _add_ifc_box_rep(m_in, body_i, slab_el, deck_l_m * 1000.0, 10000.0, 250.0, 0.0, 30000.0, 0.0)
    q_sl = ifcopenshell.api.run("pset.add_qto", m_in, product=slab_el, name="Qto_SlabBaseQuantities")
    ifcopenshell.api.run(
        "pset.edit_qto",
        m_in,
        qto=q_sl,
        properties={"NetArea": deck_area_m2, "NetVolume": deck_area_m2 * 0.25, "Depth": 250.0},
    )
    pl24 = ifcopenshell.api.run("root.create_entity", m_in, ifc_class="IfcPlate", name="Barrier-Glass-24mm")
    _add_ifc_box_rep(m_in, body_i, pl24, 2000.0, 24.0, 1500.0, 0.0, 50000.0, 0.0)
    q_p24 = ifcopenshell.api.run("pset.add_qto", m_in, product=pl24, name="Qto_PlateBaseQuantities")
    ifcopenshell.api.run(
        "pset.edit_qto", m_in, qto=q_p24, properties={"NetArea": 3.0, "NetVolume": 0.072, "Width": 24.0}
    )

    ifcopenshell.api.run(
        "spatial.assign_container",
        m_in,
        relating_structure=rpart_i,
        products=[pave_el, course_el, kerb_el, slab_el, pl24],
    )
    m_in.write(str(ifc_inf))

    nat_inf_els = {e.ifc_class: e for e in IFCAdapter([ifc_inf]).extract_elements()}
    step_inf = _run_pure_step_ifc_probe(ifc_inf)
    step_by_cls = {e["ifc_class"]: e for e in step_inf["elements"]}

    true_pave_area = pave_l_m * pave_w_m
    checks.append(
        _num_check(
            check_id="I3.3_IFC43_NATIVE_PAVEMENT_AREA",
            suite="I3",
            seed=seed,
            metric="ifc_pavement_net_area_m2",
            expected=true_pave_area,
            actual=nat_inf_els["IfcPavement"].net_area_m2 if "IfcPavement" in nat_inf_els else 0.0,
            tolerance_pct=1.0,
            severity_if_fail="HIGH",
        )
    )
    checks.append(
        _num_check(
            check_id="I3.3_IFC43_NATIVE_COURSE_AREA",
            suite="I3",
            seed=seed,
            metric="ifc_course_net_area_m2",
            expected=true_pave_area,
            actual=nat_inf_els["IfcCourse"].net_area_m2 if "IfcCourse" in nat_inf_els else 0.0,
            tolerance_pct=1.0,
            severity_if_fail="HIGH",
        )
    )
    step_infra_found = sum(1 for k in ("IfcPavement", "IfcCourse", "IfcKerb") if k in step_by_cls)
    checks.append(
        _bool_check(
            check_id="I3.3_IFC43_PURE_STEP_INFRA_CLASSES",
            suite="I3",
            seed=seed,
            metric="ifc43_infra_classes_extracted",
            expected=3,
            actual=step_infra_found,
            passed=step_infra_found == 3,
            severity_if_fail="BLOCKER",
            details={"missing_classes": [k for k in ("IfcPavement", "IfcCourse", "IfcKerb") if k not in step_by_cls]},
        )
    )
    checks.append(
        _num_check(
            check_id="I3.3_IFC43_PURE_STEP_MM_LARGE_AREA",
            suite="I3",
            seed=seed,
            metric="step_slab_net_area_m2",
            expected=deck_area_m2,
            actual=float(step_by_cls["IfcSlab"]["net_area_m2"]) if "IfcSlab" in step_by_cls else 0.0,
            tolerance_pct=0.5,
            severity_if_fail="BLOCKER",
            details={"note": "Tests _pick_ifc_qty scaling bug when LENGTHUNIT=mm, AREAUNIT=m2, and NetArea>10000m2."},
        )
    )
    checks.append(
        _num_check(
            check_id="I3.3_IFC43_PURE_STEP_MM_THIN_WIDTH",
            suite="I3",
            seed=seed,
            metric="step_plate_width_m",
            expected=0.024,
            actual=float(step_by_cls["IfcPlate"]["width_or_thk_m"]) if "IfcPlate" in step_by_cls else 0.0,
            tolerance_pct=1.0,
            severity_if_fail="HIGH",
            details={"note": "Tests _pick_ifc_qty leaving 24mm unconverted as 24.0m because 24 <= 50."},
        )
    )

    return checks


def run_suite_i4(repo_root: Path) -> list[CheckResult]:
    """Suite I4: Real-world infrastructure & elevation corpus checks."""
    checks: list[CheckResult] = []
    corpus_env = os.environ.get("OPENQTO_REAL_WORLD_CORPUS_DIR", "").strip()
    corpus_dir = Path(corpus_env) if corpus_env else (repo_root / "benchmarks" / "corpus" / "real_world")

    # --- I4.1: 05_bSMART_Infra_Bridge_IFC43.ifc ---
    bridge_path = corpus_dir / "05_bSMART_Infra_Bridge_IFC43.ifc"
    if bridge_path.exists():
        ad_nat = IFCAdapter([bridge_path])
        insp_nat = ad_nat.inspect()
        els_nat = ad_nat.extract_elements()
        step_br = _run_pure_step_ifc_probe(bridge_path)

        nat_count = len(els_nat)
        step_count = int(step_br["total_entities"])
        nat_views = len(insp_nat.views)
        step_views = len(step_br["views"])

        nat_by_cls: dict[str, int] = {}
        for e in els_nat:
            nat_by_cls[e.ifc_class] = nat_by_cls.get(e.ifc_class, 0) + 1
        step_by_cls: dict[str, int] = {}
        for e in step_br["elements"]:
            cls = str(e["ifc_class"])
            step_by_cls[cls] = step_by_cls.get(cls, 0) + 1
        dropped_cls = {k: v - step_by_cls.get(k, 0) for k, v in nat_by_cls.items() if v > step_by_cls.get(k, 0)}

        checks.append(
            _bool_check(
                check_id="I4.1_BRIDGE_IFC43_NATIVE_EXTRACTION",
                suite="I4",
                seed=None,
                metric="native_elements_and_spatial_parts",
                expected="50 elements across 9 bridge/site parts",
                actual=f"{nat_count} elements across {nat_views} spatial parts",
                passed=nat_count == 50 and nat_views >= 8,
                severity_if_fail="HIGH",
                details={
                    "native_by_class": nat_by_cls,
                    "earthworks_fill_vol_m3": round(
                        sum(e.net_volume_m3 for e in els_nat if e.ifc_class == "IfcEarthworksFill"), 4
                    ),
                },
            )
        )
        checks.append(
            _bool_check(
                check_id="I4.1_BRIDGE_IFC43_PURE_STEP_ELEMENT_PARITY",
                suite="I4",
                seed=None,
                metric="step_vs_native_element_count",
                expected=nat_count,
                actual=step_count,
                passed=step_count == nat_count,
                severity_if_fail="BLOCKER",
                details={
                    "dropped_classes": dropped_cls,
                    "lost_earthworks_vol_m3": round(
                        sum(e.net_volume_m3 for e in els_nat if e.ifc_class == "IfcEarthworksFill"), 4
                    ),
                },
            )
        )
        checks.append(
            _bool_check(
                check_id="I4.1_BRIDGE_IFC43_PURE_STEP_SPATIAL_PARTS",
                suite="I4",
                seed=None,
                metric="step_spatial_containers_count",
                expected=nat_views,
                actual=step_views,
                passed=step_views == nat_views,
                severity_if_fail="HIGH",
                details={"step_views": step_br["views"]},
            )
        )

        # Verify IfcSign area vs surface area (signs in bridge model have total_surface reported as net_area!)
        signs = [e for e in els_nat if e.ifc_class == "IfcSign"]
        sign_ratio = (
            sum(e.net_area_m2 for e in signs) / max(1e-9, sum(e.total_surface_area_m2 for e in signs)) if signs else 0.0
        )
        checks.append(
            _bool_check(
                check_id="I4.1_BRIDGE_IFC43_SIGN_NET_VS_SURFACE_AREA",
                suite="I4",
                seed=None,
                metric="ifcsign_single_face_area_not_full_surface",
                expected="< 0.60 * total_surface",
                actual=f"{sign_ratio:.3f} * total_surface (net={sum(e.net_area_m2 for e in signs):.4f} m2)",
                passed=sign_ratio < 0.60,
                severity_if_fail="MEDIUM",
                details={
                    "sign_count": len(signs),
                    "net_area_sum_m2": round(sum(e.net_area_m2 for e in signs), 4),
                    "surface_sum_m2": round(sum(e.total_surface_area_m2 for e in signs), 4),
                },
            )
        )

    # --- I4.2: 13_Commercial_Front_Elevation.dwg ---
    elev_dwg = corpus_dir / "13_Commercial_Front_Elevation.dwg"
    if elev_dwg.exists():
        insp_dwg = DXFAdapter(elev_dwg).inspect()
        insp_dwg_d = insp_dwg.to_dict()
        has_non_plan_dwg = any(d.code == "NON_PLAN_VIEW_DETECTED" for d in insp_dwg.defects)
        checks.append(
            _bool_check(
                check_id="I4.2_COMMERCIAL_ELEV_DWG_NON_PLAN_DETECTED",
                suite="I4",
                seed=None,
                metric="non_plan_view_detected_on_front_elevation_dwg",
                expected=True,
                actual=has_non_plan_dwg,
                passed=has_non_plan_dwg,
                severity_if_fail="HIGH",
                details={"views": [(v.view_id, v.view_type, v.title, v.entity_count) for v in insp_dwg.views]},
            )
        )

        # Verify whether vertical_wall_area is blocked on VIEW_1 of 13_Commercial_Front_Elevation.dwg
        dwg_ext_blocked = False
        try:
            validate_mapping_contract(
                insp_dwg_d,
                _base_mapping(
                    insp_dwg_d,
                    unit_scale_to_m=0.0254,
                    mom_standard="POMI",
                    dispositions={
                        "I-WALL-FULL": {"status": "MAPPED", "measurement_mode": "vertical_wall_area", "height_m": 3.5}
                    },
                    extra={"active_view_ids": ["VIEW_1"]},
                ),
                actual_source_paths=[elev_dwg],
            )
        except EITLGateError:
            dwg_ext_blocked = True
        checks.append(
            _bool_check(
                check_id="I4.2_COMMERCIAL_ELEV_DWG_EXTRUSION_LOCK",
                suite="I4",
                seed=None,
                metric="vertical_wall_area_blocked_on_elevation_dwg",
                expected=True,
                actual=dwg_ext_blocked,
                passed=dwg_ext_blocked,
                severity_if_fail="HIGH",
            )
        )

        # Check duplicate entity-loss conversion warning string bug (dxf_adapter.py:L403)
        conv_warns = list(insp_dwg.conversion_info.get("warnings") or [])
        has_dup_warns = len(conv_warns) != len(set(conv_warns))
        checks.append(
            _bool_check(
                check_id="I4.2_COMMERCIAL_ELEV_DWG_NO_DUPLICATE_WARNINGS",
                suite="I4",
                seed=None,
                metric="duplicate_conversion_warnings_present",
                expected=False,
                actual=has_dup_warns,
                passed=not has_dup_warns,
                severity_if_fail="LOW",
                details={"warnings_count": len(conv_warns), "unique_count": len(set(conv_warns))},
            )
        )

    return checks


def run_benchmark(seeds: list[int], repo_root: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    all_checks: list[CheckResult] = []

    with tempfile.TemporaryDirectory(prefix="qto_eval_infra_facade_") as tmp_s:
        tmp_dir = Path(tmp_s)
        for seed in seeds:
            all_checks.extend(run_suite_i1(seed, tmp_dir))
            all_checks.extend(run_suite_i2(seed, tmp_dir))
            all_checks.extend(run_suite_i3(seed, tmp_dir))
        all_checks.extend(run_suite_i4(repo_root))

    elapsed = round(time.perf_counter() - t0, 3)

    by_suite: dict[str, dict[str, int]] = {}
    for chk in all_checks:
        st = by_suite.setdefault(chk.suite, {"total": 0, "passed": 0, "failed": 0})
        st["total"] += 1
        if chk.passed:
            st["passed"] += 1
        else:
            st["failed"] += 1

    # Aggregate unique check IDs across seeds
    unique_ids: dict[str, dict[str, Any]] = {}
    for chk in all_checks:
        u = unique_ids.setdefault(
            chk.check_id,
            {
                "suite": chk.suite,
                "metric": chk.metric,
                "severity_if_fail": chk.severity_if_fail,
                "runs": 0,
                "passed_runs": 0,
                "failed_runs": 0,
                "max_abs_rel_err_pct": None,
            },
        )
        u["runs"] += 1
        if chk.passed:
            u["passed_runs"] += 1
        else:
            u["failed_runs"] += 1
        if chk.rel_err_pct is not None:
            cur = u["max_abs_rel_err_pct"]
            cand = abs(chk.rel_err_pct)
            u["max_abs_rel_err_pct"] = cand if cur is None else max(cur, cand)

    total = len(all_checks)
    passed = sum(1 for c in all_checks if c.passed)
    failed = total - passed
    unique_passed = sum(1 for v in unique_ids.values() if v["failed_runs"] == 0)
    unique_failed = len(unique_ids) - unique_passed

    return {
        "benchmark": "discipline_6_infra_site_landscape_facade",
        "engine_version": openqto.__version__,
        "seeds": seeds,
        "elapsed_sec": elapsed,
        "summary": {
            "total_checks": total,
            "passed": passed,
            "failed": failed,
            "pass_rate_pct": round((passed / total) * 100.0, 2) if total else 0.0,
            "unique_check_ids": len(unique_ids),
            "unique_passed": unique_passed,
            "unique_failed": unique_failed,
            "by_suite": by_suite,
        },
        "unique_check_summary": unique_ids,
        "checks": [asdict(c) for c in all_checks],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Discipline 6 Infrastructure, Site Works, Landscape & Facade Eval")
    parser.add_argument("--seeds", type=int, default=3, help="Number of randomized seeds to evaluate (default: 3)")
    parser.add_argument("--base-seed", type=int, default=101, help="First deterministic seed (default: 101)")
    parser.add_argument("--repo-root", type=Path, default=None, help="Path to OpenQTO repo root for real-world corpus")
    parser.add_argument("--out", type=Path, default=None, help="Optional JSON output path")
    args = parser.parse_args()

    repo_root = args.repo_root.resolve() if args.repo_root else ENGINE_ROOT
    seeds = [args.base_seed + idx * 101 for idx in range(max(1, args.seeds))]
    report = run_benchmark(seeds=seeds, repo_root=repo_root)

    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2, sort_keys=False) + "\n", encoding="utf-8")

    s = report["summary"]
    print(
        f"Discipline 6 Infra/Facade Eval (OpenQTO v{report['engine_version']}, "
        f"seeds={seeds}, {report['elapsed_sec']}s): "
        f"{s['passed']}/{s['total_checks']} passed ({s['pass_rate_pct']}%), "
        f"{s['unique_passed']}/{s['unique_check_ids']} unique checks passing."
    )
    for suite_k, st in sorted(s["by_suite"].items()):
        print(f"  {suite_k}: {st['passed']}/{st['total']} passed ({st['failed']} failed)")
    print("Failing unique checks:")
    for cid, meta in report["unique_check_summary"].items():
        if meta["failed_runs"] > 0:
            err_s = (
                f" max|rel_err|={meta['max_abs_rel_err_pct']:.3f}%" if meta["max_abs_rel_err_pct"] is not None else ""
            )
            print(f"  [{meta['severity_if_fail']:7s}] {cid}: {meta['failed_runs']}/{meta['runs']} failed{err_s}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
