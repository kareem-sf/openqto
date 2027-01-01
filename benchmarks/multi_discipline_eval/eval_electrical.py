"""Reproducible Randomized Evaluation & Adversarial Audit Suite for Discipline 4: Electrical.

Audits unmodified OpenQTO v0.0.10 across four structured evaluation suites:
  - E1: Randomized flattened 0-layer lighting & power vector PDF + bilingual EN/AR TPN DB schedule
        + Legend & Section --ref + 6-check Pre-Delivery Validation Gate + Excel/HTML output.
  - E2: Randomized AutoCAD electrical DXF with cable trays, power & lighting circuits, block ATTRIBs,
        panel schedule, vertical drops, section risers, and Excel/HTML output.
  - E3: Adversarial electrical torture cases including all 5 PR #6 deferred review items.
  - E4: Real-world electrical PDF holdout (EL-9100.pdf + --ref DB.pdf) timing, RSS, and PDV metrics.

Usage:
    python eval_electrical.py --seeds 3 --out results_electrical.json
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import resource
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import ezdxf
import matplotlib
import openpyxl
import psutil
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from shapely.geometry import LineString, Polygon

ENGINE_ROOT = Path(__file__).resolve().parents[2]
if not sys.path or sys.path[0] != str(ENGINE_ROOT):
    sys.path.insert(0, str(ENGINE_ROOT))

import openqto
from openqto.adapters import create_adapter
from openqto.calculator import run_calculation, validate_mapping_contract
from openqto.electrical import (
    PANEL_ID_RE,
    attach_reference_inspections,
    classify_electrical_system,
    parse_compound_luminaire_count,
    parse_conductor_spec,
)
from openqto.electrical_pdf import (
    _EMERGENCY_DB_RE,
    DB_PANEL_CALLOUT_RE,
    DBZoneProposal,
    analyze_flattened_electrical_pdf,
    extract_legend_symbol_templates,
    parse_circuit_tag_text,
    resolve_short_tag_zone_binding,
)
from openqto.excel_renderer import render_single_sheet_qto_excel
from openqto.geometry_ops import ExtractedGeomItem
from openqto.html_renderer import render_qto_html_report
from openqto.intelligence import DecodedTextEntity
from openqto.models import EITLGateError
from openqto.pdf_text import (
    _extract_compact_text_stream_bytes,
    _extract_spans_pypdf_fallback,
    _extract_spans_pypdfium2,
)

MM_TO_PT = 72.0 / 25.4
PT_TO_MM = 25.4 / 72.0

_DEJAVU_REGISTERED = False


def _ensure_bilingual_font() -> str:
    """Registers bundled DejaVuSans TrueType font (Latin + Arabic glyphs) for ReportLab."""
    global _DEJAVU_REGISTERED
    if not _DEJAVU_REGISTERED:
        ttf_path = Path(matplotlib.get_data_path()) / "fonts" / "ttf" / "DejaVuSans.ttf"
        if not ttf_path.is_file():
            raise FileNotFoundError(f"DejaVuSans.ttf not found at {ttf_path}")
        pdfmetrics.registerFont(TTFont("DejaVuSans", str(ttf_path)))
        _DEJAVU_REGISTERED = True
    return "DejaVuSans"


def _visual_arabic(logical_ar: str) -> str:
    """Reverses each Arabic word's characters for ReportLab so PDFium reads logical RTL order."""
    return " ".join(w[::-1] for w in logical_ar.split())


@dataclass
class CheckResult:
    case_id: str
    suite: str
    seed: int
    passed: bool
    expected: Any
    actual: Any
    error_metric: dict[str, Any] = field(default_factory=dict)
    notes: str = ""
    bug_id: str = ""


def _rel_err_pct(actual: float, expected: float) -> float:
    if abs(expected) <= 1e-12:
        return 0.0 if abs(actual) <= 1e-12 else 100.0
    return round(abs(actual - expected) / abs(expected) * 100.0, 4)


def _draw_mm_rect(c: canvas.Canvas, cx_mm: float, cy_mm: float, w_mm: float, h_mm: float, angle_deg: float = 0.0) -> None:
    """Draws a rotated closed rectangle centered at (cx_mm, cy_mm) in paper mm."""
    c.saveState()
    c.translate(cx_mm * MM_TO_PT, cy_mm * MM_TO_PT)
    if angle_deg:
        c.rotate(angle_deg)
    c.rect(-0.5 * w_mm * MM_TO_PT, -0.5 * h_mm * MM_TO_PT, w_mm * MM_TO_PT, h_mm * MM_TO_PT, stroke=1, fill=0)
    c.restoreState()


def _draw_mm_circle_poly(c: canvas.Canvas, cx_mm: float, cy_mm: float, r_mm: float, sides: int = 16) -> None:
    """Draws a closed polygonal circle centered at (cx_mm, cy_mm) in paper mm."""
    p = c.beginPath()
    for k in range(sides):
        ang = 2.0 * math.pi * k / sides
        px = (cx_mm + r_mm * math.cos(ang)) * MM_TO_PT
        py = (cy_mm + r_mm * math.sin(ang)) * MM_TO_PT
        if k == 0:
            p.moveTo(px, py)
        else:
            p.lineTo(px, py)
    p.close()
    c.drawPath(p, stroke=1, fill=0)


def _draw_mm_diamond(c: canvas.Canvas, cx_mm: float, cy_mm: float, r_mm: float) -> None:
    """Draws a compact diamond socket symbol centered at (cx_mm, cy_mm) in paper mm."""
    p = c.beginPath()
    pts = [(cx_mm, cy_mm + r_mm), (cx_mm + r_mm, cy_mm), (cx_mm, cy_mm - r_mm), (cx_mm - r_mm, cy_mm)]
    p.moveTo(pts[0][0] * MM_TO_PT, pts[0][1] * MM_TO_PT)
    for px, py in pts[1:]:
        p.lineTo(px * MM_TO_PT, py * MM_TO_PT)
    p.close()
    c.drawPath(p, stroke=1, fill=0)


def _draw_mm_homerun_arrow(
    c: canvas.Canvas,
    tail_mm: tuple[float, float],
    dir_xy: tuple[float, float],
    length_mm: float = 3.2,
    half_w_mm: float = 1.0,
) -> tuple[float, float]:
    """Draws a filled sharp triangular homerun arrowhead pointing along dir_xy; returns tip_mm."""
    ux, uy = dir_xy
    nx, ny = -uy, ux
    tip = (tail_mm[0] + ux * length_mm, tail_mm[1] + uy * length_mm)
    b1 = (tail_mm[0] + nx * half_w_mm, tail_mm[1] + ny * half_w_mm)
    b2 = (tail_mm[0] - nx * half_w_mm, tail_mm[1] - ny * half_w_mm)
    p = c.beginPath()
    p.moveTo(tip[0] * MM_TO_PT, tip[1] * MM_TO_PT)
    p.lineTo(b1[0] * MM_TO_PT, b1[1] * MM_TO_PT)
    p.lineTo(b2[0] * MM_TO_PT, b2[1] * MM_TO_PT)
    p.close()
    c.drawPath(p, stroke=0, fill=1)
    return tip


def _draw_exploded_dashed_arc_mm(
    c: canvas.Canvas,
    p0_mm: tuple[float, float],
    p1_mm: tuple[float, float],
    sagitta_mm: float,
    dash_mm: float = 2.0,
    gap_mm: float = 1.2,
) -> float:
    """Draws an exploded multi-segment circular arc of individual uniform dashes between p0 and p1.

    Returns exact analytical continuous arc length in paper mm (chord-to-chord arc length).
    """
    dx = p1_mm[0] - p0_mm[0]
    dy = p1_mm[1] - p0_mm[1]
    chord = math.hypot(dx, dy)
    if chord < 1e-6 or abs(sagitta_mm) < 1e-4:
        c.line(p0_mm[0] * MM_TO_PT, p0_mm[1] * MM_TO_PT, p1_mm[0] * MM_TO_PT, p1_mm[1] * MM_TO_PT)
        return chord

    s_abs = abs(sagitta_mm)
    sign = 1.0 if sagitta_mm >= 0 else -1.0
    radius = (chord * chord) / (8.0 * s_abs) + 0.5 * s_abs
    half_theta = math.asin(min(1.0, chord / (2.0 * radius)))
    total_theta = 2.0 * half_theta
    true_arc_len = radius * total_theta

    mx, my = 0.5 * (p0_mm[0] + p1_mm[0]), 0.5 * (p0_mm[1] + p1_mm[1])
    nx, ny = (-dy / chord) * sign, (dx / chord) * sign
    # Circle center lies opposite to sagitta bulge by (R - s)
    d_cen = radius - s_abs
    cx, cy = mx - nx * d_cen, my - ny * d_cen

    a0 = math.atan2(p0_mm[1] - cy, p0_mm[0] - cx)
    a1 = math.atan2(p1_mm[1] - cy, p1_mm[0] - cx)
    # Shortest angular sweep matching bulge sign
    da = (a1 - a0 + math.pi) % (2.0 * math.pi) - math.pi
    if abs(abs(da) - total_theta) > 1e-3:
        da = total_theta if da >= 0 else -total_theta

    pitch = dash_mm + gap_mm
    n_cycles = max(3, round((true_arc_len + gap_mm) / pitch))
    eff_pitch = (true_arc_len + gap_mm) / n_cycles
    eff_dash = max(0.8, eff_pitch - gap_mm)
    eff_gap = max(0.6, eff_pitch - eff_dash)

    s_cur = 0.0
    for k in range(n_cycles):
        s_start = s_cur
        s_end = min(true_arc_len, s_start + eff_dash)
        if s_end - s_start < 0.5:
            break
        # Approximate each dash with a 3-point smooth polyline along the true arc
        pts_d = []
        for frac in (0.0, 0.5, 1.0):
            s_val = s_start + frac * (s_end - s_start)
            ang = a0 + da * (s_val / true_arc_len)
            pts_d.append((cx + radius * math.cos(ang), cy + radius * math.sin(ang)))
        p = c.beginPath()
        p.moveTo(pts_d[0][0] * MM_TO_PT, pts_d[0][1] * MM_TO_PT)
        p.lineTo(pts_d[1][0] * MM_TO_PT, pts_d[1][1] * MM_TO_PT)
        p.lineTo(pts_d[2][0] * MM_TO_PT, pts_d[2][1] * MM_TO_PT)
        c.drawPath(p, stroke=1, fill=0)
        s_cur = s_end + eff_gap
        if k == n_cycles - 1:
            break
    return true_arc_len


def _build_bilingual_tpn_db_pdf(
    pdf_path: Path,
    *,
    panel_tables: list[dict[str, Any]],
) -> None:
    """Creates a multi-table bilingual EN/AR bordered TPN DB schedule PDF."""
    font = _ensure_bilingual_font()
    page_w_mm, page_h_mm = 297.0, 210.0
    c = canvas.Canvas(str(pdf_path), pagesize=(page_w_mm * MM_TO_PT, page_h_mm * MM_TO_PT))

    for t_idx, tbl in enumerate(panel_tables):
        if t_idx > 0:
            c.showPage()
        c.setFont(font, 10)
        c.drawString(16 * MM_TO_PT, 195 * MM_TO_PT, tbl["title"])
        xs_mm = [16.0, 32.0, 48.0, 72.0, 146.0, 224.0, 250.0, 280.0]
        rows = tbl["rows"]
        row_h = 8.5
        y_top = 186.0
        ys_mm = [y_top - i * row_h for i in range(len(rows) + 1)]
        c.setLineWidth(0.5)
        for x in xs_mm:
            c.line(x * MM_TO_PT, ys_mm[-1] * MM_TO_PT, x * MM_TO_PT, ys_mm[0] * MM_TO_PT)
        for y in ys_mm:
            c.line(xs_mm[0] * MM_TO_PT, y * MM_TO_PT, xs_mm[-1] * MM_TO_PT, y * MM_TO_PT)
        c.setFont(font, 7.2)
        for ri, row in enumerate(rows):
            y_txt = (ys_mm[ri] - 5.6) * MM_TO_PT
            for ci, cell_txt in enumerate(row):
                c.drawString((xs_mm[ci] + 1.5) * MM_TO_PT, y_txt, str(cell_txt))
    c.save()


def _build_legend_pdf(pdf_path: Path, entries: list[tuple[str, str]]) -> None:
    """Creates a clean --ref Electrical Lighting & Power Legend PDF."""
    font = _ensure_bilingual_font()
    c = canvas.Canvas(str(pdf_path), pagesize=(210.0 * MM_TO_PT, 297.0 * MM_TO_PT))
    c.setFont(font, 11)
    c.drawString(20 * MM_TO_PT, 275 * MM_TO_PT, "ELECTRICAL LIGHTING & POWER SYMBOL LEGEND")
    xs_mm = [20.0, 50.0, 185.0]
    row_h = 9.0
    y_top = 262.0
    all_rows = [("SYMBOL CODE", "DESCRIPTION")] + entries
    ys_mm = [y_top - i * row_h for i in range(len(all_rows) + 1)]
    c.setLineWidth(0.5)
    for x in xs_mm:
        c.line(x * MM_TO_PT, ys_mm[-1] * MM_TO_PT, x * MM_TO_PT, ys_mm[0] * MM_TO_PT)
    for y in ys_mm:
        c.line(xs_mm[0] * MM_TO_PT, y * MM_TO_PT, xs_mm[-1] * MM_TO_PT, y * MM_TO_PT)
    c.setFont(font, 8.5)
    for ri, (code, desc) in enumerate(all_rows):
        y_txt = (ys_mm[ri] - 6.0) * MM_TO_PT
        c.drawString((xs_mm[0] + 2.0) * MM_TO_PT, y_txt, code)
        c.drawString((xs_mm[1] + 2.0) * MM_TO_PT, y_txt, desc)
    c.save()


def _build_section_pdf(
    pdf_path: Path,
    floor_elevations_m: list[float],
    *,
    include_legend_cross_ref: bool = False,
) -> None:
    """Creates a --ref Building Section PDF with verified spot levels (+optional adversarial legend cross-ref)."""
    font = _ensure_bilingual_font()
    c = canvas.Canvas(str(pdf_path), pagesize=(210.0 * MM_TO_PT, 297.0 * MM_TO_PT))
    c.setFont(font, 11)
    c.drawString(20 * MM_TO_PT, 275 * MM_TO_PT, "BUILDING SECTION A-A   SCALE 1:100")
    c.setLineWidth(0.5)
    for idx, elev in enumerate(floor_elevations_m):
        y_mm = 70.0 + idx * 45.0
        c.line(30 * MM_TO_PT, y_mm * MM_TO_PT, 170 * MM_TO_PT, y_mm * MM_TO_PT)
        c.setFont(font, 9)
        c.drawString(173 * MM_TO_PT, (y_mm - 1.5) * MM_TO_PT, f"FFL +{elev:.2f} m")
    if include_legend_cross_ref:
        c.setFont(font, 8)
        c.drawString(20 * MM_TO_PT, 45 * MM_TO_PT, "GENERAL NOTE: SEE ELECTRICAL LEGEND ON SHEET E-001")
        c.drawString(20 * MM_TO_PT, 36 * MM_TO_PT, "L01 - CONCRETE STRIP FOOTING 600x300")
        c.drawString(20 * MM_TO_PT, 28 * MM_TO_PT, "P01 - STRUCTURAL PIER COLUMN")
    c.save()


