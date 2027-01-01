"""Reproducible Adversarial Eval & Benchmark Suite - Discipline 2: Architectural & Arabic RTL.

Evaluates unmodified OpenQTO against exact analytical ground truth across randomized seeds:
  A1: 2-line walls, 4-line cavity walls (.dxf & .pdf), gapped openings, dynamic *U* blocks + ATTRIB,
      and pure-Python geometry fallback parity (OPENQTO_FORCE_PURE_GEOM=1).
  A2: Room finishes with nested column/shaft islands, L-shaped room tagging, multi-plan Model Space
      layout clustering & plan_sections isolation, and borderless structural grid axes.
  A3: Arabic RTL visual reversal, Presentation Forms-B, CP1256 mojibake, Arabic-Indic digits,
      mixed Arabic/English/numeric labels, logical Arabic false-reversal traps, European UTF-8
      accented strings, and AutoCAD %% control codes (.dxf & .pdf).
  A4: Skewed & red-stamped scanned raster PDFs (solid vs double-line walls, pale vs bold vs dark
      crimson red stamps, Arabic watermark OCR, deskew, scale recovery, area/wall accuracy).
  A5: Real-world architectural corpus checks (20_MENA DXF, 14_Lab07 DWG, 18_CCWI DXF, 03_AC20 IFC4).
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
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

ENGINE_ROOT = Path(__file__).resolve().parents[2]
if not sys.path or sys.path[0] != str(ENGINE_ROOT):
    sys.path.insert(0, str(ENGINE_ROOT))

import openqto
from openqto._geom_compat import HAS_SHAPELY, Polygon, box
from openqto.adapters import create_adapter
from openqto.adapters.dxf_adapter import DXFAdapter
from openqto.adapters.ifc_adapter import IFCAdapter
from openqto.adapters.pdf_adapter import PDFAdapter
from openqto.arabic_text import decode_cad_text, normalize_pdf_text
from openqto.calculator import run_calculation, validate_mapping_contract
from openqto.models import EITLGateError

OPENQTO_PKG_DIR = ENGINE_ROOT / "openqto"
OPENQTO_REPO_ROOT = ENGINE_ROOT

LATIN_FONT_CANDIDATES = (
    "/usr/share/fonts/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)
ARABIC_FONT_CANDIDATES = (
    "/usr/share/fonts/noto/NotoSansArabic-Bold.ttf",
    "/usr/share/fonts/noto/NotoSansArabic-Regular.ttf",
    "/usr/share/fonts/noto/NotoNaskhArabicUI-Bold.ttf",
)


@dataclass
class CheckResult:
    check_id: str
    section: str
    seed: int | None
    passed: bool
    expected: Any
    actual: Any
    error_pct: float | None = None
    notes: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)


def _find_font(candidates: tuple[str, ...]) -> str | None:
    for p in candidates:
        if Path(p).is_file():
            return p
    return None


def _rel_err_pct(actual: float, expected: float) -> float:
    if abs(expected) < 1e-9:
        return 0.0 if abs(actual) < 1e-9 else 100.0
    return round(abs(actual - expected) / abs(expected) * 100.0, 4)


def _signed_err_pct(actual: float, expected: float) -> float:
    if abs(expected) < 1e-9:
        return 0.0 if abs(actual) < 1e-9 else 100.0
    return round((actual - expected) / abs(expected) * 100.0, 4)


def _std_approval() -> dict[str, str]:
    return {
        "status": "APPROVED",
        "mode": "STRICT_EITL",
        "authorized_by": "QA Auditor",
        "confirmation_statement": "Verified for automated deterministic benchmark evaluation.",
    }


def _add_rect_ring_lines(
    msp: Any,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    layer: str,
    *,
    angle_deg: float = 0.0,
    pivot: tuple[float, float] = (0.0, 0.0),
) -> None:
    pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    if abs(angle_deg) > 1e-9:
        rad = math.radians(angle_deg)
        ca, sa = math.cos(rad), math.sin(rad)
        px, py = pivot
        rot_pts = []
        for x, y in pts:
            dx, dy = x - px, y - py
            rot_pts.append((px + dx * ca - dy * sa, py + dx * sa + dy * ca))
        pts = rot_pts
    for k in range(4):
        msp.add_line(pts[k], pts[(k + 1) % 4], dxfattribs={"layer": layer})


def _build_vector_cavity_pdf(pdf_path: Path, room_w_m: float, room_h_m: float) -> float:
    """Generates a 1:100 vector PDF with two 4-line cavity wall rooms (100+50+100mm = 250mm total).

    Returns exact analytical centerline total in meters.
    """
    mm_to_pt = 72.0 / 25.4
    w_pt = 420.0 * mm_to_pt
    h_pt = 297.0 * mm_to_pt
    lines = ["q", "0 0 0 RG", "0.5 w"]

    def add_seg_mm(x0: float, y0: float, x1: float, y1: float) -> None:
        lines.append(f"{x0 * mm_to_pt:.3f} {y0 * mm_to_pt:.3f} m {x1 * mm_to_pt:.3f} {y1 * mm_to_pt:.3f} l S")

    rw_mm = room_w_m * 10.0  # 1:100 => 1m = 10mm
    rh_mm = room_h_m * 10.0
    for rx0, ry0 in [(60.0, 80.0), (60.0 + rw_mm + 40.0, 80.0)]:
        for off in (0.0, 1.0, 1.5, 2.5):  # 100mm outer + 50mm cavity + 100mm inner
            x0, y0, x1, y1 = rx0 - off, ry0 - off, rx0 + rw_mm + off, ry0 + rh_mm + off
            add_seg_mm(x0, y0, x1, y0)
            add_seg_mm(x1, y0, x1, y1)
            add_seg_mm(x1, y1, x0, y1)
            add_seg_mm(x0, y1, x0, y0)
    lines.append("Q")

    lines.append("BT /F1 12 Tf 150 760 Td (GROUND FLOOR PLAN - SCALE 1:100) Tj ET")
    lines.append("q 0.2 0.2 0.2 RG 0.2 w")
    add_seg_mm(60.0, 80.0 + rh_mm + 15.0, 60.0 + rw_mm, 80.0 + rh_mm + 15.0)
    add_seg_mm(60.0, 80.0 + rh_mm + 12.0, 60.0, 80.0 + rh_mm + 18.0)
    add_seg_mm(60.0 + rw_mm, 80.0 + rh_mm + 12.0, 60.0 + rw_mm, 80.0 + rh_mm + 18.0)
    add_seg_mm(45.0, 80.0, 45.0, 80.0 + rh_mm)
    add_seg_mm(42.0, 80.0, 48.0, 80.0)
    add_seg_mm(42.0, 80.0 + rh_mm, 48.0, 80.0 + rh_mm)
    lines.append("Q")
    lines.append(
        f"BT /F1 10 Tf {(60.0 + rw_mm * 0.42) * mm_to_pt:.2f} {(80.0 + rh_mm + 18.0) * mm_to_pt:.2f} "
        f"Td ({room_w_m:.2f} m) Tj ET"
    )
    lines.append(
        f"BT /F1 10 Tf {26.0 * mm_to_pt:.2f} {(80.0 + rh_mm * 0.48) * mm_to_pt:.2f} Td ({room_h_m:.2f} m) Tj ET"
    )

    stream = DecodedStreamObject()
    stream.set_data("\n".join(lines).encode("latin-1"))
    writer = PdfWriter()
    page = writer.add_blank_page(width=w_pt, height=h_pt)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    page[NameObject("/Contents")] = writer._add_object(stream)
    with pdf_path.open("wb") as fh:
        writer.write(fh)

    # Exact centerline per room: 2 * ((W + 0.25) + (H + 0.25)) across 2 rooms
    return round(2.0 * (2.0 * ((room_w_m + 0.25) + (room_h_m + 0.25))), 4)


def run_section_a1(seed: int, tmp_dir: Path) -> list[CheckResult]:
    """A1: Randomized 2-line walls, 4-line cavity walls, gapped openings, dynamic blocks, pure-Python parity."""
    rng = random.Random(seed)
    checks: list[CheckResult] = []

    # --- A1.1 + A1.2 + A1.3 Combined Randomized DXF ---
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6  # Meters
    doc.appids.add("AcDbBlockRepETag")
    msp = doc.modelspace()

    # 1) 2-line 200mm walls at 0, 30, 45, 90 deg + closed room L-corners + T-junction
    rot_lens = [round(rng.uniform(4.0, 8.5), 2) for _ in range(4)]
    rot_angles = [0.0, 30.0, 45.0, 90.0]
    thk_2 = 0.20
    for idx, (deg, seg_l) in enumerate(zip(rot_angles, rot_lens, strict=True)):
        rad = math.radians(deg)
        ux, uy = math.cos(rad), math.sin(rad)
        nx, ny = -uy, ux
        ox, oy = idx * 12.0, 0.0
        msp.add_line((ox, oy), (ox + seg_l * ux, oy + seg_l * uy), dxfattribs={"layer": "A-WALL-2L-ROT"})
        msp.add_line(
            (ox + thk_2 * nx, oy + thk_2 * ny),
            (ox + seg_l * ux + thk_2 * nx, oy + seg_l * uy + thk_2 * ny),
            dxfattribs={"layer": "A-WALL-2L-ROT"},
        )
    exp_rot_2l_cl = round(sum(rot_lens), 4)

    # Closed rectangular room (2-line 200mm walls) + interior T-junction partition
    rm_w = round(rng.uniform(5.0, 8.0), 2)
    rm_h = round(rng.uniform(4.0, 6.5), 2)
    rx0, ry0 = 0.0, 15.0
    # Outer perimeter ring at [-0.20, rm_w+0.20] x [-0.20, rm_h+0.20]
    _add_rect_ring_lines(msp, rx0 - 0.20, ry0 - 0.20, rx0 + rm_w + 0.20, ry0 + rm_h + 0.20, "A-WALL-2L-ROOM")
    # Inner perimeter ring at [0, rm_w] x [0, rm_h]
    _add_rect_ring_lines(msp, rx0, ry0, rx0 + rm_w, ry0 + rm_h, "A-WALL-2L-ROOM")
    exp_room_2l_cl = round(2.0 * ((rm_w + 0.20) + (rm_h + 0.20)), 4)

    # T-junction 200mm walls: main wall L_main + perpendicular stub L_stub
    l_main = round(rng.uniform(8.0, 12.0), 2)
    l_stub = round(rng.uniform(3.0, 5.0), 2)
    tx0, ty0 = 20.0, 15.0
    mid_x = tx0 + l_main * 0.5
    msp.add_line((tx0, ty0), (tx0 + l_main, ty0), dxfattribs={"layer": "A-WALL-TJ"})
    msp.add_line((tx0, ty0 + 0.20), (mid_x - 0.10, ty0 + 0.20), dxfattribs={"layer": "A-WALL-TJ"})
    msp.add_line((mid_x + 0.10, ty0 + 0.20), (tx0 + l_main, ty0 + 0.20), dxfattribs={"layer": "A-WALL-TJ"})
    msp.add_line((mid_x - 0.10, ty0 + 0.20), (mid_x - 0.10, ty0 + 0.20 + l_stub), dxfattribs={"layer": "A-WALL-TJ"})
    msp.add_line((mid_x + 0.10, ty0 + 0.20), (mid_x + 0.10, ty0 + 0.20 + l_stub), dxfattribs={"layer": "A-WALL-TJ"})
    # Exact centerline-to-centerline length: main (l_main) + stub from main CL (ty0+0.10) to end (ty0+0.20+l_stub)
    exp_tj_cl_net = round(l_main + l_stub, 4)
    exp_tj_cl_exact = round(l_main + l_stub + 0.10, 4)

    # 2) 4-line cavity wall room: 100mm outer + 50mm cavity + 100mm inner = 250mm total
    cw = round(rng.uniform(5.0, 8.0), 2)
    ch = round(rng.uniform(4.0, 6.5), 2)
    cav_rot = rng.choice([0.0, 30.0, 45.0])
    cx0, cy0 = 0.0, 30.0
    for off in (0.0, 0.10, 0.15, 0.25):
        _add_rect_ring_lines(
            msp,
            cx0 - off,
            cy0 - off,
            cx0 + cw + off,
            cy0 + ch + off,
            "A-WALL-CAV4",
            angle_deg=cav_rot,
            pivot=(cx0, cy0),
        )
    exp_cav4_cl = round(2.0 * ((cw + 0.25) + (ch + 0.25)), 4)
    wall_h_m = round(rng.uniform(2.8, 3.6), 2)
    exp_cav4_area = round(exp_cav4_cl * wall_h_m, 4)

    # 3) 4-line cavity wall (120mm outer + 80mm cavity + 120mm inner = 320mm): straight run
    cav320_l = round(rng.uniform(7.0, 12.0), 2)
    for y_off in (0.0, 0.12, 0.20, 0.32):
        msp.add_line((20.0, 30.0 + y_off), (20.0 + cav320_l, 30.0 + y_off), dxfattribs={"layer": "A-WALL-CAV320"})

    # 4) Two distinct parallel 150mm walls separated by 300mm clear chase (c2c = 450mm)
    chase_l = round(rng.uniform(6.0, 11.0), 2)
    for y_off in (0.0, 0.15, 0.45, 0.60):
        msp.add_line((20.0, 35.0 + y_off), (20.0 + chase_l, 35.0 + y_off), dxfattribs={"layer": "A-WALL-CHASE"})
    exp_chase_cl = round(2.0 * chase_l, 4)

    # 5) Gapped floor polygons: 3mm gap (heal) and 150mm gap (quarantine)
    fl_w = round(rng.uniform(4.0, 7.0), 2)
    fl_h = round(rng.uniform(3.0, 5.5), 2)
    msp.add_lwpolyline(
        [(0.0, 48.0), (fl_w, 48.0), (fl_w, 48.0 + fl_h), (0.0, 48.0 + fl_h), (0.0, 48.003)],
        close=False,
        dxfattribs={"layer": "A-FLOOR-GAP"},
    )
    msp.add_lwpolyline(
        [(12.0, 48.0), (12.0 + fl_w, 48.0), (12.0 + fl_w, 48.0 + fl_h), (12.0, 48.0 + fl_h), (12.0, 48.150)],
        close=False,
        dxfattribs={"layer": "A-FLOOR-GAP"},
    )
    exp_healed_area = round(fl_w * fl_h, 4)

    # 6) 900mm door openings with anonymous dynamic blocks (*U*) + ATTRIB (MARK, WIDTH, HEIGHT, Arabic ROOM)
    blk_src = doc.blocks.new("DOOR_900")
    blk_src.add_line((0.0, 0.0), (0.90, 0.0))
    anon_name = f"*U{rng.randint(10, 89)}"
    blk_anon = doc.blocks.new(anon_name)
    blk_anon.add_line((0.0, 0.0), (0.90, 0.0))

    # Continuous wall with 900mm door (must deduct 0.90 * 2.10 = 1.89 m2)
    dw_len = round(rng.uniform(8.0, 12.0), 2)
    msp.add_line((0.0, 60.0), (dw_len, 60.0), dxfattribs={"layer": "A-WALL-CONT-DOOR"})
    msp.add_line((0.0, 60.20), (dw_len, 60.20), dxfattribs={"layer": "A-WALL-CONT-DOOR"})
    ins_d1 = msp.add_blockref(anon_name, (dw_len * 0.5, 60.10), dxfattribs={"layer": "A-DOORS"})
    ins_d1.set_xdata("AcDbBlockRepETag", [(1000, "DOOR_900")])
    ins_d1.add_attrib("MARK", "D-01", insert=(dw_len * 0.5, 60.10))
    ins_d1.add_attrib("WIDTH", "0.90", insert=(dw_len * 0.5, 60.10))
    ins_d1.add_attrib("HEIGHT", "2.10", insert=(dw_len * 0.5, 60.10))
    ins_d1.add_attrib("ROOM", "غرفة نوم", insert=(dw_len * 0.5, 60.10))
    exp_cont_wall_net = round(dw_len * wall_h_m - 0.90 * 2.10, 4)

    # Physically gapped wall at 900mm door opening (must NOT double-deduct)
    gap_half = 0.45
    msp.add_line((0.0, 66.0), (dw_len * 0.5 - gap_half, 66.0), dxfattribs={"layer": "A-WALL-GAP-DOOR"})
    msp.add_line((0.0, 66.20), (dw_len * 0.5 - gap_half, 66.20), dxfattribs={"layer": "A-WALL-GAP-DOOR"})
    msp.add_line((dw_len * 0.5 + gap_half, 66.0), (dw_len, 66.0), dxfattribs={"layer": "A-WALL-GAP-DOOR"})
    msp.add_line((dw_len * 0.5 + gap_half, 66.20), (dw_len, 66.20), dxfattribs={"layer": "A-WALL-GAP-DOOR"})
    ins_d2 = msp.add_blockref(anon_name, (dw_len * 0.5, 66.10), dxfattribs={"layer": "A-DOORS"})
    ins_d2.set_xdata("AcDbBlockRepETag", [(1000, "DOOR_900")])
    ins_d2.add_attrib("MARK", "D-02", insert=(dw_len * 0.5, 66.10))
    ins_d2.add_attrib("WIDTH", "0.90", insert=(dw_len * 0.5, 66.10))
    ins_d2.add_attrib("HEIGHT", "2.10", insert=(dw_len * 0.5, 66.10))
    ins_d2.add_attrib("ROOM", "حمام", insert=(dw_len * 0.5, 66.10))
    exp_gap_wall_net = round((dw_len - 0.90) * wall_h_m, 4)

    dxf_path = tmp_dir / f"a1_seed_{seed}.dxf"
    doc.saveas(dxf_path)

    adapter = DXFAdapter(dxf_path)
    insp = adapter.inspect()
    insp_d = insp.to_dict()
    disps: dict[str, Any] = {lp.name: {"status": "EXCLUDED"} for lp in insp.layers_or_classes}
    disps["A-WALL-2L-ROT"] = {
        "status": "MAPPED",
        "measurement_mode": "paired_centerline_length",
        "title": "2-Line Rotated Walls",
        "discipline": "Architectural",
    }
    disps["A-WALL-2L-ROOM"] = {
        "status": "MAPPED",
        "measurement_mode": "paired_centerline_length",
        "title": "2-Line Room Walls",
        "discipline": "Architectural",
    }
    disps["A-WALL-TJ"] = {
        "status": "MAPPED",
        "measurement_mode": "paired_centerline_length",
        "title": "2-Line T-Junction",
        "discipline": "Architectural",
    }
    disps["A-WALL-CAV4"] = {
        "status": "MAPPED",
        "measurement_mode": "vertical_wall_area",
        "height_m": wall_h_m,
        "title": "4-Line Cavity Wall Area",
        "discipline": "Architectural",
    }
    disps["A-WALL-CAV320"] = {
        "status": "MAPPED",
        "measurement_mode": "paired_centerline_length",
        "title": "4-Line Cavity 120+80+120",
        "discipline": "Architectural",
    }
    disps["A-WALL-CHASE"] = {
        "status": "MAPPED",
        "measurement_mode": "paired_centerline_length",
        "title": "Parallel 150mm Walls w 300mm Chase",
        "discipline": "Architectural",
    }
    disps["A-FLOOR-GAP"] = {
        "status": "MAPPED",
        "measurement_mode": "closed_polygon_area",
        "title": "Gapped Floor Polygons",
        "discipline": "Architectural",
    }
    disps["A-WALL-CONT-DOOR"] = {
        "status": "MAPPED",
        "measurement_mode": "vertical_wall_area",
        "height_m": wall_h_m,
        "title": "Continuous Wall With Door",
        "discipline": "Architectural",
    }
    disps["A-WALL-GAP-DOOR"] = {
        "status": "MAPPED",
        "measurement_mode": "vertical_wall_area",
        "height_m": wall_h_m,
        "title": "Gapped Wall With Door",
        "discipline": "Architectural",
    }
    disps["A-DOORS"] = {
        "status": "MAPPED",
        "measurement_mode": "block_count",
        "title": "Dynamic Door Blocks",
        "discipline": "Architectural",
    }
    mapping = {
        "source_sha256": insp.source_sha256,
        "inspection_id": insp.inspection_id,
        "unit_scale_to_m": 1.0,
        "mom_standard": "LOCAL_EXACT",
        "snap_gap_tolerance_m": 0.01,
        "opening_schedule": {"DOOR_900": {"width_m": 0.90, "height_m": 2.10}},
        "approval": _std_approval(),
        "dispositions": disps,
    }
    res = run_calculation([dxf_path], insp_d, mapping)
    grp_by_layer = {g.layer_or_class: g for g in res.groups}
    row_by_layer = {r.layer_or_class: r for r in res.ledger_rows}

    # Check A1.1a: 2-line walls at 0/30/45/90 deg
    act_rot = grp_by_layer["A-WALL-2L-ROT"].net_total
    checks.append(
        CheckResult(
            check_id="A1_2line_rotated_walls",
            section="A1",
            seed=seed,
            passed=_rel_err_pct(act_rot, exp_rot_2l_cl) <= 0.1,
            expected=exp_rot_2l_cl,
            actual=act_rot,
            error_pct=_signed_err_pct(act_rot, exp_rot_2l_cl),
            notes="2-line 200mm walls at 0/30/45/90 deg",
        )
    )

    # Check A1.1b: 2-line closed room L-corners (mean girth)
    act_rm2 = grp_by_layer["A-WALL-2L-ROOM"].net_total
    checks.append(
        CheckResult(
            check_id="A1_2line_room_L_corners",
            section="A1",
            seed=seed,
            passed=_rel_err_pct(act_rm2, exp_room_2l_cl) <= 0.1,
            expected=exp_room_2l_cl,
            actual=act_rm2,
            error_pct=_signed_err_pct(act_rm2, exp_room_2l_cl),
            notes=f"2-line 200mm room ({rm_w}x{rm_h}m) mean-girth centerline",
        )
    )

    # Check A1.1c: 2-line T-junction centerline
    act_tj = grp_by_layer["A-WALL-TJ"].net_total
    checks.append(
        CheckResult(
            check_id="A1_2line_T_junction",
            section="A1",
            seed=seed,
            passed=abs(act_tj - exp_tj_cl_net) <= 0.05 or abs(act_tj - exp_tj_cl_exact) <= 0.05,
            expected=exp_tj_cl_exact,
            actual=act_tj,
            error_pct=_signed_err_pct(act_tj, exp_tj_cl_exact),
            notes=f"T-junction main={l_main}m + stub={l_stub}m (net={exp_tj_cl_net}m, cl-to-cl={exp_tj_cl_exact}m)",
        )
    )

    # Check A1.2a: 4-line cavity wall room centerline & vertical wall area (100+50+100=250mm)
    act_cav4_area = grp_by_layer["A-WALL-CAV4"].net_total
    act_cav4_len = row_by_layer["A-WALL-CAV4"].length_m
    act_cav4_thk = row_by_layer["A-WALL-CAV4"].width_or_thk_m
    checks.append(
        CheckResult(
            check_id="A1_4line_cavity_room_cl_and_area",
            section="A1",
            seed=seed,
            passed=_rel_err_pct(act_cav4_len, exp_cav4_cl) <= 0.5 and abs(act_cav4_thk - 0.25) <= 0.02,
            expected={"centerline_m": exp_cav4_cl, "area_m2": exp_cav4_area, "thickness_m": 0.25},
            actual={"centerline_m": act_cav4_len, "area_m2": act_cav4_area, "thickness_m": act_cav4_thk},
            error_pct=_signed_err_pct(act_cav4_len, exp_cav4_cl),
            notes=f"4-line cavity room ({cw}x{ch}m, rot={cav_rot} deg, 100+50+100mm); outer-leaf overhang inflation",
        )
    )

    # Check A1.2b: 4-line cavity 120+80+120=320mm (does air cavity 80mm get paired first as wall thickness?)
    act_cav320_thk = row_by_layer["A-WALL-CAV320"].width_or_thk_m
    act_cav320_len = grp_by_layer["A-WALL-CAV320"].net_total
    checks.append(
        CheckResult(
            check_id="A1_4line_cavity_120_80_120_thickness",
            section="A1",
            seed=seed,
            passed=_rel_err_pct(act_cav320_len, cav320_l) <= 0.5 and act_cav320_thk >= 0.12,
            expected={"centerline_m": cav320_l, "thickness_m": 0.32},
            actual={"centerline_m": act_cav320_len, "thickness_m": act_cav320_thk},
            error_pct=_signed_err_pct(act_cav320_thk, 0.32),
            notes="120mm+80mm cavity+120mm: nearest-first pairs 80mm air gap instead of wall leaves",
        )
    )

    # Check A1.2c: Two distinct parallel 150mm walls separated by 300mm chase (c2c=450mm < cavity_band=467.5mm)
    act_chase = grp_by_layer["A-WALL-CHASE"].net_total
    checks.append(
        CheckResult(
            check_id="A1_two_parallel_walls_300mm_chase",
            section="A1",
            seed=seed,
            passed=_rel_err_pct(act_chase, exp_chase_cl) <= 1.0,
            expected=exp_chase_cl,
            actual=act_chase,
            error_pct=_signed_err_pct(act_chase, exp_chase_cl),
            notes="Two distinct 150mm walls 300mm apart (c2c=450mm) erased by cavity_band=467.5mm",
        )
    )

    # Check A1.2d: Vector PDF 4-line cavity wall (false E_PDF_UNPAIRED_WALL_CONTAMINATION block + overcount)
    pdf_cav = tmp_dir / f"a1_cavity4_seed_{seed}.pdf"
    exp_pdf_cav_cl = _build_vector_cavity_pdf(pdf_cav, round(rng.uniform(5.0, 7.0), 2), round(rng.uniform(4.0, 5.5), 2))
    pdf_ad = PDFAdapter([pdf_cav])
    pdf_insp = pdf_ad.inspect()
    wall_lyr = max(pdf_insp.layers_or_classes, key=lambda lp: lp.entity_count)
    pdf_disps = {lp.name: {"status": "EXCLUDED"} for lp in pdf_insp.layers_or_classes}
    pdf_disps[wall_lyr.name] = {
        "status": "MAPPED",
        "measurement_mode": "paired_centerline_length",
        "title": "PDF 4-Line Cavity Walls",
        "discipline": "Architectural",
    }
    pdf_map = {
        "source_sha256": pdf_insp.source_sha256,
        "inspection_id": pdf_insp.inspection_id,
        "unit_scale_to_m": 0.1,
        "mom_standard": "POMI",
        "approval": _std_approval(),
        "dispositions": pdf_disps,
    }
    blocked_code = ""
    try:
        validate_mapping_contract(pdf_insp.to_dict(), pdf_map, [pdf_cav])
    except EITLGateError as exc:
        blocked_code = exc.code
    pdf_disps[wall_lyr.name]["paired_only"] = True
    pdf_res = run_calculation([pdf_cav], pdf_insp.to_dict(), pdf_map)
    act_pdf_cav_cl = pdf_res.groups[0].net_total if pdf_res.groups else 0.0
    checks.append(
        CheckResult(
            check_id="A1_pdf_4line_cavity_gate_and_cl",
            section="A1",
            seed=seed,
            passed=(blocked_code == "") and (_rel_err_pct(act_pdf_cav_cl, exp_pdf_cav_cl) <= 0.5),
            expected={"gate_blocked": "", "pair_ratio_min": 0.95, "centerline_m": exp_pdf_cav_cl},
            actual={
                "gate_blocked": blocked_code,
                "pair_ratio": wall_lyr.parallel_pair_ratio,
                "centerline_m": act_pdf_cav_cl,
            },
            error_pct=_signed_err_pct(act_pdf_cav_cl, exp_pdf_cav_cl),
            notes="compute_paired_wall_centerlines_from_items reports pair_ratio~0.52 on 100%-paired 4-line cavity PDF",
        )
    )

    # Check A1.3a: 3mm gap healed & 150mm broken polygon quarantined
    act_floor = grp_by_layer["A-FLOOR-GAP"].net_total
    quar_open = [q for q in res.quarantined_defects if q.code == "QUARANTINED_OPEN_POLYLINE"]
    checks.append(
        CheckResult(
            check_id="A1_gap_heal_3mm_and_quarantine_150mm",
            section="A1",
            seed=seed,
            passed=_rel_err_pct(act_floor, exp_healed_area) <= 0.1 and len(quar_open) == 1,
            expected={"healed_area_m2": exp_healed_area, "quarantined_count": 1},
            actual={"healed_area_m2": act_floor, "quarantined_count": len(quar_open)},
            error_pct=_signed_err_pct(act_floor, exp_healed_area),
            notes="3mm drafting gap healed; 150mm broken polygon quarantined",
        )
    )

    # Check A1.3b: Dynamic *U* blocks + ATTRIB + continuous vs gapped door opening deduction
    act_doors = grp_by_layer["A-DOORS"].net_total
    act_cont_door = grp_by_layer["A-WALL-CONT-DOOR"].net_total
    act_gap_door = grp_by_layer["A-WALL-GAP-DOOR"].net_total
    blk_attrs = insp.intelligence.block_attributes
    resolved_names = sorted({ba["block_name"] for ba in blk_attrs})
    ar_rooms_attr = sorted({ba["attributes"].get("ROOM", "") for ba in blk_attrs})
    checks.append(
        CheckResult(
            check_id="A1_dynamic_blocks_attrib_and_openings",
            section="A1",
            seed=seed,
            passed=(
                act_doors == 2.0
                and resolved_names == ["DOOR_900"]
                and ar_rooms_attr == ["حمام", "غرفة نوم"]
                and _rel_err_pct(act_cont_door, exp_cont_wall_net) <= 0.1
                and _rel_err_pct(act_gap_door, exp_gap_wall_net) <= 0.1
            ),
            expected={
                "door_count": 2.0,
                "resolved_block": ["DOOR_900"],
                "attrib_rooms": ["حمام", "غرفة نوم"],
                "cont_wall_net_m2": exp_cont_wall_net,
                "gapped_wall_net_m2": exp_gap_wall_net,
            },
            actual={
                "door_count": act_doors,
                "resolved_block": resolved_names,
                "attrib_rooms": ar_rooms_attr,
                "cont_wall_net_m2": act_cont_door,
                "gapped_wall_net_m2": act_gap_door,
            },
            error_pct=max(_rel_err_pct(act_cont_door, exp_cont_wall_net), _rel_err_pct(act_gap_door, exp_gap_wall_net)),
            notes=f"Dynamic block {anon_name}->DOOR_900 with MARK/WIDTH/HEIGHT/Arabic ROOM ATTRIB",
        )
    )

    # Check A1.4: Pure-Python geometry fallback parity (OPENQTO_FORCE_PURE_GEOM=1) via isolated subprocess
    pure_script = f"""
