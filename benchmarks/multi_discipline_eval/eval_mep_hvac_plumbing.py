"""Reproducible randomized eval and benchmark suite for Mechanical/HVAC & Plumbing/Fire Fighting QTO.

Audits OpenQTO v0.0.10 across four suites:
- M1: Randomized Mechanical/HVAC 2D DXF (double-line ducts, MEP blocks + ATTRIB) + Flattened 0-layer PDF.
- M2: Randomized Plumbing & Fire Fighting 2D DXF (piping, sloped drainage/IL, sprinklers, MOM rules) + Flattened PDF.
- M3: Randomized 3D BIM IFC4 (+ IFC2x3 riser) MEP models with/without Qto_*BaseQuantities + pure-Python STEP parity.
- M4: Real-world MEP corpus (IFC4.3 plumbing, IFC4 HVAC, 3-model federated BIM, commercial gas/plumbing DWG).

Run standalone:
    python eval_mep_hvac_plumbing.py --seeds 3 --out results_mep_hvac_plumbing.json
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
import ifcopenshell.geom
import numpy as np
from reportlab.lib.units import mm as rl_mm
from reportlab.pdfgen import canvas as rl_canvas

ENGINE_ROOT = Path(__file__).resolve().parents[2]
if not sys.path or sys.path[0] != str(ENGINE_ROOT):
    sys.path.insert(0, str(ENGINE_ROOT))

import openqto
from openqto.adapters.dxf_adapter import DXFAdapter
from openqto.adapters.ifc_adapter import IFCAdapter
from openqto.adapters.pdf_adapter import PDFAdapter
from openqto.calculator import run_calculation


@dataclass
class CheckResult:
    case_id: str
    suite: str
    seed: int | str
    passed: bool
    metric_name: str
    expected: Any
    actual: Any
    rel_error_pct: float | None = None
    tolerance_pct: float | None = None
    notes: str = ""
    details: dict[str, Any] = field(default_factory=dict)


def _rel_err_pct(actual: float, expected: float) -> float:
    if abs(expected) <= 1e-12:
        return 0.0 if abs(actual) <= 1e-9 else 100.0
    return round(((actual - expected) / abs(expected)) * 100.0, 4)


def _approval_block() -> dict[str, Any]:
    return {
        "status": "APPROVED",
        "mode": "STRICT_EITL",
        "authorized_by": "Benchmark Harness",
        "confirmation_statement": "Confirmed deterministic benchmark ground truth mapping.",
    }


def _build_full_dispositions(
    inspection_dict: dict[str, Any],
    mapped: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Populates 100% of inspected layers/classes so EITL accounting passes cleanly."""
    disps: dict[str, dict[str, Any]] = {}
    for prof in inspection_dict.get("layers_or_classes", []):
        lname = str(prof["name"])
        disps[lname] = mapped.get(lname, {"status": "EXCLUDED", "reason": "Non-target benchmark layer"})
    return disps


def _make_mapping(
    inspection_dict: dict[str, Any],
    mapped: dict[str, dict[str, Any]],
    *,
    unit_scale_to_m: float = 1.0,
    mom_standard: str = "POMI",
    mom_overrides: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "inspection_id": inspection_dict["inspection_id"],
        "source_sha256": inspection_dict["source_sha256"],
        "approval": _approval_block(),
        "unit_scale_to_m": unit_scale_to_m,
        "mom_standard": mom_standard,
        "coding_system": "CSI_MASTERFORMAT",
        "dispositions": _build_full_dispositions(inspection_dict, mapped),
    }
    if mom_overrides:
        payload["mom_overrides"] = mom_overrides
    if extra:
        payload.update(extra)
    return payload


def _group_total(result: Any, layer_or_class: str, mode: str | None = None) -> float:
    total = 0.0
    for grp in result.groups:
        if grp.layer_or_class == layer_or_class and (mode is None or grp.measurement_mode == mode):
            total += float(grp.net_total)
    return round(total, 5)


def _run_pure_step_ifc_subprocess(
    ifc_paths: list[Path],
    mapped: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Runs IFCAdapter.inspect() and run_calculation() in an isolated subprocess with OPENQTO_FORCE_PURE_IFC=1."""
    worker = r"""
import json, os, sys
from pathlib import Path
from openqto.adapters.ifc_adapter import IFCAdapter
from openqto.calculator import run_calculation

payload = json.loads(sys.stdin.read())
paths = [Path(p) for p in payload["paths"]]
mapped = payload["mapped"]
ad = IFCAdapter(paths)
insp = ad.inspect()
insp_dict = insp.to_dict()
els = ad.extract_elements()

disps = {}
for prof in insp_dict.get("layers_or_classes", []):
    name = prof["name"]
    if name in mapped:
        disps[name] = mapped[name]
    else:
        disps[name] = {"status": "EXCLUDED", "reason": "Benchmark non-target"}

mapping = {
    "inspection_id": insp_dict["inspection_id"],
    "source_sha256": insp_dict["source_sha256"],
    "approval": {
        "status": "APPROVED",
        "mode": "STRICT_EITL",
        "authorized_by": "Benchmark Harness",
        "confirmation_statement": "Confirmed deterministic benchmark ground truth mapping.",
    },
    "unit_scale_to_m": 1.0,
    "mom_standard": "POMI",
    "coding_system": "CSI_MASTERFORMAT",
    "dispositions": disps,
}
res = run_calculation(paths, insp_dict, mapping, proofs_dir=None)
out = {
    "converter_used": insp_dict["conversion_info"].get("converter_used"),
    "total_entities": insp_dict["total_entities"],
    "classes": {p["name"]: p["entity_count"] for p in insp_dict["layers_or_classes"]},
    "storeys": [v["title"] for v in insp_dict["views"]],
    "elements": [
        {
            "global_id": e.global_id,
            "ifc_class": e.ifc_class,
            "class_type_key": e.class_type_key,
            "name": e.name,
            "storey": e.storey,
            "length_m": e.length_m,
            "net_area_m2": e.net_area_m2,
            "net_volume_m3": e.net_volume_m3,
            "qto_pset_values": e.qto_pset_values,
            "has_qto_pset": e.has_qto_pset,
        }
        for e in els
    ],
    "groups": [
        {
            "layer_or_class": g.layer_or_class,
            "measurement_mode": g.measurement_mode,
            "unit": g.unit,
            "item_count": g.item_count,
            "net_total": g.net_total,
            "dimension_source": g.dimension_source,
        }
        for g in res.groups
    ],
    "row_dim_sources": sorted({r.dimension_source for r in res.ledger_rows}),
}
print(json.dumps(out))
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ENGINE_ROOT)
    env["OPENQTO_FORCE_PURE_IFC"] = "1"
    proc = subprocess.run(
        [sys.executable, "-c", worker],
        input=json.dumps({"paths": [str(p) for p in ifc_paths], "mapped": mapped}),
        text=True,
        capture_output=True,
        env=env,
        cwd=tempfile.gettempdir(),
        check=True,
    )
    return json.loads(proc.stdout)


# =============================================================================
# SUITE M1: RANDOMIZED MECHANICAL / HVAC 2D DXF + FLATTENED 0-LAYER PDF
# =============================================================================