def _build_e1_flattened_plan_pdf(
    pdf_path: Path,
    rng: random.Random,
    *,
    add_homerun_arrows: bool = False,
    add_orphan_luminaire: bool = False,
    add_mixing_dashed_on_normal: bool = False,
    add_unscheduled_tag: bool = False,
    omit_emerg_circuit: bool = False,
) -> dict[str, Any]:
    """Generates a randomized flattened 0-OCG electrical vector PDF with exact analytical ground truth."""
    font = _ensure_bilingual_font()
    page_w_mm, page_h_mm = 420.0, 297.0
    scale_to_m = 0.1  # 1:100 -> 1 paper mm = 0.1 m
    c = canvas.Canvas(str(pdf_path), pagesize=(page_w_mm * MM_TO_PT, page_h_mm * MM_TO_PT))

    # Outer A3 sheet border (so plan_bbox matches realistic CAD sheet dimensions)
    c.setLineWidth(0.20 * MM_TO_PT)
    c.rect(5.0 * MM_TO_PT, 5.0 * MM_TO_PT, 410.0 * MM_TO_PT, 287.0 * MM_TO_PT, stroke=1, fill=0)

    # Title block & verified 1:100 dimension bar (100.0 mm paper == 10.00 m)
    c.setFont(font, 9)
    c.drawString(16 * MM_TO_PT, 280 * MM_TO_PT, "GROUND FLOOR LIGHTING & POWER PLAN   SCALE 1:100")
    c.setLineWidth(0.15 * MM_TO_PT)
    c.line(25 * MM_TO_PT, 266 * MM_TO_PT, 125 * MM_TO_PT, 266 * MM_TO_PT)
    c.setFont(font, 7.5)
    c.drawString(67 * MM_TO_PT, 268.5 * MM_TO_PT, "10.00 m")

    # Thick 0.60 mm zone divider separating Zone 1 (NDB-L1 / EDB-L1, x < 210) and Zone 2 (NDB-L2, x > 210)
    c.setLineWidth(0.60 * MM_TO_PT)
    c.line(210 * MM_TO_PT, 30 * MM_TO_PT, 210 * MM_TO_PT, 255 * MM_TO_PT)

    # Panel callouts in each zone
    c.setFont(font, 7.5)
    c.drawString(24 * MM_TO_PT, 240 * MM_TO_PT, "NDB-L1")
    c.drawString(24 * MM_TO_PT, 150 * MM_TO_PT, "EDB-L1")
    c.drawString(228 * MM_TO_PT, 240 * MM_TO_PT, "NDB-L2")

    # Randomized fixture counts & spacings
    n_l01 = rng.randint(3, 5)
    n_l02 = rng.randint(3, 4)
    n_p01 = rng.randint(3, 4)
    n_e01 = rng.randint(3, 4)

    sp_l01 = round(rng.uniform(22.0, 28.0), 2)
    sp_l02 = round(rng.uniform(24.0, 30.0), 2)
    sp_p01 = round(rng.uniform(22.0, 28.0), 2)
    sp_e01 = round(rng.uniform(26.0, 32.0), 2)

    c.setLineWidth(0.20 * MM_TO_PT)
    c.setFont(font, 6.2)

    # --- Circuit 1: NDB-L1 / 1R (Normal Lighting - Circular L01 luminaires, SOLID wire) ---
    l01_r = 2.4
    l01_y = 215.0
    l01_xs = [45.0 + i * sp_l01 for i in range(n_l01)]
    for x in l01_xs:
        _draw_mm_circle_poly(c, x, l01_y, l01_r)
        c.drawString((x - 2.2) * MM_TO_PT, (l01_y + 3.4) * MM_TO_PT, "L01")
    c1_len_mm = 0.0
    for i in range(n_l01 - 1):
        x_a = l01_xs[i] + l01_r
        x_b = l01_xs[i + 1] - l01_r
        c.line(x_a * MM_TO_PT, l01_y * MM_TO_PT, x_b * MM_TO_PT, l01_y * MM_TO_PT)
        c1_len_mm += x_b - x_a
    if add_homerun_arrows:
        stub_len = 8.0
        c.line((l01_xs[0] - l01_r) * MM_TO_PT, l01_y * MM_TO_PT, (l01_xs[0] - l01_r - stub_len) * MM_TO_PT, l01_y * MM_TO_PT)
        c1_len_mm += stub_len
        _draw_mm_homerun_arrow(c, (l01_xs[0] - l01_r - stub_len, l01_y), (-1.0, 0.0))
        c.drawString((l01_xs[0] - l01_r - stub_len - 10.0) * MM_TO_PT, (l01_y + 3.2) * MM_TO_PT, "1R/NDB-L1")
    else:
        c.drawString((0.5 * (l01_xs[0] + l01_xs[1]) - 5.0) * MM_TO_PT, (l01_y - 3.6) * MM_TO_PT, "1R/NDB-L1")

    # --- Circuit 2: NDB-L1 / 1Y (Normal Power Sockets - Diamond P01 symbols, SOLID wire) ---
    p01_r = 2.2
    p01_y = 175.0
    p01_xs = [45.0 + i * sp_p01 for i in range(n_p01)]
    for x in p01_xs:
        _draw_mm_diamond(c, x, p01_y, p01_r)
        c.drawString((x - 2.2) * MM_TO_PT, (p01_y + 3.2) * MM_TO_PT, "P01")
    c2_len_mm = 0.0
    for i in range(n_p01 - 1):
        x_a = p01_xs[i] + p01_r
        x_b = p01_xs[i + 1] - p01_r
        c.line(x_a * MM_TO_PT, p01_y * MM_TO_PT, x_b * MM_TO_PT, p01_y * MM_TO_PT)
        c2_len_mm += x_b - x_a
    c.drawString((0.5 * (p01_xs[0] + p01_xs[1]) - 5.0) * MM_TO_PT, (p01_y - 3.6) * MM_TO_PT, "1Y/NDB-L1")

    # --- Circuit 3: EDB-L1 / 1R (Emergency Lighting - Rectangular E01, EXPLODED DASHED ARCS) ---
    e01_w, e01_h = 5.4, 2.4
    e01_y = 120.0
    e01_xs = [45.0 + i * sp_e01 for i in range(n_e01)]
    c3_len_mm = 0.0
    if not omit_emerg_circuit:
        for i, x in enumerate(e01_xs):
            ang = [0.0, 90.0, 45.0, -45.0][i % 4]
            _draw_mm_rect(c, x, e01_y, e01_w, e01_h, angle_deg=ang)
            c.drawString((x - 2.2) * MM_TO_PT, (e01_y + 4.2) * MM_TO_PT, "E01")
        for i in range(n_e01 - 1):
            p_start = (e01_xs[i] + 2.8, e01_y)
            p_end = (e01_xs[i + 1] - 2.8, e01_y)
            sag = round(rng.uniform(4.2, 6.0), 2)
            c3_len_mm += _draw_exploded_dashed_arc_mm(c, p_start, p_end, sagitta_mm=sag, dash_mm=2.0, gap_mm=1.2)
        c.drawString((0.5 * (e01_xs[0] + e01_xs[1]) - 5.0) * MM_TO_PT, (e01_y + 6.8) * MM_TO_PT, "1R/EDB-L1")

    # --- Circuit 4: NDB-L2 / 1R (Zone 2 Normal Lighting - Rotated Rectangular L02, SOLID wire) ---
    l02_w, l02_h = 5.2, 2.2
    l02_y = 215.0
    l02_xs = [240.0 + i * sp_l02 for i in range(n_l02)]
    for i, x in enumerate(l02_xs):
        ang = [0.0, 45.0, -45.0, 90.0][i % 4]
        _draw_mm_rect(c, x, l02_y, l02_w, l02_h, angle_deg=ang)
        c.drawString((x - 2.2) * MM_TO_PT, (l02_y + 4.2) * MM_TO_PT, "L02")
    c4_len_mm = 0.0
    for i in range(n_l02 - 1):
        x_a = l02_xs[i] + 2.7
        x_b = l02_xs[i + 1] - 2.7
        if add_mixing_dashed_on_normal:
            c4_len_mm += _draw_exploded_dashed_arc_mm(c, (x_a, l02_y), (x_b, l02_y), sagitta_mm=4.5, dash_mm=2.0, gap_mm=1.2)
        else:
            c.line(x_a * MM_TO_PT, l02_y * MM_TO_PT, x_b * MM_TO_PT, l02_y * MM_TO_PT)
            c4_len_mm += x_b - x_a
    l02_tag_y = l02_y + 6.5 if add_mixing_dashed_on_normal else l02_y - 3.6
    c.drawString((0.5 * (l02_xs[0] + l02_xs[1]) - 5.0) * MM_TO_PT, l02_tag_y * MM_TO_PT, "1R/NDB-L2")

    # --- Distinct green closed riser shaft anchor for electrical_section_riser test ---
    c.saveState()
    c.setStrokeColorRGB(0.0, 0.55, 0.15)
    c.setLineWidth(0.25 * MM_TO_PT)
    c.rect(24.0 * MM_TO_PT, 224.0 * MM_TO_PT, 6.0 * MM_TO_PT, 6.0 * MM_TO_PT, stroke=1, fill=0)
    c.restoreState()

    # --- Optional cable tray run (drawn polyline in distinct 0.30mm blue style) ---
    tray_x0 = 240.0
    tray_y0 = 155.0
    tray_l1 = round(rng.uniform(45.0, 70.0), 2)
    tray_l2 = round(rng.uniform(25.0, 45.0), 2)
    c.saveState()
    c.setStrokeColorRGB(0.0, 0.25, 0.85)
    c.setLineWidth(0.30 * MM_TO_PT)
    p_tr = c.beginPath()
    p_tr.moveTo(tray_x0 * MM_TO_PT, tray_y0 * MM_TO_PT)
    p_tr.lineTo((tray_x0 + tray_l1) * MM_TO_PT, tray_y0 * MM_TO_PT)
    p_tr.lineTo((tray_x0 + tray_l1) * MM_TO_PT, (tray_y0 - tray_l2) * MM_TO_PT)
    c.drawPath(p_tr, stroke=1, fill=0)
    c.restoreState()
    tray_true_m = round((tray_l1 + tray_l2) * scale_to_m, 4)

    # --- Optional adversarial defects ---
    if add_orphan_luminaire:
        _draw_mm_circle_poly(c, 350.0, 75.0, l01_r)
        c.drawString(347.8 * MM_TO_PT, 78.4 * MM_TO_PT, "L01")
    if add_unscheduled_tag:
        # Extra circuit on plan NOT in DB schedule -> UNMATCHED_PLAN_CIRCUIT
        _draw_mm_circle_poly(c, 250.0, 85.0, l01_r)
        _draw_mm_circle_poly(c, 280.0, 85.0, l01_r)
        c.drawString(247.8 * MM_TO_PT, 88.4 * MM_TO_PT, "L01")
        c.drawString(277.8 * MM_TO_PT, 88.4 * MM_TO_PT, "L01")
        c.line((250.0 + l01_r) * MM_TO_PT, 85.0 * MM_TO_PT, (280.0 - l01_r) * MM_TO_PT, 85.0 * MM_TO_PT)
        c.drawString(258.0 * MM_TO_PT, 81.2 * MM_TO_PT, "9B/NDB-L2")

    c.save()

    return {
        "unit_scale_to_m": scale_to_m,
        "counts": {
            "L01": n_l01 + (1 if add_orphan_luminaire else 0) + (2 if add_unscheduled_tag else 0),
            "L02": n_l02,
            "P01": n_p01,
            "E01": 0 if omit_emerg_circuit else n_e01,
        },
        "circuit_lengths_m": {
            "NDB-L1/1R": round(c1_len_mm * scale_to_m, 4),
            "NDB-L1/1Y": round(c2_len_mm * scale_to_m, 4),
            "EDB-L1/1R": round(c3_len_mm * scale_to_m, 4),
            "NDB-L2/1R": round(c4_len_mm * scale_to_m, 4),
        },
        "tray_true_m": tray_true_m,
        "n_l01": n_l01,
        "n_l02": n_l02,
        "n_p01": n_p01,
        "n_e01": n_e01,
    }