import json, math
from pathlib import Path
from openqto._geom_compat import HAS_SHAPELY, LineString, Polygon, box
from openqto.adapters.dxf_adapter import DXFAdapter
from openqto.calculator import run_calculation

p = Path({str(dxf_path)!r})
ad = DXFAdapter(p)
insp = ad.inspect()
mapping = {json.dumps(mapping, ensure_ascii=False)}
mapping["inspection_id"] = insp.inspection_id
mapping["source_sha256"] = insp.source_sha256
res = run_calculation([p], insp.to_dict(), mapping)
groups = {{g.layer_or_class: g.net_total for g in res.groups}}

# Adversarial non-convex parity primitives
L_poly = Polygon([(0, 0), (10, 0), (10, 5), (5, 5), (5, 10), (0, 10)])
notch_len = LineString([(6, 6), (9, 9)]).intersection(L_poly).length
buf_neg_area = L_poly.buffer(-0.5).area

pts_c = []
for i in range(40):
    a = math.pi * i / 39.0
    pts_c.append((10.0 * math.cos(a), 10.0 * math.sin(a)))
for i in range(39, -1, -1):
    a = math.pi * i / 39.0
    pts_c.append((8.0 * math.cos(a), 8.0 * math.sin(a)))
c_poly = Polygon(pts_c)
c_inter_area = c_poly.intersection(box(-12, 0, 12, 12)).area