def _create_m1_hvac_dxf(dxf_path: Path, seed: int) -> dict[str, Any]:
    rng = random.Random(seed)
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6  # Meters
    msp = doc.modelspace()

    for lyr in (
        "M-HVAC-DUCT-SUP",
        "M-HVAC-TRUNK",
        "M-HVAC-CORR-2PAR",
        "M-HVAC-CORR-3PAR",
        "M-HVAC-EQUIP",
        "M-HVAC-ANNO",
    ):
        if lyr not in doc.layers:
            doc.layers.add(lyr)

    msp.add_text("MECHANICAL HVAC PLAN - LEVEL 01", dxfattribs={"layer": "M-HVAC-ANNO", "height": 0.40}).set_placement(
        (0.0, 28.0)
    )

    # 1. Multi-width rectangular GI supply ducts (600mm, 400mm, 300mm) on M-HVAC-DUCT-SUP with closed end caps
    l_600 = round(rng.uniform(8.0, 16.0), 2)
    l_400 = round(rng.uniform(6.0, 14.0), 2)
    l_300 = round(rng.uniform(5.0, 12.0), 2)
    ducts_spec = [
        (0.60, 0.40, l_600, 0.0),
        (0.40, 0.30, l_400, 4.0),
        (0.30, 0.25, l_300, 8.0),
    ]
    for w_m, _h_m, length_m, y0 in ducts_spec:
        msp.add_line((0.0, y0), (length_m, y0), dxfattribs={"layer": "M-HVAC-DUCT-SUP"})
        msp.add_line((0.0, y0 + w_m), (length_m, y0 + w_m), dxfattribs={"layer": "M-HVAC-DUCT-SUP"})
        msp.add_line((0.0, y0), (0.0, y0 + w_m), dxfattribs={"layer": "M-HVAC-DUCT-SUP"})
        msp.add_line((length_m, y0), (length_m, y0 + w_m), dxfattribs={"layer": "M-HVAC-DUCT-SUP"})

    true_multi_cl = round(l_600 + l_400 + l_300, 4)
    true_sheet_area = round(
        2.0 * (0.60 + 0.40) * l_600 + 2.0 * (0.40 + 0.30) * l_400 + 2.0 * (0.30 + 0.25) * l_300,
        4,
    )

    # 2. Large 1000mm AHU main trunk duct on M-HVAC-TRUNK (> 0.85m default max_wall_thickness_m)
    l_trunk = round(rng.uniform(10.0, 18.0), 2)
    y_tr = 12.0
    msp.add_line((0.0, y_tr), (l_trunk, y_tr), dxfattribs={"layer": "M-HVAC-TRUNK"})
    msp.add_line((0.0, y_tr + 1.00), (l_trunk, y_tr + 1.00), dxfattribs={"layer": "M-HVAC-TRUNK"})

    # 3. Two parallel 300mm ducts in corridor with 150mm gap (c2c = 0.45m)
    l_par2 = round(rng.uniform(7.0, 13.0), 2)
    y_p2 = 16.0
    for dy in (0.0, 0.45):
        msp.add_line((0.0, y_p2 + dy), (l_par2, y_p2 + dy), dxfattribs={"layer": "M-HVAC-CORR-2PAR"})
        msp.add_line((0.0, y_p2 + dy + 0.30), (l_par2, y_p2 + dy + 0.30), dxfattribs={"layer": "M-HVAC-CORR-2PAR"})

    # 4. Three parallel 300mm ducts in corridor rack with 300mm gaps (6 uniformly spaced lines)
    l_par3 = round(rng.uniform(7.0, 13.0), 2)
    y_p3 = 20.0
    for dy in (0.0, 0.60, 1.20):
        msp.add_line((0.0, y_p3 + dy), (l_par3, y_p3 + dy), dxfattribs={"layer": "M-HVAC-CORR-3PAR"})
        msp.add_line((0.0, y_p3 + dy + 0.30), (l_par3, y_p3 + dy + 0.30), dxfattribs={"layer": "M-HVAC-CORR-3PAR"})

    # 5. MEP Equipment & Terminal blocks with ATTRIB tags (TAG, CFM, SIZE, SYSTEM)
    block_defs = {
        "DIFFUSER_SQ": (0.6, 0.6),
        "GRILLE_RET": (0.6, 0.3),
        "VAV_BOX": (0.8, 0.5),
        "FCU_UNIT": (1.2, 0.6),
        "AHU_UNIT": (2.4, 1.4),
    }
    for bname, (bw, bh) in block_defs.items():
        blk = doc.blocks.new(name=bname)
        blk.add_lwpolyline([(0, 0), (bw, 0), (bw, bh), (0, bh)], close=True)
        blk.add_line((0, 0), (bw, bh))
        for tag_i, tag_name in enumerate(("TAG", "CFM", "SIZE", "SYSTEM")):
            blk.add_attdef(tag_name, insert=(0.0, -0.25 * (tag_i + 1)), dxfattribs={"height": 0.15})

    counts = {
        "DIFFUSER_SQ": rng.randint(6, 12),
        "GRILLE_RET": rng.randint(4, 8),
        "VAV_BOX": rng.randint(2, 5),
        "FCU_UNIT": rng.randint(2, 4),
        "AHU_UNIT": rng.randint(1, 2),
    }
    expected_attrs: list[dict[str, str]] = []
    cursor_x = 22.0
    for bname, cnt in counts.items():
        for idx in range(1, cnt + 1):
            bx = cursor_x + (idx % 4) * 3.0
            by = (idx // 4) * 3.0
            ins = msp.add_blockref(bname, (bx, by), dxfattribs={"layer": "M-HVAC-EQUIP"})
            size_val = "600x600" if (idx % 2 == 0) else "300x300"
            sys_val = "RETURN" if bname == "GRILLE_RET" else "SUPPLY"
            cfm_val = str(rng.choice([150, 300, 450, 800, 2400]))
            tag_val = f"{bname[:3]}-{idx:02d}"
            attrs = {"TAG": tag_val, "CFM": cfm_val, "SIZE": size_val, "SYSTEM": sys_val}
            ins.add_auto_attribs(attrs)
            expected_attrs.append({"block_name": bname, **attrs})
        cursor_x += 14.0

    # 6. Nested DIFFUSER_SQ inside an XCLIPped ceiling module block (triggers expand_geom=True)
    # Non-uniformly scaled container block with <= 40 primitives triggers _should_expand_block_geometry=True!
    mod_blk = doc.blocks.new(name="CEILING_ZONE_MOD")
    mod_blk.add_lwpolyline([(0, 0), (6, 0), (6, 6), (0, 6)], close=True)
    nested_diff_count = rng.randint(2, 4)
    for ni in range(nested_diff_count):
        n_ins = mod_blk.add_blockref(
            "DIFFUSER_SQ", (1.0 + ni * 1.2, 2.0), dxfattribs={"layer": "M-HVAC-EQUIP"}
        )
        n_ins.add_auto_attribs(
            {"TAG": f"NDIF-{ni + 1:02d}", "CFM": "250", "SIZE": "600x600", "SYSTEM": "SUPPLY"}
        )
    # xscale != yscale (1.05 vs 1.0) with 5 primitives forces _should_expand_block_geometry() -> True
    msp.add_blockref(
        "CEILING_ZONE_MOD",
        (35.0, 20.0),
        dxfattribs={"layer": "M-HVAC-ANNO", "xscale": 1.05, "yscale": 1.0},
    )

    total_counts = dict(counts)
    total_counts["DIFFUSER_SQ"] = total_counts["DIFFUSER_SQ"] + nested_diff_count

    doc.saveas(str(dxf_path))
    return {
        "l_600": l_600,
        "l_400": l_400,
        "l_300": l_300,
        "true_multi_cl": true_multi_cl,
        "true_sheet_area": true_sheet_area,
        "true_trunk_cl": l_trunk,
        "true_par2_cl": round(2.0 * l_par2, 4),
        "true_par3_cl": round(3.0 * l_par3, 4),
        "top_level_counts": counts,
        "total_counts": total_counts,
        "nested_diff_count": nested_diff_count,
        "expected_top_level_attrs": expected_attrs,
    }


def _create_m1_hvac_flattened_pdf(pdf_path: Path, seed: int) -> dict[str, Any]:
    """Creates a flattened 0-layer 1:100 HVAC vector PDF with clean & adversarial color/dash systems."""
    rng = random.Random(seed + 1000)
    # A3 landscape: 420mm x 297mm, scale 1:100 => 1 paper mm = 0.10 m (10mm paper = 1.0 m)
    w_mm, h_mm = 420.0, 297.0
    scale_to_m = 0.1
    c = rl_canvas.Canvas(str(pdf_path), pagesize=(w_mm * rl_mm, h_mm * rl_mm))
    c.setFont("Helvetica-Bold", 11)
    c.setFillColorRGB(0.0, 0.0, 0.0)
    c.drawString(20 * rl_mm, 275 * rl_mm, "MECHANICAL HVAC PLAN - FLATTENED 0-LAYER")
    c.drawString(20 * rl_mm, 265 * rl_mm, "SCALE 1:100")

    # Verified dimension anchors so PDF scale calibration locks onto 1:100
    c.setStrokeColorRGB(0.25, 0.25, 0.25)
    c.setLineWidth(0.20 * rl_mm)
    c.line(30 * rl_mm, 25 * rl_mm, 130 * rl_mm, 25 * rl_mm)  # 100 mm paper = 10.00 m
    c.line(30 * rl_mm, 22 * rl_mm, 30 * rl_mm, 28 * rl_mm)
    c.line(130 * rl_mm, 22 * rl_mm, 130 * rl_mm, 28 * rl_mm)
    c.setFont("Helvetica", 9)
    c.drawString(74 * rl_mm, 27 * rl_mm, "10.00")

    c.line(20 * rl_mm, 40 * rl_mm, 20 * rl_mm, 140 * rl_mm)  # 100 mm paper = 10.00 m
    c.line(17 * rl_mm, 40 * rl_mm, 23 * rl_mm, 40 * rl_mm)
    c.line(17 * rl_mm, 140 * rl_mm, 23 * rl_mm, 140 * rl_mm)
    c.drawString(22 * rl_mm, 88 * rl_mm, "10.00")

    # Cleanly separated 5-cluster HVAC/Fire set (LW=0.35mm)
    l_sup_circ = round(rng.uniform(12.0, 22.0), 2)
    l_ret_circ = round(rng.uniform(10.0, 18.0), 2)
    l_chws = round(rng.uniform(14.0, 24.0), 2)
    l_chwr = round(rng.uniform(14.0, 24.0), 2)
    l_fire = round(rng.uniform(8.0, 16.0), 2)

    def _draw_run(
        x0_mm: float,
        y0_mm: float,
        len_m: float,
        rgb: tuple[float, float, float],
        lw_mm: float,
        dash: list[float] | None,
    ) -> None:
        c.saveState()
        c.setStrokeColorRGB(*rgb)
        c.setLineWidth(lw_mm * rl_mm)
        if dash:
            c.setDash(dash)
        len_paper_mm = len_m / scale_to_m
        # Two-segment L-run totaling exact len_m
        seg1 = len_paper_mm * 0.65
        seg2 = len_paper_mm * 0.35
        p = c.beginPath()
        p.moveTo(x0_mm * rl_mm, y0_mm * rl_mm)
        p.lineTo((x0_mm + seg1) * rl_mm, y0_mm * rl_mm)
        p.lineTo((x0_mm + seg1) * rl_mm, (y0_mm + seg2) * rl_mm)
        c.drawPath(p, stroke=1, fill=0)
        c.restoreState()

    # 1. Supply circular duct: GREEN SOLID LW0.35mm
    _draw_run(40.0, 60.0, l_sup_circ, (0.0, 0.70, 0.0), 0.35, None)
    # 2. Return circular duct: GREEN DASHED LW0.35mm
    _draw_run(40.0, 80.0, l_ret_circ, (0.0, 0.70, 0.0), 0.35, [6, 3])
    # 3. CHWS: BLUE SOLID LW0.35mm
    _draw_run(40.0, 100.0, l_chws, (0.0, 0.0, 0.90), 0.35, None)
    # 4. CHWR: BLUE DASHED LW0.35mm
    _draw_run(40.0, 120.0, l_chwr, (0.0, 0.0, 0.90), 0.35, [6, 3])
    # 5. Fire Fighting: RED SOLID LW0.50mm (distinct LW from adversarial group below)
    _draw_run(40.0, 140.0, l_fire, (0.95, 0.0, 0.0), 0.50, None)

    # Adversarial Trap A: Fire RED (1,0,0) vs Hot Water ORANGE (1,0.45,0) vs Drainage BROWN (0.55,0.27,0.07) at LW0.70mm
    l_trap_red = round(rng.uniform(5.0, 9.0), 2)
    l_trap_orange = round(rng.uniform(5.0, 9.0), 2)
    l_trap_brown = round(rng.uniform(5.0, 9.0), 2)
    _draw_run(220.0, 60.0, l_trap_red, (1.0, 0.0, 0.0), 0.70, None)
    _draw_run(220.0, 80.0, l_trap_orange, (1.0, 0.45, 0.0), 0.70, None)
    _draw_run(220.0, 100.0, l_trap_brown, (0.55, 0.27, 0.07), 0.70, None)

    # Adversarial Trap B: Dash vs Dash-Dot same color & LW (MAGENTA LW0.50mm)
    l_dash1 = round(rng.uniform(5.0, 9.0), 2)
    l_dashdot = round(rng.uniform(5.0, 9.0), 2)
    _draw_run(220.0, 140.0, l_dash1, (0.90, 0.0, 0.90), 0.50, [6, 3])
    _draw_run(220.0, 165.0, l_dashdot, (0.90, 0.0, 0.90), 0.50, [12, 3, 2, 3])

    # Adversarial Trap C: Thin dashed colored MEP line (CYAN LW0.15mm DASHED) -> role check
    l_thin_cyan = round(rng.uniform(6.0, 10.0), 2)
    _draw_run(220.0, 200.0, l_thin_cyan, (0.0, 0.85, 0.85), 0.15, [6, 3])

    c.showPage()
    c.save()

    return {
        "scale_to_m": scale_to_m,
        "l_sup_circ": l_sup_circ,
        "l_ret_circ": l_ret_circ,
        "l_chws": l_chws,
        "l_chwr": l_chwr,
        "l_fire": l_fire,
        "l_trap_red": l_trap_red,
        "l_trap_orange": l_trap_orange,
        "l_trap_brown": l_trap_brown,
        "l_dash1": l_dash1,
        "l_dashdot": l_dashdot,
        "l_thin_cyan": l_thin_cyan,
    }


def _create_extgstate_dash_pdf(pdf_path: Path, length_m: float, scale_to_m: float = 0.1) -> None:
    """Crafts a minimal valid ISO 32000-1 PDF where dash pattern is set via /ExtGState /D (Cairo/Revit style)."""
    w_pt = 420.0 * 72.0 / 25.4
    h_pt = 297.0 * 72.0 / 25.4
    len_pt = (length_m / scale_to_m) * 72.0 / 25.4
    x0_pt = 50.0 * 72.0 / 25.4
    y1_pt = 100.0 * 72.0 / 25.4
    y2_pt = 140.0 * 72.0 / 25.4
    stream = (
        f"BT /F1 12 Tf 40 760 Td (HVAC PLAN SCALE 1:100) Tj ET\n"
        f"0 0 1 RG 1.0 w\n"
        f"{x0_pt:.2f} {y1_pt:.2f} m {x0_pt + len_pt:.2f} {y1_pt:.2f} l S\n"
        f"q /GS1 gs 0 0 1 RG 1.0 w\n"
        f"{x0_pt:.2f} {y2_pt:.2f} m {x0_pt + len_pt:.2f} {y2_pt:.2f} l S Q\n"
    ).encode("ascii")

    objs: list[bytes] = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        (
            f"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 {w_pt:.2f} {h_pt:.2f}] "
            f"/Resources << /Font << /F1 4 0 R >> /ExtGState << /GS1 6 0 R >> >> /Contents 5 0 R >> endobj\n"
        ).encode("ascii"),
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        f"5 0 obj << /Length {len(stream)} >> stream\n".encode("ascii") + stream + b"endstream endobj\n",
        b"6 0 obj << /Type /ExtGState /D [[6 3] 0] /LW 1.0 >> endobj\n",
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objs:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    pdf_path.write_bytes(bytes(buf))


def run_suite_m1(seeds: list[int]) -> list[CheckResult]:
    results: list[CheckResult] = []
    with tempfile.TemporaryDirectory(prefix="eval_m1_") as td:
        tdir = Path(td)
        for seed in seeds:
            # --- M1a + M1b: HVAC DXF ---
            dxf_path = tdir / f"m1_hvac_s{seed}.dxf"
            gt = _create_m1_hvac_dxf(dxf_path, seed)
            ad = DXFAdapter(dxf_path)
            insp = ad.inspect()
            insp_dict = insp.to_dict()
            prof_map = {p.name: p for p in insp.layers_or_classes}

            # Check M1a-1a: inspect() detects 600mm duct width
            sup_prof = prof_map["M-HVAC-DUCT-SUP"]
            detected_600 = any(abs(t - 0.60) <= 0.02 for t in sup_prof.estimated_wall_thicknesses_raw)
            results.append(
                CheckResult(
                    case_id="M1a_inspect_detects_600mm_duct",
                    suite="M1",
                    seed=seed,
                    passed=detected_600,
                    metric_name="detected_600mm_in_inspect",
                    expected=[0.3, 0.4, 0.6],
                    actual=sup_prof.estimated_wall_thicknesses_raw,
                    notes=(
                        f"inspect parallel_pair_ratio={sup_prof.parallel_pair_ratio}; "
                        "dxf_adapter.py:624-628 hardcodes max_thickness_raw=0.50m"
                    ),
                )
            )

            # Calculate default paired_centerline_length (paired_only=False)
            mapping_def = _make_mapping(
                insp_dict,
                {
                    "M-HVAC-DUCT-SUP": {
                        "status": "MAPPED",
                        "measurement_mode": "paired_centerline_length",
                        "title": "GI Supply Ducts (600/400/300)",
                        "code": "23 31 13",
                        "discipline": "Mechanical",
                    },
                    "M-HVAC-TRUNK": {
                        "status": "MAPPED",
                        "measurement_mode": "paired_centerline_length",
                        "title": "GI Trunk Duct 1000mm",
                        "code": "23 31 13.01",
                        "discipline": "Mechanical",
                    },
                    "M-HVAC-CORR-2PAR": {
                        "status": "MAPPED",
                        "measurement_mode": "paired_centerline_length",
                        "title": "Corridor 2 Parallel 300mm Ducts",
                        "code": "23 31 13.02",
                        "discipline": "Mechanical",
                    },
                    "M-HVAC-CORR-3PAR": {
                        "status": "MAPPED",
                        "measurement_mode": "paired_centerline_length",
                        "title": "Corridor 3 Parallel 300mm Ducts",
                        "code": "23 31 13.03",
                        "discipline": "Mechanical",
                    },
                    "M-HVAC-EQUIP": {
                        "status": "MAPPED",
                        "measurement_mode": "block_count",
                        "title": "HVAC Equipment & Terminals",
                        "code": "23 37 13",
                        "discipline": "Mechanical",
                    },
                },
                unit_scale_to_m=1.0,
            )
            res_def = run_calculation([dxf_path], insp_dict, mapping_def, proofs_dir=None)

            # M1a-1b: Multi-width ducts default paired_centerline_length accuracy
            act_multi = _group_total(res_def, "M-HVAC-DUCT-SUP", "paired_centerline_length")
            err_multi = _rel_err_pct(act_multi, gt["true_multi_cl"])
            results.append(
                CheckResult(
                    case_id="M1a_multi_width_duct_cl_default",
                    suite="M1",
                    seed=seed,
                    passed=abs(err_multi) <= 2.0,
                    metric_name="centerline_length_m",
                    expected=gt["true_multi_cl"],
                    actual=act_multi,
                    rel_error_pct=err_multi,
                    tolerance_pct=2.0,
                    notes="Unpaired 300mm/600mm end-caps fail median_thk +/-20% filter in geometry_ops.py:909-916",
                )
            )

            # M1a-1c: Multi-width ducts per-width separation capability
            sup_rows = [r for r in res_def.ledger_rows if r.layer_or_class == "M-HVAC-DUCT-SUP"]
            distinct_widths = sorted({round(r.width_or_thk_m, 2) for r in sup_rows})
            results.append(
                CheckResult(
                    case_id="M1a_multi_width_duct_separation",
                    suite="M1",
                    seed=seed,
                    passed=distinct_widths == [0.3, 0.4, 0.6],
                    metric_name="distinct_output_widths_m",
                    expected=[0.3, 0.4, 0.6],
                    actual=distinct_widths,
                    notes=f"Rows emitted={len(sup_rows)}; calculator.py:2511 collapses all widths to min thickness",
                )
            )

            # M1a-1d: Multi-width ducts paired_only=True centerline accuracy
            mapping_po = _make_mapping(
                insp_dict,
                {
                    "M-HVAC-DUCT-SUP": {
                        "status": "MAPPED",
                        "measurement_mode": "paired_centerline_length",
                        "paired_only": True,
                        "title": "GI Supply Ducts (paired_only)",
                        "code": "23 31 13",
                        "discipline": "Mechanical",
                    }
                },
                unit_scale_to_m=1.0,
            )
            res_po = run_calculation([dxf_path], insp_dict, mapping_po, proofs_dir=None)
            act_po = _group_total(res_po, "M-HVAC-DUCT-SUP", "paired_centerline_length")
            err_po = _rel_err_pct(act_po, gt["true_multi_cl"])
            results.append(
                CheckResult(
                    case_id="M1a_multi_width_duct_cl_paired_only",
                    suite="M1",
                    seed=seed,
                    passed=abs(err_po) <= 1.0,
                    metric_name="centerline_length_m",
                    expected=gt["true_multi_cl"],
                    actual=act_po,
                    rel_error_pct=err_po,
                    tolerance_pct=1.0,
                    notes="paired_only=True accurately strips end-caps when ducts <= 0.85m and isolated",
                )
            )

            # M1a-2: 1000mm AHU main trunk duct default max_wall_thickness_m=0.85
            act_trunk = _group_total(res_def, "M-HVAC-TRUNK", "paired_centerline_length")
            err_trunk = _rel_err_pct(act_trunk, gt["true_trunk_cl"])
            results.append(
                CheckResult(
                    case_id="M1a_trunk_1000mm_default_pairing",
                    suite="M1",
                    seed=seed,
                    passed=abs(err_trunk) <= 2.0,
                    metric_name="centerline_length_m",
                    expected=gt["true_trunk_cl"],
                    actual=act_trunk,
                    rel_error_pct=err_trunk,
                    tolerance_pct=2.0,
                    notes="Default max_wall_thickness_m=0.85m leaves 1000mm trunk unpaired (2x overcount)",
                )
            )

            # M1a-3a: Two parallel 300mm corridor ducts with 150mm gap
            act_par2 = _group_total(res_def, "M-HVAC-CORR-2PAR", "paired_centerline_length")
            err_par2 = _rel_err_pct(act_par2, gt["true_par2_cl"])
            results.append(
                CheckResult(
                    case_id="M1a_two_parallel_ducts_airgap_cavity_collapse",
                    suite="M1",
                    seed=seed,
                    passed=abs(err_par2) <= 2.0,
                    metric_name="centerline_length_m",
                    expected=gt["true_par2_cl"],
                    actual=act_par2,
                    rel_error_pct=err_par2,
                    tolerance_pct=2.0,
                    notes="Stage B pairs 150mm air gap first + Stage C cavity_band erases outer pair (-50%)",
                )
            )

            # M1a-3b: Three parallel 300mm corridor rack ducts (6 evenly spaced lines)
            act_par3 = _group_total(res_def, "M-HVAC-CORR-3PAR", "paired_centerline_length")
            err_par3 = _rel_err_pct(act_par3, gt["true_par3_cl"])
            results.append(
                CheckResult(
                    case_id="M1a_three_parallel_ducts_hatch_false_positive",
                    suite="M1",
                    seed=seed,
                    passed=abs(err_par3) <= 2.0,
                    metric_name="centerline_length_m",
                    expected=gt["true_par3_cl"],
                    actual=act_par3,
                    rel_error_pct=err_par3,
                    tolerance_pct=2.0,
                    notes="Stage A periodic hatch filter rejects all 6 lines -> unpaired 2x overcount (+100%)",
                )
            )

            # M1b-1: Full MEP equipment block counts exact (including nested DIFFUSER_SQ inside ceiling module)
            equip_rows = [r for r in res_def.ledger_rows if r.layer_or_class == "M-HVAC-EQUIP"]
            exp_total = sum(gt["total_counts"].values())
            act_total = len(equip_rows)
            per_blk_actual: dict[str, int] = {}
            for r in equip_rows:
                bn = r.entity_type.replace("BLOCK:", "")
                per_blk_actual[bn] = per_blk_actual.get(bn, 0) + 1
            results.append(
                CheckResult(
                    case_id="M1b_full_mep_block_counts",
                    suite="M1",
                    seed=seed,
                    passed=per_blk_actual == gt["total_counts"],
                    metric_name="block_counts_by_name",
                    expected=gt["total_counts"],
                    actual=per_blk_actual,
                    rel_error_pct=_rel_err_pct(float(act_total), float(exp_total)),
                    tolerance_pct=0.0,
                    notes="Includes nested DIFFUSER_SQ blocks inside the expanded ceiling container block.",
                )
            )

            # M1b-2: Inspection extracts ATTRIB tags (TAG, CFM, SIZE, SYSTEM) for 100% of blocks (incl. nested)
            insp_attrs = insp.intelligence.block_attributes
            insp_attr_tags_ok = (
                len(insp_attrs) == exp_total
                and all({"TAG", "CFM", "SIZE", "SYSTEM"} <= set(a["attributes"].keys()) for a in insp_attrs)
            )
            results.append(
                CheckResult(
                    case_id="M1b_inspect_block_attributes_extraction",
                    suite="M1",
                    seed=seed,
                    passed=insp_attr_tags_ok,
                    metric_name="attributed_block_count",
                    expected=exp_total,
                    actual=len(insp_attrs),
                    rel_error_pct=_rel_err_pct(float(len(insp_attrs)), float(exp_total)),
                    tolerance_pct=0.0,
                )
            )

            # M1b-3: Calculated QTOEntityRow preserves ATTRIB tags (TAG/CFM/SIZE/SYSTEM) for 100% of blocks
            rows_with_attrib = sum(
                1 for r in equip_rows if ("CFM" in r.metadata or "TAG" in r.metadata or "CFM" in r.notes)
            )
            results.append(
                CheckResult(
                    case_id="M1b_calc_ledger_preserves_block_attributes",
                    suite="M1",
                    seed=seed,
                    passed=rows_with_attrib == exp_total,
                    metric_name="ledger_rows_with_attributes",
                    expected=exp_total,
                    actual=rows_with_attrib,
                    rel_error_pct=_rel_err_pct(float(rows_with_attrib), float(exp_total)),
                    tolerance_pct=0.0,
                    notes="Verifies 100% ATTRIB preservation (top-level + nested blocks) into QTOEntityRow metadata/notes.",
                )
            )

            # M1b-4: Nested DIFFUSER_SQ inside expanded ceiling module block counted
            exp_diff_with_nested = gt["total_counts"]["DIFFUSER_SQ"]
            act_diff = per_blk_actual.get("DIFFUSER_SQ", 0)
            results.append(
                CheckResult(
                    case_id="M1b_nested_diffuser_block_counted",
                    suite="M1",
                    seed=seed,
                    passed=act_diff == exp_diff_with_nested,
                    metric_name="diffuser_count_incl_nested",
                    expected=exp_diff_with_nested,
                    actual=act_diff,
                    rel_error_pct=_rel_err_pct(float(act_diff), float(exp_diff_with_nested)),
                    tolerance_pct=0.0,
                    notes="Verifies nested DIFFUSER_SQ sub-blocks inside expanded container block are counted as block_refs.",
                )
            )

            # --- M1c: Flattened 0-Layer HVAC Vector PDF ---
            pdf_path = tdir / f"m1_hvac_flat_s{seed}.pdf"
            pgt = _create_m1_hvac_flattened_pdf(pdf_path, seed)
            pad = PDFAdapter([pdf_path])
            pinsp = pad.inspect()
            pinsp_dict = pinsp.to_dict()
            p_profs = {p.name: p for p in pinsp.layers_or_classes}

            # M1c-1: Clean 5-style HVAC/Fire separation & raw_length accuracy
            expected_clean_styles = {
                "STYLE_GREEN_LW0.35mm_SOLID": pgt["l_sup_circ"],
                "STYLE_GREEN_LW0.35mm_DASHED": pgt["l_ret_circ"],
                "STYLE_BLUE_LW0.35mm_SOLID": pgt["l_chws"],
                "STYLE_BLUE_LW0.35mm_DASHED": pgt["l_chwr"],
                "STYLE_RED_LW0.50mm_SOLID": pgt["l_fire"],
            }
            all_clean_present = all(k in p_profs for k in expected_clean_styles)
            if all_clean_present:
                pmap = _make_mapping(
                    pinsp_dict,
                    {
                        sname: {
                            "status": "MAPPED",
                            "measurement_mode": "raw_length",
                            "title": sname,
                            "code": f"23 {idx:02d} 00",
                            "discipline": "Mechanical",
                        }
                        for idx, sname in enumerate(expected_clean_styles, start=1)
                    },
                    unit_scale_to_m=pgt["scale_to_m"],
                )
                pres = run_calculation([pdf_path], pinsp_dict, pmap, proofs_dir=None)
                style_errs = {
                    sname: _rel_err_pct(_group_total(pres, sname, "raw_length"), exp_len)
                    for sname, exp_len in expected_clean_styles.items()
                }
                max_abs_err = max(abs(v) for v in style_errs.values())
                actual_lens = {s: _group_total(pres, s, "raw_length") for s in expected_clean_styles}
            else:
                style_errs = {}
                max_abs_err = 100.0
                actual_lens = {s: (s in p_profs) for s in expected_clean_styles}

            results.append(
                CheckResult(
                    case_id="M1c_pdf_clean_5style_raw_length_accuracy",
                    suite="M1",
                    seed=seed,
                    passed=all_clean_present and max_abs_err <= 0.5,
                    metric_name="max_rel_error_pct",
                    expected=expected_clean_styles,
                    actual=actual_lens,
                    rel_error_pct=max_abs_err,
                    tolerance_pct=0.5,
                    details={"per_style_rel_err_pct": style_errs},
                )
            )

            # M1c-2: Adversarial color collision (Fire Red vs Hot Water Orange vs Drainage Brown at LW0.70mm)
            lw070_clusters = [name for name in p_profs if "LW0.70mm_SOLID" in name]
            results.append(
                CheckResult(
                    case_id="M1c_pdf_color_separation_red_orange_brown",
                    suite="M1",
                    seed=seed,
                    passed=len(lw070_clusters) == 3,
                    metric_name="distinct_style_clusters",
                    expected=3,
                    actual=len(lw070_clusters),
                    rel_error_pct=_rel_err_pct(float(len(lw070_clusters)), 3.0),
                    tolerance_pct=0.0,
                    notes=f"Clusters={lw070_clusters}; pdf_stream.py:853-876 collapses orange+brown into RED",
                )
            )

            # M1c-3: Adversarial dash pattern collision (DASHED [6 3] vs DASH-DOT [12 3 2 3] on MAGENTA LW0.50mm)
            mag_dash_clusters = [name for name in p_profs if "MAGENTA" in name and "LW0.50mm" in name]
            results.append(
                CheckResult(
                    case_id="M1c_pdf_dash_vs_dashdot_separation",
                    suite="M1",
                    seed=seed,
                    passed=len(mag_dash_clusters) == 2,
                    metric_name="distinct_dash_clusters",
                    expected=2,
                    actual=len(mag_dash_clusters),
                    rel_error_pct=_rel_err_pct(float(len(mag_dash_clusters)), 2.0),
                    tolerance_pct=0.0,
                    notes=f"Clusters={mag_dash_clusters}; pdf_stream.py:899 collapses all dash arrays into DASHED",
                )
            )

            # M1c-4: Thin dashed colored MEP line (CYAN LW0.15mm DASHED) role classification
            cyan_prof = p_profs.get("STYLE_CYAN_LW0.15mm_DASHED")
            cyan_role = cyan_prof.suggested_role if cyan_prof else "MISSING"
            results.append(
                CheckResult(
                    case_id="M1c_pdf_thin_dashed_colored_mep_role",
                    suite="M1",
                    seed=seed,
                    passed=cyan_role == "CANDIDATE_TAKEOFF",
                    metric_name="suggested_role",
                    expected="CANDIDATE_TAKEOFF",
                    actual=cyan_role,
                    notes="pdf_adapter.py:91 classifies any LW0.15mm DASHED (even colored CYAN/BLUE) as ANNOTATION",
                )
            )

            # M1c-5: ExtGState /D dash pattern separation
            egs_pdf = tdir / f"m1_extgstate_s{seed}.pdf"
            _create_extgstate_dash_pdf(egs_pdf, length_m=10.0)
            egs_insp = PDFAdapter([egs_pdf]).inspect()
            egs_blue_clusters = [p.name for p in egs_insp.layers_or_classes if "BLUE" in p.name]
            results.append(
                CheckResult(
                    case_id="M1c_pdf_extgstate_dash_separation",
                    suite="M1",
                    seed=seed,
                    passed=len(egs_blue_clusters) == 2,
                    metric_name="distinct_solid_vs_extgstate_dashed",
                    expected=2,
                    actual=len(egs_blue_clusters),
                    rel_error_pct=_rel_err_pct(float(len(egs_blue_clusters)), 2.0),
                    tolerance_pct=0.0,
                    notes=f"Clusters={egs_blue_clusters}; pdf_stream.py:2180-2191 ignores /D in ExtGState",
                )
            )

    return results


# =============================================================================
# SUITE M2: RANDOMIZED PLUMBING & FIRE FIGHTING 2D DXF + FLATTENED PDF
# =============================================================================


def _create_m2_plumbing_fire_dxf(dxf_path: Path, seed: int) -> dict[str, Any]:
    rng = random.Random(seed + 2000)
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6  # Meters
    msp = doc.modelspace()

    for lyr in (
        "P-CW-SUPPLY",
        "P-HW-SUPPLY",
        "P-SAN-DRAIN",
        "P-SAN-3D-SLOPED",
        "FP-SPRINKLER-MAIN",
        "FP-SPRINKLER-BRANCH",
        "FP-RISER-3D",
        "P-FIXTURES",
        "FP-HEADS",
        "P-ANNO",
    ):
        if lyr not in doc.layers:
            doc.layers.add(lyr)

    msp.add_text("PLUMBING & FIRE FIGHTING PLAN - GROUND FLOOR", dxfattribs={"layer": "P-ANNO", "height": 0.35}).set_placement(
        (0.0, 26.0)
    )

    # 1. Cold & Hot Water Supply 2D polyline runs (with a deliberate collinear overlap on P-CW-SUPPLY)
    cw_seg1 = round(rng.uniform(8.0, 14.0), 2)
    cw_seg2 = round(rng.uniform(4.0, 9.0), 2)
    msp.add_lwpolyline([(0.0, 2.0), (cw_seg1, 2.0), (cw_seg1, 2.0 + cw_seg2)], dxfattribs={"layer": "P-CW-SUPPLY"})
    # Deliberate 3.0m collinear overlap duplicate on P-CW-SUPPLY (must be deduplicated!)
    msp.add_line((2.0, 2.0), (5.0, 2.0), dxfattribs={"layer": "P-CW-SUPPLY"})
    true_cw_len = round(cw_seg1 + cw_seg2, 4)

    hw_seg1 = round(rng.uniform(6.0, 12.0), 2)
    hw_seg2 = round(rng.uniform(3.0, 8.0), 2)
    msp.add_lwpolyline([(0.0, 4.0), (hw_seg1, 4.0), (hw_seg1, 4.0 + hw_seg2)], dxfattribs={"layer": "P-HW-SUPPLY"})
    true_hw_len = round(hw_seg1 + hw_seg2, 4)

    # 2. 2D Sloped Drainage run with Invert Level (IL) annotations
    san_dx = round(rng.uniform(12.0, 22.0), 2)
    msp.add_line((0.0, 8.0), (san_dx, 8.0), dxfattribs={"layer": "P-SAN-DRAIN"})
    il_start = 1.20
    il_end = round(il_start - san_dx * 0.02, 2)  # 2% slope (1:50)
    msp.add_text(f"IL +{il_start:.2f}", dxfattribs={"layer": "P-ANNO", "height": 0.25}).set_placement((0.2, 8.4))
    msp.add_text(f"IL +{il_end:.2f}", dxfattribs={"layer": "P-ANNO", "height": 0.25}).set_placement((san_dx - 1.0, 8.4))
    # Multi-level MTEXT on single callout & manhole callout + negative integer IL
    msp.add_mtext(
        f"SLOPE 1:50\\PIL +{il_start:.2f} -> IL +{il_end:.2f}",
        dxfattribs={"layer": "P-ANNO", "char_height": 0.25, "insert": (san_dx * 0.5, 9.2)},
    )
    msp.add_mtext(
        "MH-01\\PGL +2.50\\PIL +0.65",
        dxfattribs={"layer": "P-ANNO", "char_height": 0.25, "insert": (san_dx + 1.0, 8.5)},
    )
    msp.add_text("IL -1", dxfattribs={"layer": "P-ANNO", "height": 0.25}).set_placement((san_dx + 3.0, 8.5))

    # 3. 3D Sloped drainage pipe + 3D Vertical Fire Riser (Z != 0)
    slope_dx = round(rng.uniform(8.0, 14.0), 2)
    slope_dz = round(rng.uniform(1.5, 3.0), 2)
    msp.add_line((0.0, 12.0, slope_dz), (slope_dx, 12.0, 0.0), dxfattribs={"layer": "P-SAN-3D-SLOPED"})
    true_3d_sloped_len = round(math.hypot(slope_dx, slope_dz), 4)

    riser_h = round(rng.uniform(3.2, 4.5), 2)
    msp.add_line((2.0, 15.0, 0.0), (2.0, 15.0, riser_h), dxfattribs={"layer": "FP-RISER-3D"})
    # Add a tiny reference horizontal stub on a separate check? No, pure vertical riser on FP-RISER-3D!

    # 4. Fire Fighting Main with 0.20m gaps at tee/elbow fittings (tests measure_pipes_over_fittings)
    fp_seg_a = round(rng.uniform(5.0, 9.0), 2)
    fp_seg_b = round(rng.uniform(5.0, 9.0), 2)
    fitting_gap = 0.20
    msp.add_line((0.0, 18.0), (fp_seg_a, 18.0), dxfattribs={"layer": "FP-SPRINKLER-MAIN"})
    msp.add_line(
        (fp_seg_a + fitting_gap, 18.0),
        (fp_seg_a + fitting_gap + fp_seg_b, 18.0),
        dxfattribs={"layer": "FP-SPRINKLER-MAIN"},
    )
    true_fp_net_between_fittings = round(fp_seg_a + fp_seg_b, 4)
    true_fp_over_fittings = round(fp_seg_a + fitting_gap + fp_seg_b, 4)

    fp_branch = round(rng.uniform(6.0, 11.0), 2)
    msp.add_line((fp_seg_a + 0.10, 18.10), (fp_seg_a + 0.10, 18.10 + fp_branch), dxfattribs={"layer": "FP-SPRINKLER-BRANCH"})

    # 5. Sanitary Fixture blocks (WC, WB, FD, SH) + Sprinkler head blocks (SPRINKLER_PEND) + Fitting block
    for bname in ("WC", "WB", "FD", "SH", "SPRINKLER_PEND", "PIPE_TEE"):
        blk = doc.blocks.new(name=bname)
        blk.add_circle((0.0, 0.0), radius=0.18)
        blk.add_line((-0.18, 0.0), (0.18, 0.0))
        blk.add_line((0.0, -0.18), (0.0, 0.18))

    msp.add_blockref("PIPE_TEE", (fp_seg_a + 0.10, 18.0), dxfattribs={"layer": "FP-SPRINKLER-MAIN"})

    fixt_counts = {
        "WC": rng.randint(3, 7),
        "WB": rng.randint(3, 7),
        "FD": rng.randint(2, 6),
        "SH": rng.randint(1, 4),
    }
    fx = 1.0
    for bname, cnt in fixt_counts.items():
        for i in range(cnt):
            msp.add_blockref(bname, (fx + i * 1.5, 22.0), dxfattribs={"layer": "P-FIXTURES"})
        fx += 12.0

    sprinkler_cnt = rng.randint(6, 14)
    for i in range(sprinkler_cnt):
        msp.add_blockref("SPRINKLER_PEND", (1.0 + i * 2.5, 20.0), dxfattribs={"layer": "FP-HEADS"})

    doc.saveas(str(dxf_path))
    return {
        "true_cw_len": true_cw_len,
        "true_hw_len": true_hw_len,
        "true_san_2d_len": san_dx,
        "true_3d_sloped_len": true_3d_sloped_len,
        "true_3d_sloped_xy_proj": slope_dx,
        "true_riser_h": riser_h,
        "true_fp_net_between_fittings": true_fp_net_between_fittings,
        "true_fp_over_fittings": true_fp_over_fittings,
        "true_fp_branch": fp_branch,
        "fixt_counts": fixt_counts,
        "sprinkler_cnt": sprinkler_cnt,
        "il_start": il_start,
        "il_end": il_end,
    }


def _create_m2_plumbing_fire_pdf(pdf_path: Path, seed: int) -> dict[str, Any]:
    """Creates a flattened 1:100 Plumbing & Fire Fighting PDF with pipes + multi-stroke sprinkler symbols."""
    rng = random.Random(seed + 2500)
    w_mm, h_mm = 420.0, 297.0
    scale_to_m = 0.1
    c = rl_canvas.Canvas(str(pdf_path), pagesize=(w_mm * rl_mm, h_mm * rl_mm))
    c.setFont("Helvetica-Bold", 11)
    c.drawString(20 * rl_mm, 275 * rl_mm, "PLUMBING & FIRE FIGHTING PLAN")
    c.drawString(20 * rl_mm, 265 * rl_mm, "SCALE 1:100")

    # Verified dim anchors
    c.setStrokeColorRGB(0.25, 0.25, 0.25)
    c.setLineWidth(0.20 * rl_mm)
    c.line(30 * rl_mm, 25 * rl_mm, 130 * rl_mm, 25 * rl_mm)
    c.line(30 * rl_mm, 22 * rl_mm, 30 * rl_mm, 28 * rl_mm)
    c.line(130 * rl_mm, 22 * rl_mm, 130 * rl_mm, 28 * rl_mm)
    c.setFont("Helvetica", 9)
    c.drawString(74 * rl_mm, 27 * rl_mm, "10.00")
    c.line(20 * rl_mm, 40 * rl_mm, 20 * rl_mm, 140 * rl_mm)
    c.line(17 * rl_mm, 40 * rl_mm, 23 * rl_mm, 40 * rl_mm)
    c.line(17 * rl_mm, 140 * rl_mm, 23 * rl_mm, 140 * rl_mm)
    c.drawString(22 * rl_mm, 88 * rl_mm, "10.00")

    l_cw = round(rng.uniform(10.0, 18.0), 2)
    l_ff = round(rng.uniform(12.0, 20.0), 2)
    l_san = round(rng.uniform(9.0, 16.0), 2)

    def _pipe(y_mm: float, length_m: float, rgb: tuple[float, float, float], lw_mm: float) -> None:
        c.saveState()
        c.setStrokeColorRGB(*rgb)
        c.setLineWidth(lw_mm * rl_mm)
        c.line(40 * rl_mm, y_mm * rl_mm, (40.0 + length_m / scale_to_m) * rl_mm, y_mm * rl_mm)
        c.restoreState()

    _pipe(70.0, l_cw, (0.0, 0.0, 0.9), 0.35)
    _pipe(100.0, l_ff, (0.95, 0.0, 0.0), 0.50)
    _pipe(130.0, l_san, (0.0, 0.65, 0.0), 0.35)

    # Vector sprinkler head symbols: circle + 2 crosshairs = 3 vector strokes each (MAGENTA LW0.25mm)
    spr_cnt = rng.randint(5, 9)
    c.saveState()
    c.setStrokeColorRGB(0.85, 0.0, 0.85)
    c.setLineWidth(0.25 * rl_mm)
    for i in range(spr_cnt):
        cx = 50.0 + i * 25.0
        cy = 180.0
        r = 2.0
        c.circle(cx * rl_mm, cy * rl_mm, r * rl_mm, stroke=1, fill=0)
        c.line((cx - r) * rl_mm, cy * rl_mm, (cx + r) * rl_mm, cy * rl_mm)
        c.line(cx * rl_mm, (cy - r) * rl_mm, cx * rl_mm, (cy + r) * rl_mm)
    c.restoreState()

    c.showPage()
    c.save()
    return {"scale_to_m": scale_to_m, "l_cw": l_cw, "l_ff": l_ff, "l_san": l_san, "spr_cnt": spr_cnt}


def run_suite_m2(seeds: list[int]) -> list[CheckResult]:
    results: list[CheckResult] = []
    with tempfile.TemporaryDirectory(prefix="eval_m2_") as td:
        tdir = Path(td)
        for seed in seeds:
            dxf_path = tdir / f"m2_plumb_fire_s{seed}.dxf"
            gt = _create_m2_plumbing_fire_dxf(dxf_path, seed)
            ad = DXFAdapter(dxf_path)
            insp = ad.inspect()
            insp_dict = insp.to_dict()
            insp_layers = {p.name for p in insp.layers_or_classes}

            mapped_base: dict[str, dict[str, Any]] = {
                "P-CW-SUPPLY": {
                    "status": "MAPPED",
                    "measurement_mode": "raw_length",
                    "title": "Cold Water Supply Pipe",
                    "code": "22 11 16",
                    "discipline": "Plumbing",
                },
                "P-HW-SUPPLY": {
                    "status": "MAPPED",
                    "measurement_mode": "raw_length",
                    "title": "Hot Water Supply Pipe",
                    "code": "22 11 16.01",
                    "discipline": "Plumbing",
                },
                "P-SAN-DRAIN": {
                    "status": "MAPPED",
                    "measurement_mode": "raw_length",
                    "title": "Sanitary Drainage Pipe 2D",
                    "code": "22 13 16",
                    "discipline": "Plumbing",
                },
                "P-SAN-3D-SLOPED": {
                    "status": "MAPPED",
                    "measurement_mode": "raw_length",
                    "title": "Sloped 3D Drainage Pipe",
                    "code": "22 13 16.01",
                    "discipline": "Plumbing",
                },
                "FP-SPRINKLER-MAIN": {
                    "status": "MAPPED",
                    "measurement_mode": "raw_length",
                    "title": "Fire Sprinkler Main Pipe",
                    "code": "21 13 13",
                    "discipline": "Fire Protection",
                },
                "FP-SPRINKLER-BRANCH": {
                    "status": "MAPPED",
                    "measurement_mode": "raw_length",
                    "title": "Fire Sprinkler Branch Pipe",
                    "code": "21 13 13.01",
                    "discipline": "Fire Protection",
                },
                "P-FIXTURES": {
                    "status": "MAPPED",
                    "measurement_mode": "block_count",
                    "title": "Sanitary Fixtures",
                    "code": "22 40 00",
                    "discipline": "Plumbing",
                },
                "FP-HEADS": {
                    "status": "MAPPED",
                    "measurement_mode": "block_count",
                    "title": "Sprinkler Heads",
                    "code": "21 13 13.02",
                    "discipline": "Fire Protection",
                },
            }
            if "FP-RISER-3D" in insp_layers:
                mapped_base["FP-RISER-3D"] = {
                    "status": "MAPPED",
                    "measurement_mode": "raw_length",
                    "title": "3D Vertical Fire Riser",
                    "code": "21 13 13.03",
                    "discipline": "Fire Protection",
                }

            # Run with measure_pipes_over_fittings=True (POMI default)
            map_over = _make_mapping(insp_dict, mapped_base, unit_scale_to_m=1.0, mom_standard="POMI")
            res_over = run_calculation([dxf_path], insp_dict, map_over, proofs_dir=None)

            # Run with measure_pipes_over_fittings=False
            map_net = _make_mapping(
                insp_dict,
                mapped_base,
                unit_scale_to_m=1.0,
                mom_standard="POMI",
                mom_overrides={"measure_pipes_over_fittings": False},
            )
            res_net = run_calculation([dxf_path], insp_dict, map_net, proofs_dir=None)

            # M2a-1: Cold water raw_length + overlap deduplication accuracy
            act_cw = _group_total(res_over, "P-CW-SUPPLY", "raw_length")
            err_cw = _rel_err_pct(act_cw, gt["true_cw_len"])
            results.append(
                CheckResult(
                    case_id="M2a_cw_pipe_dedup_length",
                    suite="M2",
                    seed=seed,
                    passed=abs(err_cw) <= 0.5,
                    metric_name="length_m",
                    expected=gt["true_cw_len"],
                    actual=act_cw,
                    rel_error_pct=err_cw,
                    tolerance_pct=0.5,
                    notes="Includes 3.0m collinear overlap deduplication",
                )
            )

            # M2a-2: Hot water & 2D drainage & Fire branch accuracy
            act_hw = _group_total(res_over, "P-HW-SUPPLY", "raw_length")
            act_san2d = _group_total(res_over, "P-SAN-DRAIN", "raw_length")
            act_fp_br = _group_total(res_over, "FP-SPRINKLER-BRANCH", "raw_length")
            max_pipe_err = max(
                abs(_rel_err_pct(act_hw, gt["true_hw_len"])),
                abs(_rel_err_pct(act_san2d, gt["true_san_2d_len"])),
                abs(_rel_err_pct(act_fp_br, gt["true_fp_branch"])),
            )
            results.append(
                CheckResult(
                    case_id="M2a_hw_drain_fp_branch_lengths",
                    suite="M2",
                    seed=seed,
                    passed=max_pipe_err <= 0.5,
                    metric_name="max_rel_error_pct",
                    expected={"hw": gt["true_hw_len"], "san2d": gt["true_san_2d_len"], "fp_br": gt["true_fp_branch"]},
                    actual={"hw": act_hw, "san2d": act_san2d, "fp_br": act_fp_br},
                    rel_error_pct=max_pipe_err,
                    tolerance_pct=0.5,
                )
            )

            # M2a-3: 3D Sloped drainage pipe true 3D length (not 2D XY projection)
            act_3d_sloped = _group_total(res_over, "P-SAN-3D-SLOPED", "raw_length")
            err_3d_sloped = _rel_err_pct(act_3d_sloped, gt["true_3d_sloped_len"])
            results.append(
                CheckResult(
                    case_id="M2a_3d_sloped_drainage_pipe_length",
                    suite="M2",
                    seed=seed,
                    passed=abs(err_3d_sloped) <= 0.5,
                    metric_name="sloped_3d_length_m",
                    expected=gt["true_3d_sloped_len"],
                    actual=act_3d_sloped,
                    rel_error_pct=err_3d_sloped,
                    tolerance_pct=0.5,
                    notes=(
                        f"XY projection={gt['true_3d_sloped_xy_proj']}m; "
                        "geometry_ops.py:227-235 drops LINE Z coordinates"
                    ),
                )
            )

            # M2a-4: 3D Vertical Fire Riser in DXF
            act_riser = _group_total(res_over, "FP-RISER-3D", "raw_length")
            err_riser = _rel_err_pct(act_riser, gt["true_riser_h"])
            results.append(
                CheckResult(
                    case_id="M2a_3d_vertical_fire_riser_dxf",
                    suite="M2",
                    seed=seed,
                    passed=abs(err_riser) <= 0.5,
                    metric_name="vertical_riser_length_m",
                    expected=gt["true_riser_h"],
                    actual=act_riser,
                    rel_error_pct=err_riser,
                    tolerance_pct=0.5,
                    notes="geometry_ops.py:233-235 discards vertical 3D LINE (2D dist=0 <= 1e-9 -> returns None)",
                )
            )

            # M2a-5: Invert Level (IL) spot-level extraction (single + multi-level MTEXT + negative integer)
            spot_lvs = insp.intelligence.spot_levels
            il_vals = sorted(lv.elevation_value for lv in spot_lvs if lv.level_tag == "IL")
            # Expected 6 IL values: il_start, il_end (single texts), il_start, il_end (arrow MTEXT), 0.65 (MH-01), -1.0
            expected_il_count = 6
            has_mh_il = any(abs(lv.elevation_value - 0.65) < 1e-3 and lv.level_tag == "IL" for lv in spot_lvs)
            has_neg_int_il = any(abs(lv.elevation_value - (-1.0)) < 1e-3 and lv.level_tag == "IL" for lv in spot_lvs)
            results.append(
                CheckResult(
                    case_id="M2a_invert_level_il_extraction",
                    suite="M2",
                    seed=seed,
                    passed=len(il_vals) == expected_il_count and has_mh_il and has_neg_int_il,
                    metric_name="extracted_il_count",
                    expected=expected_il_count,
                    actual=len(il_vals),
                    rel_error_pct=_rel_err_pct(float(len(il_vals)), float(expected_il_count)),
                    tolerance_pct=0.0,
                    notes=(
                        f"Extracted ILs={il_vals}, has_MH_IL_0.65={has_mh_il}, has_IL_neg1={has_neg_int_il}; "
                        "intelligence.py:614 break drops 2nd level in MTEXT & regex misses integer 'IL -1'"
                    ),
                )
            )

            # M2a-6: Sanitary fixtures (WC, WB, FD, SH) + Sprinkler heads exact block counts
            fixt_rows = [r for r in res_over.ledger_rows if r.layer_or_class == "P-FIXTURES"]
            fixt_actual: dict[str, int] = {}
            for r in fixt_rows:
                bn = r.entity_type.replace("BLOCK:", "")
                fixt_actual[bn] = fixt_actual.get(bn, 0) + 1
            spr_actual = int(_group_total(res_over, "FP-HEADS", "block_count"))
            results.append(
                CheckResult(
                    case_id="M2a_sanitary_and_sprinkler_block_counts",
                    suite="M2",
                    seed=seed,
                    passed=(fixt_actual == gt["fixt_counts"] and spr_actual == gt["sprinkler_cnt"]),
                    metric_name="fixture_and_sprinkler_counts",
                    expected={**gt["fixt_counts"], "SPRINKLER_PEND": gt["sprinkler_cnt"]},
                    actual={**fixt_actual, "SPRINKLER_PEND": spr_actual},
                    rel_error_pct=_rel_err_pct(
                        float(sum(fixt_actual.values()) + spr_actual),
                        float(sum(gt["fixt_counts"].values()) + gt["sprinkler_cnt"]),
                    ),
                    tolerance_pct=0.0,
                )
            )

            # M2a-7: MOM measure_pipes_over_fittings behavior (True vs False)
            len_over = _group_total(res_over, "FP-SPRINKLER-MAIN", "raw_length")
            len_net = _group_total(res_net, "FP-SPRINKLER-MAIN", "raw_length")
            # Under measure_pipes_over_fittings=True, expected length should include the 0.20m fitting bridge;
            # under False, it should remain net between fittings (so len_over != len_net and len_over == over_fittings).
            mom_enforced = abs(len_over - gt["true_fp_over_fittings"]) <= 0.02 and abs(len_over - len_net) >= 0.10
            results.append(
                CheckResult(
                    case_id="M2a_mom_measure_pipes_over_fittings",
                    suite="M2",
                    seed=seed,
                    passed=mom_enforced,
                    metric_name="pipe_length_over_fittings_m",
                    expected={"over_true": gt["true_fp_over_fittings"], "over_false": gt["true_fp_net_between_fittings"]},
                    actual={"over_true": len_over, "over_false": len_net},
                    rel_error_pct=_rel_err_pct(len_over, gt["true_fp_over_fittings"]),
                    tolerance_pct=0.5,
                    notes="mom_rules.py defines measure_pipes_over_fittings but calculator.py never references it (dead config)",
                )
            )

            # --- M2b: Flattened 0-Layer Plumbing & Fire PDF ---
            pdf_path = tdir / f"m2_plumb_fire_s{seed}.pdf"
            pgt = _create_m2_plumbing_fire_pdf(pdf_path, seed)
            pad = PDFAdapter([pdf_path])
            pinsp = pad.inspect()
            pinsp_dict = pinsp.to_dict()
            p_profs = {p.name: p for p in pinsp.layers_or_classes}

            pipe_styles = {
                "STYLE_BLUE_LW0.35mm_SOLID": pgt["l_cw"],
                "STYLE_RED_LW0.50mm_SOLID": pgt["l_ff"],
                "STYLE_GREEN_LW0.35mm_SOLID": pgt["l_san"],
            }
            spr_style = "STYLE_MAGENTA_LW0.25mm_SOLID"
            pmapped: dict[str, dict[str, Any]] = {
                sname: {
                    "status": "MAPPED",
                    "measurement_mode": "raw_length",
                    "title": sname,
                    "code": f"22 {idx:02d} 00",
                    "discipline": "Plumbing",
                }
                for idx, sname in enumerate(pipe_styles, start=1)
                if sname in p_profs
            }
            if spr_style in p_profs:
                pmapped[spr_style] = {
                    "status": "MAPPED",
                    "measurement_mode": "entity_count",
                    "title": "Sprinkler Heads (Flattened PDF)",
                    "code": "21 13 13",
                    "discipline": "Fire Protection",
                }
            pres = run_calculation([pdf_path], pinsp_dict, _make_mapping(pinsp_dict, pmapped, unit_scale_to_m=pgt["scale_to_m"]), proofs_dir=None)

            act_pdf_pipes = {s: _group_total(pres, s, "raw_length") for s in pipe_styles}
            max_pdf_pipe_err = max(abs(_rel_err_pct(act_pdf_pipes[s], exp)) for s, exp in pipe_styles.items())
            results.append(
                CheckResult(
                    case_id="M2b_pdf_plumbing_fire_pipe_lengths",
                    suite="M2",
                    seed=seed,
                    passed=max_pdf_pipe_err <= 0.5,
                    metric_name="max_rel_error_pct",
                    expected=pipe_styles,
                    actual=act_pdf_pipes,
                    rel_error_pct=max_pdf_pipe_err,
                    tolerance_pct=0.5,
                )
            )

            act_spr_pdf = int(_group_total(pres, spr_style, "entity_count"))
            err_spr_pdf = _rel_err_pct(float(act_spr_pdf), float(pgt["spr_cnt"]))
            results.append(
                CheckResult(
                    case_id="M2b_pdf_flattened_sprinkler_symbol_count",
                    suite="M2",
                    seed=seed,
                    passed=act_spr_pdf == pgt["spr_cnt"],
                    metric_name="sprinkler_head_count",
                    expected=pgt["spr_cnt"],
                    actual=act_spr_pdf,
                    rel_error_pct=err_spr_pdf,
                    tolerance_pct=0.0,
                    notes=(
                        "v0.1.0 architectural roadmap metric: flattened non-electrical PDFs do not yet cluster "
                        "multi-stroke sprinkler symbols into single symbol instances (3-stroke sprinkler counts 3x)."
                    ),
                )
            )

    return results


# =============================================================================
# SUITE M3: RANDOMIZED 3D BIM IFC4 (+ IFC2x3 RISER) MEP + STEP FALLBACK PARITY
# =============================================================================


def _create_m3_ifc4_mep(
    ifc_path: Path,
    seed: int,
    *,
    with_qto: bool,
) -> dict[str, Any]:
    rng = random.Random(seed + 3000)
    m = ifcopenshell.api.run("project.create_file", version="IFC4")
    proj = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcProject", name=f"MEP_BIM_S{seed}")
    ifcopenshell.api.run("unit.assign_unit", m, length={"is_metric": True, "raw": "METERS"})
    ctx = ifcopenshell.api.run("context.add_context", m, context_type="Model")
    body = ifcopenshell.api.run(
        "context.add_context",
        m,
        context_type="Model",
        context_identifier="Body",
        target_view="MODEL_VIEW",
        parent=ctx,
    )
    site = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcSite", name="Site")
    bldg = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcBuilding", name="Bldg")
    storey = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcBuildingStorey", name="Level 01")
    storey.Elevation = 0.0
    ifcopenshell.api.run("aggregate.assign_object", m, relating_object=proj, products=[site])
    ifcopenshell.api.run("aggregate.assign_object", m, relating_object=site, products=[bldg])
    ifcopenshell.api.run("aggregate.assign_object", m, relating_object=bldg, products=[storey])

    def _place_rect_extrusion(
        el: Any,
        origin_xyz: tuple[float, float, float],
        axis_dir: tuple[float, float, float],
        ref_dir: tuple[float, float, float],
        prof_x: float,
        prof_y: float,
        depth: float,
    ) -> None:
        prof = m.createIfcRectangleProfileDef("AREA", None, None, prof_x, prof_y)
        ax = m.createIfcAxis2Placement3D(
            m.createIfcCartesianPoint(origin_xyz),
            m.createIfcDirection(axis_dir),
            m.createIfcDirection(ref_dir),
        )
        solid = m.createIfcExtrudedAreaSolid(prof, ax, m.createIfcDirection((0.0, 0.0, 1.0)), depth)
        rep = m.createIfcShapeRepresentation(body, "Body", "SweptSolid", [solid])
        el.Representation = m.createIfcProductDefinitionShape(None, None, [rep])

    def _place_hollow_circle_extrusion(
        el: Any,
        origin_xyz: tuple[float, float, float],
        axis_dir: tuple[float, float, float],
        ref_dir: tuple[float, float, float],
        radius: float,
        wall_thk: float,
        depth: float,
    ) -> None:
        prof = m.createIfcCircleHollowProfileDef("AREA", None, None, radius, wall_thk)
        ax = m.createIfcAxis2Placement3D(
            m.createIfcCartesianPoint(origin_xyz),
            m.createIfcDirection(axis_dir),
            m.createIfcDirection(ref_dir),
        )
        solid = m.createIfcExtrudedAreaSolid(prof, ax, m.createIfcDirection((0.0, 0.0, 1.0)), depth)
        rep = m.createIfcShapeRepresentation(body, "Body", "SweptSolid", [solid])
        el.Representation = m.createIfcProductDefinitionShape(None, None, [rep])

    def _place_curved_swept_pipe(
        el: Any,
        origin_xyz: tuple[float, float, float],
        radius_outer: float,
        bend_radius: float,
    ) -> float:
        # 90-degree circular arc polyline (32 segments) swept with IfcSweptDiskSolid
        pts = [
            (
                origin_xyz[0] + bend_radius * math.cos(a),
                origin_xyz[1] + bend_radius * math.sin(a),
                origin_xyz[2],
            )
            for a in np.linspace(0.0, math.pi * 0.5, 33)
        ]
        ifc_pts = [m.createIfcCartesianPoint(tuple(float(c) for c in p)) for p in pts]
        curve = m.createIfcPolyline(ifc_pts)
        solid = m.createIfcSweptDiskSolid(curve, radius_outer, None, None, None)
        rep = m.createIfcShapeRepresentation(body, "Body", "SweptSolid", [solid])
        el.Representation = m.createIfcProductDefinitionShape(None, None, [rep])
        return round(0.5 * math.pi * bend_radius, 5)

    # 1. Straight rectangular GI ducts (IfcDuctSegment::GI_Rect_600x400)
    n_ducts = rng.randint(2, 4)
    duct_lens: list[float] = []
    duct_outer_areas: list[float] = []
    duct_weights: list[float] = []
    for i in range(n_ducts):
        dl = round(rng.uniform(2.5, 6.0), 2)
        d = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcDuctSegment", name=f"GI_Rect_600x400:{i + 1}")
        d.ObjectType = "GI_Rect_600x400"
        ifcopenshell.api.run("spatial.assign_container", m, relating_structure=storey, products=[d])
        _place_rect_extrusion(d, (0.0, i * 2.0, 3.0), (1.0, 0.0, 0.0), (0.0, 0.0, 1.0), 0.60, 0.40, dl)
        oa = round(2.0 * (0.60 + 0.40) * dl, 5)
        wt = round(oa * 7.85, 3)  # ~1.0mm GI sheet
        duct_lens.append(dl)
        duct_outer_areas.append(oa)
        duct_weights.append(wt)
        if with_qto:
            q = ifcopenshell.api.run("pset.add_qto", m, product=d, name="Qto_DuctSegmentBaseQuantities")
            ifcopenshell.api.run(
                "pset.edit_qto", m, qto=q, properties={"Length": dl, "OuterSurfaceArea": oa, "GrossWeight": wt}
            )

    # 2. Short wide rectangular GI duct spool (W=1.20m, H=0.60m, L=0.50m -> W > L trap!)
    spool_l = 0.50
    spool_w = 1.20
    spool_h = 0.60
    spool_oa = round(2.0 * (spool_w + spool_h) * spool_l, 5)
    spool = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcDuctSegment", name="GI_Plenum_Spool")
    spool.ObjectType = "GI_Plenum_Spool"
    ifcopenshell.api.run("spatial.assign_container", m, relating_structure=storey, products=[spool])
    _place_rect_extrusion(spool, (10.0, 0.0, 3.0), (1.0, 0.0, 0.0), (0.0, 0.0, 1.0), spool_w, spool_h, spool_l)
    if with_qto:
        q = ifcopenshell.api.run("pset.add_qto", m, product=spool, name="Qto_DuctSegmentBaseQuantities")
        ifcopenshell.api.run(
            "pset.edit_qto",
            m,
            qto=q,
            properties={"Length": spool_l, "OuterSurfaceArea": spool_oa, "GrossWeight": 14.13},
        )

    # 3. Straight hollow circular pipes (IfcPipeSegment::CHW_DN150_Hollow)
    n_pipes = rng.randint(2, 4)
    pipe_lens: list[float] = []
    pipe_outer_areas: list[float] = []
    pipe_r = 0.084  # DN150 OD=168mm
    pipe_wt = 0.007
    for i in range(n_pipes):
        pl = round(rng.uniform(3.0, 6.5), 2)
        p = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcPipeSegment", name=f"CHW_DN150_Hollow:{i + 1}")
        p.ObjectType = "CHW_DN150_Hollow"
        ifcopenshell.api.run("spatial.assign_container", m, relating_structure=storey, products=[p])
        _place_hollow_circle_extrusion(p, (0.0, 10.0 + i * 1.5, 2.8), (1.0, 0.0, 0.0), (0.0, 0.0, 1.0), pipe_r, pipe_wt, pl)
        poa = round(2.0 * math.pi * pipe_r * pl, 5)
        pipe_lens.append(pl)
        pipe_outer_areas.append(poa)
        if with_qto:
            q = ifcopenshell.api.run("pset.add_qto", m, product=p, name="Qto_PipeSegmentBaseQuantities")
            ifcopenshell.api.run(
                "pset.edit_qto",
                m,
                qto=q,
                properties={"Length": pl, "OuterSurfaceArea": poa, "GrossWeight": round(pl * 28.2, 3)},
            )

    # 4. Curved 90-degree bent pipe segment (IfcPipeSegment::CHW_Bent_90deg)
    bend_r = round(rng.uniform(1.4, 2.2), 2)
    bent_p = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcPipeSegment", name="CHW_Bent_90deg")
    bent_p.ObjectType = "CHW_Bent_90deg"
    ifcopenshell.api.run("spatial.assign_container", m, relating_structure=storey, products=[bent_p])
    bent_arc_len = _place_curved_swept_pipe(bent_p, (10.0, 10.0, 2.8), 0.06, bend_r)
    bent_oa = round(2.0 * math.pi * 0.06 * bent_arc_len, 5)
    if with_qto:
        q = ifcopenshell.api.run("pset.add_qto", m, product=bent_p, name="Qto_PipeSegmentBaseQuantities")
        ifcopenshell.api.run(
            "pset.edit_qto", m, qto=q, properties={"Length": bent_arc_len, "OuterSurfaceArea": bent_oa, "GrossWeight": 32.0}
        )

    # 5. Terminals & Fittings (core STEP-supported classes)
    core_counts = {
        "IfcAirTerminal": rng.randint(3, 6),
        "IfcFireSuppressionTerminal": rng.randint(4, 8),
        "IfcSanitaryTerminal": rng.randint(2, 5),
        "IfcDuctFitting": rng.randint(2, 4),
        "IfcPipeFitting": rng.randint(2, 5),
    }
    cx = 0.0
    for cls_name, cnt in core_counts.items():
        for i in range(cnt):
            el = ifcopenshell.api.run("root.create_entity", m, ifc_class=cls_name, name=f"{cls_name}_Std:{i + 1}")
            el.ObjectType = f"{cls_name}_Std"
            ifcopenshell.api.run("spatial.assign_container", m, relating_structure=storey, products=[el])
            _place_rect_extrusion(el, (cx + i * 1.5, 20.0, 2.6), (0.0, 0.0, 1.0), (1.0, 0.0, 0.0), 0.4, 0.4, 0.25)
        cx += 15.0

    # 6. Extended IFC4 MEP classes missing from _ifc_step_fallback.py
    ext_classes = [
        "IfcUnitaryEquipment",
        "IfcAirTerminalBox",
        "IfcDamper",
        "IfcWasteTerminal",
        "IfcDistributionChamberElement",
    ]
    for idx, cls_name in enumerate(ext_classes):
        el = ifcopenshell.api.run("root.create_entity", m, ifc_class=cls_name, name=f"{cls_name}_Unit")
        el.ObjectType = f"{cls_name}_Unit"
        ifcopenshell.api.run("spatial.assign_container", m, relating_structure=storey, products=[el])
        _place_rect_extrusion(el, (idx * 2.5, 26.0, 2.5), (0.0, 0.0, 1.0), (1.0, 0.0, 0.0), 0.8, 0.6, 0.5)

    m.write(str(ifc_path))
    return {
        "true_duct_len": round(sum(duct_lens), 4),
        "true_duct_outer_area": round(sum(duct_outer_areas), 4),
        "true_duct_weight": round(sum(duct_weights), 3),
        "true_spool_len": spool_l,
        "true_spool_width": spool_w,
        "true_pipe_len": round(sum(pipe_lens), 4),
        "true_pipe_outer_area": round(sum(pipe_outer_areas), 4),
        "true_bent_len": bent_arc_len,
        "core_counts": core_counts,
        "ext_classes": ext_classes,
    }


def _create_m3_unit_and_ifc2x3_traps(tdir: Path, seed: int) -> dict[str, Any]:
    """Creates (a) Millimeter IFC4 with 40mm fitting, (b) Imperial Foot IFC4 pipe, (c) IFC2x3 IfcFlowSegment riser."""
    rng = random.Random(seed + 3500)

    # (a) Millimeter IFC4 with short 40mm pipe offset (val <= 50 triggers STEP fallback bug)
    mm_path = tdir / f"m3_mm_s{seed}.ifc"
    m_mm = ifcopenshell.api.run("project.create_file", version="IFC4")
    p_mm = ifcopenshell.api.run("root.create_entity", m_mm, ifc_class="IfcProject", name="MM_MEP")
    ifcopenshell.api.run("unit.assign_unit", m_mm, length={"is_metric": True, "raw": "MILLIMETERS"})
    st_mm = ifcopenshell.api.run("root.create_entity", m_mm, ifc_class="IfcBuildingStorey", name="L1")
    st_mm.Elevation = 0.0
    ifcopenshell.api.run("aggregate.assign_object", m_mm, relating_object=p_mm, products=[st_mm])
    short_mm = round(rng.uniform(35.0, 48.0), 1)  # 0.035..0.048 m, <= 50.0!
    pf = ifcopenshell.api.run("root.create_entity", m_mm, ifc_class="IfcPipeFitting", name="DN40_Nipple")
    pf.ObjectType = "DN40_Nipple"
    ifcopenshell.api.run("spatial.assign_container", m_mm, relating_structure=st_mm, products=[pf])
    q_mm = ifcopenshell.api.run("pset.add_qto", m_mm, product=pf, name="Qto_PipeFittingBaseQuantities")
    ifcopenshell.api.run("pset.edit_qto", m_mm, qto=q_mm, properties={"Length": short_mm})
    m_mm.write(str(mm_path))

    # (b) Imperial Foot IFC4 pipe (e.g., 20 ft = 6.096 m)
    ft_path = tdir / f"m3_ft_s{seed}.ifc"
    m_ft = ifcopenshell.api.run("project.create_file", version="IFC4")
    p_ft = ifcopenshell.api.run("root.create_entity", m_ft, ifc_class="IfcProject", name="FT_MEP")
    ifcopenshell.api.run("unit.assign_unit", m_ft, length={"is_metric": False, "raw": "FEET"})
    st_ft = ifcopenshell.api.run("root.create_entity", m_ft, ifc_class="IfcBuildingStorey", name="L1")
    st_ft.Elevation = 0.0
    ifcopenshell.api.run("aggregate.assign_object", m_ft, relating_object=p_ft, products=[st_ft])
    len_ft = round(rng.uniform(15.0, 30.0), 1)
    ps = ifcopenshell.api.run("root.create_entity", m_ft, ifc_class="IfcPipeSegment", name="CW_Main_FT")
    ps.ObjectType = "CW_Main_FT"
    ifcopenshell.api.run("spatial.assign_container", m_ft, relating_structure=st_ft, products=[ps])
    q_ft = ifcopenshell.api.run("pset.add_qto", m_ft, product=ps, name="Qto_PipeSegmentBaseQuantities")
    ifcopenshell.api.run("pset.edit_qto", m_ft, qto=q_ft, properties={"Length": len_ft})
    m_ft.write(str(ft_path))

    # (c) IFC2x3 IfcFlowSegment vertical fire riser (D=0.15m, H=3.60m)
    v23_path = tdir / f"m3_ifc2x3_riser_s{seed}.ifc"
    m23 = ifcopenshell.api.run("project.create_file", version="IFC2X3")
    person = ifcopenshell.api.run("owner.add_person", m23, identification="bench", family_name="Benchmark")
    org = ifcopenshell.api.run("owner.add_organisation", m23, identification="org", name="BenchmarkOrg")
    p_org = ifcopenshell.api.run("owner.add_person_and_organisation", m23, person=person, organisation=org)
    app = ifcopenshell.api.run("owner.add_application", m23)
    ifcopenshell.api.owner.settings.get_user = lambda _f: p_org  # type: ignore[assignment]
    ifcopenshell.api.owner.settings.get_application = lambda _f: app  # type: ignore[assignment]
    p23 = ifcopenshell.api.run("root.create_entity", m23, ifc_class="IfcProject", name="IFC2X3_MEP")
    ifcopenshell.api.run("unit.assign_unit", m23, length={"is_metric": True, "raw": "METERS"})
    ctx23 = ifcopenshell.api.run("context.add_context", m23, context_type="Model")
    body23 = ifcopenshell.api.run(
        "context.add_context",
        m23,
        context_type="Model",
        context_identifier="Body",
        target_view="MODEL_VIEW",
        parent=ctx23,
    )
    site23 = ifcopenshell.api.run("root.create_entity", m23, ifc_class="IfcSite", name="Site")
    bldg23 = ifcopenshell.api.run("root.create_entity", m23, ifc_class="IfcBuilding", name="Bldg")
    st23 = ifcopenshell.api.run("root.create_entity", m23, ifc_class="IfcBuildingStorey", name="Level 01")
    st23.Elevation = 0.0
    ifcopenshell.api.run("aggregate.assign_object", m23, relating_object=p23, products=[site23])
    ifcopenshell.api.run("aggregate.assign_object", m23, relating_object=site23, products=[bldg23])
    ifcopenshell.api.run("aggregate.assign_object", m23, relating_object=bldg23, products=[st23])

    riser_h = round(rng.uniform(3.2, 4.4), 2)
    riser_d = 0.15
    riser = ifcopenshell.api.run("root.create_entity", m23, ifc_class="IfcFlowSegment", name="FP_Vertical_Riser")
    riser.ObjectType = "FP_Vertical_Riser"
    ifcopenshell.api.run("spatial.assign_container", m23, relating_structure=st23, products=[riser])
    pos2d = m23.createIfcAxis2Placement2D(
        m23.createIfcCartesianPoint((0.0, 0.0)),
        m23.createIfcDirection((1.0, 0.0)),
    )
    cprof = m23.createIfcCircleProfileDef("AREA", None, pos2d, riser_d * 0.5)
    cax = m23.createIfcAxis2Placement3D(
        m23.createIfcCartesianPoint((0.0, 0.0, 0.0)),
        m23.createIfcDirection((0.0, 0.0, 1.0)),
        m23.createIfcDirection((1.0, 0.0, 0.0)),
    )
    csolid = m23.createIfcExtrudedAreaSolid(cprof, cax, m23.createIfcDirection((0.0, 0.0, 1.0)), riser_h)
    crep = m23.createIfcShapeRepresentation(body23, "Body", "SweptSolid", [csolid])
    riser.Representation = m23.createIfcProductDefinitionShape(None, None, [crep])
    m23.write(str(v23_path))

    return {
        "mm_path": mm_path,
        "true_short_m": round(short_mm * 0.001, 5),
        "ft_path": ft_path,
        "true_ft_in_m": round(len_ft * 0.3048, 4),
        "v23_path": v23_path,
        "true_riser_h": riser_h,
        "riser_d": riser_d,
    }


def run_suite_m3(seeds: list[int]) -> list[CheckResult]:
    results: list[CheckResult] = []
    with tempfile.TemporaryDirectory(prefix="eval_m3_") as td:
        tdir = Path(td)
        for seed in seeds:
            # --- M3a: IFC4 WITH Qto_*BaseQuantities ---
            ifc_qto = tdir / f"m3_mep_qto_s{seed}.ifc"
            gt = _create_m3_ifc4_mep(ifc_qto, seed, with_qto=True)

            ad_q = IFCAdapter([ifc_qto])
            insp_q = ad_q.inspect()
            insp_q_dict = insp_q.to_dict()
            els_q = ad_q.extract_elements()

            mapped_len = {
                "IfcDuctSegment::GI_Rect_600x400": {
                    "status": "MAPPED",
                    "measurement_mode": "ifc_length",
                    "title": "GI Rect Duct Length",
                    "code": "23 31 13",
                    "discipline": "Mechanical",
                },
                "IfcDuctSegment::GI_Plenum_Spool": {
                    "status": "MAPPED",
                    "measurement_mode": "ifc_length",
                    "title": "GI Plenum Spool Length",
                    "code": "23 31 13.01",
                    "discipline": "Mechanical",
                },
                "IfcPipeSegment::CHW_DN150_Hollow": {
                    "status": "MAPPED",
                    "measurement_mode": "ifc_length",
                    "title": "CHW DN150 Pipe Length",
                    "code": "23 21 13",
                    "discipline": "Mechanical",
                },
                "IfcPipeSegment::CHW_Bent_90deg": {
                    "status": "MAPPED",
                    "measurement_mode": "ifc_length",
                    "title": "CHW 90-deg Bent Pipe Length",
                    "code": "23 21 13.01",
                    "discipline": "Mechanical",
                },
                **{
                    f"{cls}::{cls}_Std": {
                        "status": "MAPPED",
                        "measurement_mode": "ifc_count",
                        "title": cls,
                        "code": "23 37 00",
                        "discipline": "Mechanical",
                    }
                    for cls in gt["core_counts"]
                },
            }
            res_len = run_calculation([ifc_qto], insp_q_dict, _make_mapping(insp_q_dict, mapped_len), proofs_dir=None)

            mapped_area = {
                "IfcDuctSegment::GI_Rect_600x400": {
                    "status": "MAPPED",
                    "measurement_mode": "ifc_net_area",
                    "title": "GI Rect Duct Outer Surface Area",
                    "code": "23 31 13.A",
                    "discipline": "Mechanical",
                },
                "IfcPipeSegment::CHW_DN150_Hollow": {
                    "status": "MAPPED",
                    "measurement_mode": "ifc_net_area",
                    "title": "CHW DN150 Pipe Outer Surface Area",
                    "code": "23 21 13.A",
                    "discipline": "Mechanical",
                },
            }
            res_area = run_calculation([ifc_qto], insp_q_dict, _make_mapping(insp_q_dict, mapped_area), proofs_dir=None)

            # M3a-1: Straight rectangular duct & straight pipe ifc_length accuracy (native)
            act_duct_l = _group_total(res_len, "IfcDuctSegment::GI_Rect_600x400", "ifc_length")
            act_pipe_l = _group_total(res_len, "IfcPipeSegment::CHW_DN150_Hollow", "ifc_length")
            max_straight_err = max(
                abs(_rel_err_pct(act_duct_l, gt["true_duct_len"])),
                abs(_rel_err_pct(act_pipe_l, gt["true_pipe_len"])),
            )
            results.append(
                CheckResult(
                    case_id="M3a_native_straight_duct_pipe_length",
                    suite="M3",
                    seed=seed,
                    passed=max_straight_err <= 0.5,
                    metric_name="max_rel_error_pct",
                    expected={"duct_m": gt["true_duct_len"], "pipe_m": gt["true_pipe_len"]},
                    actual={"duct_m": act_duct_l, "pipe_m": act_pipe_l},
                    rel_error_pct=max_straight_err,
                    tolerance_pct=0.5,
                )
            )

            # M3a-2: Short wide duct spool length (W=1.20m > L=0.50m) even WITH Qto.Length=0.50
            act_spool_l = _group_total(res_len, "IfcDuctSegment::GI_Plenum_Spool", "ifc_length")
            err_spool = _rel_err_pct(act_spool_l, gt["true_spool_len"])
            results.append(
                CheckResult(
                    case_id="M3a_native_short_wide_duct_spool_length",
                    suite="M3",
                    seed=seed,
                    passed=abs(err_spool) <= 1.0,
                    metric_name="spool_length_m",
                    expected=gt["true_spool_len"],
                    actual=act_spool_l,
                    rel_error_pct=err_spool,
                    tolerance_pct=1.0,
                    notes="ifc_adapter.py:180-185 PCA picks width 1.20m over length 0.50m and ignores Qto.Length (+140%)",
                )
            )

            # M3a-3: Curved 90-deg bent pipe length (PCA chord vs true arc length)
            act_bent_l = _group_total(res_len, "IfcPipeSegment::CHW_Bent_90deg", "ifc_length")
            err_bent = _rel_err_pct(act_bent_l, gt["true_bent_len"])
            results.append(
                CheckResult(
                    case_id="M3a_native_curved_90deg_pipe_length",
                    suite="M3",
                    seed=seed,
                    passed=abs(err_bent) <= 2.0,
                    metric_name="curved_pipe_length_m",
                    expected=gt["true_bent_len"],
                    actual=act_bent_l,
                    rel_error_pct=err_bent,
                    tolerance_pct=2.0,
                    notes="ifc_adapter.py:180-185 PCA projects curved sweep onto chord instead of centerline arc length",
                )
            )

            # M3a-4: Solid rect duct & hollow pipe outer surface area vs ifc_net_area (native)
            act_duct_a = _group_total(res_area, "IfcDuctSegment::GI_Rect_600x400", "ifc_net_area")
            act_pipe_a = _group_total(res_area, "IfcPipeSegment::CHW_DN150_Hollow", "ifc_net_area")
            err_duct_a = _rel_err_pct(act_duct_a, gt["true_duct_outer_area"])
            err_pipe_a = _rel_err_pct(act_pipe_a, gt["true_pipe_outer_area"])
            results.append(
                CheckResult(
                    case_id="M3a_native_duct_pipe_outer_surface_area",
                    suite="M3",
                    seed=seed,
                    passed=abs(err_duct_a) <= 2.0 and abs(err_pipe_a) <= 2.0,
                    metric_name="outer_surface_area_m2",
                    expected={"duct_m2": gt["true_duct_outer_area"], "hollow_pipe_m2": gt["true_pipe_outer_area"]},
                    actual={"duct_m2": act_duct_a, "hollow_pipe_m2": act_pipe_a},
                    rel_error_pct=max(abs(err_duct_a), abs(err_pipe_a)),
                    tolerance_pct=2.0,
                    notes=(
                        f"duct_err={err_duct_a:+.2f}% (end-caps), hollow_pipe_err={err_pipe_a:+.2f}% (inner bore+caps); "
                        "ifc_adapter.py:191 sets net_area=total_surface and ignores Qto.OuterSurfaceArea"
                    ),
                )
            )

            # M3a-5: GrossWeight extraction in native ifc_adapter._extract_qto_psets
            duct_els_native = [e for e in els_q if e.class_type_key == "IfcDuctSegment::GI_Rect_600x400"]
            has_weight_native = all("GrossWeight" in e.qto_pset_values for e in duct_els_native)
            results.append(
                CheckResult(
                    case_id="M3a_native_qto_gross_weight_extracted",
                    suite="M3",
                    seed=seed,
                    passed=has_weight_native,
                    metric_name="gross_weight_present_in_qto_dict",
                    expected=True,
                    actual=has_weight_native,
                    notes="ifc_adapter.py:245 omits 'weight'/'mass' from _extract_qto_psets filter",
                )
            )

            # M3a-6: Core MEP terminals & fittings count (native)
            act_core_counts = {
                cls: int(_group_total(res_len, f"{cls}::{cls}_Std", "ifc_count")) for cls in gt["core_counts"]
            }
            results.append(
                CheckResult(
                    case_id="M3a_native_mep_terminal_fitting_counts",
                    suite="M3",
                    seed=seed,
                    passed=act_core_counts == gt["core_counts"],
                    metric_name="terminal_and_fitting_counts",
                    expected=gt["core_counts"],
                    actual=act_core_counts,
                    rel_error_pct=0.0 if act_core_counts == gt["core_counts"] else 100.0,
                    tolerance_pct=0.0,
                )
            )

            # --- M3a STEP Fallback Parity (OPENQTO_FORCE_PURE_IFC=1) ---
            step_len_out = _run_pure_step_ifc_subprocess([ifc_qto], mapped_len)
            step_area_out = _run_pure_step_ifc_subprocess([ifc_qto], mapped_area)

            step_duct_l = sum(
                g["net_total"] for g in step_len_out["groups"] if g["layer_or_class"] == "IfcDuctSegment::GI_Rect_600x400"
            )
            step_spool_l = sum(
                g["net_total"] for g in step_len_out["groups"] if g["layer_or_class"] == "IfcDuctSegment::GI_Plenum_Spool"
            )
            step_duct_a = sum(
                g["net_total"] for g in step_area_out["groups"] if g["layer_or_class"] == "IfcDuctSegment::GI_Rect_600x400"
            )
            step_pipe_a = sum(
                g["net_total"] for g in step_area_out["groups"] if g["layer_or_class"] == "IfcPipeSegment::CHW_DN150_Hollow"
            )
            step_ext_found = [
                cls for cls in gt["ext_classes"] if f"{cls}::{cls}_Unit" in step_len_out["classes"]
            ]

            results.append(
                CheckResult(
                    case_id="M3a_step_fallback_qto_length_parity",
                    suite="M3",
                    seed=seed,
                    passed=(
                        abs(_rel_err_pct(step_duct_l, gt["true_duct_len"])) <= 0.5
                        and abs(_rel_err_pct(step_spool_l, gt["true_spool_len"])) <= 0.5
                    ),
                    metric_name="step_qto_length_m",
                    expected={"duct_m": gt["true_duct_len"], "spool_m": gt["true_spool_len"]},
                    actual={"duct_m": round(step_duct_l, 4), "spool_m": round(step_spool_l, 4)},
                    rel_error_pct=max(
                        abs(_rel_err_pct(step_duct_l, gt["true_duct_len"])),
                        abs(_rel_err_pct(step_spool_l, gt["true_spool_len"])),
                    ),
                    tolerance_pct=0.5,
                    notes="STEP reads Qto.Length accurately when meters and Qto present",
                )
            )

            results.append(
                CheckResult(
                    case_id="M3a_step_fallback_outer_surface_area_parity",
                    suite="M3",
                    seed=seed,
                    passed=(
                        abs(_rel_err_pct(step_duct_a, gt["true_duct_outer_area"])) <= 1.0
                        and abs(_rel_err_pct(step_pipe_a, gt["true_pipe_outer_area"])) <= 1.0
                    ),
                    metric_name="step_outer_surface_area_m2",
                    expected={"duct_m2": gt["true_duct_outer_area"], "pipe_m2": gt["true_pipe_outer_area"]},
                    actual={"duct_m2": round(step_duct_a, 4), "pipe_m2": round(step_pipe_a, 4)},
                    rel_error_pct=_rel_err_pct(step_duct_a, gt["true_duct_outer_area"]),
                    tolerance_pct=1.0,
                    notes="_ifc_step_fallback.py:396-400 omits 'outersurfacearea' -> 0.0 m2 (-100% loss)",
                )
            )

            results.append(
                CheckResult(
                    case_id="M3a_step_fallback_extended_mep_classes",
                    suite="M3",
                    seed=seed,
                    passed=len(step_ext_found) == len(gt["ext_classes"]),
                    metric_name="extended_mep_classes_extracted",
                    expected=gt["ext_classes"],
                    actual=step_ext_found,
                    rel_error_pct=_rel_err_pct(float(len(step_ext_found)), float(len(gt["ext_classes"]))),
                    tolerance_pct=0.0,
                    notes="_ifc_step_fallback.py:16-84 omits IfcUnitaryEquipment, IfcAirTerminalBox, IfcDamper, IfcWasteTerminal, IfcDistributionChamberElement",
                )
            )

            step_dim_srcs = step_len_out.get("row_dim_sources", [])
            honest_dim_src = all("ifcopenshell" not in s.lower() and "brep" not in s.lower() for s in step_dim_srcs)
            results.append(
                CheckResult(
                    case_id="M3a_step_fallback_provenance_honesty",
                    suite="M3",
                    seed=seed,
                    passed=honest_dim_src and bool(step_dim_srcs),
                    metric_name="dimension_source_label",
                    expected="Pure-Python STEP Fallback (Qto_*BaseQuantities)",
                    actual=step_dim_srcs,
                    notes="calculator.py:4750 hardcodes '3D BRep Mesh (ifcopenshell.geom)' even under OPENQTO_FORCE_PURE_IFC=1",
                )
            )

            # --- M3b: IFC4 WITHOUT Qto_*BaseQuantities (BRep Geometry Fallback vs STEP) ---
            ifc_noqto = tdir / f"m3_mep_noqto_s{seed}.ifc"
            gt_nq = _create_m3_ifc4_mep(ifc_noqto, seed, with_qto=False)
            ad_nq = IFCAdapter([ifc_noqto])
            insp_nq = ad_nq.inspect()
            insp_nq_dict = insp_nq.to_dict()
            res_nq_len = run_calculation([ifc_noqto], insp_nq_dict, _make_mapping(insp_nq_dict, mapped_len), proofs_dir=None)

            nq_duct_l = _group_total(res_nq_len, "IfcDuctSegment::GI_Rect_600x400", "ifc_length")
            nq_pipe_l = _group_total(res_nq_len, "IfcPipeSegment::CHW_DN150_Hollow", "ifc_length")
            results.append(
                CheckResult(
                    case_id="M3b_native_noqto_straight_brep_length",
                    suite="M3",
                    seed=seed,
                    passed=max(
                        abs(_rel_err_pct(nq_duct_l, gt_nq["true_duct_len"])),
                        abs(_rel_err_pct(nq_pipe_l, gt_nq["true_pipe_len"])),
                    )
                    <= 0.5,
                    metric_name="noqto_straight_length_m",
                    expected={"duct_m": gt_nq["true_duct_len"], "pipe_m": gt_nq["true_pipe_len"]},
                    actual={"duct_m": nq_duct_l, "pipe_m": nq_pipe_l},
                    rel_error_pct=max(
                        abs(_rel_err_pct(nq_duct_l, gt_nq["true_duct_len"])),
                        abs(_rel_err_pct(nq_pipe_l, gt_nq["true_pipe_len"])),
                    ),
                    tolerance_pct=0.5,
                )
            )

            step_nq_out = _run_pure_step_ifc_subprocess([ifc_noqto], mapped_len)
            step_nq_duct_l = sum(
                g["net_total"] for g in step_nq_out["groups"] if g["layer_or_class"] == "IfcDuctSegment::GI_Rect_600x400"
            )
            results.append(
                CheckResult(
                    case_id="M3b_step_noqto_extrusion_length_fallback",
                    suite="M3",
                    seed=seed,
                    passed=abs(_rel_err_pct(step_nq_duct_l, gt_nq["true_duct_len"])) <= 1.0,
                    metric_name="step_noqto_duct_length_m",
                    expected=gt_nq["true_duct_len"],
                    actual=round(step_nq_duct_l, 4),
                    rel_error_pct=_rel_err_pct(step_nq_duct_l, gt_nq["true_duct_len"]),
                    tolerance_pct=1.0,
                    notes="_ifc_step_fallback.py does not parse IfcExtrudedAreaSolid.Depth -> returns 0.0 m (-100%)",
                )
            )

            # --- M3c: Unit Scaling Traps (MM <= 50, Imperial Feet) & IFC2x3 IfcFlowSegment Vertical Riser ---
            traps = _create_m3_unit_and_ifc2x3_traps(tdir, seed)

            step_mm = _run_pure_step_ifc_subprocess(
                [traps["mm_path"]],
                {
                    "IfcPipeFitting::DN40_Nipple": {
                        "status": "MAPPED",
                        "measurement_mode": "ifc_length",
                        "title": "DN40 Nipple",
                        "code": "22 11 16",
                        "discipline": "Plumbing",
                    }
                },
            )
            act_mm_m = sum(g["net_total"] for g in step_mm["groups"])
            err_mm = _rel_err_pct(act_mm_m, traps["true_short_m"])
            results.append(
                CheckResult(
                    case_id="M3c_step_mm_short_fitting_unit_scaling",
                    suite="M3",
                    seed=seed,
                    passed=abs(err_mm) <= 1.0,
                    metric_name="short_fitting_length_m",
                    expected=traps["true_short_m"],
                    actual=round(act_mm_m, 4),
                    rel_error_pct=err_mm,
                    tolerance_pct=1.0,
                    notes="_ifc_step_fallback.py:352 skips mm->m scaling when val <= 50.0 (1000x overcount)",
                )
            )

            step_ft = _run_pure_step_ifc_subprocess(
                [traps["ft_path"]],
                {
                    "IfcPipeSegment::CW_Main_FT": {
                        "status": "MAPPED",
                        "measurement_mode": "ifc_length",
                        "title": "CW Main FT",
                        "code": "22 11 16",
                        "discipline": "Plumbing",
                    }
                },
            )
            act_ft_m = sum(g["net_total"] for g in step_ft["groups"])
            err_ft = _rel_err_pct(act_ft_m, traps["true_ft_in_m"])
            results.append(
                CheckResult(
                    case_id="M3c_step_imperial_feet_unit_scaling",
                    suite="M3",
                    seed=seed,
                    passed=abs(err_ft) <= 1.0,
                    metric_name="pipe_length_m",
                    expected=traps["true_ft_in_m"],
                    actual=round(act_ft_m, 4),
                    rel_error_pct=err_ft,
                    tolerance_pct=1.0,
                    notes="_ifc_step_fallback.py:352 checks l_scale < 0.05; FOOT (0.3048) never converted (+228%)",
                )
            )

            ad23 = IFCAdapter([traps["v23_path"]])
            insp23 = ad23.inspect().to_dict()
            res23 = run_calculation(
                [traps["v23_path"]],
                insp23,
                _make_mapping(
                    insp23,
                    {
                        "IfcFlowSegment::FP_Vertical_Riser": {
                            "status": "MAPPED",
                            "measurement_mode": "ifc_length",
                            "title": "IFC2x3 Vertical Fire Riser",
                            "code": "21 13 13",
                            "discipline": "Fire Protection",
                        }
                    },
                ),
                proofs_dir=None,
            )
            act_v23_l = _group_total(res23, "IfcFlowSegment::FP_Vertical_Riser", "ifc_length")
            err_v23 = _rel_err_pct(act_v23_l, traps["true_riser_h"])
            results.append(
                CheckResult(
                    case_id="M3c_native_ifc2x3_flowsegment_vertical_riser",
                    suite="M3",
                    seed=seed,
                    passed=abs(err_v23) <= 1.0,
                    metric_name="vertical_riser_length_m",
                    expected=traps["true_riser_h"],
                    actual=act_v23_l,
                    rel_error_pct=err_v23,
                    tolerance_pct=1.0,
                    notes="ifc_adapter.py:177 misses 'flowsegment' -> else branch returns 2D XY diameter (~0.15m) instead of height",
                )
            )

    return results


# =============================================================================
# SUITE M4: REAL-WORLD MEP CORPUS CHECKS
# =============================================================================


def _compute_true_outer_lateral_area(ifc_path: Path, ifc_class: str) -> tuple[int, float, float]:
    """Computes exact outer lateral surface area & 3D PCA length across all instances of ifc_class."""
    model = ifcopenshell.open(str(ifc_path))
    settings = ifcopenshell.geom.settings()
    settings.set(settings.USE_WORLD_COORDS, True)
    outer_lat_sum = 0.0
    len_sum = 0.0
    els = model.by_type(ifc_class)
    for el in els:
        shape = ifcopenshell.geom.create_shape(settings, el)
        v = np.asarray(shape.geometry.verts, dtype=np.float64).reshape(-1, 3)
        f = np.asarray(shape.geometry.faces, dtype=np.int32).reshape(-1, 3)
        v0, v1, v2 = v[f[:, 0]], v[f[:, 1]], v[f[:, 2]]
        cross = np.cross(v1 - v0, v2 - v0)
        norms_len = np.linalg.norm(cross, axis=1)
        areas = 0.5 * norms_len
        valid = norms_len > 1e-12
        normals = np.zeros_like(cross)
        normals[valid] = cross[valid] / norms_len[valid, None]
        vc = v - v.mean(axis=0)
        ev, evec = np.linalg.eigh(np.cov(vc, rowvar=False))
        order = np.argsort(ev)[::-1]
        evec = evec[:, order]
        axis = evec[:, 0]
        proj = vc @ evec
        len_sum += float(proj[:, 0].max() - proj[:, 0].min())
        end_mask = np.abs(normals @ axis) > 0.7
        lat_mask = ~end_mask
        tri_c = (v0 + v1 + v2) / 3.0 - v.mean(axis=0)
        tri_c_perp = tri_c - np.outer(tri_c @ axis, axis)
        rad_dot = np.einsum("ij,ij->i", tri_c_perp, normals)
        outer_lat_sum += float(areas[lat_mask & (rad_dot > 0)].sum())
    return len(els), round(len_sum, 4), round(outer_lat_sum, 4)


def run_suite_m4(corpus_dir: Path, *, skip_dwg: bool = False) -> list[CheckResult]:
    results: list[CheckResult] = []

    # 1. 06_bSMART_Infra_Plumbing_IFC43.ifc
    f06 = corpus_dir / "06_bSMART_Infra_Plumbing_IFC43.ifc"
    n_pipes_06, gt_len_06, gt_outer_06 = _compute_true_outer_lateral_area(f06, "IfcPipeSegment")
    ad06 = IFCAdapter([f06])
    insp06 = ad06.inspect()
    insp06_dict = insp06.to_dict()
    res06_len = run_calculation(
        [f06],
        insp06_dict,
        _make_mapping(
            insp06_dict,
            {
                "IfcPipeSegment::sewer pipe": {
                    "status": "MAPPED",
                    "measurement_mode": "ifc_length",
                    "title": "Sewer Pipe Length",
                    "code": "33 31 00",
                    "discipline": "Plumbing",
                },
                "IfcDistributionChamberElement::sewer manhole": {
                    "status": "MAPPED",
                    "measurement_mode": "ifc_count",
                    "title": "Sewer Manholes",
                    "code": "33 39 13",
                    "discipline": "Plumbing",
                },
            },
        ),
        proofs_dir=None,
    )
    res06_area = run_calculation(
        [f06],
        insp06_dict,
        _make_mapping(
            insp06_dict,
            {
                "IfcPipeSegment::sewer pipe": {
                    "status": "MAPPED",
                    "measurement_mode": "ifc_net_area",
                    "title": "Sewer Pipe Outer Area",
                    "code": "33 31 00.A",
                    "discipline": "Plumbing",
                }
            },
        ),
        proofs_dir=None,
    )
    act_len_06 = _group_total(res06_len, "IfcPipeSegment::sewer pipe", "ifc_length")
    act_mh_06 = int(_group_total(res06_len, "IfcDistributionChamberElement::sewer manhole", "ifc_count"))
    act_area_06 = _group_total(res06_area, "IfcPipeSegment::sewer pipe", "ifc_net_area")

    results.append(
        CheckResult(
            case_id="M4_06_plumbing_ifc43_native_pipe_length_and_manholes",
            suite="M4",
            seed="real_world",
            passed=abs(_rel_err_pct(act_len_06, gt_len_06)) <= 0.5 and act_mh_06 == 2,
            metric_name="pipe_length_m_and_manholes",
            expected={"pipe_count": n_pipes_06, "pipe_len_m": gt_len_06, "manholes": 2},
            actual={"pipe_count": n_pipes_06, "pipe_len_m": act_len_06, "manholes": act_mh_06},
            rel_error_pct=_rel_err_pct(act_len_06, gt_len_06),
            tolerance_pct=0.5,
        )
    )
    results.append(
        CheckResult(
            case_id="M4_06_plumbing_ifc43_native_pipe_outer_surface_area",
            suite="M4",
            seed="real_world",
            passed=abs(_rel_err_pct(act_area_06, gt_outer_06)) <= 2.0,
            metric_name="outer_surface_area_m2",
            expected=gt_outer_06,
            actual=act_area_06,
            rel_error_pct=_rel_err_pct(act_area_06, gt_outer_06),
            tolerance_pct=2.0,
            notes="Hollow concrete sewer pipes: ifc_adapter.py:191 sums inner bore + outer shell + end rims (+90.4%)",
        )
    )

    step06 = _run_pure_step_ifc_subprocess([f06], {})
    results.append(
        CheckResult(
            case_id="M4_06_plumbing_ifc43_step_fallback_entity_parity",
            suite="M4",
            seed="real_world",
            passed=step06["total_entities"] == insp06.total_entities and "IfcDistributionChamberElement::sewer manhole" in step06["classes"],
            metric_name="step_entity_count",
            expected=insp06.total_entities,
            actual=step06["total_entities"],
            rel_error_pct=_rel_err_pct(float(step06["total_entities"]), float(insp06.total_entities)),
            tolerance_pct=0.0,
            notes=f"STEP dropped 2 sewer manholes + 2 assemblies and 4 IFC4.3 site containers; storeys={step06['storeys']}",
        )
    )

    # 2. 09_bSMART_Fed_Building_Hvac_IFC4.ifc
    f09 = corpus_dir / "09_bSMART_Fed_Building_Hvac_IFC4.ifc"
    _, gt_len_09, gt_outer_09 = _compute_true_outer_lateral_area(f09, "IfcDuctSegment")
    ad09 = IFCAdapter([f09])
    insp09 = ad09.inspect()
    insp09_dict = insp09.to_dict()
    res09 = run_calculation(
        [f09],
        insp09_dict,
        _make_mapping(
            insp09_dict,
            {
                "IfcDuctSegment::building element": {
                    "status": "MAPPED",
                    "measurement_mode": "ifc_length",
                    "title": "Flue Duct Length",
                    "code": "23 31 13",
                    "discipline": "Mechanical",
                },
                "IfcAirTerminal::chimney cover": {
                    "status": "MAPPED",
                    "measurement_mode": "ifc_count",
                    "title": "Chimney Cover",
                    "code": "23 37 00",
                    "discipline": "Mechanical",
                },
                "IfcAirTerminal::house fireplace cap": {
                    "status": "MAPPED",
                    "measurement_mode": "ifc_count",
                    "title": "Fireplace Cap",
                    "code": "23 37 00.01",
                    "discipline": "Mechanical",
                },
            },
        ),
        proofs_dir=None,
    )
    res09_area = run_calculation(
        [f09],
        insp09_dict,
        _make_mapping(
            insp09_dict,
            {
                "IfcDuctSegment::building element": {
                    "status": "MAPPED",
                    "measurement_mode": "ifc_net_area",
                    "title": "Flue Duct Outer Area",
                    "code": "23 31 13.A",
                    "discipline": "Mechanical",
                }
            },
        ),
        proofs_dir=None,
    )
    act_len_09 = _group_total(res09, "IfcDuctSegment::building element", "ifc_length")
    act_area_09 = _group_total(res09_area, "IfcDuctSegment::building element", "ifc_net_area")
    act_air_09 = int(
        _group_total(res09, "IfcAirTerminal::chimney cover", "ifc_count")
        + _group_total(res09, "IfcAirTerminal::house fireplace cap", "ifc_count")
    )
    results.append(
        CheckResult(
            case_id="M4_09_hvac_ifc4_native_duct_length_and_terminals",
            suite="M4",
            seed="real_world",
            passed=abs(_rel_err_pct(act_len_09, gt_len_09)) <= 0.5 and act_air_09 == 2,
            metric_name="duct_length_m_and_air_terminals",
            expected={"duct_len_m": gt_len_09, "air_terminals": 2},
            actual={"duct_len_m": act_len_09, "air_terminals": act_air_09},
            rel_error_pct=_rel_err_pct(act_len_09, gt_len_09),
            tolerance_pct=0.5,
        )
    )
    results.append(
        CheckResult(
            case_id="M4_09_hvac_ifc4_native_duct_outer_surface_area",
            suite="M4",
            seed="real_world",
            passed=abs(_rel_err_pct(act_area_09, gt_outer_09)) <= 2.0,
            metric_name="outer_surface_area_m2",
            expected=gt_outer_09,
            actual=act_area_09,
            rel_error_pct=_rel_err_pct(act_area_09, gt_outer_09),
            tolerance_pct=2.0,
            notes="Hollow circular flue duct: ifc_adapter.py:191 sums inner+outer wall (+90.48%)",
        )
    )

    # 3. Federated 3-Model BIM (07_Arch + 08_Str + 09_Hvac) - Order-Dependent GlobalId Dedup Bug!
    f07 = corpus_dir / "07_bSMART_Fed_Building_Arch_IFC4.ifc"
    f08 = corpus_dir / "08_bSMART_Fed_Building_Str_IFC4.ifc"

    fed_mapped = {
        "IfcChimney::house - chimney": {
            "status": "MAPPED",
            "measurement_mode": "ifc_net_volume",
            "title": "House Chimney Volume",
            "code": "23 51 00",
            "discipline": "Mechanical",
        },
        "IfcDuctSegment::building element": {
            "status": "MAPPED",
            "measurement_mode": "ifc_length",
            "title": "Flue Duct Length",
            "code": "23 31 13",
            "discipline": "Mechanical",
        },
        "IfcBuildingElementProxy::origin": {
            "status": "MAPPED",
            "measurement_mode": "ifc_count",
            "title": "Origin Marker",
            "code": "01 71 00",
            "discipline": "BIM",
        },
    }

    from openqto.adapters.ifc_adapter import _MEM_IFC_CACHE

    sha_fed = IFCAdapter([f07, f08, f09]).sha256
    fed_pkl = Path(tempfile.gettempdir()) / "qto_geom_cache" / f"ifc_full_{sha_fed[:24]}.pkl"

    def _run_fed_order(paths: list[Path], *, clear_cache: bool) -> tuple[Any, Any]:
        if clear_cache:
            _MEM_IFC_CACHE.clear()
            fed_pkl.unlink(missing_ok=True)
        ad_f = IFCAdapter(paths)
        insp_f = ad_f.inspect()
        insp_f_dict = insp_f.to_dict()
        res_f = run_calculation(paths, insp_f_dict, _make_mapping(insp_f_dict, fed_mapped), proofs_dir=None)
        return insp_f, res_f

    insp_fed_a, res_fed_a = _run_fed_order([f07, f08, f09], clear_cache=True)  # Canonical Arch -> Str -> Hvac
    _insp_fed_cached, res_fed_cached = _run_fed_order([f08, f07, f09], clear_cache=False)  # Hits poisoned cache!
    _insp_fed_b, res_fed_b = _run_fed_order([f08, f07, f09], clear_cache=True)  # Fresh Str -> Arch -> Hvac

    chim_vol_a = _group_total(res_fed_a, "IfcChimney::house - chimney", "ifc_net_volume")
    chim_vol_b_cached = _group_total(res_fed_cached, "IfcChimney::house - chimney", "ifc_net_volume")
    chim_vol_b_fresh = _group_total(res_fed_b, "IfcChimney::house - chimney", "ifc_net_volume")
    origin_cnt_calc = int(_group_total(res_fed_a, "IfcBuildingElementProxy::origin", "ifc_count"))
    origin_prof_insp = next(
        (p for p in insp_fed_a.layers_or_classes if p.name == "IfcBuildingElementProxy::origin"), None
    )
    origin_cnt_insp = origin_prof_insp.entity_count if origin_prof_insp else 0

    results.append(
        CheckResult(
            case_id="M4_federated_bim_duplicate_globalid_preserves_geometry",
            suite="M4",
            seed="real_world",
            passed=(abs(chim_vol_a - 2.2446) <= 0.01 and abs(chim_vol_a - chim_vol_b_fresh) <= 1e-4),
            metric_name="chimney_net_volume_m3",
            expected={"arch_str_hvac": 2.2446, "str_arch_hvac_fresh": 2.2446, "str_arch_hvac_cached": 2.2446},
            actual={
                "arch_str_hvac": chim_vol_a,
                "str_arch_hvac_fresh": chim_vol_b_fresh,
                "str_arch_hvac_cached": chim_vol_b_cached,
            },
            rel_error_pct=_rel_err_pct(chim_vol_a, 2.2446),
            tolerance_pct=0.5,
            notes=(
                "calculator.py:4652-4669 first-wins dedup keeps geometry-less shell from 07_Arch (0.0 m3) while "
                "fresh [08_Str, 07_Arch, 09_Hvac] recovers 2.2446 m3; plus base.py:16 sorted sha256 poisons disk cache"
            ),
        )
    )
    results.append(
        CheckResult(
            case_id="M4_federated_bim_inspect_dedup_consistency",
            suite="M4",
            seed="real_world",
            passed=(origin_cnt_insp == 1 and origin_cnt_calc == 1),
            metric_name="origin_proxy_count_inspect_vs_calc",
            expected={"inspect": 1, "calculate": 1},
            actual={"inspect": origin_cnt_insp, "calculate": origin_cnt_calc},
            rel_error_pct=_rel_err_pct(float(origin_cnt_insp), 1.0),
            tolerance_pct=0.0,
            notes="ifc_adapter.py:575-586 does not deduplicate GlobalIds in inspect() profiles (3x inflated)",
        )
    )

    # 4. 11_Commercial_MEP_Gas_Distribution_Plan.dwg
    if not skip_dwg:
        f11 = corpus_dir / "11_Commercial_MEP_Gas_Distribution_Plan.dwg"
        with tempfile.TemporaryDirectory(prefix="eval_m4_dwg_") as dwg_cache:
            ad11 = DXFAdapter(f11, cache_dir=Path(dwg_cache))
            insp11 = ad11.inspect()
            insp11_dict = insp11.to_dict()

            dwg_warnings = list(insp11.conversion_info.get("warnings") or [])
            has_dup_warn = len(dwg_warnings) != len(set(dwg_warnings))
            has_loss_defect = any(d.code == "DWG_CONVERSION_ENTITY_LOSS" for d in insp11.defects)

            res11 = run_calculation(
                [f11],
                insp11_dict,
                _make_mapping(
                    insp11_dict,
                    {
                        "SUI GAS LINE": {
                            "status": "MAPPED",
                            "measurement_mode": "raw_length",
                            "title": "Gas Distribution Pipework",
                            "code": "22 66 00",
                            "discipline": "Plumbing",
                        },
                        "Water Main": {
                            "status": "MAPPED",
                            "measurement_mode": "raw_length",
                            "title": "Water Main Pipework",
                            "code": "22 11 16",
                            "discipline": "Plumbing",
                        },
                        "Hot water supply": {
                            "status": "MAPPED",
                            "measurement_mode": "raw_length",
                            "title": "Hot Water Supply Pipework",
                            "code": "22 11 16.01",
                            "discipline": "Plumbing",
                        },
                        "COLD WATER SUPPLY": {
                            "status": "MAPPED",
                            "measurement_mode": "raw_length",
                            "title": "Cold Water Supply Pipework",
                            "code": "22 11 16.02",
                            "discipline": "Plumbing",
                        },
                        "ventilation": {
                            "status": "MAPPED",
                            "measurement_mode": "paired_centerline_length",
                            "title": "Ventilation Ductwork",
                            "code": "23 31 13",
                            "discipline": "Mechanical",
                        },
                        "A-fixt": {
                            "status": "MAPPED",
                            "measurement_mode": "block_count",
                            "title": "Plumbing Fixtures",
                            "code": "22 40 00",
                            "discipline": "Plumbing",
                        },
                    },
                    unit_scale_to_m=0.0254,  # $INSUNITS = 1 (Inches)
                ),
                proofs_dir=None,
                cache_dir=Path(dwg_cache),
            )

            gas_m = _group_total(res11, "SUI GAS LINE", "raw_length")
            wm_m = _group_total(res11, "Water Main", "raw_length")
            hw_m = _group_total(res11, "Hot water supply", "raw_length")
            vent_m = _group_total(res11, "ventilation", "paired_centerline_length")
            fixt_cnt = int(_group_total(res11, "A-fixt", "block_count"))

            results.append(
                CheckResult(
                    case_id="M4_11_commercial_gas_dwg_takeoff_and_loss_audit",
                    suite="M4",
                    seed="real_world",
                    passed=has_loss_defect and gas_m > 500.0 and wm_m > 300.0 and hw_m > 150.0 and fixt_cnt == 14,
                    metric_name="mep_quantities_and_entity_loss_audit",
                    expected={"loss_defect_flagged": True, "fixt_blocks": 14, "gas_m_gt": 500.0},
                    actual={
                        "loss_defect_flagged": has_loss_defect,
                        "dropped_entity_types": insp11.conversion_info.get("dropped_entity_types"),
                        "gas_m": gas_m,
                        "water_main_m": wm_m,
                        "hot_water_m": hw_m,
                        "ventilation_cl_m": vent_m,
                        "fixt_blocks": fixt_cnt,
                        "block_attrs_extracted": len(insp11.intelligence.block_attributes),
                    },
                    notes="Real-world 19.9MB Commercial MEP DWG converted via pycadkit; ACAD_TABLE x1 + 3DSOLID x230 dropped and flagged",
                )
            )
            results.append(
                CheckResult(
                    case_id="M4_11_commercial_gas_dwg_no_duplicate_warnings",
                    suite="M4",
                    seed="real_world",
                    passed=not has_dup_warn,
                    metric_name="unique_vs_total_warnings",
                    expected={"total": len(set(dwg_warnings)), "unique": len(set(dwg_warnings))},
                    actual={"total": len(dwg_warnings), "unique": len(set(dwg_warnings))},
                    notes="dxf_adapter.py:467 checks capitalized 'Dropped:' while converter.py:273 emits lowercase 'dropped:'",
                )
            )

    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Reproducible randomized eval & benchmark for OpenQTO Mechanical/HVAC + Plumbing/Fire Fighting."
    )
    parser.add_argument("--seeds", type=int, default=3, help="Number of deterministic random seeds (default: 3).")
    parser.add_argument("--base-seed", type=int, default=42, help="Starting random seed (default: 42).")
    parser.add_argument("--out", type=Path, default=None, help="Path to write JSON results report.")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Path to OpenQTO repository containing benchmarks/corpus/real_world.",
    )
    parser.add_argument("--skip-dwg", action="store_true", help="Skip 19.9MB DWG conversion in M4.")
    args = parser.parse_args()

    t0 = time.perf_counter()
    repo_root = args.repo_root.resolve() if args.repo_root else ENGINE_ROOT
    corpus_env = os.environ.get("OPENQTO_REAL_WORLD_CORPUS_DIR", "").strip()
    corpus_dir = Path(corpus_env) if corpus_env else (repo_root / "benchmarks" / "corpus" / "real_world")
    seeds = [args.base_seed + i for i in range(args.seeds)]

    all_checks: list[CheckResult] = []
    all_checks.extend(run_suite_m1(seeds))
    all_checks.extend(run_suite_m2(seeds))
    all_checks.extend(run_suite_m3(seeds))
    if corpus_dir.is_dir():
        all_checks.extend(run_suite_m4(corpus_dir, skip_dwg=args.skip_dwg))

    by_suite: dict[str, dict[str, int]] = {}
    for chk in all_checks:
        st = by_suite.setdefault(chk.suite, {"total": 0, "passed": 0, "failed": 0})
        st["total"] += 1
        if chk.passed:
            st["passed"] += 1
        else:
            st["failed"] += 1

    # Aggregate unique failing case_ids across seeds
    failing_cases: dict[str, list[dict[str, Any]]] = {}
    for chk in all_checks:
        if not chk.passed:
            failing_cases.setdefault(chk.case_id, []).append(
                {
                    "seed": chk.seed,
                    "expected": chk.expected,
                    "actual": chk.actual,
                    "rel_error_pct": chk.rel_error_pct,
                    "notes": chk.notes,
                }
            )

    summary = {
        "benchmark": "openqto_mep_hvac_plumbing_fire_eval",
        "openqto_version": getattr(openqto, "__version__", "unknown"),
        "seeds": seeds,
        "elapsed_sec": round(time.perf_counter() - t0, 3),
        "totals": {
            "total_checks": len(all_checks),
            "passed": sum(1 for c in all_checks if c.passed),
            "failed": sum(1 for c in all_checks if not c.passed),
            "pass_rate_pct": round(100.0 * sum(1 for c in all_checks if c.passed) / max(1, len(all_checks)), 2),
        },
        "by_suite": by_suite,
        "unique_failing_case_ids": sorted(failing_cases.keys()),
        "failing_case_summary": failing_cases,
        "checks": [asdict(c) for c in all_checks],
    }

    payload_json = json.dumps(summary, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload_json + "\n", encoding="utf-8")
    else:
        print(payload_json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