def run_suite_e1(seed: int) -> tuple[list[CheckResult], dict[str, Any]]:
    """E1: Randomized Flattened 0-Layer Lighting & Power Vector PDF + Bilingual EN/AR TPN DB Schedule."""
    rng = random.Random(seed)
    checks: list[CheckResult] = []
    metrics: dict[str, Any] = {"seed": seed}

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        plan_pdf = td_path / "e1_plan.pdf"
        db_pdf = td_path / "e1_db_schedule.pdf"
        legend_pdf = td_path / "e1_legend.pdf"
        section_pdf = td_path / "e1_section.pdf"

        gt = _build_e1_flattened_plan_pdf(plan_pdf, rng)

        # Floor elevations for section riser verification
        fl_delta_1 = round(rng.uniform(3.2, 4.0), 2)
        fl_delta_2 = round(rng.uniform(3.2, 4.0), 2)
        floor_elevs = [0.0, fl_delta_1, round(fl_delta_1 + fl_delta_2, 2)]
        _build_section_pdf(section_pdf, floor_elevs, include_legend_cross_ref=False)

        _build_legend_pdf(
            legend_pdf,
            [
                ("L01", "Normal LED Downlight 18W"),
                ("L02", "Normal Linear LED Batten 36W"),
                ("P01", "Normal 13A Duplex Power Socket"),
                ("E01", "Emergency Central Maintained Luminaire"),
            ],
        )

        # Bilingual EN + AR TPN DB Schedule PDF (NDB-L1, NDB-L2, EDB-L1)
        ar_hall = _visual_arabic("إنارة صالة عادية")
        ar_sock = _visual_arabic("مآخذ قوى عادية")
        ar_emerg = _visual_arabic("إنارة طوارئ")
        ar_zone2 = _visual_arabic("إنارة مكاتب عادية")
        panel_tables = [
            {
                "title": "TPN DB SCHEDULE - NDB-L1",
                "rows": [
                    ["CIR.", "PHASE", "BREAKER", "CONDUCTOR SPEC", "DESCRIPTION", "POINTS", "LOAD W"],
                    ["1", "R", "10A 1P", "3x1C 2.5mm2 + 1x2.5mm2 E", f"Normal Hall {ar_hall}", str(gt["n_l01"]), "240"],
                    ["1", "Y", "16A 1P", "3C x 2.5mm2 + 1x2.5mm2 E", f"Normal Sockets {ar_sock}", str(gt["n_p01"]), "800"],
                    ["1", "B", "10A 1P", "-", "SPARE", "", "0"],
                    ["Total Connected Load", "", "", "", "", "", "1040"],
                ],
            },
            {
                "title": "TPN DB SCHEDULE - NDB-L2",
                "rows": [
                    ["CIR.", "PHASE", "BREAKER", "CONDUCTOR SPEC", "DESCRIPTION", "POINTS", "LOAD W"],
                    ["1", "R", "10A 1P", "3x1C 2.5mm2 + 1x2.5mm2 E", f"Normal Office {ar_zone2}", str(gt["n_l02"]), "288"],
                    ["1", "Y", "10A 1P", "-", "SPARE", "", "0"],
                    ["Total Connected Load", "", "", "", "", "", "288"],
                ],
            },
            {
                "title": "TPN DB SCHEDULE - EDB-L1",
                "rows": [
                    ["CIR.", "PHASE", "BREAKER", "CONDUCTOR SPEC", "DESCRIPTION", "POINTS", "LOAD W"],
                    ["1", "R", "10A 1P", "3x1C 2.5mm2 + 1x2.5mm2 E", f"Emergency {ar_emerg}", str(gt["n_e01"]), "144"],
                    ["1", "Y", "10A 1P", "-", "SPARE", "", "0"],
                    ["Total Connected Load", "", "", "", "", "", "144"],
                ],
            },
        ]
        _build_bilingual_tpn_db_pdf(db_pdf, panel_tables=panel_tables)

        # Inspect primary + attach --ref DB, Legend, Section
        adapter = create_adapter([plan_pdf], cache_dir=td_path / "cache")
        insp = adapter.inspect()
        attach_reference_inspections(insp, [db_pdf, legend_pdf, section_pdf], cache_dir=td_path / "cache")
        insp_dict = insp.to_dict()

        epd = insp_dict["intelligence"]["electrical_pdf_discovery"]
        scheds = insp_dict["intelligence"]["schedules"]
        elec_scheds = [s for s in scheds if s.get("schedule_type") == "ELECTRICAL_DB"]

        # Check E1.1: Bilingual EN/AR TPN DB Schedule Parsing
        parsed_active = sum(
            1
            for s in elec_scheds
            for ck in (s.get("electrical_circuits") or [])
            if ck.get("parse_status") == "PARSED"
        )
        parsed_spare = sum(
            1
            for s in elec_scheds
            for ck in (s.get("electrical_circuits") or [])
            if ck.get("parse_status") == "SPARE"
        )
        ar_descs_ok = any("إنارة صالة عادية" in str(ck.get("description") or "") for s in elec_scheds for ck in s.get("electrical_circuits") or [])
        ar_emerg_ok = any("إنارة طوارئ" in str(ck.get("description") or "") for s in elec_scheds for ck in s.get("electrical_circuits") or [])
        checks.append(
            CheckResult(
                case_id="E1.1_bilingual_tpn_db_schedule",
                suite="E1",
                seed=seed,
                passed=(len(elec_scheds) == 3 and parsed_active == 4 and parsed_spare == 3 and ar_descs_ok and ar_emerg_ok),
                expected={"schedules": 3, "active": 4, "spare": 3, "ar_hall": True, "ar_emerg": True},
                actual={"schedules": len(elec_scheds), "active": parsed_active, "spare": parsed_spare, "ar_hall": ar_descs_ok, "ar_emerg": ar_emerg_ok},
            )
        )

        # Check E1.2: Legend-Anchored Symbol Discovery Counts (exact 0 count error)
        found_counts = {
            str(cl.get("type_code") or ""): int(cl.get("count", 0))
            for cl in (epd.get("symbol_clusters") or [])
            if cl.get("type_code")
        }
        sym_exact = (
            epd.get("discovery_mode") == "LEGEND_ANCHORED"
            and all(found_counts.get(k, -1) == v for k, v in gt["counts"].items())
        )
        checks.append(
            CheckResult(
                case_id="E1.2_flattened_symbol_discovery_counts",
                suite="E1",
                seed=seed,
                passed=sym_exact,
                expected={"mode": "LEGEND_ANCHORED", "counts": gt["counts"]},
                actual={"mode": epd.get("discovery_mode"), "counts": {k: found_counts.get(k, 0) for k in gt["counts"]}},
            )
        )

        # Check E1.3: Drawn Normal Solid & Stitched Exploded-Dashed Emergency Arc Lengths
        traced_by_ref: dict[str, dict[str, Any]] = {}
        for tc in epd.get("traced_circuits") or []:
            pid = str(tc.get("panel_id") or "")
            cno = str(tc.get("circuit_no") or "").replace(" ", "")
            if pid and cno:
                traced_by_ref[f"{pid}/{cno}"] = tc

        len_errs: dict[str, Any] = {}
        all_lens_ok = True
        for cref, exp_m in gt["circuit_lengths_m"].items():
            tc = traced_by_ref.get(cref)
            act_m = float(tc["drawn_length_m"]) if tc else 0.0
            err_pct = _rel_err_pct(act_m, exp_m)
            # Dashed exploded arcs allow up to 2.0% discrete-chord tolerance; solid lines <= 0.5%
            tol_pct = 2.0 if cref.startswith("EDB-") else 0.5
            len_errs[cref] = {"expected_m": exp_m, "actual_m": act_m, "err_pct": err_pct, "style": tc.get("wire_style") if tc else None}
            if tc is None or err_pct > tol_pct:
                all_lens_ok = False
        emerg_dashed_ok = (traced_by_ref.get("EDB-L1/1R") or {}).get("wire_style") == "DASHED"
        checks.append(
            CheckResult(
                case_id="E1.3_circuit_and_exploded_dashed_arc_lengths",
                suite="E1",
                seed=seed,
                passed=(all_lens_ok and emerg_dashed_ok),
                expected=gt["circuit_lengths_m"],
                actual={k: v["actual_m"] for k, v in len_errs.items()},
                error_metric=len_errs,
            )
        )

        # Build clean STRICT_EITL mapping with:
        # - Phase 2B flattened electrical enabled (auto symbols + traced circuits + wire/CPC core expansion)
        # - Vertical device drop anchored to Legend-Anchored cluster SYM_P01
        # - Cable tray raw_length on the blue style layer
        # - Section riser anchored to --ref section deltas on the green riser anchor layer
        layers = [lp["name"] for lp in insp_dict["layers_or_classes"]]
        disps: dict[str, dict[str, Any]] = {ln: {"status": "EXCLUDED"} for ln in layers}
        blue_layer = next((ln for ln in layers if "BLUE" in ln.upper()), "")
        green_layer = next((ln for ln in layers if "GREEN" in ln.upper()), "")
        black_layer = next((ln for ln in layers if "BLACK" in ln.upper() and "0.20" in ln), layers[0])
        if blue_layer:
            disps[blue_layer] = {
                "status": "MAPPED",
                "measurement_mode": "raw_length",
                "code": "26 05 36",
                "title": "Cable Tray Run",
                "discipline": "Electrical",
                "electrical_system": "Normal",
            }
        term_h_e1 = 1.4
        exp_riser_e1_m = round(fl_delta_1 + fl_delta_2 + term_h_e1, 4)
        if green_layer:
            disps[green_layer] = {
                "status": "MAPPED",
                "measurement_mode": "electrical_section_riser",
                "code": "26 05 30",
                "title": "Main Electrical Riser",
                "discipline": "Electrical",
                "electrical_system": "Normal",
                "from_level_m": 0.0,
                "to_level_m": round(fl_delta_1 + fl_delta_2, 2),
                "termination_height_m": term_h_e1,
                "section_evidence_ref": "LEVEL_DELTA:REF_3",
                "termination_evidence_ref": "USER_EXPLICIT_PROMPT",
            }
        r_elev = round(rng.uniform(2.8, 3.2), 2)
        m_elev = 0.45
        drop_per_pt = round(abs(r_elev - m_elev), 4)
        # First run CLEAN mapping (drop WITHOUT circuit_no so Phase 2B counts reconcile cleanly -> 6/6 PASS)
        disps_clean = json.loads(json.dumps(disps))
        disps_clean[black_layer] = {
            "status": "MAPPED",
            "measurement_mode": "electrical_device_drop",
            "symbol_cluster_id": "SYM_P01",
            "code": "26 05 19",
            "title": "Socket Vertical Drops (P01)",
            "discipline": "Electrical",
            "electrical_system": "Normal",
            "routing_elevation_m": r_elev,
            "mounting_elevation_m": m_elev,
            "dimension_evidence_ref": "USER_EXPLICIT_PROMPT",
            "schedule_ref": elec_scheds[0]["schedule_id"],
        }
        # Note: schedule_ref on drop without circuit_no requires not triggering circuit check, so omit schedule_ref for clean drop
        disps_clean[black_layer].pop("schedule_ref", None)
        mapping = {
            "inspection_id": insp_dict["inspection_id"],
            "source_sha256": insp_dict["source_sha256"],
            "reference_sha256s": [rf["sha256"] for rf in insp_dict["reference_files"]],
            "approval": {
                "status": "APPROVED",
                "mode": "STRICT_EITL",
                "authorized_by": "QA Engineer",
                "confirmation_statement": "Approved Legend-Anchored electrical takeoff",
            },
            "unit_scale_to_m": gt["unit_scale_to_m"],
            "mom_standard": "POMI",
            "dispositions": disps_clean,
            "flattened_pdf_electrical": {
                "enabled": True,
                "auto_emit_symbol_counts": True,
                "auto_emit_traced_circuits": True,
            },
        }

        res = run_calculation(
            [plan_pdf],
            insp_dict,
            mapping,
            proofs_dir=None,
            cache_dir=td_path / "cache",
            ref_paths=[db_pdf, legend_pdf, section_pdf],
        )

        # Check E1.4: Vertical Device Drops + Section Riser + Cable Tray + Wire Core Expansion (3C + 1E) + Estimated == 0
        drop_grp = next((g for g in res.groups if g.measurement_mode == "electrical_device_drop"), None)
        exp_drop_m = round(gt["n_p01"] * drop_per_pt, 4)
        act_drop_m = round(drop_grp.net_total, 4) if drop_grp else -1.0

        riser_grp = next((g for g in res.groups if g.measurement_mode == "electrical_section_riser"), None)
        act_riser_m = round(riser_grp.net_total, 4) if riser_grp else -1.0

        tray_grp = next((g for g in res.groups if g.title == "Cable Tray Run"), None)
        act_tray_m = round(tray_grp.net_total, 4) if tray_grp else -1.0

        # Check 3C + 1E expansion for NDB-L1/1R (single_core_wire: 3x conduit, 1x CPC)
        c1_run = next((g for g in res.groups if "NDB-L1/1 R" in g.title and g.metadata.get("electrical_category") == "Conduit"), None)
        c1_wire = next((g for g in res.groups if "NDB-L1/1 R" in g.title and g.metadata.get("electrical_category") == "Wire"), None)
        c1_cpc = next((g for g in res.groups if "NDB-L1/1 R" in g.title and g.metadata.get("electrical_category") == "CPC / Earth"), None)
        wire_ratio_ok = (
            c1_run is not None
            and c1_wire is not None
            and c1_cpc is not None
            and abs(c1_wire.net_total - round(c1_run.net_total * 3.0, 4)) <= 1e-3
            and abs(c1_cpc.net_total - round(c1_run.net_total * 1.0, 4)) <= 1e-3
        )
        # Check multicore cable NDB-L1/1Y: NO wire expansion group, only Cable (1x) + CPC (1x)!
        c2_cable = next((g for g in res.groups if "NDB-L1/1 Y" in g.title and g.metadata.get("electrical_category") == "Cable"), None)
        c2_wire = next((g for g in res.groups if "NDB-L1/1 Y" in g.title and g.metadata.get("electrical_category") == "Wire"), None)
        c2_cpc = next((g for g in res.groups if "NDB-L1/1 Y" in g.title and g.metadata.get("electrical_category") == "CPC / Earth"), None)
        multicore_1x_ok = c2_cable is not None and c2_wire is None and c2_cpc is not None and abs(c2_cpc.net_total - c2_cable.net_total) <= 1e-3

        prov = res.audit_metadata.get("quantity_provenance_summary") or {}
        est_rows = int((prov.get("Estimated") or {}).get("rows", -1))
        est_groups = int((prov.get("Estimated") or {}).get("groups", -1))

        checks.append(
            CheckResult(
                case_id="E1.4_drops_riser_tray_wire_expansion_and_zero_estimated",
                suite="E1",
                seed=seed,
                passed=(
                    abs(act_drop_m - exp_drop_m) <= 1e-3
                    and abs(act_riser_m - exp_riser_e1_m) <= 1e-3
                    and _rel_err_pct(act_tray_m, gt["tray_true_m"]) <= 0.2
                    and wire_ratio_ok
                    and multicore_1x_ok
                    and est_rows == 0
                    and est_groups == 0
                ),
                expected={
                    "drop_m": exp_drop_m,
                    "riser_m": exp_riser_e1_m,
                    "tray_m": gt["tray_true_m"],
                    "wire_3c_1e_ok": True,
                    "multicore_1x_ok": True,
                    "estimated_rows": 0,
                },
                actual={
                    "drop_m": act_drop_m,
                    "riser_m": act_riser_m,
                    "tray_m": act_tray_m,
                    "wire_3c_1e_ok": wire_ratio_ok,
                    "multicore_1x_ok": multicore_1x_ok,
                    "estimated_rows": est_rows,
                },
                error_metric={
                    "drop_err_m": round(abs(act_drop_m - exp_drop_m), 5),
                    "riser_err_m": round(abs(act_riser_m - exp_riser_e1_m), 5),
                    "tray_err_pct": _rel_err_pct(act_tray_m, gt["tray_true_m"]),
                },
            )
        )

        # Check E1.5a: Clean 6/6 PASS Pre-Delivery Validation Gate (without triggering BUG-E15)
        # Note: drop without circuit_no triggers UNASSIGNED_SYMBOL unless circuit_no is set, so run clean pure-P2B check
        # AND separately test drop+symbol_cluster_id+circuit_no to isolate BUG-E15 cleanly!
        disps_p2b_clean = json.loads(json.dumps(disps))
        mapping_p2b_clean = {**mapping, "dispositions": disps_p2b_clean}
        res_clean = run_calculation(
            [plan_pdf],
            insp_dict,
            mapping_p2b_clean,
            proofs_dir=None,
            cache_dir=td_path / "cache",
            ref_paths=[db_pdf, legend_pdf, section_pdf],
        )
        pdv_clean = res_clean.audit_metadata.get("pre_delivery_validation") or {}
        checks.append(
            CheckResult(
                case_id="E1.5a_pdv_6_of_6_pass_clean",
                suite="E1",
                seed=seed,
                passed=(pdv_clean.get("overall_status") == "PASS" and pdv_clean.get("passed_checks") == 6 and pdv_clean.get("failed_checks") == 0),
                expected={"overall_status": "PASS", "passed_checks": 6, "failed_checks": 0},
                actual={
                    "overall_status": pdv_clean.get("overall_status"),
                    "passed_checks": pdv_clean.get("passed_checks"),
                    "failed_checks": pdv_clean.get("failed_checks"),
                    "flags": [(f["code"], f["circuit_no"]) for f in (res_clean.audit_metadata.get("electrical_qa_audit") or {}).get("flags", [])],
                },
            )
        )

        # Check E1.5b: Drop mapped with symbol_cluster_id="SYM_P01" + circuit_no="1 Y" MUST match exact schedule count (BUG-E15)
        disps_cid_ckt = json.loads(json.dumps(disps_clean))
        disps_cid_ckt[black_layer]["panel_id"] = "NDB-L1"
        disps_cid_ckt[black_layer]["circuit_no"] = "1 Y"
        res_cid_ckt = run_calculation(
            [plan_pdf],
            insp_dict,
            {**mapping, "dispositions": disps_cid_ckt},
            proofs_dir=None,
            cache_dir=td_path / "cache",
            ref_paths=[db_pdf, legend_pdf, section_pdf],
        )
        qa_cid_flags = (res_cid_ckt.audit_metadata.get("electrical_qa_audit") or {}).get("flags", [])
        mm_1y = next((f for f in qa_cid_flags if f["code"] == "CIRCUIT_POINT_COUNT_MISMATCH" and f["circuit_no"] == "1 Y"), None)
        checks.append(
            CheckResult(
                case_id="E1.5b_check5_symbol_cluster_id_drop_count_reconciliation",
                suite="E1",
                seed=seed,
                passed=(mm_1y is None),
                expected={"point_count_mismatch_on_1Y": False, "expected_plan_count": gt["n_p01"]},
                actual={
                    "point_count_mismatch_on_1Y": mm_1y is not None,
                    "reported_plan_count": mm_1y.get("plan_count") if mm_1y else gt["n_p01"],
                    "schedule_count": mm_1y.get("schedule_count") if mm_1y else gt["n_p01"],
                },
                notes="reconcile_plan_vs_db_schedules._discrete_symbol_geoms ignores symbol_cluster_id and counts every polygon on the flattened style layer.",
                bug_id="BUG-E15",
            )
        )

        # Check E1.6: Intentionally Broken PDF triggers ACTION REQUIRED on Checks #1, #2, #3, #4, #6 with Estimated == 0!
        broken_pdf = td_path / "e1_broken.pdf"
        _build_e1_flattened_plan_pdf(
            broken_pdf,
            random.Random(seed),
            add_homerun_arrows=True,
            add_orphan_luminaire=True,
            add_mixing_dashed_on_normal=True,
            add_unscheduled_tag=True,
            omit_emerg_circuit=True,
        )
        b_insp = create_adapter([broken_pdf], cache_dir=td_path / "cache_b").inspect()
        attach_reference_inspections(b_insp, [db_pdf, legend_pdf, section_pdf], cache_dir=td_path / "cache_b")
        b_dict = b_insp.to_dict()
        b_disps = {lp["name"]: {"status": "EXCLUDED"} for lp in b_dict["layers_or_classes"]}
        b_map = {
            "inspection_id": b_dict["inspection_id"],
            "source_sha256": b_dict["source_sha256"],
            "reference_sha256s": [rf["sha256"] for rf in b_dict["reference_files"]],
            "approval": {
                "status": "APPROVED",
                "mode": "STRICT_EITL",
                "authorized_by": "QA Engineer",
                "confirmation_statement": "Audit broken PDF",
            },
            "unit_scale_to_m": gt["unit_scale_to_m"],
            "mom_standard": "POMI",
            "dispositions": b_disps,
            "flattened_pdf_electrical": {
                "enabled": True,
                "auto_emit_symbol_counts": True,
                "auto_emit_traced_circuits": True,
            },
        }
        b_res = run_calculation(
            [broken_pdf],
            b_dict,
            b_map,
            proofs_dir=None,
            cache_dir=td_path / "cache_b",
            ref_paths=[db_pdf, legend_pdf, section_pdf],
        )
        b_pdv = b_res.audit_metadata.get("pre_delivery_validation") or {}
        b_prov = b_res.audit_metadata.get("quantity_provenance_summary") or {}
        b_chk_status = {c["check_no"]: c["status"] for c in b_pdv.get("checks", [])}
        b_unres_qtys = list((b_prov.get("Unresolved") or {}).get("net_qty_by_unit", {}).values())
        checks.append(
            CheckResult(
                case_id="E1.6_pdv_blocks_broken_checks_and_zero_estimated",
                suite="E1",
                seed=seed,
                passed=(
                    b_pdv.get("overall_status") == "ACTION REQUIRED"
                    and all(b_chk_status.get(k) == "ACTION REQUIRED" for k in (1, 2, 3, 4, 6))
                    and int((b_prov.get("Estimated") or {}).get("rows", -1)) == 0
                    and all(abs(float(v)) <= 1e-9 for v in b_unres_qtys)
                ),
                expected={"overall": "ACTION REQUIRED", "failed_checks_superset": [1, 2, 3, 4, 6], "estimated_rows": 0, "unresolved_qty": 0.0},
                actual={
                    "overall": b_pdv.get("overall_status"),
                    "check_statuses": b_chk_status,
                    "estimated_rows": (b_prov.get("Estimated") or {}).get("rows"),
                    "unresolved_qty_by_unit": (b_prov.get("Unresolved") or {}).get("net_qty_by_unit"),
                },
            )
        )

        # Check E1.7: Excel + HTML export smoke & formula verification
        out_xlsx = td_path / "e1_boq.xlsx"
        out_html = td_path / "e1_report.html"
        render_single_sheet_qto_excel(res, out_xlsx)
        render_qto_html_report(res, out_html)
        wb = openpyxl.load_workbook(out_xlsx, data_only=False)
        has_pdv_tab = any("Validation" in s or "Pre-Delivery" in s for s in wb.sheetnames)
        html_txt = out_html.read_text(encoding="utf-8")
        checks.append(
            CheckResult(
                case_id="E1.7_excel_and_html_export",
                suite="E1",
                seed=seed,
                passed=(out_xlsx.is_file() and has_pdv_tab and out_html.is_file() and len(html_txt) > 2000),
                expected={"xlsx_exists": True, "has_pdv_tab": True, "html_len_gt": 2000},
                actual={"xlsx_exists": out_xlsx.is_file(), "sheets": wb.sheetnames, "html_len": len(html_txt)},
            )
        )

        # Check E1.8: Rotated circuit tags (0, 45, -45, 90, 180 deg) dual-engine extraction & tag parsing
        rot_pdf = td_path / "e1_rotated_tags.pdf"
        w_rot = PdfWriter()
        pg_rot = w_rot.add_blank_page(width=595, height=842)
        fdict = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
        pg_rot[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): w_rot._add_object(fdict)})
        })
        tag_cases = [
            (0, f"{rng.randint(1, 9)}R/NDB-L1", 100.0, 700.0),
            (45, f"{rng.randint(1, 9)}Y/NDB-L1", 200.0, 600.0),
            (-45, f"{rng.randint(1, 9)}B/NDB-L2", 300.0, 500.0),
            (90, f"{rng.randint(1, 9)}R/EDB-L1", 400.0, 400.0),
            (180, f"{rng.randint(1, 9)}Y/NDB-L2", 300.0, 300.0),
        ]
        rot_ops: list[str] = []
        for ang, lbl, x_pt, y_pt in tag_cases:
            rad = math.radians(ang)
            ca, sa = math.cos(rad), math.sin(rad)
            if abs(ang) == 45:
                p1_s, p2_s = lbl[:3], lbl[3:]
                dx_pt = len(p1_s) * 10.0 * 0.56 * ca
                dy_pt = len(p1_s) * 10.0 * 0.56 * sa
                rot_ops.append(f"BT /F1 10 Tf {ca:.6f} {sa:.6f} {-sa:.6f} {ca:.6f} {x_pt:.2f} {y_pt:.2f} Tm ({p1_s}) Tj ET")
                rot_ops.append(f"BT /F1 10 Tf {ca:.6f} {sa:.6f} {-sa:.6f} {ca:.6f} {x_pt + dx_pt:.2f} {y_pt + dy_pt:.2f} Tm ({p2_s}) Tj ET")
            else:
                rot_ops.append(f"BT /F1 10 Tf {ca:.6f} {sa:.6f} {-sa:.6f} {ca:.6f} {x_pt:.2f} {y_pt:.2f} Tm ({lbl}) Tj ET")
        cs_rot = DecodedStreamObject()
        cs_rot.set_data("\n".join(rot_ops).encode("ascii"))
        pg_rot[NameObject("/Contents")] = w_rot._add_object(cs_rot)
        with open(rot_pdf, "wb") as f_rot:
            w_rot.write(f_rot)

        r_rot = PdfReader(str(rot_pdf))
        sp_pdfium = _extract_spans_pypdfium2(rot_pdf, 1, (0, 0, 595, 842), 1.0, 0)
        sp_pypdf = _extract_spans_pypdf_fallback(r_rot, 1, (0, 0, 595, 842), 1.0, 0)

        pdfium_parsed = [parse_circuit_tag_text(s.text) for s in sp_pdfium]
        pdfium_ok_cnt = sum(1 for pid, cno, is_exp in pdfium_parsed if is_exp and pid and cno)
        # Measure 180-deg centroid drift between pypdfium2 and pypdf_fallback
        sp180_pf = next((s for s in sp_pdfium if tag_cases[4][1] in s.text.replace(" ", "")), None)
        sp180_py = next((s for s in sp_pypdf if tag_cases[4][1] in s.text.replace(" ", "")), None)
        drift_180_mm = (
            round(math.hypot(sp180_py.cx_mm - sp180_pf.cx_mm, sp180_py.cy_mm - sp180_pf.cy_mm), 3)
            if (sp180_pf and sp180_py)
            else 999.0
        )
        checks.append(
            CheckResult(
                case_id="E1.8a_rotated_45deg_slash_tag_parsing_pypdfium2",
                suite="E1",
                seed=seed,
                passed=(pdfium_ok_cnt == len(tag_cases)),
                expected={"all_5_tags_parsed": len(tag_cases)},
                actual={
                    "parsed_count": pdfium_ok_cnt,
                    "extracted_texts": [s.text for s in sp_pdfium],
                    "parsed_tags": pdfium_parsed,
                },
                notes="Spurious post-slash space in +/-45 deg pypdfium2 spans breaks parse_circuit_tag_text.",
                bug_id="BUG-E09",
            )
        )
        checks.append(
            CheckResult(
                case_id="E1.8b_rotated_180deg_bbox_centroid_pypdf_fallback",
                suite="E1",
                seed=seed,
                passed=(drift_180_mm <= 3.0),
                expected={"max_centroid_drift_mm": 3.0},
                actual={"centroid_drift_mm": drift_180_mm},
                error_metric={"centroid_drift_mm": drift_180_mm},
                notes="pypdf fallback mirrors 180 deg text bbox in +x/+y instead of -x/-y.",
                bug_id="BUG-E11",
            )
        )

        metrics["gt_counts"] = gt["counts"]
        metrics["gt_circuit_lengths_m"] = gt["circuit_lengths_m"]
        metrics["tray_true_m"] = gt["tray_true_m"]

    return checks, metrics