p_hole = Polygon([(0, 0), (10, 0), (10, 10), (0, 10)], holes=[[(1, 1), (4, 1), (4, 9), (1, 9)]])
u_len = box(0, 0, 4, 4).union(box(2, 0, 6, 4)).length

print(json.dumps({{
    "has_shapely": HAS_SHAPELY,
    "groups": groups,
    "notch_len": round(notch_len, 4),
    "buf_neg_area": round(buf_neg_area, 4),
    "c_inter_area": round(c_inter_area, 4),
    "hole_centroid_x": round(p_hole.centroid.x, 4),
    "union_length": round(u_len, 4),
}}))
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ENGINE_ROOT)
    env["OPENQTO_FORCE_PURE_GEOM"] = "1"
    proc = subprocess.run(
        [sys.executable, "-c", pure_script],
        cwd=str(tmp_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    pure_out = json.loads(proc.stdout.strip().splitlines()[-1])

    shp_groups = {g.layer_or_class: g.net_total for g in res.groups}
    max_dxf_diff = max(abs(shp_groups[k] - pure_out["groups"].get(k, 0.0)) for k in shp_groups)
    checks.append(
        CheckResult(
            check_id="A1_pure_geom_dxf_parity",
            section="A1",
            seed=seed,
            passed=(not pure_out["has_shapely"]) and max_dxf_diff <= 1e-3,
            expected=shp_groups,
            actual=pure_out["groups"],
            error_pct=round(max_dxf_diff, 4),
            notes="Shapely vs OPENQTO_FORCE_PURE_GEOM=1 parity on standard straight DXF walls/floors",
        )
    )

    # Compare pure-Python vs Shapely on adversarial non-convex primitives
    l_poly = Polygon([(0, 0), (10, 0), (10, 5), (5, 5), (5, 10), (0, 10)])
    shp_buf_neg = round(l_poly.buffer(-0.5).area, 4)
    pts_c = [(10.0 * math.cos(math.pi * i / 39.0), 10.0 * math.sin(math.pi * i / 39.0)) for i in range(40)] + [
        (8.0 * math.cos(math.pi * i / 39.0), 8.0 * math.sin(math.pi * i / 39.0)) for i in range(39, -1, -1)
    ]
    shp_c_inter = round(Polygon(pts_c).intersection(box(-12, 0, 12, 12)).area, 4)
    shp_hole_cx = round(
        Polygon([(0, 0), (10, 0), (10, 10), (0, 10)], holes=[[(1, 1), (4, 1), (4, 9), (1, 9)]]).centroid.x, 4
    )
    shp_u_len = round(box(0, 0, 4, 4).union(box(2, 0, 6, 4)).length, 4)

    adv_parity_ok = (
        abs(pure_out["notch_len"] - 0.0) <= 1e-3
        and _rel_err_pct(pure_out["buf_neg_area"], shp_buf_neg) <= 1.0
        and _rel_err_pct(pure_out["c_inter_area"], shp_c_inter) <= 1.0
        and abs(pure_out["hole_centroid_x"] - shp_hole_cx) <= 0.05
        and _rel_err_pct(pure_out["union_length"], shp_u_len) <= 1.0
    )
    checks.append(
        CheckResult(
            check_id="A1_pure_geom_nonconvex_parity",
            section="A1",
            seed=seed,
            passed=adv_parity_ok,
            expected={
                "notch_len": 0.0,
                "buf_neg_area": shp_buf_neg,
                "c_inter_area": shp_c_inter,
                "hole_centroid_x": shp_hole_cx,
                "union_length": shp_u_len,
            },
            actual={
                "notch_len": pure_out["notch_len"],
                "buf_neg_area": pure_out["buf_neg_area"],
                "c_inter_area": pure_out["c_inter_area"],
                "hole_centroid_x": pure_out["hole_centroid_x"],
                "union_length": pure_out["union_length"],
            },
            error_pct=_signed_err_pct(pure_out["c_inter_area"], shp_c_inter),
            notes=(
                "Non-convex LineString.intersection AABB fallback, buffer(-d) AABB fallback, >64v convex-hull fallback"
            ),
        )
    )
    return checks


def run_section_a2(seed: int, tmp_dir: Path) -> list[CheckResult]:
    """A2: Room finishes with nested column/shaft islands, L-room tagging, multi-plan Model Space & grids."""
    rng = random.Random(seed + 17)
    checks: list[CheckResult] = []

    # --- A2.1: Multi-room finish plan with internal column/shaft islands + L-shaped room ---
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    msp = doc.modelspace()

    # Create 4 rooms (each < 25% of total canvas so extract_rooms accepts all of them)
    room_w = round(rng.uniform(6.0, 9.0), 2)
    room_h = round(rng.uniform(5.0, 7.5), 2)
    col_s = round(rng.uniform(0.8, 1.4), 2)
    shaft_w = round(rng.uniform(1.2, 2.0), 2)
    shaft_h = round(rng.uniform(1.0, 1.8), 2)

    # Room 1 (bottom-left): rectangular room with internal column island on A-FINISH
    msp.add_lwpolyline(
        [(0, 0), (room_w, 0), (room_w, room_h), (0, room_h)], close=True, dxfattribs={"layer": "A-FINISH"}
    )
    msp.add_lwpolyline(
        [(2.0, 2.0), (2.0 + col_s, 2.0), (2.0 + col_s, 2.0 + col_s), (2.0, 2.0 + col_s)],
        close=True,
        dxfattribs={"layer": "A-FINISH"},
    )
    msp.add_text("LIVING ROOM", dxfattribs={"layer": "A-TEXT", "insert": (1.0, 1.0), "height": 0.3})

    # Room 2 (bottom-right): rectangular room with internal shaft island on A-FINISH
    ox2 = room_w + 1.0
    msp.add_lwpolyline(
        [(ox2, 0), (ox2 + room_w, 0), (ox2 + room_w, room_h), (ox2, room_h)],
        close=True,
        dxfattribs={"layer": "A-FINISH"},
    )
    msp.add_lwpolyline(
        [
            (ox2 + 2.0, 1.5),
            (ox2 + 2.0 + shaft_w, 1.5),
            (ox2 + 2.0 + shaft_w, 1.5 + shaft_h),
            (ox2 + 2.0, 1.5 + shaft_h),
        ],
        close=True,
        dxfattribs={"layer": "A-FINISH"},
    )
    msp.add_text("OFFICE 102", dxfattribs={"layer": "A-TEXT", "insert": (ox2 + 1.0, 1.0), "height": 0.3})

    # Room 3 (top-left): L-shaped room (cut out top-right quadrant) + fixture placed OUTSIDE in concave notch!
    oy3 = room_h + 1.0
    lw, lh = room_w, room_h
    l_pts = [(0, oy3), (lw, oy3), (lw, oy3 + lh * 0.5), (lw * 0.5, oy3 + lh * 0.5), (lw * 0.5, oy3 + lh), (0, oy3 + lh)]
    msp.add_lwpolyline(l_pts, close=True, dxfattribs={"layer": "A-FINISH"})
    msp.add_text("BEDROOM 103", dxfattribs={"layer": "A-TEXT", "insert": (1.0, oy3 + 1.0), "height": 0.3})
    # Fixture placed STRICTLY OUTSIDE BEDROOM 103 inside the empty concave notch!
    notch_pt = (lw * 0.75, oy3 + lh * 0.75)
    msp.add_circle(notch_pt, radius=0.2, dxfattribs={"layer": "A-FIXTURE"})

    # Room 4 (top-right): HATCH with internal island hole (control check for HATCH island deduction)
    ox4, oy4 = room_w + 1.0, room_h + 1.0
    hatch = msp.add_hatch(dxfattribs={"layer": "A-FINISH-HATCH"})
    hatch.paths.add_polyline_path(
        [(ox4, oy4), (ox4 + room_w, oy4), (ox4 + room_w, oy4 + room_h), (ox4, oy4 + room_h)],
        is_closed=True,
    )
    hatch.paths.add_polyline_path(
        [
            (ox4 + 2.0, oy4 + 1.5),
            (ox4 + 2.0 + col_s, oy4 + 1.5),
            (ox4 + 2.0 + col_s, oy4 + 1.5 + col_s),
            (ox4 + 2.0, oy4 + 1.5 + col_s),
        ],
        is_closed=True,
    )
    msp.add_text("KITCHEN", dxfattribs={"layer": "A-TEXT", "insert": (ox4 + 1.0, oy4 + 1.0), "height": 0.3})

    # Borderless structural grid axes around the plan (A, B, C / 1, 2, 3)
    grid_xs = [0.0, room_w + 0.5, 2 * room_w + 1.0]
    grid_ys = [0.0, room_h + 0.5, 2 * room_h + 1.0]
    for lbl, gx in zip(["A", "B", "C"], grid_xs, strict=True):
        msp.add_line((gx, -1.5), (gx, grid_ys[-1] + 1.5), dxfattribs={"layer": "S-GRID"})
        msp.add_text(lbl, dxfattribs={"layer": "S-GRID", "insert": (gx, grid_ys[-1] + 2.0), "height": 0.35})
    for lbl, gy in zip(["1", "2", "3"], grid_ys, strict=True):
        msp.add_line((-1.5, gy), (grid_xs[-1] + 1.5, gy), dxfattribs={"layer": "S-GRID"})
        msp.add_text(lbl, dxfattribs={"layer": "S-GRID", "insert": (-2.0, gy), "height": 0.35})

    p_isl = tmp_dir / f"a2_islands_seed_{seed}.dxf"
    doc.saveas(p_isl)

    ad_isl = DXFAdapter(p_isl)
    insp_isl = ad_isl.inspect()
    insp_isl_d = insp_isl.to_dict()

    exp_room1_net = round(room_w * room_h - col_s * col_s, 4)
    exp_room2_net = round(room_w * room_h - shaft_w * shaft_h, 4)
    exp_room3_net = round(0.75 * room_w * room_h, 4)
    exp_poly_finish_net = round(exp_room1_net + exp_room2_net + exp_room3_net, 4)
    exp_hatch_net = round(room_w * room_h - col_s * col_s, 4)

    rooms_by_name = {r.name: r.area_raw for r in insp_isl.intelligence.rooms}
    liv_area_insp = rooms_by_name.get("LIVING ROOM", 0.0)
    checks.append(
        CheckResult(
            check_id="A2_extract_rooms_deducts_islands",
            section="A2",
            seed=seed,
            passed=abs(liv_area_insp - exp_room1_net) <= 0.05,
            expected=exp_room1_net,
            actual=liv_area_insp,
            error_pct=_signed_err_pct(liv_area_insp, exp_room1_net),
            notes="extract_rooms() reports gross polygon area without deducting internal column/shaft islands",
        )
    )

    disps_isl: dict[str, Any] = {lp.name: {"status": "EXCLUDED"} for lp in insp_isl.layers_or_classes}
    disps_isl["A-FINISH"] = {
        "status": "MAPPED",
        "measurement_mode": "closed_polygon_area",
        "title": "Polyline Room Finishes",
        "discipline": "Architectural",
    }
    disps_isl["A-FINISH-HATCH"] = {
        "status": "MAPPED",
        "measurement_mode": "hatch_area",
        "title": "Hatch Room Finish w Island",
        "discipline": "Architectural",
    }
    disps_isl["A-FIXTURE"] = {
        "status": "MAPPED",
        "measurement_mode": "entity_count",
        "title": "Exterior Notch Fixture",
        "discipline": "Architectural",
    }
    res_isl = run_calculation(
        [p_isl],
        insp_isl_d,
        {
            "source_sha256": insp_isl.source_sha256,
            "inspection_id": insp_isl.inspection_id,
            "unit_scale_to_m": 1.0,
            "mom_standard": "POMI",
            "approval": _std_approval(),
            "dispositions": disps_isl,
        },
    )
    g_map = {g.layer_or_class: g for g in res_isl.groups}
    act_poly_net = g_map["A-FINISH"].net_total
    act_hatch_net = g_map["A-FINISH-HATCH"].net_total
    checks.append(
        CheckResult(
            check_id="A2_closed_poly_island_deduction",
            section="A2",
            seed=seed,
            passed=_rel_err_pct(act_poly_net, exp_poly_finish_net) <= 0.1,
            expected=exp_poly_finish_net,
            actual=act_poly_net,
            error_pct=_signed_err_pct(act_poly_net, exp_poly_finish_net),
            notes="closed_polygon_area conserves union (gross area) instead of subtracting interior island voids",
        )
    )
    checks.append(
        CheckResult(
            check_id="A2_hatch_island_deduction_control",
            section="A2",
            seed=seed,
            passed=_rel_err_pct(act_hatch_net, exp_hatch_net) <= 0.1,
            expected=exp_hatch_net,
            actual=act_hatch_net,
            error_pct=_signed_err_pct(act_hatch_net, exp_hatch_net),
            notes="Control: DXF HATCH with inner island boundary ring deducts hole correctly",
        )
    )

    fix_rows = [r for r in res_isl.ledger_rows if r.layer_or_class == "A-FIXTURE"]
    notch_room_ref = fix_rows[0].room_ref if fix_rows else ""
    checks.append(
        CheckResult(
            check_id="A2_L_room_notch_room_ref_false_tag",
            section="A2",
            seed=seed,
            passed=(notch_room_ref == ""),
            expected="",
            actual=notch_room_ref,
            notes="_find_room() uses axis-aligned bbox box(*rb) instead of actual L-room polygon",
        )
    )

    v_axes_n = len(insp_isl.intelligence.grid_system.vertical_axes)
    h_axes_n = len(insp_isl.intelligence.grid_system.horizontal_axes)
    checks.append(
        CheckResult(
            check_id="A2_borderless_modelspace_grid_axes",
            section="A2",
            seed=seed,
            passed=(v_axes_n == 3 and h_axes_n == 3),
            expected={"vertical_axes": 3, "horizontal_axes": 3},
            actual={"vertical_axes": v_axes_n, "horizontal_axes": h_axes_n},
            notes=(
                "extract_grid_axes() 3.2% outer margin strip deletes perimeter grid labels when no sheet border exists"
            ),
        )
    )

    # --- A2.2: Multi-plan Model Space Layout (Unframed & Framed) ---
    plan_specs = [
        ("GROUND FLOOR PLAN", 0.0, round(rng.uniform(9.0, 12.0), 2), round(rng.uniform(7.0, 9.0), 2)),
        ("FIRST FLOOR PLAN", 24.0, round(rng.uniform(7.5, 10.5), 2), round(rng.uniform(6.5, 8.5), 2)),
        ("ROOF PLAN", 48.0, round(rng.uniform(6.0, 8.5), 2), round(rng.uniform(5.5, 7.5), 2)),
    ]

    # Case A: Unframed side-by-side Model Space (>100 entities total, realistic multi-room layout without sheet frames)
    doc_uf = ezdxf.new("R2010")
    doc_uf.header["$INSUNITS"] = 6
    msp_uf = doc_uf.modelspace()
    for title, ox, pw, ph in plan_specs:
        for off in (0.0, 0.20):
            _add_rect_ring_lines(msp_uf, ox - off, -off, ox + pw + off, ph + off, "A-WALL")
        # 2x2 internal rooms + small interior fixtures (no single monolithic slab pretending to be a title frame)
        for rx in range(2):
            for ry in range(2):
                x0 = ox + rx * (pw * 0.5) + 0.15
                y0 = ry * (ph * 0.5) + 0.15
                x1 = ox + (rx + 1) * (pw * 0.5) - 0.15
                y1 = (ry + 1) * (ph * 0.5) - 0.15
                msp_uf.add_lwpolyline(
                    [(x0, y0), (x1, y0), (x1, y1), (x0, y1)], close=True, dxfattribs={"layer": "A-FINISH"}
                )
                for k in range(6):
                    fx = x0 + 0.2 + k * 0.4
                    msp_uf.add_line((fx, y0 + 0.2), (fx, y0 + 0.9), dxfattribs={"layer": "A-FURN"})
        msp_uf.add_text(title, dxfattribs={"layer": "A-TEXT", "insert": (ox + 1.5, -1.8), "height": 0.4})
    p_uf = tmp_dir / f"a2_multiplan_unframed_seed_{seed}.dxf"
    doc_uf.saveas(p_uf)
    insp_uf = DXFAdapter(p_uf).inspect()
    uf_titles = [v.title for v in insp_uf.views]
    exp_uf_titles = [p[0] for p in plan_specs]
    checks.append(
        CheckResult(
            check_id="A2_multiplan_unframed_clustering",
            section="A2",
            seed=seed,
            passed=(len(insp_uf.views) == 3 and set(uf_titles) == set(exp_uf_titles)),
            expected={"view_count": 3, "titles": exp_uf_titles},
            actual={
                "view_count": len(insp_uf.views),
                "titles": uf_titles,
                "detected_from": [v.detected_from for v in insp_uf.views],
            },
            notes=(
                "Side-by-side unframed plans fail spatial clustering because 0.40*core_h "
                "strips all vertical exterior walls"
            ),
        )
    )

    # Case B: Framed side-by-side Model Space -> verify detect_views_and_clusters + plan_sections isolation
    doc_fr = ezdxf.new("R2010")
    doc_fr.header["$INSUNITS"] = 6
    msp_fr = doc_fr.modelspace()
    exp_sections: dict[str, dict[str, float]] = {}
    for title, ox, pw, ph in plan_specs:
        msp_fr.add_lwpolyline(
            [(ox - 3.0, -4.0), (ox + 16.0, -4.0), (ox + 16.0, 13.0), (ox - 3.0, 13.0)],
            close=True,
            dxfattribs={"layer": "A-BORDER"},
        )
        for off in (0.0, 0.20):
            _add_rect_ring_lines(msp_fr, ox - off, -off, ox + pw + off, ph + off, "A-WALL")
        msp_fr.add_lwpolyline(
            [(ox, 0), (ox + pw, 0), (ox + pw, ph), (ox, ph)], close=True, dxfattribs={"layer": "A-FINISH"}
        )
        for k in range(10):
            msp_fr.add_line((ox + 0.5 + k * 0.4, 1.0), (ox + 0.5 + k * 0.4, 2.0), dxfattribs={"layer": "A-FURN"})
        msp_fr.add_text(title, dxfattribs={"layer": "A-TEXT", "insert": (ox + 1.0, -2.5), "height": 0.4})
        exp_sections[title] = {
            "area_m2": round(pw * ph, 4),
            "wall_cl_m": round(2.0 * ((pw + 0.20) + (ph + 0.20)), 4),
        }
    p_fr = tmp_dir / f"a2_multiplan_framed_seed_{seed}.dxf"
    doc_fr.saveas(p_fr)
    insp_fr = DXFAdapter(p_fr).inspect()
    iso_ok = False
    act_sections: dict[str, dict[str, float]] = {}
    if len(insp_fr.views) == 3:
        fr_map = {
            "source_sha256": insp_fr.source_sha256,
            "inspection_id": insp_fr.inspection_id,
            "unit_scale_to_m": 1.0,
            "mom_standard": "POMI",
            "approval": _std_approval(),
            "dispositions": {
                "A-BORDER": {"status": "EXCLUDED"},
                "A-FURN": {"status": "EXCLUDED"},
                "A-TEXT": {"status": "EXCLUDED"},
                "A-FINISH": {
                    "status": "MAPPED",
                    "measurement_mode": "closed_polygon_area",
                    "title": "Floor Finish",
                    "discipline": "Architectural",
                },
                "A-WALL": {
                    "status": "MAPPED",
                    "measurement_mode": "paired_centerline_length",
                    "title": "Walls",
                    "discipline": "Architectural",
                },
            },
            "plans": [
                {"plan_id": f"P{i + 1}", "title": v.title, "view_id": v.view_id, "dispositions": {}}
                for i, v in enumerate(insp_fr.views)
            ],
        }
        res_fr = run_calculation([p_fr], insp_fr.to_dict(), fr_map)
        for sec in res_fr.plan_sections:
            sg = {g.layer_or_class: g.net_total for g in sec.groups}
            act_sections[sec.title] = {
                "area_m2": sg.get("A-FINISH", 0.0),
                "wall_cl_m": sg.get("A-WALL", 0.0),
            }
        iso_ok = len(res_fr.plan_sections) == 3 and all(
            k in act_sections
            and abs(act_sections[k]["area_m2"] - exp_sections[k]["area_m2"]) <= 0.01
            and abs(act_sections[k]["wall_cl_m"] - exp_sections[k]["wall_cl_m"]) <= 0.01
            for k in exp_sections
        )
    checks.append(
        CheckResult(
            check_id="A2_multiplan_framed_plan_sections_isolation",
            section="A2",
            seed=seed,
            passed=iso_ok,
            expected=exp_sections,
            actual=act_sections,
            notes="Framed 3-plan Model Space view detection and plan_sections zero cross-plan leakage",
        )
    )
    return checks


def run_section_a3(seed: int, tmp_dir: Path) -> list[CheckResult]:
    """A3: Arabic RTL, Legacy Encoding, Presentation Forms & International UTF-8 Torture (.dxf & .pdf)."""
    rng = random.Random(seed + 31)
    checks: list[CheckResult] = []
    rm_no = rng.randint(10, 99)
    dim_m = round(rng.uniform(3.2, 6.8), 2)

    # 1. Reversed visual-order Arabic room names
    rev_cases = [
        ("مون ةفرغ", "غرفة نوم"),
        ("مامح", "حمام"),
        ("لابقتسا", "استقبال"),
        ("خبطم", "مطبخ"),
    ]
    rev_cad_ok = all(decode_cad_text(raw).text == exp for raw, exp in rev_cases)
    rev_pdf_ok = all(normalize_pdf_text(raw).text == exp for raw, exp in rev_cases)
    checks.append(
        CheckResult(
            check_id="A3_reversed_arabic_visual_order",
            section="A3",
            seed=seed,
            passed=rev_cad_ok and rev_pdf_ok,
            expected=dict(rev_cases),
            actual={
                "cad": {raw: decode_cad_text(raw).text for raw, _ in rev_cases},
                "pdf": {raw: normalize_pdf_text(raw).text for raw, _ in rev_cases},
            },
            notes="Standard LTR-visual-reversed Arabic room names",
        )
    )

    # 2. Word-wise reversed Arabic & 'لاقتسا' stem edge case
    ww_cad = decode_cad_text("ةفرغ مون").text
    stem_typo_cad = decode_cad_text("لاقتسا").text
    checks.append(
        CheckResult(
            check_id="A3_wordwise_reversed_and_stem_typo",
            section="A3",
            seed=seed,
            passed=(ww_cad == "غرفة نوم"),
            expected={"ةفرغ مون": "غرفة نوم", "لاقتسا": "استقال (note: reception reversed is لابقتسا)"},
            actual={"ةفرغ مون": ww_cad, "لاقتسا": stem_typo_cad},
            notes="Full-string reversal turns word-wise reversed 'ةفرغ مون' into 'نوم غرفة'",
        )
    )

    # 3. Arabic Presentation Forms-B (DXF vs PDF + DXF extract_rooms impact!)
    pf_logical = "\ufed0\ufeae\ufed3\ufe94 \ufee7\ufeee\ufee1"  # غرفة نوم in Presentation Forms-B
    pf_reversed = "\ufee1\ufeee\ufee7 \ufe94\ufed3\ufeae\ufed0"  # reversed Presentation Forms-B
    pf_cad_log = decode_cad_text(pf_logical).text
    pf_cad_rev = decode_cad_text(pf_reversed).text
    pf_pdf_log = normalize_pdf_text(pf_logical).text
    pf_pdf_rev = normalize_pdf_text(pf_reversed).text

    # Verify real DXF room extraction failure with Presentation Forms-B
    doc_pf = ezdxf.new("R2010")
    doc_pf.header["$INSUNITS"] = 6
    msp_pf = doc_pf.modelspace()
    msp_pf.add_lwpolyline([(0, 0), (20, 0), (20, 20), (0, 20)], close=True, dxfattribs={"layer": "A-SITE"})
    msp_pf.add_lwpolyline([(1, 1), (6, 1), (6, 5), (1, 5)], close=True, dxfattribs={"layer": "A-FINISH"})
    msp_pf.add_text(pf_logical, dxfattribs={"layer": "A-TEXT", "insert": (3.0, 3.0), "height": 0.3})
    p_pf = tmp_dir / f"a3_pf_seed_{seed}.dxf"
    doc_pf.saveas(p_pf)
    pf_rooms = DXFAdapter(p_pf).inspect().intelligence.rooms
    checks.append(
        CheckResult(
            check_id="A3_arabic_presentation_forms_dxf_vs_pdf",
            section="A3",
            seed=seed,
            passed=(pf_cad_log == "غرفة نوم" and pf_cad_rev == "غرفة نوم" and len(pf_rooms) == 1),
            expected={
                "cad_logical": "غرفة نوم",
                "cad_reversed": "غرفة نوم",
                "pdf_logical": "غرفة نوم",
                "pdf_reversed": "غرفة نوم",
                "dxf_rooms_detected": 1,
            },
            actual={
                "cad_logical": pf_cad_log,
                "cad_reversed": pf_cad_rev,
                "pdf_logical": pf_pdf_log,
                "pdf_reversed": pf_pdf_rev,
                "dxf_rooms_detected": len(pf_rooms),
            },
            notes="decode_cad_text() never calls normalize_arabic_presentation_forms(), breaking DXF room detection",
        )
    )

    # 4. CP1256 mojibake + Arabic-Indic digits + mixed Arabic+English+numbers
    cp_raw = "غرفة نوم".encode("cp1256").decode("latin-1")
    cp_cad = decode_cad_text(cp_raw).text
    cp_pdf = normalize_pdf_text(cp_raw).text
    digits_raw = "٣٫٦٠"
    digits_cad = decode_cad_text(digits_raw).text
    mixed_logical = f"غرفة نوم {rm_no:02d} - {dim_m:.2f}m"
    mixed_visual = f"{dim_m:.2f}m - {rm_no:02d} مون ةفرغ"
    mixed_log_cad = decode_cad_text(mixed_logical).text
    mixed_vis_cad = decode_cad_text(mixed_visual).text
    checks.append(
        CheckResult(
            check_id="A3_cp1256_digits_and_mixed_bidi",
            section="A3",
            seed=seed,
            passed=(
                cp_cad == "غرفة نوم"
                and cp_pdf == "غرفة نوم"
                and digits_cad == "3.60"
                and mixed_log_cad == mixed_logical
                and mixed_vis_cad == mixed_logical
            ),
            expected={
                "cp1256": "غرفة نوم",
                "digits": "3.60",
                "mixed_logical": mixed_logical,
                "mixed_visual": mixed_logical,
            },
            actual={
                "cp1256_cad": cp_cad,
                "cp1256_pdf": cp_pdf,
                "digits_cad": digits_cad,
                "mixed_logical": mixed_log_cad,
                "mixed_visual": mixed_vis_cad,
            },
            notes="CP1256 mojibake recovery, Arabic-Indic decimal conversion, and mixed BiDi labels",
        )
    )

    # 5. Logical Arabic false-positive reversal trap (substring match on 'مون' and 'ملس')
    logical_ar_terms = [
        "شباك ألمونيوم",
        "باب ألمونيوم",
        "مونة أسمنتية",
        "خرسانة ملساء",
        "محارة ناعمة ملساء",
    ]
    ar_corrupted_cad = {t: decode_cad_text(t).text for t in logical_ar_terms if decode_cad_text(t).text != t}
    ar_corrupted_pdf = {t: normalize_pdf_text(t).text for t in logical_ar_terms if normalize_pdf_text(t).text != t}
    checks.append(
        CheckResult(
            check_id="A3_logical_arabic_false_reversal_bug",
            section="A3",
            seed=seed,
            passed=(len(ar_corrupted_cad) == 0 and len(ar_corrupted_pdf) == 0),
            expected={"corrupted_cad_count": 0, "corrupted_pdf_count": 0},
            actual={
                "corrupted_cad_count": len(ar_corrupted_cad),
                "corrupted_pdf_count": len(ar_corrupted_pdf),
                "corrupted_cad": ar_corrupted_cad,
            },
            notes="Substring match 'stem in text' on 'مون'/'ملس' reverses aluminum/mortar/smooth-concrete Arabic terms",
        )
    )

    # 6. Valid European UTF-8 accented strings (French / German / Portuguese)
    eu_strings = [
        "créée",
        "étanchéité",
        "façade",
        "Bemaßung",
        "Straße",
        "Größe",
        "Maßänderung",
        "construção",
        "seção",
        "rééducation",
        "agréée",
    ]
    eu_cad_failures: dict[str, dict[str, Any]] = {}
    eu_pdf_failures: dict[str, dict[str, Any]] = {}
    for s in eu_strings:
        dc = decode_cad_text(s)
        dp = normalize_pdf_text(s)
        if dc.text != s or not dc.is_readable or dc.is_arabic:
            eu_cad_failures[s] = {"text": dc.text, "readable": dc.is_readable, "method": dc.encoding_method}
        if dp.text != s or not dp.is_readable or dp.is_arabic:
            eu_pdf_failures[s] = {"text": dp.text, "readable": dp.is_readable, "method": dp.encoding_method}

    checks.append(
        CheckResult(
            check_id="A3_european_utf8_false_mojibake",
            section="A3",
            seed=seed,
            passed=(len(eu_cad_failures) == 0 and len(eu_pdf_failures) == 0),
            expected={"cad_failures": 0, "pdf_failures": 0},
            actual={
                "cad_failures": len(eu_cad_failures),
                "pdf_failures": len(eu_pdf_failures),
                "cad_details": eu_cad_failures,
                "pdf_details": eu_pdf_failures,
            },
            notes="MOJIBAKE_LATIN1_RE kills 'créée'/'Größe'/'construção'; CP1256 corrupts 'Maßänderung'->'Maكنnderung'",
        )
    )

    # 7. AutoCAD legacy %% control codes (observed in 18_CCWI corpus)
    pct_cases = {"%%uGREAT ROOM": "GREAT ROOM", "%%c200": "Ø200", "%%p0.05": "±0.05", "%%d45": "45°"}
    pct_actual = {k: decode_cad_text(k).text for k in pct_cases}
    checks.append(
        CheckResult(
            check_id="A3_autocad_percent_control_codes",
            section="A3",
            seed=seed,
            passed=all(not v.startswith("%%") for v in pct_actual.values()),
            expected=pct_cases,
            actual=pct_actual,
            notes="AutoCAD %%u/%%c/%%p/%%d codes left unstripped in decode_cad_text()",
        )
    )
    return checks


def _build_scanned_architectural_pdf(
    pdf_path: Path,
    *,
    bldg_w_m: float,
    bldg_h_m: float,
    split_ratio: float,
    skew_deg: float,
    wall_style: str,
    stamp_rgba: tuple[int, int, int, int],
    stamp_rot_deg: float,
    stamp_box: bool = True,
    dpi: int = 200,
) -> dict[str, float]:
    """Renders a 1:100 architectural plan with scale bar, dims, red stamp + Arabic watermark, and skew."""
    paper_w_mm, paper_h_mm = 297.0, 210.0
    px_per_mm = dpi / 25.4
    w_px = round(paper_w_mm * px_per_mm)
    h_px = round(paper_h_mm * px_per_mm)
    img = Image.new("RGBA", (w_px, h_px), (255, 255, 255, 255))
    draw = ImageDraw.Draw(img)

    def mm_to_px(x_mm: float, y_mm: float) -> tuple[int, int]:
        return (round(x_mm * px_per_mm), round((paper_h_mm - y_mm) * px_per_mm))

    w_mm = bldg_w_m * 10.0  # 1:100 => 1m = 10mm
    h_mm = bldg_h_m * 10.0
    x0 = (paper_w_mm - w_mm) * 0.5
    y0 = 82.0
    x1 = x0 + w_mm
    y1 = y0 + h_mm
    t_mm = 2.5  # 250mm wall thickness on 1:100 sheet
    x_mid = x0 + w_mm * split_ratio

    if wall_style == "solid":
        draw.rectangle(
            [mm_to_px(x0 - t_mm / 2, y1 + t_mm / 2), mm_to_px(x1 + t_mm / 2, y0 - t_mm / 2)], fill=(15, 15, 15, 255)
        )
        draw.rectangle(
            [mm_to_px(x0 + t_mm / 2, y1 - t_mm / 2), mm_to_px(x_mid - t_mm / 2, y0 + t_mm / 2)],
            fill=(255, 255, 255, 255),
        )
        draw.rectangle(
            [mm_to_px(x_mid + t_mm / 2, y1 - t_mm / 2), mm_to_px(x1 - t_mm / 2, y0 + t_mm / 2)],
            fill=(255, 255, 255, 255),
        )
    else:
        lw = max(2, round(0.40 * px_per_mm))
        draw.rectangle(
            [mm_to_px(x0 - t_mm / 2, y1 + t_mm / 2), mm_to_px(x1 + t_mm / 2, y0 - t_mm / 2)],
            outline=(15, 15, 15, 255),
            width=lw,
        )
        draw.rectangle(
            [mm_to_px(x0 + t_mm / 2, y1 - t_mm / 2), mm_to_px(x_mid - t_mm / 2, y0 + t_mm / 2)],
            outline=(15, 15, 15, 255),
            width=lw,
        )
        draw.rectangle(
            [mm_to_px(x_mid + t_mm / 2, y1 - t_mm / 2), mm_to_px(x1 - t_mm / 2, y0 + t_mm / 2)],
            outline=(15, 15, 15, 255),
            width=lw,
        )

    dim_lw = max(1, round(0.30 * px_per_mm))
    # Top horizontal dimension
    draw.line([mm_to_px(x0, y1 + 14.0), mm_to_px(x1, y1 + 14.0)], fill=(20, 20, 20, 255), width=dim_lw)
    draw.line([mm_to_px(x0, y1 + 11.0), mm_to_px(x0, y1 + 17.0)], fill=(20, 20, 20, 255), width=dim_lw)
    draw.line([mm_to_px(x1, y1 + 11.0), mm_to_px(x1, y1 + 17.0)], fill=(20, 20, 20, 255), width=dim_lw)
    # Left vertical dimension
    draw.line([mm_to_px(x0 - 15.0, y0), mm_to_px(x0 - 15.0, y1)], fill=(20, 20, 20, 255), width=dim_lw)
    draw.line([mm_to_px(x0 - 18.0, y0), mm_to_px(x0 - 12.0, y0)], fill=(20, 20, 20, 255), width=dim_lw)
    draw.line([mm_to_px(x0 - 18.0, y1), mm_to_px(x0 - 12.0, y1)], fill=(20, 20, 20, 255), width=dim_lw)

    # Graphic scale bar: 0 to 5m (50mm wide at 1:100)
    for i in range(5):
        bx0 = 80.0 + i * 10.0
        bx1 = bx0 + 10.0
        fill_c = (15, 15, 15, 255) if i % 2 == 0 else (255, 255, 255, 255)
        draw.rectangle([mm_to_px(bx0, 31.0), mm_to_px(bx1, 28.0)], fill=fill_c, outline=(15, 15, 15, 255), width=2)

    latin_fp = _find_font(LATIN_FONT_CANDIDATES)
    arabic_fp = _find_font(ARABIC_FONT_CANDIDATES)
    font = ImageFont.truetype(latin_fp, round(4.5 * px_per_mm)) if latin_fp else ImageFont.load_default()
    font_lg = ImageFont.truetype(latin_fp, round(10.5 * px_per_mm)) if latin_fp else font
    font_ar = ImageFont.truetype(arabic_fp, round(10.0 * px_per_mm)) if arabic_fp else font_lg

    draw.text(mm_to_px((x0 + x1) * 0.5 - 10.0, y1 + 22.0), f"{bldg_w_m:.2f} m", fill=(15, 15, 15, 255), font=font)
    draw.text(mm_to_px(x0 - 38.0, (y0 + y1) * 0.5 + 3.0), f"{bldg_h_m:.2f} m", fill=(15, 15, 15, 255), font=font)
    draw.text(mm_to_px(78.0, 39.0), "0", fill=(15, 15, 15, 255), font=font)
    draw.text(mm_to_px(126.0, 39.0), "5 m", fill=(15, 15, 15, 255), font=font)
    draw.text(mm_to_px(75.0, 196.0), "GROUND FLOOR PLAN - SCALE 1:100", fill=(15, 15, 15, 255), font=font)

    # Stamp translucent red review watermark + Arabic "مسودة" across the plan
    overlay = Image.new("RGBA", (w_px, h_px), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    if stamp_box:
        odraw.rectangle([mm_to_px(55.0, 148.0), mm_to_px(245.0, 92.0)], outline=stamp_rgba, width=14)
    odraw.text(mm_to_px(62.0, 138.0), "PRELIMINARY", fill=stamp_rgba, font=font_lg)
    odraw.text(mm_to_px(62.0, 118.0), "NOT FOR CONSTRUCTION", fill=stamp_rgba, font=font_lg)
    odraw.text(mm_to_px(172.0, 138.0), "مسودة", fill=stamp_rgba, font=font_ar)
    overlay = overlay.rotate(stamp_rot_deg, resample=Image.BICUBIC, fillcolor=(0, 0, 0, 0))
    img = Image.alpha_composite(img, overlay).convert("RGB")
    img = img.rotate(-skew_deg, resample=Image.BICUBIC, fillcolor=(255, 255, 255))
    img.save(str(pdf_path), "PDF", resolution=float(dpi))

    # Exact analytical ground truth (meters / m2)
    t_m = 0.25
    footprint_m2 = round(bldg_w_m * bldg_h_m, 4)
    room1_w = bldg_w_m * split_ratio - t_m
    room2_w = bldg_w_m * (1.0 - split_ratio) - t_m
    room_h_clear = bldg_h_m - t_m
    rooms_area_m2 = round((room1_w + room2_w) * room_h_clear, 4)
    wall_cl_m = round(2.0 * (bldg_w_m + bldg_h_m) + bldg_h_m, 4)
    return {
        "scale_to_m": 0.10,
        "footprint_m2": footprint_m2,
        "rooms_area_m2": rooms_area_m2,
        "wall_cl_m": wall_cl_m,
    }


def run_section_a4(seed: int, tmp_dir: Path) -> list[CheckResult]:
    """A4: Skewed & red-stamped scanned raster PDF evaluation across 4 real-world regimes."""
    rng = random.Random(seed + 53)
    checks: list[CheckResult] = []

    bldg_w_m = round(rng.uniform(8.5, 11.5), 2)
    bldg_h_m = round(rng.uniform(5.5, 7.2), 2)
    split_r = round(rng.uniform(0.42, 0.58), 2)
    skew_pos = round(2.2 + rng.uniform(-0.3, 0.3), 2)
    skew_neg = round(-1.8 + rng.uniform(-0.3, 0.3), 2)

    scenarios = [
        ("pale_text_watermark_solid_pos", skew_pos, "solid", (220, 30, 30, 85), 25.0, False, True),
        ("bold_red_box_solid_pos", skew_pos, "solid", (220, 30, 30, 160), 14.0, True, False),
        ("bold_red_box_solid_neg", skew_neg, "solid", (220, 30, 30, 160), 14.0, True, False),
        ("crimson_dark_box_solid", skew_pos, "solid", (130, 15, 15, 225), 14.0, True, False),
        ("double_line_walls_red_box", skew_pos, "double", (220, 30, 30, 160), 25.0, False, False),
    ]

    for tag, skew, wstyle, rgba, srot, sbox, run_calc in scenarios:
        pdf_p = tmp_dir / f"a4_{tag}_seed_{seed}.pdf"
        gt = _build_scanned_architectural_pdf(
            pdf_p,
            bldg_w_m=bldg_w_m,
            bldg_h_m=bldg_h_m,
            split_ratio=split_r,
            skew_deg=skew,
            wall_style=wstyle,
            stamp_rgba=rgba,
            stamp_rot_deg=srot,
            stamp_box=sbox,
        )
        ad = PDFAdapter([pdf_p])
        insp = ad.inspect()
        _, _, ocr_texts = ad.extract_entities()
        pg = insp.intelligence.pdf_calibration["pages"][0]
        cal = pg["calibration"]
        det_skew = float(pg["skew_deg_corrected"])
        skew_err = round(abs(det_skew - skew), 3)
        rast_def = next((d.metrics for d in insp.defects if d.code == "PDF_RASTER_PAGE"), {})
        had_stamp = bool(rast_def.get("had_colored_stamp", False))
        ver_scale = cal.get("verified_scale_to_m")
        scale_err = _rel_err_pct(float(ver_scale), gt["scale_to_m"]) if ver_scale else 100.0
        scale_method = str(cal.get("verification_method") or "")

        lyrs = {lp.name: lp for lp in insp.layers_or_classes}
        eff_s = float(ver_scale) if ver_scale else gt["scale_to_m"]
        fp_m2 = (
            round(float(lyrs["PDF_RASTER_FOOTPRINT"].area_stats_raw.get("sum", 0.0)) * (eff_s**2), 4)
            if "PDF_RASTER_FOOTPRINT" in lyrs
            else 0.0
        )
        rm_m2 = (
            round(float(lyrs["PDF_RASTER_ROOMS"].area_stats_raw.get("sum", 0.0)) * (eff_s**2), 4)
            if "PDF_RASTER_ROOMS" in lyrs
            else 0.0
        )
        wl_m = (
            round(float(lyrs["PDF_RASTER_WALLS"].length_stats_raw.get("sum", 0.0)) * eff_s, 4)
            if "PDF_RASTER_WALLS" in lyrs
            else 0.0
        )

        calc_footprint_m2: float | None = None
        calc_rooms_m2: float | None = None
        calc_walls_m: float | None = None
        if run_calc and "PDF_RASTER_FOOTPRINT" in lyrs and "PDF_RASTER_ROOMS" in lyrs and "PDF_RASTER_WALLS" in lyrs:
            r_disps = {lp.name: {"status": "EXCLUDED"} for lp in insp.layers_or_classes}
            r_disps["PDF_RASTER_FOOTPRINT"] = {
                "status": "MAPPED",
                "measurement_mode": "closed_polygon_area",
                "title": "Raster Footprint",
                "discipline": "Architectural",
            }
            r_disps["PDF_RASTER_ROOMS"] = {
                "status": "MAPPED",
                "measurement_mode": "closed_polygon_area",
                "title": "Raster Clear Rooms",
                "discipline": "Architectural",
            }
            r_disps["PDF_RASTER_WALLS"] = {
                "status": "MAPPED",
                "measurement_mode": "raw_length",
                "title": "Raster Wall Centerlines",
                "discipline": "Architectural",
            }
            r_map = {
                "source_sha256": insp.source_sha256,
                "inspection_id": insp.inspection_id,
                "unit_scale_to_m": eff_s,
                "mom_standard": "POMI",
                "approval": _std_approval(),
                "dispositions": r_disps,
            }
            r_res = run_calculation([pdf_p], insp.to_dict(), r_map)
            rg = {g.layer_or_class: g.net_total for g in r_res.groups}
            calc_footprint_m2 = rg.get("PDF_RASTER_FOOTPRINT")
            calc_rooms_m2 = rg.get("PDF_RASTER_ROOMS")
            calc_walls_m = rg.get("PDF_RASTER_WALLS")

        arabic_ocr_found = any("مسودة" in t.text or t.is_arabic for t in ocr_texts)
        stamp_leaked_ocr = any("PRELIMINARY" in t.text.upper() or "CONSTRUCTION" in t.text.upper() for t in ocr_texts)

        fp_err = _rel_err_pct(fp_m2, gt["footprint_m2"])
        rm_err = _rel_err_pct(rm_m2, gt["rooms_area_m2"])
        wl_err = _rel_err_pct(wl_m, gt["wall_cl_m"])
        passed = (
            skew_err <= 0.45
            and scale_err <= 2.5
            and scale_method in ("SCALE_BAR_VERIFIED", "DIM_PAIR_VERIFIED")
            and fp_err <= 4.0
            and rm_err <= 4.0
            and wl_err <= 4.0
        )
        checks.append(
            CheckResult(
                check_id=f"A4_raster_{tag}",
                section="A4",
                seed=seed,
                passed=passed,
                expected={
                    "skew_deg": skew,
                    "scale_to_m": gt["scale_to_m"],
                    "footprint_m2": gt["footprint_m2"],
                    "rooms_area_m2": gt["rooms_area_m2"],
                    "wall_cl_m": gt["wall_cl_m"],
                },
                actual={
                    "skew_deg": det_skew,
                    "skew_err_deg": skew_err,
                    "had_colored_stamp": had_stamp,
                    "stamp_leaked_to_ocr": stamp_leaked_ocr,
                    "arabic_ocr_detected": arabic_ocr_found,
                    "scale_to_m": ver_scale,
                    "scale_method": scale_method,
                    "footprint_m2": fp_m2,
                    "rooms_area_m2": rm_m2,
                    "wall_cl_m": wl_m,
                    "calc_footprint_m2": calc_footprint_m2,
                    "calc_rooms_m2": calc_rooms_m2,
                    "calc_walls_m": calc_walls_m,
                },
                error_pct=round(max(fp_err, rm_err, wl_err), 2),
                notes=f"wall_style={wstyle}, stamp_rgba={rgba}",
            )
        )
    return checks


def run_section_a5() -> list[CheckResult]:
    """A5: Real-World Architectural Corpus Checks (20_MENA DXF, 14_Lab07 DWG, 18_CCWI DXF, 03_AC20 IFC4)."""
    checks: list[CheckResult] = []

    # 1. 20_MENA_Arabic_Torture_Villa_GroundTruth.dxf
    p20 = OPENQTO_REPO_ROOT / "benchmarks/corpus/calibrated/20_MENA_Arabic_Torture_Villa_GroundTruth.dxf"
    gt20 = json.loads(
        (OPENQTO_REPO_ROOT / "benchmarks/corpus/calibrated/20_MENA_Arabic_Torture_Villa_GroundTruth.json").read_text(
            encoding="utf-8"
        )
    )
    ad20 = DXFAdapter(p20)
    insp20 = ad20.inspect()
    insp20_d = insp20.to_dict()

    qty_act: dict[str, float] = {}
    for mom in ("POMI", "LOCAL_EXACT"):
        disps20 = {lp.name: {"status": "EXCLUDED"} for lp in insp20.layers_or_classes}
        disps20["A-WALL-200"] = {
            "status": "MAPPED",
            "measurement_mode": "vertical_wall_area",
            "height_m": 3.4,
            "title": "Walls 200mm",
            "discipline": "Architectural",
            "dimension_evidence_ref": "LEVEL_DELTA:3.4",
        }
        disps20["A-OPENINGS"] = {
            "status": "MAPPED",
            "measurement_mode": "block_count",
            "title": "Openings",
            "discipline": "Architectural",
        }
        disps20["Layer1"] = {
            "status": "MAPPED",
            "measurement_mode": "closed_polygon_area",
            "title": "Floor Finishes",
            "discipline": "Architectural",
        }
        disps20["A-CURVE-ARCH"] = {
            "status": "MAPPED",
            "measurement_mode": "raw_length",
            "title": "Curved Arch",
            "discipline": "Architectural",
        }
        disps20["A-XCLIP-SLAB"] = {
            "status": "MAPPED",
            "measurement_mode": "closed_polygon_area",
            "title": "Modular Slab",
            "discipline": "Structural",
        }
        res20 = run_calculation(
            [p20],
            insp20_d,
            {
                "source_sha256": insp20.source_sha256,
                "inspection_id": insp20.inspection_id,
                "unit_scale_to_m": 1.0,
                "mom_standard": mom,
                "acknowledge_missing_xrefs": True,
                "snap_gap_tolerance_m": 0.05,
                "opening_schedule": {
                    "D1": {"width_m": 1.0, "height_m": 2.2},
                    "W1": {"width_m": 1.5, "height_m": 1.2},
                    "V1": {"width_m": 0.6, "height_m": 0.6},
                },
                "approval": _std_approval(),
                "dispositions": disps20,
            },
        )
        g20 = {g.layer_or_class: g for g in res20.groups}
        wrow = next(r for r in res20.ledger_rows if r.layer_or_class == "A-WALL-200")
        if mom == "POMI":
            qty_act["wall_centerline_length_m"] = wrow.length_m
            qty_act["wall_gross_area_m2"] = g20["A-WALL-200"].gross_total
            qty_act["wall_net_area_pomi_m2"] = g20["A-WALL-200"].net_total
            qty_act["openings_total_count"] = g20["A-OPENINGS"].net_total
            qty_act["layer1_healed_floor_area_m2"] = g20["Layer1"].net_total
            qty_act["arch_curve_length_m"] = g20["A-CURVE-ARCH"].net_total
            qty_act["non_uniform_slab_area_m2"] = g20["A-XCLIP-SLAB"].net_total
        else:
            qty_act["wall_net_area_exact_m2"] = g20["A-WALL-200"].net_total

    gt_q = gt20["expected_quantities"]
    max_q_err = max(_rel_err_pct(qty_act[k], float(gt_q[k])) for k in gt_q)
    checks.append(
        CheckResult(
            check_id="A5_corpus_20_MENA_quantities",
            section="A5",
            seed=None,
            passed=max_q_err <= 0.05,
            expected=gt_q,
            actual=qty_act,
            error_pct=max_q_err,
            notes="20_MENA_Arabic_Torture_Villa_GroundTruth.dxf exact QTO parity across all 8 metrics",
        )
    )
    v20 = len(insp20.intelligence.grid_system.vertical_axes)
    h20 = len(insp20.intelligence.grid_system.horizontal_axes)
    checks.append(
        CheckResult(
            check_id="A5_corpus_20_MENA_grid_axes",
            section="A5",
            seed=None,
            passed=(v20 == 3 and h20 == 3),
            expected={"vertical_axes": 3, "horizontal_axes": 3},
            actual={"vertical_axes": v20, "horizontal_axes": h20},
            notes="S-GRID has A/B/C and 1/2/3 but extract_grid_axes() drops all 6 via 3.2% margin strip",
        )
    )

    corpus_env = os.environ.get("OPENQTO_REAL_WORLD_CORPUS_DIR", "").strip()
    rw_dir = Path(corpus_env) if corpus_env else (OPENQTO_REPO_ROOT / "benchmarks/corpus/real_world")

    # 2. 14_Lab07_Architectural_Working_Plan.dwg
    p14 = rw_dir / "14_Lab07_Architectural_Working_Plan.dwg"
    if p14.exists():
        insp14 = create_adapter([p14]).inspect()
        warns14 = list(insp14.conversion_info.get("warnings") or [])
        dup_warn = len(warns14) != len(set(warns14))
        vp_boxes_14 = [box(*v.bbox) for v in insp14.views if len(v.bbox) == 4]
        nested_same_plan_vp = (
            len(vp_boxes_14) >= 2
            and insp14.views[0].entity_count == insp14.views[1].entity_count
            and (vp_boxes_14[0].contains(vp_boxes_14[1]) or vp_boxes_14[1].contains(vp_boxes_14[0]))
        )
        checks.append(
            CheckResult(
                check_id="A5_corpus_14_Lab07_dwg_audit",
                section="A5",
                seed=None,
                passed=(insp14.total_entities > 700 and not dup_warn and not nested_same_plan_vp),
                expected={"duplicate_warnings": False, "nested_same_plan_viewports": False},
                actual={
                    "total_entities": insp14.total_entities,
                    "dropped_entity_types": insp14.conversion_info.get("dropped_entity_types"),
                    "warning_count": len(warns14),
                    "duplicate_warnings": dup_warn,
                    "views": [(v.view_id, v.bbox, v.entity_count) for v in insp14.views],
                    "nested_same_plan_viewports": nested_same_plan_vp,
                },
                notes=(
                    "14_Lab07 DWG: case-sensitive 'Dropped:' check duplicates warning; "
                    "nested Layout1/Layout2 viewports covering the exact same 688 entities trigger false MULTI_VIEW"
                ),
            )
        )

    # 3. 18_CCWI_MultiLayer_Floorplan.dxf
    p18 = rw_dir / "18_CCWI_MultiLayer_Floorplan.dxf"
    if p18.exists():
        insp18 = DXFAdapter(p18).inspect()
        max_vp_ent = max((v.entity_count for v in insp18.views), default=0)
        vp_cov_pct = round(max_vp_ent / max(1, insp18.total_entities) * 100.0, 2)
        raw_pct_rooms = [r.name for r in insp18.intelligence.rooms if "%%" in r.name]
        checks.append(
            CheckResult(
                check_id="A5_corpus_18_CCWI_viewport_coverage_and_text",
                section="A5",
                seed=None,
                passed=(vp_cov_pct >= 50.0 and len(raw_pct_rooms) == 0),
                expected={"min_viewport_entity_coverage_pct": 50.0, "unstripped_percent_room_labels": 0},
                actual={
                    "total_entities": insp18.total_entities,
                    "views": [(v.view_id, v.bbox, v.entity_count) for v in insp18.views],
                    "max_viewport_entity_coverage_pct": vp_cov_pct,
                    "raw_percent_rooms": raw_pct_rooms,
                },
                notes="18_CCWI DXF: default Paper Space viewports cover 1/967 (0.1%) entities; room names leak raw '%%u'",
            )
        )

    # 4. 03_AC20_FZK_Haus_IFC4.ifc
    p03 = rw_dir / "03_AC20_FZK_Haus_IFC4.ifc"
    if p03.exists():
        ad03 = IFCAdapter([p03])
        insp03 = ad03.inspect()
        els03 = ad03.extract_elements()
        vol_errs: list[float] = []
        for el in els03:
            q_vol = el.qto_pset_values.get("NetVolume")
            if q_vol and el.net_volume_m3 > 1e-4:
                vol_errs.append(_rel_err_pct(el.net_volume_m3, q_vol))
        max_ifc_vol_err = max(vol_errs) if vol_errs else 0.0
        umlaut_preserved = any("Eingangstür" in lp.name for lp in insp03.layers_or_classes) and any(
            "Geländer" in lp.name for lp in insp03.layers_or_classes
        )

        # Run multi-storey IFC calculation
        disps03 = {lp.name: {"status": "EXCLUDED"} for lp in insp03.layers_or_classes}
        for lp in insp03.layers_or_classes:
            if lp.name.startswith("IfcWallStandardCase::") or lp.name.startswith("IfcSlab::"):
                disps03[lp.name] = {
                    "status": "MAPPED",
                    "measurement_mode": "ifc_net_volume",
                    "title": lp.name,
                    "discipline": "Architectural",
                }
        res03 = run_calculation(
            [p03],
            insp03.to_dict(),
            {
                "source_sha256": insp03.source_sha256,
                "inspection_id": insp03.inspection_id,
                "unit_scale_to_m": 1.0,
                "mom_standard": "POMI",
                "approval": _std_approval(),
                "dispositions": disps03,
            },
        )
        checks.append(
            CheckResult(
                check_id="A5_corpus_03_FZK_Haus_ifc4_mesh_and_utf8",
                section="A5",
                seed=None,
                passed=(max_ifc_vol_err <= 0.6 and umlaut_preserved and len(res03.plan_sections) == 2),
                expected={"max_qto_vol_err_pct": 0.6, "german_utf8_preserved": True, "storey_plan_sections": 2},
                actual={
                    "elements_count": len(els03),
                    "max_qto_vol_err_pct": max_ifc_vol_err,
                    "german_utf8_preserved": umlaut_preserved,
                    "storey_plan_sections": len(res03.plan_sections),
                    "total_wall_slab_vol_m3": round(sum(g.net_total for g in res03.groups), 4),
                },
                error_pct=max_ifc_vol_err,
                notes="03_AC20_FZK_Haus_IFC4.ifc 3D BRep mesh volume vs Qto_NetVolume parity & German UTF-8",
            )
        )
        checks.append(
            CheckResult(
                check_id="A5_corpus_03_FZK_Haus_ifcspace_rooms",
                section="A5",
                seed=None,
                passed=(len(insp03.intelligence.rooms) >= 7),
                expected={"ifc_rooms_extracted": 7},
                actual={"ifc_rooms_extracted": len(insp03.intelligence.rooms)},
                notes=(
                    "IFCAdapter SKIP_IFC_CLASSES skips IfcSpace, leaving intelligence.rooms=[] on IFC4 models with 7 spaces"
                ),
            )
        )
    return checks


def main() -> int:
    parser = argparse.ArgumentParser(description="OpenQTO Architectural & Arabic RTL Adversarial Eval Suite")
    parser.add_argument("--seeds", type=int, default=3, help="Number of deterministic random seeds (default: 3)")
    parser.add_argument(
        "--out",
        type=str,
        default="",
        help="Optional output JSON report path",
    )
    args = parser.parse_args()

    t0 = time.perf_counter()
    seeds = [101 * (i + 1) for i in range(max(1, args.seeds))]
    all_checks: list[CheckResult] = []

    with tempfile.TemporaryDirectory(prefix="eval_arch_rtl_") as tmp_str:
        tmp_dir = Path(tmp_str)
        for sd in seeds:
            all_checks.extend(run_section_a1(sd, tmp_dir))
            all_checks.extend(run_section_a2(sd, tmp_dir))
            all_checks.extend(run_section_a3(sd, tmp_dir))
            all_checks.extend(run_section_a4(sd, tmp_dir))

    all_checks.extend(run_section_a5())

    elapsed = round(time.perf_counter() - t0, 2)
    by_section: dict[str, dict[str, int]] = {}
    for chk in all_checks:
        sec_stat = by_section.setdefault(chk.section, {"total": 0, "passed": 0, "failed": 0})
        sec_stat["total"] += 1
        if chk.passed:
            sec_stat["passed"] += 1
        else:
            sec_stat["failed"] += 1

    total_n = len(all_checks)
    passed_n = sum(1 for c in all_checks if c.passed)
    failed_n = total_n - passed_n

    report = {
        "benchmark": "Discipline 2: Architectural & Arabic RTL",
        "engine_version": getattr(openqto, "__version__", "unknown"),
        "has_shapely": HAS_SHAPELY,
        "seeds": seeds,
        "elapsed_sec": elapsed,
        "summary": {
            "total_checks": total_n,
            "passed": passed_n,
            "failed": failed_n,
            "pass_rate_pct": round(passed_n / max(1, total_n) * 100.0, 2),
            "by_section": by_section,
        },
        "checks": [asdict(c) for c in all_checks],
    }

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(
        f"Architectural & Arabic RTL Eval complete in {elapsed}s: "
        f"{passed_n}/{total_n} passed ({failed_n} failed) across seeds={seeds}"
    )
    for sec, st in sorted(by_section.items()):
        print(f"  {sec}: {st['passed']}/{st['total']} passed ({st['failed']} failed)")
    if args.out:
        print(f"JSON written to: {Path(args.out).name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