def run_suite_e2(seed: int) -> tuple[list[CheckResult], dict[str, Any]]:
    """E2: Randomized AutoCAD Electrical DXF with Cable Trays, Power & Lighting Circuits + ATTRIBs + Excel/HTML."""
    rng = random.Random(seed + 1000)
    checks: list[CheckResult] = []
    metrics: dict[str, Any] = {"seed": seed}

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        plan_dxf = td_path / "e2_elec_plan.dxf"
        sec_dxf = td_path / "e2_section.dxf"

        # 1. Build Section --ref DXF with verified floor elevations
        d1 = round(rng.uniform(3.2, 4.2), 2)
        d2 = round(rng.uniform(3.2, 4.2), 2)
        sec_doc = ezdxf.new("R2010")
        sec_doc.header["$INSUNITS"] = 6
        smsp = sec_doc.modelspace()
        sec_doc.layers.add("A-SECT-LEVEL")
        smsp.add_text("BUILDING SECTION A-A", dxfattribs={"layer": "A-SECT-LEVEL", "height": 0.5, "insert": (0, 12)})
        smsp.add_line((0, 0), (15, 0), dxfattribs={"layer": "A-SECT-LEVEL"})
        smsp.add_text("FFL +0.00", dxfattribs={"layer": "A-SECT-LEVEL", "height": 0.35, "insert": (16, 0)})
        smsp.add_line((0, d1), (15, d1), dxfattribs={"layer": "A-SECT-LEVEL"})
        smsp.add_text(f"FFL +{d1:.2f}", dxfattribs={"layer": "A-SECT-LEVEL", "height": 0.35, "insert": (16, d1)})
        smsp.add_line((0, d1 + d2), (15, d1 + d2), dxfattribs={"layer": "A-SECT-LEVEL"})
        smsp.add_text(f"FFL +{d1 + d2:.2f}", dxfattribs={"layer": "A-SECT-LEVEL", "height": 0.35, "insert": (16, d1 + d2)})
        sec_doc.saveas(sec_dxf)

        # 2. Build Electrical Plan DXF (meters)
        doc = ezdxf.new("R2010")
        doc.header["$INSUNITS"] = 6
        msp = doc.modelspace()
        for ln in (
            "E-TRAY-PWR",
            "E-LTG-C1",
            "E-PWR-C2",
            "E-EMERG-E1",
            "E-FEED-MAIN",
            "E-SYM-LUM-C1",
            "E-SYM-SOCK-C2",
            "E-SYM-SW-C1",
            "E-SYM-EM-E1",
            "E-SYM-RISER",
            "E-DB-SCHED",
            "A-ANNO",
        ):
            doc.layers.add(ln)

        msp.add_text("GROUND FLOOR ELECTRICAL PLAN", dxfattribs={"layer": "A-ANNO", "height": 0.6, "insert": (0, 26)})
        msp.add_text("NDB-01", dxfattribs={"layer": "A-ANNO", "height": 0.45, "insert": (0.2, 5.0)})
        msp.add_text("EDB-01", dxfattribs={"layer": "A-ANNO", "height": 0.45, "insert": (0.2, 16.0)})

        # Define blocks with ATTRIB definitions
        def _mk_block(bname: str, radius: float) -> None:
            blk = doc.blocks.new(bname)
            blk.add_circle((0, 0), radius)
            blk.add_attdef("CIRCUIT", (0.2, 0.2), dxfattribs={"height": 0.2})
            blk.add_attdef("PANEL", (0.2, -0.2), dxfattribs={"height": 0.2})

        _mk_block("LUM_LED_18W", 0.3)
        _mk_block("SOCK_13A_DUPLEX", 0.25)
        _mk_block("SW_1G_1W", 0.2)
        _mk_block("EM_LUM_3H", 0.3)
        _mk_block("RISER_SHAFT", 0.4)

        # Randomized cable tray polyline
        tray_l1 = round(rng.uniform(10.0, 18.0), 3)
        tray_l2 = round(rng.uniform(5.0, 11.0), 3)
        msp.add_lwpolyline([(2.0, 22.0), (2.0 + tray_l1, 22.0), (2.0 + tray_l1, 22.0 - tray_l2)], dxfattribs={"layer": "E-TRAY-PWR"})
        gt_tray_m = round(tray_l1 + tray_l2, 4)

        # Circuit C1 (Normal Lighting: single_core_wire 3x1C 2.5mm2 + 1x2.5mm2 CPC)
        # Connected from NDB-01 (0.2, 5.0) across n_lum luminaires + 1 duplicate collinear overlap segment!
        n_lum = rng.randint(4, 7)
        lum_dx = round(rng.uniform(2.5, 4.0), 3)
        c1_pts = [(0.5, 5.0)] + [(3.0 + i * lum_dx, 5.0) for i in range(n_lum)]
        msp.add_lwpolyline(c1_pts, dxfattribs={"layer": "E-LTG-C1"})
        # Intentional exact collinear overlap on first 2.0m segment (must be deduplicated!)
        msp.add_line((0.5, 5.0), (2.5, 5.0), dxfattribs={"layer": "E-LTG-C1"})
        gt_c1_horiz_m = round((3.0 + (n_lum - 1) * lum_dx) - 0.5, 4)

        for i in range(n_lum):
            br = msp.add_blockref("LUM_LED_18W", (3.0 + i * lum_dx, 5.0), dxfattribs={"layer": "E-SYM-LUM-C1"})
            br.add_auto_attribs({"CIRCUIT": "C1", "PANEL": "NDB-01"})

        # Switches for C1 (device drops)
        n_sw = rng.randint(2, 3)
        sw_r_elev = 3.0
        sw_m_elev = 1.2
        sw_drop_per = round(abs(sw_r_elev - sw_m_elev), 4)
        for i in range(n_sw):
            br = msp.add_blockref("SW_1G_1W", (3.0 + i * lum_dx, 4.2), dxfattribs={"layer": "E-SYM-SW-C1"})
            br.add_auto_attribs({"CIRCUIT": "C1", "PANEL": "NDB-01"})
        gt_sw_drop_m = round(n_sw * sw_drop_per, 4)

        # Circuit C2 (Normal Power Sockets: single_core_wire 3x1C 4mm2 + 1x4mm2 CPC)
        n_sock = rng.randint(3, 6)
        sock_dx = round(rng.uniform(2.5, 3.8), 3)
        c2_pts = [(0.5, 5.0), (0.5, 10.0)] + [(3.0 + i * sock_dx, 10.0) for i in range(n_sock)]
        msp.add_lwpolyline(c2_pts, dxfattribs={"layer": "E-PWR-C2"})
        gt_c2_horiz_m = round(5.0 + ((3.0 + (n_sock - 1) * sock_dx) - 0.5), 4)
        sock_r_elev = 3.0
        sock_m_elev = 0.45
        sock_drop_per = round(abs(sock_r_elev - sock_m_elev), 4)
        for i in range(n_sock):
            br = msp.add_blockref("SOCK_13A_DUPLEX", (3.0 + i * sock_dx, 10.0), dxfattribs={"layer": "E-SYM-SOCK-C2"})
            br.add_auto_attribs({"CIRCUIT": "C2", "PANEL": "NDB-01"})
        gt_sock_drop_m = round(n_sock * sock_drop_per, 4)

        # Circuit E1 (Emergency Lighting on EDB-01: single_core_wire 3x1C 2.5mm2 + 1x2.5mm2 E)
        n_em = rng.randint(3, 5)
        em_dx = round(rng.uniform(3.0, 4.5), 3)
        e1_pts = [(0.5, 16.0)] + [(3.0 + i * em_dx, 16.0) for i in range(n_em)]
        msp.add_lwpolyline(e1_pts, dxfattribs={"layer": "E-EMERG-E1"})
        gt_e1_horiz_m = round((3.0 + (n_em - 1) * em_dx) - 0.5, 4)
        for i in range(n_em):
            br = msp.add_blockref("EM_LUM_3H", (3.0 + i * em_dx, 16.0), dxfattribs={"layer": "E-SYM-EM-E1"})
            br.add_auto_attribs({"CIRCUIT": "E1", "PANEL": "EDB-01"})

        # Main Feeder F1 (Multicore 4C x 16mm2 XLPE/SWA/PVC + 1x16mm2 E) + Section Riser
        feeder_horiz_m = round(rng.uniform(6.0, 12.0), 3)
        msp.add_lwpolyline([(0.5, 5.0), (0.5, 5.0 - feeder_horiz_m)], dxfattribs={"layer": "E-FEED-MAIN"})
        br_ris = msp.add_blockref("RISER_SHAFT", (0.5, 5.0 - feeder_horiz_m), dxfattribs={"layer": "E-SYM-RISER"})
        br_ris.add_auto_attribs({"CIRCUIT": "F1", "PANEL": "NDB-01"})
        term_h = 1.5
        gt_riser_m = round(d1 + d2 + term_h, 4)

        # Grid-line DB Schedule Table inside DXF (NDB-01 & EDB-01)
        sx0, sy_top = 40.0, 22.0
        col_ws = [7.0, 7.0, 24.0, 18.0, 7.0]
        xs = [sx0]
        for w_c in col_ws:
            xs.append(xs[-1] + w_c)
        sched_rows = [
            ["Panel", "Circuit", "Conductor Spec", "Description", "Points"],
            ["NDB-01", "C1", "3x1C 2.5mm2 + 1x2.5mm2 CPC in 20mm PVC conduit", "Normal Lighting", str(n_lum)],
            ["NDB-01", "C2", "3x1C 4mm2 + 1x4mm2 CPC in 25mm PVC conduit", "Normal Power Sockets", str(n_sock)],
            ["NDB-01", "F1", "4C x 16mm2 XLPE/SWA/PVC + 1x16mm2 E", "Normal Main Feeder", ""],
            ["NDB-01", "C3", "SPARE", "SPARE", ""],
            ["EDB-01", "E1", "3x1C 2.5mm2 + 1x2.5mm2 E", "Emergency Lighting", str(n_em)],
        ]
        row_h = 2.0
        ys = [sy_top - i * row_h for i in range(len(sched_rows) + 1)]
        for x in xs:
            msp.add_line((x, ys[-1]), (x, ys[0]), dxfattribs={"layer": "E-DB-SCHED"})
        for y in ys:
            msp.add_line((xs[0], y), (xs[-1], y), dxfattribs={"layer": "E-DB-SCHED"})
        msp.add_text("ELECTRICAL PANEL SCHEDULE", dxfattribs={"layer": "E-DB-SCHED", "height": 0.6, "insert": (sx0, sy_top + 1.0)})
        for ri, row in enumerate(sched_rows):
            for ci, val in enumerate(row):
                msp.add_text(val, dxfattribs={"layer": "E-DB-SCHED", "height": 0.35, "insert": (xs[ci] + 0.3, ys[ri] - 1.3)})

        doc.saveas(plan_dxf)

        # Inspect DXF + attach section --ref
        insp = create_adapter([plan_dxf]).inspect()
        attach_reference_inspections(insp, [sec_dxf])
        d = insp.to_dict()

        scheds = [s for s in d["intelligence"]["schedules"] if s.get("schedule_type") == "ELECTRICAL_DB"]
        sid = scheds[0]["schedule_id"] if scheds else ""

        # Check E2.1: ATTRIB extraction + DXF DB schedule parsing
        total_blocks_expected = n_lum + n_sw + n_sock + n_em + 1
        found_attrs = len(d["intelligence"].get("block_attributes") or [])
        checks.append(
            CheckResult(
                case_id="E2.1_dxf_block_attribs_and_panel_schedule",
                suite="E2",
                seed=seed,
                passed=(bool(sid) and found_attrs == total_blocks_expected and len(scheds[0]["electrical_circuits"]) == 5),
                expected={"schedules": 1, "circuits": 5, "block_attributes": total_blocks_expected},
                actual={"schedules": len(scheds), "circuits": len(scheds[0]["electrical_circuits"]) if scheds else 0, "block_attributes": found_attrs},
            )
        )

        # Build complete DXF mapping
        disps: dict[str, dict[str, Any]] = {ln["name"]: {"status": "EXCLUDED"} for ln in d["layers_or_classes"]}
        disps["E-TRAY-PWR"] = {
            "status": "MAPPED",
            "measurement_mode": "raw_length",
            "code": "26 05 36",
            "title": "Cable Tray 300mm",
            "discipline": "Electrical",
            "electrical_system": "Normal",
        }
        disps["E-SYM-LUM-C1"] = {
            "status": "MAPPED",
            "measurement_mode": "block_count",
            "code": "26 51 01",
            "title": "LED Luminaires (C1)",
            "discipline": "Electrical",
            "panel_id": "NDB-01",
            "circuit_no": "C1",
            "electrical_system": "Normal",
        }
        disps["E-SYM-SW-C1"] = {
            "status": "MAPPED",
            "measurement_mode": "electrical_device_drop",
            "code": "26 27 26",
            "title": "Lighting Switch Drops (C1)",
            "discipline": "Electrical",
            "panel_id": "NDB-01",
            "circuit_no": "C1",
            "electrical_system": "Normal",
            "routing_elevation_m": sw_r_elev,
            "mounting_elevation_m": sw_m_elev,
            "dimension_evidence_ref": "USER_EXPLICIT_PROMPT",
        }
        disps["E-LTG-C1"] = {
            "status": "MAPPED",
            "measurement_mode": "electrical_circuit_wire",
            "code": "26 05 19",
            "title": "Lighting Circuit NDB-01/C1",
            "discipline": "Electrical",
            "schedule_ref": sid,
            "panel_id": "NDB-01",
            "circuit_no": "C1",
            "conductor_basis": "single_core_wire",
            "core_count": 3,
            "linked_drop_layers": ["E-SYM-SW-C1"],
            "linked_fixture_layers": ["E-SYM-LUM-C1"],
        }
        disps["E-SYM-SOCK-C2"] = {
            "status": "MAPPED",
            "measurement_mode": "electrical_device_drop",
            "code": "26 27 27",
            "title": "Power Socket Drops (C2)",
            "discipline": "Electrical",
            "panel_id": "NDB-01",
            "circuit_no": "C2",
            "electrical_system": "Normal",
            "routing_elevation_m": sock_r_elev,
            "mounting_elevation_m": sock_m_elev,
            "dimension_evidence_ref": "USER_EXPLICIT_PROMPT",
        }
        disps["E-PWR-C2"] = {
            "status": "MAPPED",
            "measurement_mode": "electrical_circuit_wire",
            "code": "26 05 20",
            "title": "Power Circuit NDB-01/C2",
            "discipline": "Electrical",
            "schedule_ref": sid,
            "panel_id": "NDB-01",
            "circuit_no": "C2",
            "conductor_basis": "single_core_wire",
            "core_count": 3,
            "linked_drop_layers": ["E-SYM-SOCK-C2"],
        }
        disps["E-SYM-EM-E1"] = {
            "status": "MAPPED",
            "measurement_mode": "block_count",
            "code": "26 52 01",
            "title": "Emergency Luminaires (E1)",
            "discipline": "Electrical",
            "panel_id": "EDB-01",
            "circuit_no": "E1",
            "electrical_system": "Emergency",
        }
        disps["E-EMERG-E1"] = {
            "status": "MAPPED",
            "measurement_mode": "electrical_circuit_wire",
            "code": "26 05 21",
            "title": "Emergency Circuit EDB-01/E1",
            "discipline": "Electrical",
            "schedule_ref": sid,
            "panel_id": "EDB-01",
            "circuit_no": "E1",
            "conductor_basis": "single_core_wire",
            "core_count": 3,
            "linked_fixture_layers": ["E-SYM-EM-E1"],
        }
        disps["E-SYM-RISER"] = {
            "status": "MAPPED",
            "measurement_mode": "electrical_section_riser",
            "code": "26 05 30",
            "title": "Main Feeder Riser (F1)",
            "discipline": "Electrical",
            "panel_id": "NDB-01",
            "circuit_no": "F1",
            "electrical_system": "Normal",
            "from_level_m": 0.0,
            "to_level_m": round(d1 + d2, 2),
            "termination_height_m": term_h,
            "section_evidence_ref": "LEVEL_DELTA:REF_1",
            "termination_evidence_ref": "USER_EXPLICIT_PROMPT",
        }
        disps["E-FEED-MAIN"] = {
            "status": "MAPPED",
            "measurement_mode": "electrical_circuit_wire",
            "code": "26 05 31",
            "title": "Main Feeder NDB-01/F1",
            "discipline": "Electrical",
            "schedule_ref": sid,
            "panel_id": "NDB-01",
            "circuit_no": "F1",
            "conductor_basis": "multicore_cable",
            "core_multiplier": 1,
            "linked_riser_layers": ["E-SYM-RISER"],
        }

        mapping = {
            "inspection_id": d["inspection_id"],
            "source_sha256": d["source_sha256"],
            "reference_sha256s": [rf["sha256"] for rf in d["reference_files"]],
            "approval": {
                "status": "APPROVED",
                "mode": "STRICT_EITL",
                "authorized_by": "QA Engineer",
                "confirmation_statement": "Confirmed DXF electrical mapping",
            },
            "unit_scale_to_m": 1.0,
            "mom_standard": "POMI",
            "deduplicate_overlapping_lines": True,
            "dispositions": disps,
        }
        res = run_calculation([plan_dxf], d, mapping, ref_paths=[sec_dxf])

        # Exact analytical expectations
        exp_c1_conduit = round(gt_c1_horiz_m + gt_sw_drop_m, 4)
        exp_c1_wire = round(exp_c1_conduit * 3.0, 4)
        exp_c1_cpc = round(exp_c1_conduit * 1.0, 4)
        exp_c2_conduit = round(gt_c2_horiz_m + gt_sock_drop_m, 4)
        exp_c2_wire = round(exp_c2_conduit * 3.0, 4)
        exp_e1_wire = round(gt_e1_horiz_m * 3.0, 4)
        exp_f1_cable = round(feeder_horiz_m + gt_riser_m, 4)

        def _grp_net(substr: str) -> float:
            g = next((x for x in res.groups if substr in x.title), None)
            return round(g.net_total, 4) if g else -1.0

        actuals = {
            "tray_m": _grp_net("Cable Tray 300mm"),
            "lum_cnt": _grp_net("LED Luminaires (C1)"),
            "sw_drop_m": _grp_net("Lighting Switch Drops (C1)"),
            "sock_drop_m": _grp_net("Power Socket Drops (C2)"),
            "riser_m": _grp_net("Main Feeder Riser (F1)"),
            "c1_conduit_m": _grp_net("Lighting Circuit NDB-01/C1 - Conduit"),
            "c1_wire_m": _grp_net("Lighting Circuit NDB-01/C1 - Single-Core Wire"),
            "c1_cpc_m": _grp_net("Lighting Circuit NDB-01/C1 - CPC Earth"),
            "c2_conduit_m": _grp_net("Power Circuit NDB-01/C2 - Conduit"),
            "c2_wire_m": _grp_net("Power Circuit NDB-01/C2 - Single-Core Wire"),
            "e1_wire_m": _grp_net("Emergency Circuit EDB-01/E1 - Single-Core Wire"),
            "f1_cable_m": _grp_net("Main Feeder NDB-01/F1 - Multi-Core Cable"),
            "f1_cpc_m": _grp_net("Main Feeder NDB-01/F1 - CPC Earth"),
        }
        expecteds = {
            "tray_m": gt_tray_m,
            "lum_cnt": float(n_lum),
            "sw_drop_m": gt_sw_drop_m,
            "sock_drop_m": gt_sock_drop_m,
            "riser_m": gt_riser_m,
            "c1_conduit_m": exp_c1_conduit,
            "c1_wire_m": exp_c1_wire,
            "c1_cpc_m": exp_c1_cpc,
            "c2_conduit_m": exp_c2_conduit,
            "c2_wire_m": exp_c2_wire,
            "e1_wire_m": exp_e1_wire,
            "f1_cable_m": exp_f1_cable,
            "f1_cpc_m": exp_f1_cable,
        }
        max_abs_err = max(abs(actuals[k] - expecteds[k]) for k in expecteds)
        checks.append(
            CheckResult(
                case_id="E2.2_dxf_exact_lengths_counts_drops_risers_and_wire_math",
                suite="E2",
                seed=seed,
                passed=(max_abs_err <= 1e-3),
                expected=expecteds,
                actual=actuals,
                error_metric={"max_abs_err": round(max_abs_err, 5)},
            )
        )

        # Check E2.3: 6/6 PASS PDV + Estimated == 0
        pdv = res.audit_metadata.get("pre_delivery_validation") or {}
        prov = res.audit_metadata.get("quantity_provenance_summary") or {}
        checks.append(
            CheckResult(
                case_id="E2.3_dxf_pdv_6_of_6_pass_and_zero_estimated",
                suite="E2",
                seed=seed,
                passed=(
                    pdv.get("overall_status") == "PASS"
                    and pdv.get("passed_checks") == 6
                    and int((prov.get("Estimated") or {}).get("rows", -1)) == 0
                ),
                expected={"overall": "PASS", "passed": 6, "estimated_rows": 0},
                actual={
                    "overall": pdv.get("overall_status"),
                    "passed": pdv.get("passed_checks"),
                    "estimated_rows": (prov.get("Estimated") or {}).get("rows"),
                    "flags": [(f["code"], f["circuit_no"]) for f in (res.audit_metadata.get("electrical_qa_audit") or {}).get("flags", [])],
                },
            )
        )

        # Check E2.4: Multicore core_multiplier > 1 MUST be hard-blocked!
        bad_map = json.loads(json.dumps(mapping))
        bad_map["dispositions"]["E-FEED-MAIN"]["core_multiplier"] = 4
        blocked_code = ""
        try:
            validate_mapping_contract(d, bad_map, actual_source_paths=[plan_dxf], actual_ref_paths=[sec_dxf])
        except EITLGateError as exc:
            blocked_code = exc.code
        checks.append(
            CheckResult(
                case_id="E2.4_multicore_multiplier_hard_lock",
                suite="E2",
                seed=seed,
                passed=(blocked_code == "E_MULTICORE_MULTIPLIER_VIOLATION"),
                expected="E_MULTICORE_MULTIPLIER_VIOLATION",
                actual=blocked_code or "NOT_BLOCKED",
            )
        )

        # Check E2.5: Excel & HTML export with live wire expansion & SUMIFS formulas
        out_xlsx = td_path / "e2_boq.xlsx"
        out_html = td_path / "e2_report.html"
        render_single_sheet_qto_excel(res, out_xlsx)
        render_qto_html_report(res, out_html)
        wb = openpyxl.load_workbook(out_xlsx, data_only=False)
        formula_cells = 0
        wire_round_formulas = 0
        for sname in wb.sheetnames:
            ws = wb[sname]
            for row in ws.iter_rows(values_only=True):
                for val in row:
                    if isinstance(val, str) and val.startswith("="):
                        formula_cells += 1
                        if "ROUND((" in val:
                            wire_round_formulas += 1
        html_txt = out_html.read_text(encoding="utf-8")
        checks.append(
            CheckResult(
                case_id="E2.5_dxf_excel_live_formulas_and_html",
                suite="E2",
                seed=seed,
                passed=(formula_cells >= 20 and wire_round_formulas >= 3 and "NDB-01" in html_txt and "EDB-01" in html_txt),
                expected={"formula_cells_gte": 20, "wire_round_formulas_gte": 3, "html_has_panels": True},
                actual={"formula_cells": formula_cells, "wire_round_formulas": wire_round_formulas, "sheets": wb.sheetnames},
            )
        )

        metrics["gt"] = expecteds

    return checks, metrics


def run_suite_e3(seed: int) -> tuple[list[CheckResult], dict[str, Any]]:
    """E3: Adversarial Electrical Torture Cases & All 5 PR #6 Deferred Items."""
    rng = random.Random(seed + 2000)
    checks: list[CheckResult] = []
    metrics: dict[str, Any] = {"seed": seed}

    def _mk_box_item(h: str, cx: float, cy: float, sz: float = 2.6, layer: str = "STYLE_BLACK_LW0.20mm_SOLID") -> ExtractedGeomItem:
        s = sz * 0.5
        poly = Polygon([(cx - s, cy - s), (cx + s, cy - s), (cx + s, cy + s), (cx - s, cy + s), (cx - s, cy - s)])
        return ExtractedGeomItem(h, h, layer, "PDF_POLY", "closed_poly", poly, True, poly.length, poly.area)

    def _mk_line_item(h: str, p0: tuple[float, float], p1: tuple[float, float], layer: str = "STYLE_BLACK_LW0.20mm_SOLID") -> ExtractedGeomItem:
        ls = LineString([p0, p1])
        return ExtractedGeomItem(h, h, layer, "PDF_LINE", "curve_or_line", ls, False, ls.length, 0.0)

    def _a3_frame_item() -> ExtractedGeomItem:
        frm = Polygon([(0, 0), (420, 0), (420, 297), (0, 297), (0, 0)])
        return ExtractedGeomItem("FRM", "FRM", "STYLE_BLACK_LW0.20mm_SOLID", "PDF_POLY", "closed_poly", frm, True, frm.length, frm.area)

    # --- E3.1: Equidistant ambiguous circuit tag between two separate fixtures/wires ---
    sep = round(rng.uniform(4.8, 7.6), 2)
    y_mid = 120.0
    y_a, y_b = y_mid - 0.5 * sep, y_mid + 0.5 * sep
    items_eq = [
        _a3_frame_item(),
        _mk_box_item("F1", 80, y_a),
        _mk_box_item("F2", 115, y_a),
        _mk_line_item("W1", (81.3, y_a), (113.7, y_a)),
        _mk_box_item("F3", 80, y_b),
        _mk_box_item("F4", 115, y_b),
        _mk_line_item("W2", (81.3, y_b), (113.7, y_b)),
    ]
    texts_eq = [
        DecodedTextEntity("T0", "PDF_TEXT", "NDB-L1", 40, y_mid, 3.0, True, False, "pdf_utf8"),
        DecodedTextEntity("T1", "PDF_TEXT", "1R/NDB-L1", 97.5, y_mid, 2.5, True, False, "pdf_utf8"),
    ]
    disc_eq = analyze_flattened_electrical_pdf(items=items_eq, texts=texts_eq, unit_scale_to_m=0.1, force_active=True)
    eq_ambig = len(disc_eq.ambiguous_junctions) >= 1 or any(tc.is_ambiguous for tc in disc_eq.traced_circuits)
    checks.append(
        CheckResult(
            case_id="E3.1_equidistant_ambiguous_circuit_tag_quarantine",
            suite="E3",
            seed=seed,
            passed=eq_ambig,
            expected={"ambiguous_quarantined": True, "silently_bound_circuits": 0},
            actual={
                "ambiguous_junctions": len(disc_eq.ambiguous_junctions),
                "traced": [(tc.circuit_id, tc.raw_tag, tc.binding_status, tc.is_ambiguous, tc.drawn_length_m) for tc in disc_eq.traced_circuits],
            },
            notes="Tag equidistant between two parallel circuits silently binds to first subgraph without ambiguity flag.",
            bug_id="BUG-E10",
        )
    )

    # --- E3.2 & E3.3: Unscheduled circuit tag + Schedule circuit with 0 plan geometry (unmapped AND mapped empty layer) ---
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        p_dxf = td_path / "e3_zero_geom.dxf"
        doc = ezdxf.new("R2010")
        doc.header["$INSUNITS"] = 6
        msp = doc.modelspace()
        for ln in ("E-LTG-C1", "E-LTG-C2-EMPTY", "E-LTG-UNSCHED", "E-SCHED"):
            doc.layers.add(ln)
        c1_len = round(rng.uniform(8.0, 15.0), 2)
        msp.add_lwpolyline([(0, 0), (c1_len, 0)], dxfattribs={"layer": "E-LTG-C1"})
        msp.add_lwpolyline([(0, 4), (6.0, 4)], dxfattribs={"layer": "E-LTG-UNSCHED"})
        # E-LTG-C2-EMPTY has a stray block (0 line geometry!)
        b_pt = doc.blocks.new("STRAY_PT")
        b_pt.add_circle((0, 0), 0.1)
        msp.add_blockref("STRAY_PT", (3, 2), dxfattribs={"layer": "E-LTG-C2-EMPTY"})

        xs = [25.0, 32.0, 50.0, 66.0, 74.0]
        ys = [12.0, 10.0, 8.0, 6.0, 4.0]
        for x in xs:
            msp.add_line((x, ys[-1]), (x, ys[0]), dxfattribs={"layer": "E-SCHED"})
        for y in ys:
            msp.add_line((xs[0], y), (xs[-1], y), dxfattribs={"layer": "E-SCHED"})
        msp.add_text("DB SCHEDULE - NDB-01", dxfattribs={"layer": "E-SCHED", "height": 0.5, "insert": (25.5, 13.0)})
        rows_s = [
            ["Circuit", "Conductor Spec", "Description", "Points"],
            ["C1", "3x1C 2.5mm2 + 1x2.5mm2 E", "Normal Lighting", "2"],
            ["C2", "3x1C 2.5mm2 + 1x2.5mm2 E", "Normal Lighting", "2"],
            ["C3", "3x1C 2.5mm2 + 1x2.5mm2 E", "Normal Lighting", "2"],
        ]
        for ri, rvals in enumerate(rows_s):
            for ci, v in enumerate(rvals):
                msp.add_text(v, dxfattribs={"layer": "E-SCHED", "height": 0.35, "insert": (xs[ci] + 0.3, ys[ri] - 1.2)})
        doc.saveas(p_dxf)

        d_insp = create_adapter([p_dxf]).inspect().to_dict()
        sid = d_insp["intelligence"]["schedules"][0]["schedule_id"]
        disps = {ln["name"]: {"status": "EXCLUDED"} for ln in d_insp["layers_or_classes"]}
        disps["E-LTG-C1"] = {
            "status": "MAPPED", "measurement_mode": "electrical_circuit_wire", "discipline": "Electrical",
            "schedule_ref": sid, "panel_id": "NDB-01", "circuit_no": "C1", "conductor_basis": "single_core_wire", "core_count": 3,
        }
        disps["E-LTG-C2-EMPTY"] = {
            "status": "MAPPED", "measurement_mode": "electrical_circuit_wire", "discipline": "Electrical",
            "schedule_ref": sid, "panel_id": "NDB-01", "circuit_no": "C2", "conductor_basis": "single_core_wire", "core_count": 3,
        }
        disps["E-LTG-UNSCHED"] = {
            "status": "MAPPED", "measurement_mode": "raw_length", "discipline": "Electrical",
            "panel_id": "NDB-01", "circuit_no": "C99", "electrical_system": "Normal",
        }
        mp = {
            "inspection_id": d_insp["inspection_id"], "source_sha256": d_insp["source_sha256"],
            "approval": {"status": "APPROVED", "mode": "STRICT_EITL", "authorized_by": "QA", "confirmation_statement": "OK"},
            "unit_scale_to_m": 1.0, "mom_standard": "POMI", "dispositions": disps,
        }
        res_z = run_calculation([p_dxf], d_insp, mp)
        qa_flags = (res_z.audit_metadata.get("electrical_qa_audit") or {}).get("flags", [])
        prov_z = res_z.audit_metadata.get("quantity_provenance_summary") or {}
        has_unmatched_c99 = any(f["code"] == "UNMATCHED_PLAN_CIRCUIT" and f["circuit_no"] == "C99" for f in qa_flags)
        has_missing_c3 = any(f["code"] == "MISSING_PLAN_CIRCUIT" and f["circuit_no"] == "C3" for f in qa_flags)
        c3_unres_grp = next((g for g in res_z.groups if g.quantity_provenance == "Unresolved" and "C3" in g.title), None)
        has_missing_c2 = any(f["code"] == "MISSING_PLAN_CIRCUIT" and f["circuit_no"] == "C2" for f in qa_flags)

        checks.append(
            CheckResult(
                case_id="E3.2_unscheduled_plan_tag_and_0geom_unmapped_circuit_unresolved",
                suite="E3",
                seed=seed,
                passed=(
                    has_unmatched_c99
                    and has_missing_c3
                    and c3_unres_grp is not None
                    and abs(c3_unres_grp.net_total) <= 1e-9
                    and int((prov_z.get("Estimated") or {}).get("rows", -1)) == 0
                ),
                expected={"unmatched_C99": True, "missing_C3_unresolved_0qty": True, "estimated_rows": 0},
                actual={
                    "unmatched_C99": has_unmatched_c99,
                    "missing_C3": has_missing_c3,
                    "c3_net_qty": c3_unres_grp.net_total if c3_unres_grp else None,
                    "estimated_rows": (prov_z.get("Estimated") or {}).get("rows"),
                },
            )
        )
        checks.append(
            CheckResult(
                case_id="E3.3_mapped_zero_line_geometry_circuit_check3",
                suite="E3",
                seed=seed,
                passed=has_missing_c2,
                expected={"missing_C2_flagged": True},
                actual={"missing_C2_flagged": has_missing_c2, "flags": [(f["code"], f["circuit_no"]) for f in qa_flags]},
                notes="Mapped electrical_circuit_wire layer with 0 line entities silently passes Check #3 and emits 0 rows.",
                bug_id="BUG-E13",
            )
        )

    # --- E3.4: Compound luminaire notation (2x18W, 3x14W LED, 4x18W vs true compound counts) ---
    n_a, n_b = rng.randint(4, 12), rng.randint(3, 9)
    true_compound_expr = f"{n_a} x 1 x 40 + {n_b} x 1 x 25"
    true_compound_res = parse_compound_luminaire_count(true_compound_expr)
    dim_reject_res = parse_compound_luminaire_count("600x600x40W LED Panel")
    lamp_spec_cases = {
        "2x18W": parse_compound_luminaire_count("Corridor Lighting 2x18W LED"),
        "3x14W LED": parse_compound_luminaire_count("Office Lighting 3x14W LED"),
        "4x18W": parse_compound_luminaire_count("Recessed Luminaire 4x18W"),
        "8 Nos. 2x18W LED": parse_compound_luminaire_count("8 Nos. 2x18W LED"),
    }
    checks.append(
        CheckResult(
            case_id="E3.4a_true_compound_and_physical_dimension_rejection",
            suite="E3",
            seed=seed,
            passed=(true_compound_res == n_a + n_b and dim_reject_res is None),
            expected={"compound_sum": n_a + n_b, "600x600x40W": None},
            actual={"compound_sum": true_compound_res, "600x600x40W": dim_reject_res},
        )
    )
    checks.append(
        CheckResult(
            case_id="E3.4b_lamp_rating_notation_2x18W_3x14W_4x18W_false_point_count",
            suite="E3",
            seed=seed,
            passed=(
                lamp_spec_cases["2x18W"] is None
                and lamp_spec_cases["3x14W LED"] is None
                and lamp_spec_cases["4x18W"] is None
                and lamp_spec_cases["8 Nos. 2x18W LED"] == 8
            ),
            expected={"2x18W": None, "3x14W LED": None, "4x18W": None, "8 Nos. 2x18W LED": 8},
            actual=lamp_spec_cases,
            notes="2-factor regex misparses luminaire lamp-wattage specs (2x18W/3x14W/4x18W) as fixture counts.",
            bug_id="BUG-E07",
        )
    )

    # --- E3.5: Self-contained emergency fixtures vs Central Battery (CBS) emergency circuits ---
    cls_sc = classify_electrical_system(
        panel_id="NDB-01",
        circuit_no="C1",
        description="Self-contained 3hr battery emergency exit luminaire",
    )
    cls_cbs_on_norm = classify_electrical_system(
        panel_id="NDB-01",
        circuit_no="C2",
        description="Central battery emergency luminaire",
    )
    cls_cbs_on_cbs = classify_electrical_system(
        panel_id="CBS-01",
        circuit_no="C1",
        description="Central battery emergency luminaire",
    )
    checks.append(
        CheckResult(
            case_id="E3.5_self_contained_vs_central_battery_classification",
            suite="E3",
            seed=seed,
            passed=(
                cls_sc["system"] == "Normal"
                and cls_sc["source"] == "SELF_CONTAINED_ON_NORMAL"
                and cls_cbs_on_norm["system"] == "Uncategorized"
                and cls_cbs_on_norm["source"] == "CONFLICT"
                and cls_cbs_on_cbs["system"] == "CBS"
            ),
            expected={"sc_on_norm": "Normal/SELF_CONTAINED_ON_NORMAL", "cbs_on_norm": "Uncategorized/CONFLICT", "cbs_on_cbs": "CBS"},
            actual={"sc_on_norm": cls_sc, "cbs_on_norm": cls_cbs_on_norm, "cbs_on_cbs": cls_cbs_on_cbs},
        )
    )

    # --- E3.6: Bare '+ E' conductor spec & 'EM-DB' panel ID regex ---
    r_mc_e = parse_conductor_spec("3C x 2.5mm2 + E")
    r_sc_e = parse_conductor_spec("3x1C 2.5mm2 + E")
    checks.append(
        CheckResult(
            case_id="E3.6a_conductor_spec_bare_plus_E",
            suite="E3",
            seed=seed,
            passed=(r_mc_e["cpc_core_count"] == 1 and r_sc_e["parse_status"] == "PARSED" and r_sc_e["cpc_core_count"] == 1),
            expected={"3C_plus_E_cpc_cores": 1, "3x1C_plus_E_status": "PARSED", "3x1C_plus_E_cpc_cores": 1},
            actual={
                "3C_plus_E_status": r_mc_e["parse_status"],
                "3C_plus_E_cpc_cores": r_mc_e["cpc_core_count"],
                "3x1C_plus_E_status": r_sc_e["parse_status"],
                "3x1C_plus_E_cpc_cores": r_sc_e["cpc_core_count"],
            },
            notes="Bare '+ E' silently drops earth on multicore cables and falsely quarantines single-core wires.",
            bug_id="BUG-E06",
        )
    )
    emdb_panel_re = bool(PANEL_ID_RE.search("TPN SCHEDULE - EM-DB"))
    emdb_callout = DB_PANEL_CALLOUT_RE.findall("EM-DB")
    emdb_tag = parse_circuit_tag_text(f"{rng.randint(1, 9)}R/EM-DB")
    emdb_emerg_re = bool(_EMERGENCY_DB_RE.search("EM-DB"))
    checks.append(
        CheckResult(
            case_id="E3.6b_hyphenated_EM_DB_panel_recognition",
            suite="E3",
            seed=seed,
            passed=(emdb_panel_re and bool(emdb_callout) and emdb_tag[2] and emdb_emerg_re),
            expected={"PANEL_ID_RE": True, "DB_PANEL_CALLOUT_RE": ["EM-DB"], "explicit_tag": True, "_EMERGENCY_DB_RE": True},
            actual={"PANEL_ID_RE": emdb_panel_re, "DB_PANEL_CALLOUT_RE": emdb_callout, "tag_result": emdb_tag, "_EMERGENCY_DB_RE": emdb_emerg_re},
            notes="Hyphenated 'EM-DB' rejected by all 4 electrical panel/tag regexes.",
            bug_id="BUG-E08",
        )
    )

    # --- E3.7 (PR #6 Deferred Item #1): Emergency dashed short tag in multi-DB zones ---
    zones_m = [
        DBZoneProposal("ZONE_1", "DB-L1 / EDB-L1", "DB-L1", "EDB-L1", "", 4, (60.0, 100.0), (20, 60, 100, 140)),
        DBZoneProposal("ZONE_2", "DB-L2 / EDB-L2", "DB-L2", "EDB-L2", "", 4, (260.0, 100.0), (220, 60, 300, 140)),
    ]
    seeds_m = [
        (60.0, 100.0, "DB-L1", "Normal"),
        (65.0, 105.0, "EDB-L1", "Emergency"),
        (260.0, 100.0, "DB-L2", "Normal"),
        (265.0, 105.0, "EDB-L2", "Emergency"),
    ]
    pt_z1 = (round(rng.uniform(45.0, 85.0), 2), round(rng.uniform(80.0, 120.0), 2))
    res_dashed_conf = resolve_short_tag_zone_binding(
        pt_z1, "DASHED", zones_m, seeds_m, [], confirmed_zone_bindings={"ZONE_1": "DB-L1", "ZONE_2": "DB-L2"}
    )
    res_mixed_auto = resolve_short_tag_zone_binding(
        pt_z1, "MIXED", zones_m, seeds_m, [], confirmed_zone_bindings={"AUTO_CONFIRM_PROPOSED": "1"}
    )
    checks.append(
        CheckResult(
            case_id="E3.7_pr6_item1_emergency_dashed_short_tag_multi_db_zone",
            suite="E3",
            seed=seed,
            passed=(res_dashed_conf[0] == "EDB-L1" and res_mixed_auto[0] == "EDB-L1"),
            expected={"dashed_confirmed_db": "EDB-L1", "mixed_bridged_stub_db": "EDB-L1"},
            actual={"dashed_confirmed": res_dashed_conf, "mixed_bridged_stub": res_mixed_auto},
            notes="confirmed_zone_bindings hijacks DASHED short tag to Normal DB; MIXED bridged stub routes to Normal DB.",
            bug_id="BUG-E01",
        )
    )

    # --- E3.8 (PR #6 Deferred Item #2): SINGLE_DB_INFERRED false trigger with 2 DBs in schedule & 1 readable DB text ---
    div_line = LineString([(210.0, 20.0), (210.0, 260.0)])
    x_wing2 = round(rng.uniform(250.0, 320.0), 2)
    items_sdi = [
        _a3_frame_item(),
        ExtractedGeomItem("DIV", "DIV", "STYLE_BLACK_LW0.60mm_SOLID", "PDF_LINE", "curve_or_line", div_line, False, div_line.length, 0.0),
        _mk_box_item("FA", 70.0, 140.0),
        _mk_box_item("FB", 110.0, 140.0),
        _mk_line_item("WA", (71.3, 140.0), (108.7, 140.0)),
        _mk_box_item("FC", x_wing2, 140.0),
        _mk_box_item("FD", x_wing2 + 35.0, 140.0),
        _mk_line_item("WB", (x_wing2 + 1.3, 140.0), (x_wing2 + 33.7, 140.0)),
    ]
    # Only DB-L1 is readable text (DB-L2 is outlined/missing on plan), while BOTH DB-L1 and DB-L2 exist in DB schedule!
    texts_sdi = [
        DecodedTextEntity("T_DB1", "PDF_TEXT", "DB-L1", 50.0, 170.0, 3.5, True, False, "pdf_utf8"),
        DecodedTextEntity("T_C1", "PDF_TEXT", "1R", 90.0, 136.5, 2.5, True, False, "pdf_utf8"),
        DecodedTextEntity("T_C2", "PDF_TEXT", "2Y", x_wing2 + 17.5, 136.5, 2.5, True, False, "pdf_utf8"),
    ]
    two_db_scheds = [
        {"schedule_type": "ELECTRICAL_DB", "title": "DB-L1", "electrical_circuits": [{"panel_id": "DB-L1", "circuit_no": "1 R"}]},
        {"schedule_type": "ELECTRICAL_DB", "title": "DB-L2", "electrical_circuits": [{"panel_id": "DB-L2", "circuit_no": "2 Y"}]},
    ]
    disc_sdi = analyze_flattened_electrical_pdf(
        items=items_sdi, texts=texts_sdi, schedules=two_db_scheds, unit_scale_to_m=0.1, force_active=True
    )
    wing2_tc = next((tc for tc in disc_sdi.traced_circuits if tc.circuit_no == "2 Y"), None)
    false_single_db = wing2_tc is not None and wing2_tc.binding_status == "SINGLE_DB_INFERRED" and wing2_tc.panel_id == "DB-L1"
    checks.append(
        CheckResult(
            case_id="E3.8_pr6_item2_single_db_inferred_multi_db_schedule_across_divider",
            suite="E3",
            seed=seed,
            passed=(not false_single_db),
            expected={"wing2_binding_not_single_db_inferred_to_DB_L1": True},
            actual={
                "wing2_panel": wing2_tc.panel_id if wing2_tc else None,
                "wing2_binding_status": wing2_tc.binding_status if wing2_tc else None,
                "zones_proposed": [z.to_dict() for z in disc_sdi.proposed_db_zones],
            },
            notes="2-DB schedule + thick zone divider + 1 readable DB text triggers SINGLE_DB_INFERRED across divider.",
            bug_id="BUG-E02",
        )
    )

    # --- E3.9 (PR #6 Deferred Item #3): (Qty) literal Q breaking q/Q balance in _extract_compact_text_stream_bytes ---
    with tempfile.TemporaryDirectory() as td:
        p_qty = Path(td) / "e3_qty_ctm.pdf"
        sc_f = round(rng.uniform(2.0, 3.5), 2)
        tx_shift = round(rng.uniform(80.0, 150.0), 1)
        w_q = PdfWriter()
        pg_q = w_q.add_blank_page(width=595, height=842)
        fdict = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
        pg_q[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): w_q._add_object(fdict)})
        })
        c1 = DecodedStreamObject()
        c1.set_data(b"q\nBT /F1 10 Tf 1 0 0 1 20 700 Tm (Qty) Tj ET\n")
        c2 = DecodedStreamObject()
        c2.set_data(f"{sc_f} 0 0 {sc_f} {tx_shift} {tx_shift} cm\nBT /F1 10 Tf 1 0 0 1 20 50 Tm (SCALED) Tj ET\nQ\n".encode("ascii"))
        c3 = DecodedStreamObject()
        c3.set_data(b"BT /F1 10 Tf 1 0 0 1 20 20 Tm (AFTER_POP) Tj ET\n")
        pg_q[NameObject("/Contents")] = ArrayObject([w_q._add_object(c1), w_q._add_object(c2), w_q._add_object(c3)])
        with open(p_qty, "wb") as fq:
            w_q.write(fq)
        rq = PdfReader(str(p_qty))
        compact_b = _extract_compact_text_stream_bytes(rq.pages[0])
        sp_gt = _extract_spans_pypdfium2(p_qty, 1, (0, 0, 595, 842), 1.0, 0)
        sp_cp = _extract_spans_pypdf_fallback(rq, 1, (0, 0, 595, 842), 1.0, 0, compact_stream_bytes=compact_b)
        gt_after = next((s for s in sp_gt if s.text == "AFTER_POP"), None)
        cp_after = next((s for s in sp_cp if s.text == "AFTER_POP"), None)
        ctm_err_mm = (
            round(math.hypot(cp_after.x0_mm - gt_after.x0_mm, cp_after.y0_mm - gt_after.y0_mm), 3)
            if (gt_after and cp_after)
            else 999.0
        )
        checks.append(
            CheckResult(
                case_id="E3.9_pr6_item3_qty_q_Q_counter_balance_ctm_corruption",
                suite="E3",
                seed=seed,
                passed=(ctm_err_mm <= 2.0),
                expected={"after_pop_xy_mm": [gt_after.x0_mm, gt_after.y0_mm] if gt_after else None, "max_err_mm": 2.0},
                actual={"after_pop_xy_mm": [cp_after.x0_mm, cp_after.y0_mm] if cp_after else None, "err_mm": ctm_err_mm},
                error_metric={"ctm_err_mm": ctm_err_mm, "scale_factor": sc_f, "tx_shift_pt": tx_shift},
                notes="Literal '(Qty)' fools chunk.count(b'q') == chunk.count(b'Q'), dropping q push and leaking CTM.",
                bug_id="BUG-E03",
            )
        )

    # --- E3.10 (PR #6 Deferred Item #4): Legend cross-reference inside Section --ref file ---
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        plan_p = td_path / "e3_plan.pdf"
        sec_p = td_path / "e3_sec_with_ref.pdf"
        _build_e1_flattened_plan_pdf(plan_p, random.Random(seed))
        _build_section_pdf(sec_p, [0.0, 3.6], include_legend_cross_ref=True)

        insp_s = create_adapter([plan_p]).inspect()
        attach_reference_inspections(insp_s, [sec_p])
        epd_s = insp_s.to_dict()["intelligence"]["electrical_pdf_discovery"]
        poisoned_l01 = next((cl for cl in (epd_s.get("symbol_clusters") or []) if cl.get("type_code") == "L01"), None)
        bogus_tpls = extract_legend_symbol_templates(
            legend_schedules=[],
            legend_texts=[
                DecodedTextEntity("T1", "PDF_TEXT", "BUILDING SECTION A-A", 50, 260, 4, True, False, "pdf_utf8"),
                DecodedTextEntity("T2", "PDF_TEXT", "SEE ELECTRICAL LEGEND ON SHEET E-001", 50, 40, 3, True, False, "pdf_utf8"),
                DecodedTextEntity("T3", "PDF_TEXT", "L01 - CONCRETE STRIP FOOTING 600x300", 50, 30, 3, True, False, "pdf_utf8"),
            ],
            ref_view_titles=["BUILDING SECTION A-A"],
        )
        checks.append(
            CheckResult(
                case_id="E3.10_pr6_item4_legend_crossref_inside_section_ref",
                suite="E3",
                seed=seed,
                passed=(epd_s.get("discovery_mode") == "VISUAL_GALLERY" and not bogus_tpls),
                expected={"discovery_mode": "VISUAL_GALLERY", "bogus_templates": {}},
                actual={
                    "discovery_mode": epd_s.get("discovery_mode"),
                    "L01_label": poisoned_l01.get("label") if poisoned_l01 else None,
                    "bogus_templates": list(bogus_tpls.keys()),
                },
                notes="Legend cross-ref note inside SECTION A-A harvests structural callouts and flips discovery_mode to LEGEND_ANCHORED.",
                bug_id="BUG-E04",
            )
        )

    # --- E3.11 (PR #6 Deferred Item #5): entity_count + symbol_cluster_id gate alignment ---
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        plan_p = td_path / "e3_gate_plan.pdf"
        _build_e1_flattened_plan_pdf(plan_p, random.Random(seed))
        insp_g = create_adapter([plan_p]).inspect().to_dict()
        epd_g = insp_g["intelligence"]["electrical_pdf_discovery"]
        cid = epd_g["symbol_clusters"][0]["cluster_id"]
        target_lyr = insp_g["layers_or_classes"][0]["name"]
        base_disps = {ln["name"]: {"status": "EXCLUDED"} for ln in insp_g["layers_or_classes"]}

        def _try_validate(mode_name: str, extra: dict[str, Any]) -> str:
            m = {
                "inspection_id": insp_g["inspection_id"],
                "source_sha256": insp_g["source_sha256"],
                "approval": {"status": "APPROVED", "mode": "DELEGATED_BEST_PRACTICES", "authorized_by": "Eng", "confirmation_statement": "OK"},
                "unit_scale_to_m": 0.1,
                "mom_standard": "POMI",
                "dispositions": {
                    **base_disps,
                    target_lyr: {"status": "MAPPED", "measurement_mode": mode_name, "symbol_cluster_id": cid, "pdf_symbol_count_confirmed": False, **extra},
                },
            }
            try:
                validate_mapping_contract(insp_g, m)
                return "PASSED_UNBLOCKED"
            except EITLGateError as exc:
                return exc.code

        drop_gate = _try_validate(
            "electrical_device_drop",
            {"routing_elevation_m": 3.0, "mounting_elevation_m": 1.2, "dimension_evidence_ref": "USER_EXPLICIT_PROMPT"},
        )
        cnt_gate = _try_validate("entity_count", {"confirmed_symbol_count": True})
        checks.append(
            CheckResult(
                case_id="E3.11_pr6_item5_entity_count_symbol_cluster_id_gate_alignment",
                suite="E3",
                seed=seed,
                passed=(drop_gate == "E_PDF_SHATTERED_SYMBOL_BLOCKED" and cnt_gate == "E_PDF_SHATTERED_SYMBOL_BLOCKED"),
                expected={"drop_gate": "E_PDF_SHATTERED_SYMBOL_BLOCKED", "entity_count_gate": "E_PDF_SHATTERED_SYMBOL_BLOCKED"},
                actual={"drop_gate": drop_gate, "entity_count_gate": cnt_gate},
                notes="entity_count + symbol_cluster_id bypasses STRICT_EITL gallery gate and bool confirmed_symbol_count check.",
                bug_id="BUG-E05",
            )
        )

    # --- E3.12: Split-span above-table schedule title dropping panel ID ---
    with tempfile.TemporaryDirectory() as td:
        p_split = Path(td) / "e3_split_title.pdf"
        c = canvas.Canvas(str(p_split), pagesize=(297 * MM_TO_PT, 210 * MM_TO_PT))
        # Two spans on SAME title line with slightly different font sizes (regular label + bold panel ID)
        c.setFont("Helvetica", 9.0)
        c.drawString(20 * MM_TO_PT, 188 * MM_TO_PT, "TPN LOAD SCHEDULE")
        c.setFont("Helvetica-Bold", 11.5)
        c.drawString(95 * MM_TO_PT, 188 * MM_TO_PT, "NDB-GF-01")
        xs_mm = [20.0, 40.0, 58.0, 125.0, 195.0, 220.0]
        rows_sp = [
            ["CIR.", "PHASE", "CONDUCTOR SPEC", "DESCRIPTION", "POINTS"],
            ["1", "R", "3x1C 2.5mm2 + 1x2.5mm2 E", "Normal Lighting", "5"],
            ["1", "Y", "3x1C 2.5mm2 + 1x2.5mm2 E", "Normal Lighting", "4"],
        ]
        ys_mm = [180.0 - i * 8.5 for i in range(len(rows_sp) + 1)]
        c.setLineWidth(0.5)
        for x in xs_mm:
            c.line(x * MM_TO_PT, ys_mm[-1] * MM_TO_PT, x * MM_TO_PT, ys_mm[0] * MM_TO_PT)
        for y in ys_mm:
            c.line(xs_mm[0] * MM_TO_PT, y * MM_TO_PT, xs_mm[-1] * MM_TO_PT, y * MM_TO_PT)
        c.setFont("Helvetica", 7.5)
        for ri, rv in enumerate(rows_sp):
            for ci, val in enumerate(rv):
                c.drawString((xs_mm[ci] + 1.5) * MM_TO_PT, (ys_mm[ri] - 5.5) * MM_TO_PT, val)
        c.save()
        insp_sp = create_adapter([p_split]).inspect()
        sc_sp = insp_sp.intelligence.schedules[0] if insp_sp.intelligence.schedules else None
        pid_sp = sc_sp.electrical_circuits[0]["panel_id"] if (sc_sp and sc_sp.electrical_circuits) else ""
        checks.append(
            CheckResult(
                case_id="E3.12_split_span_above_table_title_panel_id",
                suite="E3",
                seed=seed,
                passed=(pid_sp == "NDB-GF-01"),
                expected={"panel_id": "NDB-GF-01"},
                actual={"title": sc_sp.title if sc_sp else "", "panel_id": pid_sp},
                notes="reconstruct_pdf_schedules keeps only titles_above_sorted[0], dropping co-linear panel ID span.",
                bug_id="BUG-E12",
            )
        )

    # --- E3.13: Legend substring 'switch' misclassifies '13A Switched Socket Outlet' as is_switch=True ---
    sw_sock_tpls = extract_legend_symbol_templates(
        legend_schedules=[
            {
                "schedule_type": "LEGEND",
                "title": "ELECTRICAL SYMBOL LEGEND",
                "headers": ["CODE", "DESCRIPTION"],
                "rows": [
                    {"CODE": "P01", "DESCRIPTION": "13A Switched Socket Outlet (Twin)"},
                    {"CODE": "P02", "DESCRIPTION": "20A Double Pole Switched Fused Spur"},
                    {"CODE": "S1", "DESCRIPTION": "1-Gang 1-Way Lighting Switch"},
                ],
            }
        ]
    )
    checks.append(
        CheckResult(
            case_id="E3.13_legend_switched_socket_false_switch_classification",
            suite="E3",
            seed=seed,
            passed=(
                not sw_sock_tpls.get("P01", {}).get("is_switch", True)
                and not sw_sock_tpls.get("P02", {}).get("is_switch", True)
                and sw_sock_tpls.get("S1", {}).get("is_switch", False)
            ),
            expected={"P01_is_switch": False, "P02_is_switch": False, "S1_is_switch": True},
            actual={k: v.get("is_switch") for k, v in sw_sock_tpls.items()},
            notes="Substring 'switch' in 'switched socket' sets is_switch=True, dropping power sockets from fixture_count and breaking Check #5.",
            bug_id="BUG-E16",
        )
    )

    # --- E3.14: Phase 2B auto-emitted untagged symbol cluster silently defaults electrical_system to 'Normal' ---
    with tempfile.TemporaryDirectory() as td:
        p_sd = Path(td) / "e3_silent_normal.pdf"
        _build_e1_flattened_plan_pdf(p_sd, random.Random(seed))
        insp_sd = create_adapter([p_sd]).inspect().to_dict()
        # No Legend attached -> electrical_system_hint is '' (Uncategorized), yet Phase 2B auto-emit silently tags Normal!
        disps_sd = {ln["name"]: {"status": "EXCLUDED"} for ln in insp_sd["layers_or_classes"]}
        map_sd = {
            "inspection_id": insp_sd["inspection_id"],
            "source_sha256": insp_sd["source_sha256"],
            "approval": {
                "status": "APPROVED",
                "mode": "STRICT_EITL",
                "authorized_by": "QA",
                "confirmation_statement": "Gallery confirmed",
            },
            "unit_scale_to_m": 0.1,
            "mom_standard": "POMI",
            "dispositions": disps_sd,
            "flattened_pdf_electrical": {
                "enabled": True,
                "gallery_confirmed": True,
                "auto_emit_symbol_counts": True,
                "auto_emit_traced_circuits": False,
            },
        }
        res_sd = run_calculation([p_sd], insp_sd, map_sd)
        p2b_sym_sys = {
            g.metadata.get("phase2b_cluster_id"): g.metadata.get("electrical_system")
            for g in res_sd.groups
            if g.metadata.get("phase2b_kind") == "symbol_cluster"
        }
        # E01 has no Legend hint ('') on this Legend-less run, yet calculator.py:3897 defaults it to 'Normal'!
        e01_sys = p2b_sym_sys.get("SYM_E01")
        checks.append(
            CheckResult(
                case_id="E3.14_phase2b_zero_silent_default_to_normal",
                suite="E3",
                seed=seed,
                passed=(e01_sys in ("Emergency", "Uncategorized")),
                expected={"SYM_E01_system_not_silently_normal": ["Emergency", "Uncategorized"]},
                actual={"p2b_symbol_cluster_systems": p2b_sym_sys},
                notes="Phase 2B auto_emit_symbol_counts silently defaults empty electrical_system_hint (including SYM_E01) to 'Normal'.",
                bug_id="BUG-E14",
            )
        )

    return checks, metrics


def run_suite_e4(samples_dir: Path | None) -> tuple[list[CheckResult], dict[str, Any]]:
    """E4: Optional Real-World Electrical PDF Holdout (EL-9100.pdf + --ref DB.pdf)."""
    checks: list[CheckResult] = []
    if samples_dir is None:
        return checks, {
            "available": False,
            "skipped": True,
            "reason": "OPENQTO_HOLDOUT_ELEC_DIR not set; skipping private real-world holdout E4.",
        }
    el_pdf = samples_dir / "EL-9100.pdf"
    db_pdf = samples_dir / "DB.pdf"
    if not el_pdf.is_file() or not db_pdf.is_file():
        return checks, {
            "available": False,
            "skipped": True,
            "reason": "Holdout PDFs (EL-9100.pdf and DB.pdf) absent in configured directory; skipping E4.",
        }

    proc = psutil.Process(os.getpid())
    rss_before_mb = proc.memory_info().rss / (1024.0 * 1024.0)

    with tempfile.TemporaryDirectory() as td:
        cache_dir = Path(td) / "cache"
        t0 = time.perf_counter()
        adapter = create_adapter([el_pdf], cache_dir=cache_dir)
        insp = adapter.inspect()
        t1 = time.perf_counter()
        rss_after_plan_mb = proc.memory_info().rss / (1024.0 * 1024.0)

        attach_reference_inspections(insp, [db_pdf], cache_dir=cache_dir)
        t2 = time.perf_counter()
        rss_after_ref_mb = proc.memory_info().rss / (1024.0 * 1024.0)

        d = insp.to_dict()
        epd = d["intelligence"]["electrical_pdf_discovery"]
        elec_scheds = [s for s in d["intelligence"]["schedules"] if s.get("schedule_type") == "ELECTRICAL_DB"]
        total_db_ckts = sum(len(s.get("electrical_circuits") or []) for s in elec_scheds)
        active_db_ckts = sum(
            1
            for s in elec_scheds
            for ck in (s.get("electrical_circuits") or [])
            if ck.get("parse_status") == "PARSED"
        )
        spare_db_ckts = sum(
            1
            for s in elec_scheds
            for ck in (s.get("electrical_circuits") or [])
            if ck.get("parse_status") == "SPARE"
        )
        unparsed_db_ckts = sum(len(s.get("unparsed_rows") or []) for s in elec_scheds)

        zone_db_bindings = {
            str(z["zone_id"]): str(z["proposed_normal_db"])
            for z in (epd.get("proposed_db_zones") or [])
            if z.get("zone_id") and z.get("proposed_normal_db")
        }
        disps = {ln["name"]: {"status": "EXCLUDED"} for ln in d["layers_or_classes"]}
        mapping = {
            "inspection_id": d["inspection_id"],
            "source_sha256": d["source_sha256"],
            "reference_sha256s": [rf["sha256"] for rf in d["reference_files"]],
            "approval": {
                "status": "APPROVED",
                "mode": "STRICT_EITL",
                "authorized_by": "QA Engineer",
                "confirmation_statement": "Confirmed visual gallery and 1:200 scale",
            },
            "unit_scale_to_m": 0.2,
            "mom_standard": "POMI",
            "dispositions": disps,
            "flattened_pdf_electrical": {
                "enabled": True,
                "gallery_confirmed": True,
                "auto_emit_symbol_counts": True,
                "auto_emit_traced_circuits": True,
                "zone_db_bindings": zone_db_bindings,
            },
        }
        t3 = time.perf_counter()
        res = run_calculation([el_pdf], d, mapping, proofs_dir=None, cache_dir=cache_dir, ref_paths=[db_pdf])
        t4 = time.perf_counter()
        rss_after_calc_mb = proc.memory_info().rss / (1024.0 * 1024.0)
        peak_rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0

        pdv = res.audit_metadata.get("pre_delivery_validation") or {}
        prov = res.audit_metadata.get("quantity_provenance_summary") or {}
        qa = res.audit_metadata.get("electrical_qa_audit") or {}

        est_rows = int((prov.get("Estimated") or {}).get("rows", -1))
        unres_qtys = list((prov.get("Unresolved") or {}).get("net_qty_by_unit", {}).values())

        checks.append(
            CheckResult(
                case_id="E4.1_holdout_inspect_and_tpn_db_parsing",
                suite="E4",
                seed=0,
                passed=(
                    bool(epd.get("active"))
                    and len(elec_scheds) == 3
                    and total_db_ckts == 84
                    and unparsed_db_ckts == 0
                    and (d["views"][0].get("verified_scale_to_m") == 0.2)
                ),
                expected={"epd_active": True, "tpn_schedules": 3, "total_circuits": 84, "unparsed": 0, "scale": 0.2},
                actual={
                    "epd_active": epd.get("active"),
                    "tpn_schedules": len(elec_scheds),
                    "total_circuits": total_db_ckts,
                    "active_circuits": active_db_ckts,
                    "spare_circuits": spare_db_ckts,
                    "unparsed": unparsed_db_ckts,
                    "scale": d["views"][0].get("verified_scale_to_m"),
                },
            )
        )
        checks.append(
            CheckResult(
                case_id="E4.2_holdout_phase2b_calculate_pdv_and_zero_estimated",
                suite="E4",
                seed=0,
                passed=(
                    bool(pdv.get("active"))
                    and pdv.get("total_checks") == 6
                    and est_rows == 0
                    and all(abs(float(v)) <= 1e-9 for v in unres_qtys)
                    and len(res.groups) > 0
                ),
                expected={"pdv_active": True, "total_checks": 6, "estimated_rows": 0, "unresolved_qty": 0.0},
                actual={
                    "pdv_overall": pdv.get("overall_status"),
                    "pdv_passed_checks": pdv.get("passed_checks"),
                    "pdv_failed_checks": pdv.get("failed_checks"),
                    "estimated_rows": est_rows,
                    "unresolved_qty_by_unit": (prov.get("Unresolved") or {}).get("net_qty_by_unit"),
                    "matched_circuits": (qa.get("summary") or {}).get("matched_circuits"),
                },
            )
        )

        metrics: dict[str, Any] = {
            "available": True,
            "files": ["EL-9100.pdf", "DB.pdf"],
            "timing_sec": {
                "plan_inspect": round(t1 - t0, 3),
                "ref_inspect": round(t2 - t1, 3),
                "total_inspect": round(t2 - t0, 3),
                "calculate": round(t4 - t3, 3),
            },
            "memory_mb": {
                "rss_before": round(rss_before_mb, 2),
                "rss_after_plan": round(rss_after_plan_mb, 2),
                "rss_after_ref": round(rss_after_ref_mb, 2),
                "rss_after_calc": round(rss_after_calc_mb, 2),
                "peak_ru_maxrss": round(peak_rss_mb, 2),
            },
            "discovery_stats": epd.get("stats") or {},
            "proposed_db_zones": [z.get("label") for z in (epd.get("proposed_db_zones") or [])],
            "tpn_schedules": [
                {
                    "schedule_id": s.get("schedule_id"),
                    "title": s.get("title"),
                    "circuits": len(s.get("electrical_circuits") or []),
                    "unparsed": len(s.get("unparsed_rows") or []),
                }
                for s in elec_scheds
            ],
            "pdv": {
                "overall_status": pdv.get("overall_status"),
                "passed_checks": pdv.get("passed_checks"),
                "failed_checks": pdv.get("failed_checks"),
                "checks": [
                    {"check_no": c["check_no"], "status": c["status"], "defect_count": c["defect_count"]}
                    for c in (pdv.get("checks") or [])
                ],
            },
            "qa_summary": qa.get("summary") or {},
            "provenance_summary": prov,
        }
    return checks, metrics


def main() -> int:
    parser = argparse.ArgumentParser(description="Discipline 4 (Electrical) randomized eval & adversarial audit.")
    parser.add_argument("--seeds", type=int, default=3, help="Number of randomized seeds for E1/E2/E3 (default: 3).")
    parser.add_argument("--base-seed", type=int, default=101, help="Base seed offset (default: 101).")
    parser.add_argument("--out", type=str, default="", help="Optional path to write structured JSON results.")
    parser.add_argument(
        "--samples-dir",
        type=str,
        default="",
        help="Optional directory containing EL-9100.pdf and DB.pdf (defaults to OPENQTO_HOLDOUT_ELEC_DIR env var).",
    )
    parser.add_argument("--skip-holdout", action="store_true", help="Skip E4 real-world holdout evaluation.")
    args = parser.parse_args()

    holdout_raw = args.samples_dir.strip() or os.environ.get("OPENQTO_HOLDOUT_ELEC_DIR", "").strip()
    samples_dir = Path(holdout_raw).resolve() if holdout_raw else None

    t_start = time.perf_counter()
    seed_list = [args.base_seed + i * 101 for i in range(max(1, args.seeds))]

    all_checks: list[CheckResult] = []
    suite_metrics: dict[str, Any] = {"E1": [], "E2": [], "E3": [], "E4": {}}

    for s in seed_list:
        c1, m1 = run_suite_e1(s)
        all_checks.extend(c1)
        suite_metrics["E1"].append(m1)

        c2, m2 = run_suite_e2(s)
        all_checks.extend(c2)
        suite_metrics["E2"].append(m2)

        c3, m3 = run_suite_e3(s)
        all_checks.extend(c3)
        suite_metrics["E3"].append(m3)

    if args.skip_holdout:
        suite_metrics["E4"] = {"available": False, "skipped": True, "reason": "--skip-holdout flag set."}
    else:
        c4, m4 = run_suite_e4(samples_dir)
        all_checks.extend(c4)
        suite_metrics["E4"] = m4

    by_suite: dict[str, dict[str, int]] = {}
    for chk in all_checks:
        st = by_suite.setdefault(chk.suite, {"total": 0, "passed": 0, "failed": 0})
        st["total"] += 1
        if chk.passed:
            st["passed"] += 1
        else:
            st["failed"] += 1

    failed_bugs = sorted({chk.bug_id for chk in all_checks if not chk.passed and chk.bug_id})
    total_passed = sum(1 for c in all_checks if c.passed)
    total_failed = len(all_checks) - total_passed

    payload = {
        "discipline": "Electrical",
        "openqto_version": getattr(openqto, "__version__", "unknown"),
        "seeds": seed_list,
        "elapsed_sec": round(time.perf_counter() - t_start, 3),
        "summary": {
            "total_checks": len(all_checks),
            "passed": total_passed,
            "failed": total_failed,
            "pass_rate_pct": round(total_passed / max(len(all_checks), 1) * 100.0, 2),
            "by_suite": by_suite,
            "confirmed_bug_ids": failed_bugs,
        },
        "suite_metrics": suite_metrics,
        "checks": [asdict(c) for c in all_checks],
    }

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    print(json.dumps(payload["summary"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
