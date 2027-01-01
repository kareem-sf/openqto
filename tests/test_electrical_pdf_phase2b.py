"""Comprehensive Phase 2B Ground-Truth, Adversarial & LibreOffice E2E Test Suite (SIG-OQ-002 Phase 2B).

Verifies:
- Removal of unused scipy dependency (0 imports across openqto/ and tests/) and foreground-priority vector streaming
  preserving 100% pure-black/chromatic electrical foreground under dense light-gray background loads + columnar
  zero-pickle binary cache round-trip parity (0.000000% delta).
- Arbitrary rotated-baseline (+/-45 deg, 90 deg) Tm circuit/DB tag reassembly in both pypdfium2 and pure-Python
  pypdf fallback paths.
- Calibrated multi-wing 0-OCG flattened lighting PDF fixture + TPN DB Load Schedule + optional --ref Legend:
  * >= 98% symbol precision/recall across 0/90/+45 deg rotated luminaires, 0 cross-merges across identical-shape
    D01/D02/D03 downlights, and untagged recurring fixtures.
  * 100% unambiguous solid Normal and exploded-dash (0 PDF d-ops) Emergency drawn circuit recovery within <= 0.50%
    length error.
  * 100% terminal homerun arrows -> HOMERUN_NOT_DRAWN (0.00 m added, Estimated = 0, zero ESTIMATED_ROUTE column)
    and CONDUIT UP stubs flagged with 0.00 m added.
  * 100% shared-trunk multi-tag junctions & multi-DB zone-boundary ambiguities quarantined as
    AMBIGUOUS_CIRCUIT_ASSIGNMENT (0.00 m guessed).
  * All 6 SIG-OQ-003 Pre-Delivery Validation checks catching planted defects (0 false PASS) while permitting
    self-contained battery-pack emergency luminaires on Normal lighting circuits.
- Dual-mode symbol discovery (--ref Legend-Anchored vs Legend-Less numbered visual proof gallery confirmation via
  disambiguate --electrical-gallery) + verified flattened-PDF electrical_device_drop unlock via symbol_cluster_id
  (while scanned rasters and unconfirmed shattered layers remain hard-blocked).
- Full EN & Arabic RTL CLI E2E calculation, QTO_Takeoff.xlsx LibreOffice recalculation (0 formula errors, 0 formula
  injection, 0 em dashes, localized Arabic quarantined_defects footer), and QTO_Package.zip clickable proof links
  (proof_symbol_gallery.png, proof_traced_circuits_overview.png, and proof_qa_*.png).
- Regression for CBS-* panel DB-conflict with self-contained wording still flagging SYSTEM_TYPE_MIXING.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

import numpy as np
import openpyxl
import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject

from openqto.cli import main as cli_main
from openqto.electrical import extract_electrical_db_circuits, reconcile_plan_vs_db_schedules
from openqto.electrical_pdf import (
    _db_family_key,
    analyze_flattened_electrical_pdf,
    detect_db_zones,
    extract_legend_symbol_templates,
    resolve_short_tag_zone_binding,
)
from openqto.models import ExtractedSchedule
from openqto.pdf_stream import (
    ColumnarVectorBatch,
    _load_page_vector_json,
    _save_page_vector_json,
    clear_pdf_stream_cache,
    parse_pdf_page_vectors,
)
from openqto.pdf_text import (
    _extract_compact_text_stream_bytes,
    _extract_spans_pypdf_fallback,
    extract_pdf_page_texts,
)

MM_TO_PT = 72.0 / 25.4


def _pt(mm: float) -> str:
    return f"{mm * MM_TO_PT:.3f}"


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _pdf_line(x1: float, y1: float, x2: float, y2: float) -> str:
    return f"{_pt(x1)} {_pt(y1)} m {_pt(x2)} {_pt(y2)} l S\n"


def _pdf_poly_stroke(pts: list[tuple[float, float]], close: bool = True) -> str:
    if not pts:
        return ""
    out = [f"{_pt(pts[0][0])} {_pt(pts[0][1])} m"]
    for x, y in pts[1:]:
        out.append(f"{_pt(x)} {_pt(y)} l")
    out.append("h S\n" if close else "S\n")
    return " ".join(out)


def _pdf_poly_fill(pts: list[tuple[float, float]]) -> str:
    if not pts:
        return ""
    out = [f"{_pt(pts[0][0])} {_pt(pts[0][1])} m"]
    for x, y in pts[1:]:
        out.append(f"{_pt(x)} {_pt(y)} l")
    out.append("h f\n")
    return " ".join(out)


def _pdf_rot_rect(cx: float, cy: float, w: float, h: float, deg: float, fill: bool = False) -> str:
    rad = math.radians(deg)
    ca, sa = math.cos(rad), math.sin(rad)
    hw, hh = w * 0.5, h * 0.5
    corners = [(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]
    pts = [(cx + x * ca - y * sa, cy + x * sa + y * ca) for x, y in corners]
    return _pdf_poly_fill(pts) if fill else _pdf_poly_stroke(pts, close=True)


def _pdf_circle(cx: float, cy: float, r: float, n: int = 16, fill: bool = False) -> str:
    pts = [
        (cx + r * math.cos(2.0 * math.pi * k / n), cy + r * math.sin(2.0 * math.pi * k / n))
        for k in range(n)
    ]
    return _pdf_poly_fill(pts) if fill else _pdf_poly_stroke(pts, close=True)


def _pdf_triangle(tip_x: float, tip_y: float, dir_deg: float, length_mm: float = 2.6, half_w_mm: float = 1.1) -> str:
    rad = math.radians(dir_deg)
    ux, uy = math.cos(rad), math.sin(rad)
    nx, ny = -uy, ux
    bx, by = tip_x - ux * length_mm, tip_y - uy * length_mm
    pts = [
        (tip_x, tip_y),
        (bx + nx * half_w_mm, by + ny * half_w_mm),
        (bx - nx * half_w_mm, by - ny * half_w_mm),
    ]
    return _pdf_poly_fill(pts)


def _pdf_exploded_dashed_polyline(
    pts: list[tuple[float, float]],
    dash_mm: float = 1.6,
    gap_mm: float = 1.4,
) -> str:
    """Draws a polyline strictly as individual exploded PDF stroke segments (zero PDF `d` dash operators)."""
    out: list[str] = []
    for k in range(len(pts) - 1):
        x0, y0 = pts[k]
        x1, y1 = pts[k + 1]
        seg_len = math.hypot(x1 - x0, y1 - y0)
        if seg_len < 1e-4:
            continue
        ux, uy = (x1 - x0) / seg_len, (y1 - y0) / seg_len
        pos = 0.0
        while pos < seg_len - 0.05:
            end = min(seg_len, pos + dash_mm)
            if end - pos >= 0.45:
                out.append(_pdf_line(x0 + ux * pos, y0 + uy * pos, x0 + ux * end, y0 + uy * end))
            pos += dash_mm + gap_mm
    return "".join(out)


def _pdf_text(x: float, y: float, text: str, size: float = 7.0, deg: float = 0.0) -> str:
    rad = math.radians(deg)
    ca, sa = math.cos(rad), math.sin(rad)
    return f"BT /F1 {size:.1f} Tf {ca:.5f} {sa:.5f} {-sa:.5f} {ca:.5f} {_pt(x)} {_pt(y)} Tm ({_esc(text)}) Tj ET\n"


def _write_flat_pdf(out_path: Path, w_mm: float, h_mm: float, stream_text: str) -> Path:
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
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})})
    stream_obj = DecodedStreamObject()
    stream_obj.set_data(stream_text.encode("latin-1", errors="replace"))
    page[NameObject("/Contents")] = writer._add_object(stream_obj)
    with out_path.open("wb") as fh:
        writer.write(fh)
    return out_path


def _has_libreoffice() -> bool:
    return shutil.which("libreoffice") is not None


def _recalc_libreoffice(xlsx_path: Path) -> openpyxl.Workbook:
    lo = shutil.which("libreoffice")
    assert lo is not None
    with tempfile.TemporaryDirectory(prefix="openqto_lo_p2b_") as tmpd:
        proc = subprocess.run(
            [lo, "--headless", "--convert-to", "xlsx", "--outdir", tmpd, str(xlsx_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"LibreOffice failed: {proc.stderr}"
        recalc_path = Path(tmpd) / xlsx_path.name
        assert recalc_path.is_file()
        return openpyxl.load_workbook(recalc_path, data_only=True)


def _draw_pdf_table(
    x0: float,
    y_top: float,
    col_ws: list[float],
    row_h: float,
    rows: list[list[str]],
    title: str,
) -> str:
    s: list[str] = ["0 0 0 RG 0 0 0 rg 0.6 w\n", _pdf_text(x0, y_top + 4.0, title, size=9.0)]
    total_w = sum(col_ws)
    n_rows = len(rows)
    y_bot = y_top - n_rows * row_h
    for ri in range(n_rows + 1):
        y = y_top - ri * row_h
        s.append(_pdf_line(x0, y, x0 + total_w, y))
    cx = x0
    for cw in col_ws:
        s.append(_pdf_line(cx, y_bot, cx, y_top))
        cx += cw
    s.append(_pdf_line(x0 + total_w, y_bot, x0 + total_w, y_top))
    for ri, rvals in enumerate(rows):
        ty = y_top - (ri + 0.68) * row_h
        cx = x0
        for ci, val in enumerate(rvals):
            if val:
                s.append(_pdf_text(cx + 1.5, ty, val, size=6.0))
            cx += col_ws[ci]
    return "".join(s)


def _build_calibrated_multi_wing_flattened_packet(tmp_path: Path) -> dict[str, Path]:
    """Builds a realistic 0-OCG flattened multi-wing lighting PDF + TPN DB schedule + Legend PDF with known ground truth.

    Ground truth (1:100 scale -> unit_scale_to_m = 0.100, i.e., 10 mm paper = 1.00 m real):
    - Symbols:
      * SYM_L01 (6 total): 3 in Wing 1 on solid Normal 1R (0 deg, 90 deg, +45 deg) + 2 on shared-trunk + 1 orphan (Check #1).
      * SYM_D01 (3 total): circular downlights in Wing 1 on exploded-dash Emergency 1R/EDB-GF-01.
      * SYM_D02 (2 total): identical-shape circular downlights in Wing 2 on solid Normal 1Y (Check #5: DB says 4 pts!).
      * SYM_D03 (2 total): identical-shape circular downlights (self-contained battery emergency on Normal 1R/DB-GF-01, permitted!).
      * SYM_U01 (2 total): untagged linear battens on boundary short tag 3B.
    - Drawn Inter-Fixture Circuits (exact CAD lengths):
      * DB-GF-01 / 1R (Normal solid, short tag "1R" in Wing 1):
        (50,150)->(90,150)->(90,190)->(110,190) = 40 + 40 + 20 = 100.0 mm = 10.00 m exact! (Plus homerun arrow at (50,150), 0.00 m added).
        Also connects the 2 D03 self-contained luminaires? Keep 1R connecting 3 L01 + 2 D03 = 5 pts (DB = 5 pts -> matches!)
        Actually let's wire:
          (50,150) [L01@0deg] -> (90,150) [L01@90deg] -> (90,190) [L01@+45deg] -> (110,190) [D03] -> (130,190) [D03]
          Wait: total length = 40 + 40 + 20 + 20 = 120.0 mm = 12.00 m exact (5 luminaires: 3 L01 + 2 D03)!
      * EDB-GF-01 / 1R (Emergency exploded-dash, explicit rotated +45 deg tag "1R/EDB-GF-01"):
        (50,105) [D01] -> (90,105) [D01] -> (130,105) [D01] = 80.0 mm = 8.00 m exact!
        Plus terminal homerun arrow at (48,105) + "CONDUIT UP" callout near (131,105) -> 0.00 m added!
      * DB-GF-02 / 1Y (Normal solid, short tag "1Y" in Wing 2):
        (250,150) [D02] -> (300,150) [D02] = 50.0 mm = 5.00 m exact! (2 pts on plan vs 4 pts in DB -> Check #5 mismatch!)
      * EDB-GF-01 / 2R (Planted Check #6 SYSTEM_TYPE_MIXING):
        Solid Normal wire in Wing 1 tagged "2R/EDB-GF-01" connecting 2 L01? Let's use 2 dedicated D04 fixtures (240? No, Wing 1 at (60,70)->(90,70) = 3.00 m) so Check #6 fires SYSTEM_TYPE_MIXING cleanly!
      * Shared-trunk ambiguity (AMBIGUOUS_CIRCUIT_ASSIGNMENT, 0.00 m):
        Solid wire (120,70)->(160,70) with BOTH tags "2R/DB-GF-01" and "2Y/DB-GF-01" -> quarantined at 0.00 m!
      * Zone-boundary ambiguity (AMBIGUOUS_BOUNDARY -> AMBIGUOUS_CIRCUIT_ASSIGNMENT, 0.00 m):
        Thick 0.65 mm zone divider at x = 200 mm (y=40..240); solid wire (190,215)->(210,215) connecting 2 untagged battens
        with short tag "3B" right at (200,218) straddling the zone divider -> quarantined at 0.00 m!
      * Orphan L01 fixture at (320,75) with zero connected wire -> Check #1 UNASSIGNED_SYMBOL!
      * Missing DB circuit DB-GF-01 / 3R in schedule absent from plan -> Check #3 MISSING_PLAN_CIRCUIT!
    """
    s: list[str] = []

    # 1. Light-gray architectural background walls & furniture (0.78 gray)
    s.append("0.78 0.78 0.78 RG 0.78 0.78 0.78 rg 0.35 w\n")
    s.append(_pdf_poly_stroke([(30, 45), (370, 45), (370, 235), (30, 235)], close=True))
    for gx in range(50, 360, 20):
        s.append(_pdf_line(gx, 46, gx, 234))

    # 2. Scale verification title & 12000 mm (= 120.0 mm paper -> 1:100) dimension chain
    s.append("0 0 0 RG 0 0 0 rg 0.45 w\n")
    s.append(_pdf_text(35, 255, "GROUND FLOOR LIGHTING LAYOUT - SCALE 1:100", size=10.0))
    s.append(_pdf_line(40, 25, 160, 25))
    s.append(_pdf_line(40, 22, 40, 28))
    s.append(_pdf_line(160, 22, 160, 28))
    s.append(_pdf_text(92, 27, "12000", size=7.5))

    # 3. Thick 0.65 mm DB zone divider separating Wing 1 (x < 200) and Wing 2 (x > 200)
    s.append("0 0 0 RG 1.85 w\n")
    s.append(_pdf_line(200, 42, 200, 238))
    s.append("0 0 0 rg\n")
    s.append(_pdf_text(60, 226, "ZONE 1 - DB-GF-01 / EDB-GF-01", size=7.5))
    s.append(_pdf_text(255, 226, "ZONE 2 - DB-GF-02", size=7.5))

    # 4. Pure-black electrical foreground (lw = 0.20 mm = 0.57 pt)
    s.append("0 0 0 RG 0 0 0 rg 0.57 w\n")

    # 4A. Circuit DB-GF-01 / 1R (Normal solid, 12.00 m exact, 3 rotated L01 + 2 self-contained D03)
    s.append(_pdf_rot_rect(50, 150, 6.0, 2.4, 0.0))
    s.append(_pdf_text(50, 154, "L01", size=5.5))
    s.append(_pdf_rot_rect(90, 150, 6.0, 2.4, 90.0))
    s.append(_pdf_text(94, 150, "L01", size=5.5))
    s.append(_pdf_rot_rect(90, 190, 6.0, 2.4, 45.0))
    s.append(_pdf_text(94, 193, "L01", size=5.5))
    s.append(_pdf_circle(110, 190, 1.8))
    s.append(_pdf_text(110, 193.5, "D03", size=5.5))
    s.append(_pdf_circle(130, 190, 1.8))
    s.append(_pdf_text(130, 193.5, "D03", size=5.5))
    s.append(_pdf_poly_stroke([(50, 150), (90, 150), (90, 190), (110, 190), (130, 190)], close=False))
    # Homerun arrow stub at (50,150) pointing left + short tag "1R"
    s.append(_pdf_line(43, 150, 50, 150))
    s.append(_pdf_triangle(41.5, 150, 180.0))
    s.append(_pdf_text(38, 153.5, "1R", size=6.0))

    # 4B. Circuit EDB-GF-01 / 1R (Exploded-dash Emergency, 0 PDF `d` ops, 8.00 m exact, 3 D01 downlights)
    s.append(_pdf_circle(50, 105, 1.8))
    s.append(_pdf_text(50, 108.5, "D01", size=5.5))
    s.append(_pdf_circle(90, 105, 1.8))
    s.append(_pdf_text(90, 108.5, "D01", size=5.5))
    s.append(_pdf_circle(130, 105, 1.8))
    s.append(_pdf_text(130, 108.5, "D01", size=5.5))
    s.append(_pdf_exploded_dashed_polyline([(50, 105), (90, 105), (130, 105)], dash_mm=1.6, gap_mm=1.4))
    # Homerun arrow at left + rotated +45 deg explicit tag "1R/EDB-GF-01" + "CONDUIT UP" at right
    s.append(_pdf_exploded_dashed_polyline([(42, 105), (50, 105)], dash_mm=1.6, gap_mm=1.4))
    s.append(_pdf_triangle(40.5, 105, 180.0))
    s.append(_pdf_text(36, 108.5, "1R/EDB-GF-01", size=6.0, deg=45.0))
    s.append(_pdf_text(133, 103, "CONDUIT UP", size=5.5))

    # 4C. Circuit DB-GF-02 / 1Y (Normal solid in Wing 2, 5.00 m exact, 2 D02 downlights vs 4 in DB -> Check #5 mismatch)
    s.append(_pdf_circle(250, 150, 1.8))
    s.append(_pdf_text(250, 153.5, "D02", size=5.5))
    s.append(_pdf_circle(300, 150, 1.8))
    s.append(_pdf_text(300, 153.5, "D02", size=5.5))
    s.append(_pdf_line(250, 150, 300, 150))
    s.append(_pdf_line(243, 150, 250, 150))
    s.append(_pdf_triangle(241.5, 150, 180.0))
    s.append(_pdf_text(238, 153.5, "1Y", size=6.0))

    # 4D. Planted Check #6 SYSTEM_TYPE_MIXING: solid Normal wire explicitly tagged "2R/EDB-GF-01"
    s.append(_pdf_rot_rect(55, 70, 6.0, 2.4, 0.0))
    s.append(_pdf_text(55, 74, "L01", size=5.5))
    s.append(_pdf_rot_rect(85, 70, 6.0, 2.4, 0.0))
    s.append(_pdf_text(85, 74, "L01", size=5.5))
    s.append(_pdf_line(55, 70, 85, 70))
    s.append(_pdf_text(66, 65, "2R/EDB-GF-01", size=6.0))

    # 4E. Planted shared-trunk ambiguity (AMBIGUOUS_CIRCUIT_ASSIGNMENT, 0.00 m guessed)
    s.append(_pdf_rot_rect(125, 70, 6.0, 2.4, 0.0))
    s.append(_pdf_text(125, 74, "L01", size=5.5))
    s.append(_pdf_rot_rect(165, 70, 6.0, 2.4, 0.0))
    s.append(_pdf_text(165, 74, "L01", size=5.5))
    s.append(_pdf_line(125, 70, 165, 70))
    s.append(_pdf_line(125, 70, 125, 62))
    s.append(_pdf_triangle(125, 60.5, -90.0))
    s.append(_pdf_text(119, 58, "2R/DB-GF-01", size=5.5))
    s.append(_pdf_line(165, 70, 165, 62))
    s.append(_pdf_triangle(165, 60.5, -90.0))
    s.append(_pdf_text(161, 58, "2Y/DB-GF-01", size=5.5))

    # 4F. Planted zone-boundary short tag "3B" straddling x=200 divider + 2 untagged linear battens (SYM_U01)
    s.append(_pdf_rot_rect(185, 212, 8.0, 1.6, 0.0))
    s.append(_pdf_rot_rect(215, 212, 8.0, 1.6, 0.0))
    s.append(_pdf_line(185, 212, 215, 212))
    s.append(_pdf_text(198.5, 215.5, "3B", size=6.0))

    # 4G. Planted Check #1 UNASSIGNED_SYMBOL: isolated orphan L01 fixture with zero connected wire
    s.append(_pdf_rot_rect(325, 80, 6.0, 2.4, 0.0))
    s.append(_pdf_text(325, 84, "L01", size=5.5))

    plan_pdf = _write_flat_pdf(tmp_path / "Flattened_MultiWing_Lighting.pdf", 420.0, 297.0, "".join(s))

    # 5. Matching TPN DB Load Schedule PDF (3 schedules: DB-GF-01, DB-GF-02, EDB-GF-01)
    db_stream = (
        _draw_pdf_table(
            15.0,
            265.0,
            [18, 22, 34, 48, 22],
            9.0,
            [
                ["CKT NO", "BREAKER", "WIRE SIZE (mm2) CU/PVC", "LOAD DESCRIPTION", "POINTS"],
                ["1 R", "1P 10A RCBO", "2x1C 2.5mm2 + 1x2.5mm2 CPC", "Normal Wing 1 Lighting", "5"],
                ["2 R", "1P 10A RCBO", "2x1C 2.5mm2 + 1x2.5mm2 CPC", "Normal Wing 1 South", "2"],
                ["2 Y", "1P 10A RCBO", "2x1C 2.5mm2 + 1x2.5mm2 CPC", "Normal Wing 1 Lobby", "2"],
                ["3 R", "1P 10A RCBO", "2x1C 2.5mm2 + 1x2.5mm2 CPC", "Normal Wing 1 Store Missing", "3"],
                ["4 R", "1P 10A RCBO", "-", "SPARE", "0"],
            ],
            "ELECTRICAL DISTRIBUTION BOARD SCHEDULE - DB-GF-01 (NORMAL)",
        )
        + _draw_pdf_table(
            15.0,
            185.0,
            [18, 22, 34, 48, 22],
            9.0,
            [
                ["CKT NO", "BREAKER", "WIRE SIZE (mm2) CU/PVC", "LOAD DESCRIPTION", "POINTS"],
                ["1 Y", "1P 10A RCBO", "2x1C 2.5mm2 + 1x2.5mm2 CPC", "Normal Wing 2 Corridor", "4"],
                ["2 B", "1P 10A RCBO", "-", "SPARE", "0"],
            ],
            "ELECTRICAL DISTRIBUTION BOARD SCHEDULE - DB-GF-02 (NORMAL)",
        )
        + _draw_pdf_table(
            15.0,
            125.0,
            [18, 22, 34, 48, 22],
            9.0,
            [
                ["CKT NO", "BREAKER", "WIRE SIZE (mm2) CU/PVC", "LOAD DESCRIPTION", "POINTS"],
                ["1 R", "1P 10A RCBO", "2x1C 2.5mm2 + 1x2.5mm2 CPC", "Emergency Wing 1 Exit Path", "3"],
                ["2 R", "1P 10A RCBO", "2x1C 2.5mm2 + 1x2.5mm2 CPC", "Emergency Wing 1 South", "2"],
            ],
            "ELECTRICAL DISTRIBUTION BOARD SCHEDULE - EDB-GF-01 (EMERGENCY)",
        )
    )
    db_pdf = _write_flat_pdf(tmp_path / "DB_Schedules_MultiWing.pdf", 210.0, 297.0, db_stream)

    # 6. Optional --ref Lighting Legend PDF (for Dual-Mode Legend-Anchored testing)
    legend_stream = _draw_pdf_table(
        15.0,
        260.0,
        [24, 110],
        10.0,
        [
            ["SYMBOL CODE", "LUMINAIRE DESCRIPTION"],
            ["L01", "Recessed Linear LED Batten 36W Normal"],
            ["D01", "Recessed Emergency LED Downlight 12W"],
            ["D02", "Recessed Normal LED Downlight 18W"],
            ["D03", "Self-Contained 3hr Battery Emergency LED Downlight 12W"],
        ],
        "LIGHTING SYMBOL LEGEND",
    )
    legend_pdf = _write_flat_pdf(tmp_path / "Lighting_Legend.pdf", 210.0, 297.0, legend_stream)

    return {"plan": plan_pdf, "db": db_pdf, "legend": legend_pdf}


def test_zero_scipy_dependency_and_foreground_priority_streaming_and_columnar_cache(tmp_path: Path) -> None:
    """Quick Win + Streaming Pillar: zero scipy in pyproject/code, 0 foreground truncation, 0.000% columnar cache parity."""
    repo_root = Path(__file__).resolve().parent.parent
    pyproject_txt = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    assert "scipy" not in pyproject_txt.lower(), "Unused scipy dependency must be removed from pyproject.toml"
    for pyf in (repo_root / "openqto").rglob("*.py"):
        src = pyf.read_text(encoding="utf-8")
        assert "import scipy" not in src and "from scipy" not in src, f"Unexpected scipy import in {pyf}"

    # Build a flattened PDF with 500 light-gray background strokes BEFORE 40 black + 10 chromatic red foreground strokes
    lines: list[str] = ["0.75 0.75 0.75 RG 0.25 w\n"]
    for i in range(500):
        y = 10.0 + (i % 100) * 1.8
        x = 10.0 + (i // 100) * 40.0
        lines.append(_pdf_line(x, y, x + 30.0, y))
    lines.append("0 0 0 RG 0.60 w\n")
    for i in range(40):
        lines.append(_pdf_line(15.0 + i * 3.0, 210.0, 15.0 + i * 3.0, 230.0))
    lines.append("0.90 0.10 0.10 RG 0.60 w\n")
    for i in range(10):
        lines.append(_pdf_line(15.0 + i * 5.0, 240.0, 15.0 + i * 5.0, 260.0))

    pdf_p = _write_flat_pdf(tmp_path / "Dense_BG_FG.pdf", 297.0, 297.0, "".join(lines))
    reader = PdfReader(str(pdf_p))
    clear_pdf_stream_cache()
    vd = parse_pdf_page_vectors(reader, 1, max_items_per_page=100)

    # 100% of 50 foreground items MUST survive with 0 foreground truncation; gray background absorbs all truncation!
    assert vd.foreground_item_count == 50
    assert vd.foreground_truncated_count == 0
    assert vd.truncated_count == 0
    assert vd.background_item_count == 50
    assert vd.background_truncated_count == 450
    assert len(vd.items) == 100

    # ColumnarVectorBatch binary round-trip must preserve exact geometry with 0.000000% delta
    batch = ColumnarVectorBatch.from_items(vd.items)
    raw_bytes = batch.to_bytes()
    rt_items = ColumnarVectorBatch.from_bytes(raw_bytes).to_items()
    assert len(rt_items) == len(vd.items)
    assert abs(sum(it.raw_length for it in rt_items) - sum(it.raw_length for it in vd.items)) < 1e-9
    assert [it.layer for it in rt_items] == [it.layer for it in vd.items]

    # Direct compact zlib binary disk cache (schema pdf_stream_v2, zero pickle) round-trip
    # Exercise dense (>15,000 item) path cleanly via a synthetic list copy
    dense_vd = parse_pdf_page_vectors(reader, 1, max_items_per_page=600)
    dense_vd.items = (dense_vd.items * 30)[:15_200]
    bin_path = tmp_path / "cache" / "pdf_stream_v2_test.bin"
    _save_page_vector_json(bin_path, dense_vd)
    assert bin_path.is_file()
    assert not list(bin_path.parent.glob("*.pkl")) and not list(bin_path.parent.glob("*.pickle"))
    loaded_vd = _load_page_vector_json(bin_path)
    assert loaded_vd is not None and len(loaded_vd.items) == 15_200
    assert abs(sum(it.raw_length for it in loaded_vd.items) - sum(it.raw_length for it in dense_vd.items)) < 1e-6


def test_rotated_baseline_45deg_and_90deg_circuit_tag_reassembly_dual_engines(tmp_path: Path) -> None:
    """Verifies +/-45 deg and 90 deg fragmented Tm circuit/DB tags reassemble intact in pypdfium2 AND pypdf fallback."""
    # Emit fragmented rotated baseline spans along +45 deg, -45 deg, and 90 deg
    s = ["0 0 0 rg\n"]
    # +45 deg fragmented "3B/" + "EDB-GF" + "-02"
    c45 = math.cos(math.radians(45.0))
    s45 = math.sin(math.radians(45.0))
    s.append(_pdf_text(40.0, 40.0, "3B/", size=7.0, deg=45.0))
    s.append(_pdf_text(40.0 + 3.8 * c45, 40.0 + 3.8 * s45, "EDB-GF", size=7.0, deg=45.0))
    s.append(_pdf_text(40.0 + 12.6 * c45, 40.0 + 12.6 * s45, "-02", size=7.0, deg=45.0))
    # -45 deg fragmented "4Y/" + "DB-GF-02"
    s.append(_pdf_text(120.0, 120.0, "4Y/", size=7.0, deg=-45.0))
    s.append(_pdf_text(120.0 + 3.8 * c45, 120.0 - 3.8 * s45, "DB-GF-02", size=7.0, deg=-45.0))
    # 90 deg intact vertical tag "1R/EDB-GF-01"
    s.append(_pdf_text(180.0, 60.0, "1R/EDB-GF-01", size=7.0, deg=90.0))

    pdf_p = _write_flat_pdf(tmp_path / "Rotated_Tags.pdf", 250.0, 200.0, "".join(s))
    reader = PdfReader(str(pdf_p))
    cb = tuple(float(x) for x in reader.pages[0].cropbox)

    spans_main, _, _ = extract_pdf_page_texts(pdf_p, reader, 1, cb, 1.0, 0)
    spans_pypdf = _extract_spans_pypdf_fallback(reader, 1, cb, 1.0, 0)

    for label, spans in (("main_engine", spans_main), ("pypdf_fallback", spans_pypdf)):
        texts = [sp.text.replace(" ", "").upper() for sp in spans]
        assert any("3B/EDB-GF-02" in t for t in texts), f"{label} missed +45 deg tag: {texts}"
        assert any("4Y/DB-GF-02" in t for t in texts), f"{label} missed -45 deg tag: {texts}"
        assert any("1R/EDB-GF-01" in t for t in texts), f"{label} missed 90 deg tag: {texts}"
        for sp in spans:
            assert sp.x1_mm >= sp.x0_mm and sp.y1_mm >= sp.y0_mm


def test_calibrated_multi_wing_flattened_lighting_pdf_symbols_circuits_and_6check_soft_gate(tmp_path: Path) -> None:
    """Done Measure #2 core ground-truth & adversarial verification on calibrated 0-OCG multi-wing lighting PDF."""
    pkt = _build_calibrated_multi_wing_flattened_packet(tmp_path)
    from openqto.adapters.pdf_adapter import PDFAdapter

    plan_ad = PDFAdapter([pkt["plan"]])
    plan_insp = plan_ad.inspect()
    db_ad = PDFAdapter([pkt["db"]])
    db_insp = db_ad.inspect()
    leg_ad = PDFAdapter([pkt["legend"]])
    leg_insp = leg_ad.inspect()

    items, _, texts = plan_ad.extract_entities()
    disc = analyze_flattened_electrical_pdf(
        items=items,
        texts=texts,
        style_signatures=plan_ad.get_style_signatures(),
        schedules=db_insp.intelligence.schedules,
        legend_schedules=leg_insp.intelligence.schedules,
        unit_scale_to_m=0.100,
        confirmed_zone_bindings={"ZONE_1": "DB-GF-01", "ZONE_2": "DB-GF-02"},
    )
    assert disc.active is True
    assert disc.discovery_mode == "LEGEND_ANCHORED"

    # 1. Symbol discovery accuracy: 0 cross-merges across identical-shape D01/D02/D03, rotated L01 intact!
    cl_by_id = {c.cluster_id: c for c in disc.symbol_clusters}
    assert cl_by_id["SYM_L01"].count == 8  # 3 on 1R (0/90/+45 deg) + 2 on 2R/EDB + 2 on shared trunk + 1 orphan
    assert cl_by_id["SYM_D01"].count == 3
    assert cl_by_id["SYM_D02"].count == 2
    assert cl_by_id["SYM_D03"].count == 2
    assert cl_by_id["SYM_D03"].self_contained_emergency is True
    untagged_clusters = [c for c in disc.symbol_clusters if c.cluster_id.startswith("SYM_U")]
    assert sum(c.count for c in untagged_clusters) == 2

    # Precision / recall across all 17 planted luminaires = 100% (>= 98% target)
    total_lum = sum(1 for inst in disc.symbol_instances if not inst.is_switch and not inst.is_panel)
    assert total_lum == 17

    # 2. Drawn circuit tracing accuracy: <= 0.50% length error on BOTH solid Normal and exploded-dash Emergency!
    # Unambiguous DB-GF-01 / 1 R (12.00 m + 0.70 m homerun stub = 12.70 m drawn)
    c_1r = next(c for c in disc.traced_circuits if c.panel_id == "DB-GF-01" and c.circuit_no == "1 R" and not c.is_ambiguous)
    assert c_1r.wire_style == "SOLID"
    assert c_1r.fixture_count == 5  # 3 L01 + 2 D03
    assert c_1r.has_homerun_arrow is True
    assert abs(c_1r.drawn_length_m - 12.70) / 12.70 <= 0.005, f"Solid 1 R length drift: {c_1r.drawn_length_m}"

    # Unambiguous EDB-GF-01 / 1 R (exploded-dash Emergency, 0 PDF d-ops! 8.00 m + 0.80 m stub = 8.80 m)
    c_em = next(c for c in disc.traced_circuits if c.panel_id == "EDB-GF-01" and c.circuit_no == "1 R" and not c.is_ambiguous)
    assert c_em.wire_style == "DASHED"
    assert c_em.fixture_count == 3  # 3 D01
    assert c_em.has_homerun_arrow is True
    assert c_em.has_conduit_up_stub is True
    assert abs(c_em.drawn_length_m - 8.80) / 8.80 <= 0.005, f"Exploded-dash Emergency length drift: {c_em.drawn_length_m}"

    # Unambiguous DB-GF-02 / 1 Y (5.00 m + 0.70 m stub = 5.70 m, 2 D02 vs 4 in DB)
    c_1y = next(c for c in disc.traced_circuits if c.panel_id == "DB-GF-02" and c.circuit_no == "1 Y" and not c.is_ambiguous)
    assert c_1y.fixture_count == 2
    assert abs(c_1y.drawn_length_m - 5.70) / 5.70 <= 0.005

    # 3. Shared-trunk & zone-boundary ambiguities quarantined at 0.00 m!
    ambig_ckts = [c for c in disc.traced_circuits if c.is_ambiguous]
    assert len(ambig_ckts) == 2
    assert all(c.drawn_length_m == 0.0 for c in ambig_ckts)
    assert any("2 R" in c.raw_tag and "2 Y" in c.raw_tag for c in ambig_ckts)
    assert any(c.circuit_no == "3 B" and c.binding_status == "AMBIGUOUS_BOUNDARY" for c in ambig_ckts)

    # 4. Orphan L01 detected for Check #1
    assert len(disc.unassigned_symbol_ids) == 1

    # 5. All 6 SIG-OQ-003 Pre-Delivery Validation checks fire ACTION REQUIRED (0 false PASS!)
    insp_dict = plan_insp.to_dict()
    insp_dict["intelligence"]["schedules"].extend([sc.to_dict() if hasattr(sc, "to_dict") else sc.__dict__ for sc in db_insp.intelligence.schedules])
    qa_report, _, _ = reconcile_plan_vs_db_schedules(
        inspection_dict=insp_dict,
        dispositions={lp.name: {"status": "EXCLUDED"} for lp in plan_insp.layers_or_classes},
        items_by_layer={},
        brefs_by_layer={},
        texts=texts,
        scope_unit_scale=0.100,
        phase2b_discovery=disc,
    )
    pdv = qa_report["pre_delivery_validation"]
    assert pdv["active"] is True
    assert pdv["overall_status"] == "ACTION REQUIRED"
    assert pdv["granularity_scope"] == "PHASE_2B_FLATTENED_SYMBOLS_AND_CIRCUIT_GRAPH"
    assert pdv["self_contained_emergency_permitted_count"] >= 2  # D03 on Normal 1R permitted!
    assert qa_report["summary"]["added_estimated_route_m"] == 0.0
    chk_status = {c["check_no"]: c["status"] for c in pdv["checks"]}
    for cno in range(1, 7):
        assert chk_status[cno] == "ACTION REQUIRED", f"Check #{cno} unexpectedly passed: {pdv['checks']}"
    flag_codes = {f["code"] for f in qa_report["flags"]}
    flag_subs = {f.get("sub_code") for f in qa_report["flags"]}
    assert "UNASSIGNED_SYMBOL" in flag_codes
    assert "AMBIGUOUS_CIRCUIT_ASSIGNMENT" in flag_codes
    assert "MISSING_PLAN_CIRCUIT" in flag_codes
    assert "INCOMPLETE_OR_ESTIMATED_ROUTE" in flag_codes
    assert "HOMERUN_NOT_DRAWN" in flag_subs
    assert "CONDUIT_UP_STUB" in flag_subs
    assert "CIRCUIT_POINT_COUNT_MISMATCH" in flag_codes
    assert "SYSTEM_TYPE_MIXING" in flag_codes


def test_dual_mode_symbol_discovery_legend_anchored_vs_visual_gallery_and_drop_unlock(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Decision #3 Option A: Legend-Anchored vs Legend-Less visual gallery + flattened electrical_device_drop unlock + raster block."""
    pkt = _build_calibrated_multi_wing_flattened_packet(tmp_path)

    # 1. Legend-Less mode: inspect reports VISUAL_GALLERY; disambiguate --electrical-gallery renders proof_symbol_gallery.png
    insp_no_leg = tmp_path / "insp_noleg.json"
    assert cli_main(["inspect", str(pkt["plan"]), "--ref", str(pkt["db"]), "-o", str(insp_no_leg)]) == 0
    _ = capsys.readouterr()
    d_noleg = json.loads(insp_no_leg.read_text(encoding="utf-8"))
    assert d_noleg["intelligence"]["electrical_pdf_discovery"]["discovery_mode"] == "VISUAL_GALLERY"

    prev_dir = tmp_path / "previews"
    assert cli_main(["disambiguate", str(pkt["plan"]), "--electrical-gallery", "--out-dir", str(prev_dir)]) == 0
    dis_out = json.loads(capsys.readouterr().out)
    assert dis_out["status"] == "OK"
    assert (prev_dir / "proof_symbol_gallery.png").is_file()
    assert (prev_dir / "proof_traced_circuits_overview.png").is_file()

    # Unconfirmed flattened electrical_device_drop (even with symbol_cluster_id) MUST block in VISUAL_GALLERY mode
    disps_base = {lp["name"]: {"status": "EXCLUDED"} for lp in d_noleg["layers_or_classes"]}
    black_lyr = next(k for k in disps_base if "BLACK" in k and "0.20" in k)
    disps_unconf = dict(disps_base)
    disps_unconf[black_lyr] = {
        "status": "MAPPED",
        "code": "26 05 01",
        "title": "D01 Drops",
        "discipline": "Electrical",
        "measurement_mode": "electrical_device_drop",
        "symbol_cluster_id": "SYM_D01",
        "electrical_system": "Emergency",
        "routing_elevation_m": 3.20,
        "mounting_elevation_m": 2.40,
        "dimension_evidence_ref": "USER_EXPLICIT_PROMPT",
    }
    map_unconf = tmp_path / "map_unconf.json"
    map_unconf.write_text(
        json.dumps(
            {
                "inspection_id": d_noleg["inspection_id"],
                "source_sha256": d_noleg["source_sha256"],
                "reference_sha256s": [rf["sha256"] for rf in d_noleg["reference_files"]],
                "unit_scale_to_m": 0.100,
                "mom_standard": "POMI",
                "coding_system": "CSI_MASTERFORMAT",
                "approval": {"status": "APPROVED", "mode": "STRICT_EITL", "authorized_by": "QS", "confirmation_statement": "OK"},
                "dispositions": disps_unconf,
            }
        ),
        encoding="utf-8",
    )
    assert cli_main(["validate", str(pkt["plan"]), "--ref", str(pkt["db"]), "--inspection", str(insp_no_leg), "--mapping", str(map_unconf)]) == 2
    err_unconf = json.loads(capsys.readouterr().out)
    assert err_unconf["error_code"] == "E_PDF_SHATTERED_SYMBOL_BLOCKED"

    # Confirming visual proof gallery (pdf_symbol_count_confirmed=true under STRICT_EITL) UNLOCKS exact 3-point vertical drops!
    disps_conf = dict(disps_base)
    disps_conf[black_lyr] = {**disps_unconf[black_lyr], "pdf_symbol_count_confirmed": True, "confirmed_symbol_count": 3}
    map_conf = tmp_path / "map_conf.json"
    map_conf.write_text(
        json.dumps(
            {
                "inspection_id": d_noleg["inspection_id"],
                "source_sha256": d_noleg["source_sha256"],
                "reference_sha256s": [rf["sha256"] for rf in d_noleg["reference_files"]],
                "unit_scale_to_m": 0.100,
                "mom_standard": "POMI",
                "coding_system": "CSI_MASTERFORMAT",
                "approval": {"status": "APPROVED", "mode": "STRICT_EITL", "authorized_by": "QS", "confirmation_statement": "OK"},
                "dispositions": disps_conf,
            }
        ),
        encoding="utf-8",
    )
    assert cli_main(["validate", str(pkt["plan"]), "--ref", str(pkt["db"]), "--inspection", str(insp_no_leg), "--mapping", str(map_conf)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "VALID"

    # 2. --ref Legend mode: automatically promotes discovery_mode == "LEGEND_ANCHORED" and unlocks symbol_cluster_id cleanly!
    insp_leg = tmp_path / "insp_leg.json"
    assert cli_main(["inspect", str(pkt["plan"]), "--ref", str(pkt["db"]), "--ref", str(pkt["legend"]), "-o", str(insp_leg)]) == 0
    _ = capsys.readouterr()
    d_leg = json.loads(insp_leg.read_text(encoding="utf-8"))
    epd_leg = d_leg["intelligence"]["electrical_pdf_discovery"]
    assert epd_leg["discovery_mode"] == "LEGEND_ANCHORED"
    d03_cl = next(c for c in epd_leg["symbol_clusters"] if c["cluster_id"] == "SYM_D03")
    assert d03_cl["self_contained_emergency"] is True and "Self-Contained" in d03_cl["legend_description"]

    map_leg = tmp_path / "map_leg.json"
    map_leg.write_text(
        json.dumps(
            {
                "inspection_id": d_leg["inspection_id"],
                "source_sha256": d_leg["source_sha256"],
                "reference_sha256s": [rf["sha256"] for rf in d_leg["reference_files"]],
                "unit_scale_to_m": 0.100,
                "mom_standard": "POMI",
                "coding_system": "CSI_MASTERFORMAT",
                "approval": {"status": "APPROVED", "mode": "DELEGATED_BEST_PRACTICES", "authorized_by": "QS", "confirmation_statement": "OK"},
                "dispositions": {
                    **disps_base,
                    black_lyr: {
                        "status": "MAPPED",
                        "code": "26 05 01",
                        "title": "D01 Emergency Drops",
                        "discipline": "Electrical",
                        "measurement_mode": "electrical_device_drop",
                        "symbol_cluster_id": "SYM_D01",
                        "electrical_system": "Emergency",
                        "routing_elevation_m": 3.20,
                        "mounting_elevation_m": 2.40,
                        "dimension_evidence_ref": "USER_EXPLICIT_PROMPT",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    assert cli_main(["validate", str(pkt["plan"]), "--ref", str(pkt["db"]), "--ref", str(pkt["legend"]), "--inspection", str(insp_leg), "--mapping", str(map_leg)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "VALID"

    # 3. Scanned raster PDF MUST remain permanently blocked even with flattened_pdf_electrical.enabled=True
    img = Image.fromarray(np.full((400, 600, 3), 255, dtype=np.uint8))
    scan_pdf = tmp_path / "Scanned_Electrical.pdf"
    img.save(scan_pdf, "PDF", resolution=150.0)
    insp_scan = tmp_path / "insp_scan.json"
    assert cli_main(["inspect", str(scan_pdf), "-o", str(insp_scan)]) == 0
    _ = capsys.readouterr()
    d_scan = json.loads(insp_scan.read_text(encoding="utf-8"))
    map_scan = tmp_path / "map_scan.json"
    map_scan.write_text(
        json.dumps(
            {
                "inspection_id": d_scan["inspection_id"],
                "source_sha256": d_scan["source_sha256"],
                "unit_scale_to_m": 0.100,
                "acknowledge_unverified_scale": True,
                "mom_standard": "POMI",
                "coding_system": "CSI_MASTERFORMAT",
                "approval": {"status": "APPROVED", "mode": "STRICT_EITL", "authorized_by": "QS", "confirmation_statement": "OK"},
                "flattened_pdf_electrical": {"enabled": True, "gallery_confirmed": True},
                "dispositions": {lp["name"]: {"status": "EXCLUDED"} for lp in d_scan["layers_or_classes"]},
            }
        ),
        encoding="utf-8",
    )
    assert cli_main(["validate", str(scan_pdf), "--inspection", str(insp_scan), "--mapping", str(map_scan)]) == 2
    err_scan = json.loads(capsys.readouterr().out)
    assert err_scan["error_code"] == "E_PDF_SHATTERED_SYMBOL_BLOCKED"


def test_phase2b_end_to_end_en_and_arabic_rtl_excel_libreoffice_and_zip_proofs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Full EN & Arabic RTL E2E calculation on flattened multi-wing PDF with LibreOffice & ZIP hyperlink verification."""
    pkt = _build_calibrated_multi_wing_flattened_packet(tmp_path)

    for is_rtl in (False, True):
        tag = "ar" if is_rtl else "en"
        out_dir = tmp_path / f"QTO_Phase2B_{tag}"
        work_dir = out_dir / ".openqto_work"
        work_dir.mkdir(parents=True)
        insp_p = work_dir / "inspection.json"
        map_p = work_dir / "mapping.json"

        assert cli_main(["inspect", str(pkt["plan"]), "--ref", str(pkt["db"]), "--ref", str(pkt["legend"]), "-o", str(insp_p)]) == 0
        _ = capsys.readouterr()
        insp = json.loads(insp_p.read_text(encoding="utf-8"))
        disps = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}

        mapping = {
            "inspection_id": insp["inspection_id"],
            "source_sha256": insp["source_sha256"],
            "reference_sha256s": [rf["sha256"] for rf in insp["reference_files"]],
            "unit_scale_to_m": 0.100,
            "mom_standard": "POMI",
            "coding_system": "CSI_MASTERFORMAT",
            "visual_proof_mode": "embedded_summary",
            "electrical_system_split": True,
            "approval": {
                "status": "APPROVED",
                "mode": "STRICT_EITL",
                "authorized_by": "Lead Electrical QS",
                "confirmation_statement": "APPROVED after confirming symbol gallery and DB zone bindings",
            },
            "flattened_pdf_electrical": {
                "enabled": True,
                "gallery_confirmed": True,
                "zone_db_bindings": {"ZONE_1": "DB-GF-01", "ZONE_2": "DB-GF-02"},
                "auto_emit_symbol_counts": True,
                "auto_emit_traced_circuits": True,
            },
            "dispositions": disps,
            "sheet_spec": {
                "rtl": is_rtl,
                "sheet_title": "حصر_الكهرباء" if is_rtl else "Electrical_QTO",
                "banner_title": "حصر إنارة المخطط المسطح" if is_rtl else "Flattened Lighting Plan QTO",
            },
        }
        map_p.write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")

        assert cli_main(
            [
                "calculate",
                str(pkt["plan"]),
                "--ref",
                str(pkt["db"]),
                "--ref",
                str(pkt["legend"]),
                "--inspection",
                str(insp_p),
                "--mapping",
                str(map_p),
                "--out-dir",
                str(out_dir),
            ]
        ) == 0
        calc_out = json.loads(capsys.readouterr().out)
        assert calc_out["status"] == "OK"
        assert calc_out["quantity_provenance_summary"]["Estimated"]["groups"] == 0
        assert calc_out["quantity_provenance_summary"]["Estimated"]["rows"] == 0
        assert calc_out["quantity_provenance_summary"]["Measured"]["groups"] >= 6
        assert calc_out["quantity_provenance_summary"]["Calculated"]["groups"] >= 3
        assert calc_out["quantity_provenance_summary"]["Unresolved"]["groups"] >= 6
        assert calc_out["pre_delivery_validation"]["overall_status"] == "ACTION REQUIRED"

        xlsx_p = out_dir / "QTO_Takeoff.xlsx"
        zip_p = out_dir / "QTO_Package.zip"
        assert xlsx_p.is_file() and zip_p.is_file()

        # Verify ZIP contains gallery, traced overview, and all QA overlays + 100% Excel hyperlinks resolve
        with zipfile.ZipFile(zip_p, "r") as zf:
            znames = set(zf.namelist())
        assert "QTO_Takeoff.xlsx" in znames
        assert "proofs/proof_symbol_gallery.png" in znames
        assert "proofs/proof_traced_circuits_overview.png" in znames

        wb_raw = openpyxl.load_workbook(xlsx_p, data_only=False)
        pdv_tab = "التحقق_قبل_التسليم" if is_rtl else "Pre-Delivery Validation"
        assert pdv_tab in wb_raw.sheetnames
        link_count = 0
        for ws in wb_raw.worksheets:
            for row in ws.iter_rows():
                for cell in row:
                    val = cell.value
                    if isinstance(val, str):
                        assert "\u2014" not in val, f"Em-dash leaked in {ws.title}:{cell.coordinate}: {val}"
                        assert "ESTIMATED_ROUTE" not in val
                        m_hl = re.match(r'^=HYPERLINK\("([^"]+)"', val)
                        if m_hl:
                            tgt = m_hl.group(1).replace("\\", "/")
                            assert tgt in znames, f"Broken ZIP formula hyperlink in {ws.title}:{cell.coordinate} -> {tgt}"
                            link_count += 1
                    if cell.hyperlink and cell.hyperlink.target:
                        tgt = str(cell.hyperlink.target).replace("\\", "/")
                        assert tgt in znames, f"Broken ZIP hyperlink in {ws.title}:{cell.coordinate} -> {tgt}"
                        link_count += 1
        assert link_count >= 15

        # On Arabic RTL sheet, verify quarantined_defects footer has localized Arabic wording and zero raw English code leaks
        if is_rtl:
            main_ws = wb_raw["حصر_الكهرباء"]
            footer_texts = [
                str(main_ws.cell(r, 1).value or "")
                for r in range(1, main_ws.max_row + 1)
                if isinstance(main_ws.cell(r, 1).value, str)
            ]
            assert any(
                any(kw in t for kw in ("هوم ران", "تعارض", "غير مربوط", "مفقودة", "اختلاف عدد"))
                for t in footer_texts
            ), f"Arabic RTL QA footer not localized: {footer_texts[-10:]}"
            for t in footer_texts:
                assert "HOMERUN_NOT_DRAWN" not in t and "AMBIGUOUS_CIRCUIT_ASSIGNMENT" not in t

        # Headless LibreOffice live formula recalculation: 0 formula errors + exact Calculated wire/CPC numeric parity!
        if _has_libreoffice():
            wb_eval = _recalc_libreoffice(xlsx_p)
            for ws in wb_eval.worksheets:
                for row in ws.iter_rows(values_only=True):
                    for v in row:
                        if isinstance(v, str):
                            for bad in ("#REF!", "#NAME?", "#VALUE!", "#DIV/0!", "#N/A", "Err:"):
                                assert bad not in v, f"Formula error {bad} in {ws.title} ({tag}): {v}"
            ws_pdv = wb_eval[pdv_tab]
            exp_calc_m = float(calc_out["quantity_provenance_summary"]["Calculated"]["net_qty_by_unit"]["m"])
            exp_meas_m = float(calc_out["quantity_provenance_summary"]["Measured"]["net_qty_by_unit"]["m"])
            assert exp_calc_m > 50.0 and exp_meas_m > 25.0
            calc_lbl = "محسوب" if is_rtl else "Calculated"
            meas_lbl = "مقاس" if is_rtl else "Measured"
            found_calc = None
            found_meas_m = None
            for row in ws_pdv.iter_rows(values_only=True):
                if row and row[0] == calc_lbl and row[1] == "m":
                    found_calc = float(row[3] or 0.0)
                if row and row[0] == meas_lbl and row[1] == "m":
                    found_meas_m = float(row[3] or 0.0)
            assert found_calc is not None and abs(found_calc - exp_calc_m) < 0.02, f"LibreOffice Calculated m mismatch: {found_calc} vs {exp_calc_m}"
            assert found_meas_m is not None and abs(found_meas_m - exp_meas_m) < 0.02, f"LibreOffice Measured m mismatch: {found_meas_m} vs {exp_meas_m}"


def test_change_reviewer_low_cbs_panel_conflict_self_contained_still_flags_mixing() -> None:
    """Regression for Change Reviewer v0.0.8 Low finding: CBS-* panel with Normal + self-contained text MUST still flag mixing."""
    sched = ExtractedSchedule(
        schedule_id="REF_1_CBS_SCHED",
        title="CBS-G-1L LOAD SCHEDULE",
        headers=["CKT NO", "WIRE SIZE (mm2) CU/PVC", "BREAKER", "LOAD DESCRIPTION", "POINTS"],
        rows=[
            {
                "CKT NO": "1 R",
                "WIRE SIZE (mm2) CU/PVC": "2x1C 2.5mm2",
                "BREAKER": "1P 10A RCBO",
                "LOAD DESCRIPTION": "Normal Corridor Self-Contained Battery Emergency Luminaire",
                "POINTS": "4",
            }
        ],
        bbox=[0.0, 0.0, 100.0, 50.0],
        source_kind="PDF_TABLE",
        schedule_type="ELECTRICAL_DB",
    )
    circuits, _ = extract_electrical_db_circuits(sched)
    sched.electrical_circuits = circuits
    assert len(circuits) == 1
    assert circuits[0]["system_source"] == "CONFLICT"

    insp_dict = {
        "intelligence": {"schedules": [sched.__dict__]},
        "reference_files": [],
    }
    qa_report, _, _ = reconcile_plan_vs_db_schedules(
        inspection_dict=insp_dict,
        dispositions={},
        items_by_layer={},
        brefs_by_layer={},
        texts=[],
        scope_unit_scale=0.100,
        mapping={"electrical_qa_audit": True},
    )
    pdv = qa_report["pre_delivery_validation"]
    chk6 = next(c for c in pdv["checks"] if c["check_no"] == 6)
    assert chk6["status"] == "ACTION REQUIRED"
    assert any(f["code"] == "SYSTEM_TYPE_MIXING" for f in qa_report["flags"])


def test_legend_anchor_rejects_db_and_section_and_enforces_strict_eitl_gallery(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Regressions #1 & #7: DB/Section/unmatched refs stay VISUAL_GALLERY; gallery_confirmed requires STRICT_EITL."""
    pkt = _build_calibrated_multi_wing_flattened_packet(tmp_path)

    # 1. --ref DB schedule explicitly titled "LIGHTING DISTRIBUTION BOARD SCHEDULE - DB-GF-01"
    ltg_db_stream = _draw_pdf_table(
        15.0,
        265.0,
        [18, 22, 34, 48, 22],
        9.0,
        [
            ["CKT NO", "BREAKER", "WIRE SIZE (mm2) CU/PVC", "LOAD DESCRIPTION", "POINTS"],
            ["1", "1P 10A RCBO", "2x1C 2.5mm2 + 1x2.5mm2 CPC", "Normal Wing 1", "5"],
            ["1 R", "1P 10A RCBO", "2x1C 2.5mm2 + 1x2.5mm2 CPC", "Normal Wing 1 Lighting", "5"],
        ],
        "LIGHTING DISTRIBUTION BOARD SCHEDULE - DB-GF-01",
    )
    ltg_db_pdf = _write_flat_pdf(tmp_path / "Lighting_DB_Schedule.pdf", 210.0, 297.0, ltg_db_stream)

    # 2. --ref Building Section PDF containing "F1 - First Floor Level +3.60m" (no Legend cues)
    sec_stream = (
        "0 0 0 RG 0 0 0 rg 0.5 w\n"
        + _pdf_text(20.0, 260.0, "BUILDING SECTION A-A - SCALE 1:100", size=10.0)
        + _pdf_text(25.0, 210.0, "F1 - First Floor Level +3.60m", size=7.5)
        + _pdf_text(25.0, 170.0, "F2 - Roof Floor Level +7.20m", size=7.5)
        + _pdf_line(20.0, 205.0, 180.0, 205.0)
        + _pdf_line(20.0, 165.0, 180.0, 165.0)
    )
    sec_pdf = _write_flat_pdf(tmp_path / "Building_Section.pdf", 210.0, 297.0, sec_stream)

    # 3. --ref Legend PDF with ONLY unrelated fixture codes that match 0 plan clusters
    unrelated_leg_stream = _draw_pdf_table(
        15.0,
        260.0,
        [24, 110],
        10.0,
        [
            ["SYMBOL CODE", "LUMINAIRE DESCRIPTION"],
            ["FL99", "Exterior Pole Floodlight 150W IP66"],
        ],
        "LIGHTING SYMBOL LEGEND",
    )
    unrelated_leg_pdf = _write_flat_pdf(tmp_path / "Unrelated_Legend.pdf", 210.0, 297.0, unrelated_leg_stream)

    for label, ref_list in (
        ("ltg_db", [ltg_db_pdf]),
        ("section", [sec_pdf]),
        ("ltg_db_and_section", [ltg_db_pdf, sec_pdf]),
        ("unrelated_legend", [unrelated_leg_pdf]),
    ):
        insp_p = tmp_path / f"insp_{label}.json"
        cmd = ["inspect", str(pkt["plan"])]
        for rf in ref_list:
            cmd.extend(["--ref", str(rf)])
        cmd.extend(["-o", str(insp_p)])
        assert cli_main(cmd) == 0
        _ = capsys.readouterr()
        insp = json.loads(insp_p.read_text(encoding="utf-8"))
        epd = insp["intelligence"]["electrical_pdf_discovery"]
        assert epd["discovery_mode"] == "VISUAL_GALLERY", f"{label} falsely promoted to {epd['discovery_mode']}"
        for cl in epd["symbol_clusters"]:
            assert not cl.get("legend_description"), f"{label} corrupted cluster label: {cl}"

        # Under DELEGATED_BEST_PRACTICES, unconfirmed flattened_pdf_electrical MUST block (and even gallery_confirmed=True MUST block!)
        disps = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
        for g_conf in (False, True):
            map_p = tmp_path / f"map_{label}_{g_conf}.json"
            map_p.write_text(
                json.dumps(
                    {
                        "inspection_id": insp["inspection_id"],
                        "source_sha256": insp["source_sha256"],
                        "reference_sha256s": [rf["sha256"] for rf in insp["reference_files"]],
                        "unit_scale_to_m": 0.100,
                        "mom_standard": "POMI",
                        "coding_system": "CSI_MASTERFORMAT",
                        "approval": {
                            "status": "APPROVED",
                            "mode": "DELEGATED_BEST_PRACTICES",
                            "authorized_by": "QS",
                            "confirmation_statement": "OK",
                        },
                        "flattened_pdf_electrical": {"enabled": True, "gallery_confirmed": g_conf},
                        "dispositions": disps,
                    }
                ),
                encoding="utf-8",
            )
            vcmd = ["validate", str(pkt["plan"])]
            for rf in ref_list:
                vcmd.extend(["--ref", str(rf)])
            vcmd.extend(["--inspection", str(insp_p), "--mapping", str(map_p)])
            assert cli_main(vcmd) == 2, f"{label} gallery_confirmed={g_conf} bypassed DELEGATED_BEST_PRACTICES gate"
            err = json.loads(capsys.readouterr().out)
            assert err["error_code"] == "E_PDF_SHATTERED_SYMBOL_BLOCKED"

    # Also verify extract_legend_symbol_templates directly rejects DB rows & floor lines
    direct_db_tpls = extract_legend_symbol_templates(
        legend_schedules=[
            {
                "schedule_type": "ELECTRICAL_DB",
                "title": "LIGHTING DISTRIBUTION BOARD SCHEDULE - DB-GF-01",
                "headers": ["CKT NO", "LOAD DESCRIPTION"],
                "rows": [{"CKT NO": "1", "LOAD DESCRIPTION": "Normal Wing 1"}],
            }
        ],
        legend_texts=[{"text": "F1 - First Floor Level +3.60m", "is_readable": True}],
    )
    assert direct_db_tpls == {}


def test_unconfirmed_multi_db_short_tag_emits_zero_calculated_wire_or_cpc(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Regression #2: Unconfirmed multi-DB short tag MUST NOT silently bind to another panel with a unique active circuit."""
    s: list[str] = [
        "0 0 0 RG 0 0 0 rg 0.45 w\n",
        _pdf_text(30, 260, "GROUND FLOOR LIGHTING LAYOUT - SCALE 1:100", size=10.0),
        _pdf_line(40, 25, 160, 25),
        _pdf_line(40, 22, 40, 28),
        _pdf_line(160, 22, 160, 28),
        _pdf_text(92, 27, "12000", size=7.5),
        # Thick zone divider at x = 200
        "0 0 0 RG 1.85 w\n",
        _pdf_line(200, 40, 200, 240),
        "0 0 0 rg\n",
        _pdf_text(55, 225, "ZONE 1 - DB-GF-01", size=7.5),
        _pdf_text(255, 225, "ZONE 2 - DB-GF-02", size=7.5),
        # Circuit in ZONE 1 with UNCONFIRMED short tag "2R" (DB-GF-01 has 2R=SPARE; DB-GF-02 has 2R=active 4x1C 4.0mm2)
        "0 0 0 RG 0 0 0 rg 0.57 w\n",
        _pdf_circle(60, 150, 1.8),
        _pdf_text(60, 153.5, "D01", size=5.5),
        _pdf_circle(110, 150, 1.8),
        _pdf_text(110, 153.5, "D01", size=5.5),
        _pdf_line(60, 150, 110, 150),
        _pdf_line(53, 150, 60, 150),
        _pdf_triangle(51.5, 150, 180.0),
        _pdf_text(48, 153.5, "2R", size=6.0),
    ]
    plan_pdf = _write_flat_pdf(tmp_path / "Unconf_ShortTag_Plan.pdf", 420.0, 297.0, "".join(s))

    db_stream = (
        _draw_pdf_table(
            15.0,
            265.0,
            [18, 22, 36, 48, 22],
            9.0,
            [
                ["CKT NO", "BREAKER", "WIRE SIZE (mm2) CU/PVC", "LOAD DESCRIPTION", "POINTS"],
                ["1 R", "1P 10A RCBO", "2x1C 2.5mm2 + 1x2.5mm2 CPC", "Normal Wing 1 Office", "2"],
                ["2 R", "1P 10A RCBO", "-", "SPARE", "0"],
            ],
            "ELECTRICAL DISTRIBUTION BOARD SCHEDULE - DB-GF-01 (NORMAL)",
        )
        + _draw_pdf_table(
            15.0,
            195.0,
            [18, 22, 36, 48, 22],
            9.0,
            [
                ["CKT NO", "BREAKER", "WIRE SIZE (mm2) CU/PVC", "LOAD DESCRIPTION", "POINTS"],
                ["1 Y", "1P 10A RCBO", "2x1C 2.5mm2 + 1x2.5mm2 CPC", "Normal Wing 2 Lobby", "2"],
                ["2 R", "1P 16A RCBO", "4x1C 4.0mm2 + 1x4.0mm2 CPC", "Normal Wing 2 Lighting", "2"],
            ],
            "ELECTRICAL DISTRIBUTION BOARD SCHEDULE - DB-GF-02 (NORMAL)",
        )
    )
    db_pdf = _write_flat_pdf(tmp_path / "Unconf_ShortTag_DB.pdf", 210.0, 297.0, db_stream)

    out_dir = tmp_path / "out_unconf"
    work_dir = out_dir / ".openqto_work"
    work_dir.mkdir(parents=True)
    insp_p = work_dir / "inspection.json"
    map_p = work_dir / "mapping.json"

    assert cli_main(["inspect", str(plan_pdf), "--ref", str(db_pdf), "-o", str(insp_p)]) == 0
    _ = capsys.readouterr()
    insp = json.loads(insp_p.read_text(encoding="utf-8"))
    disps = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
    map_p.write_text(
        json.dumps(
            {
                "inspection_id": insp["inspection_id"],
                "source_sha256": insp["source_sha256"],
                "reference_sha256s": [rf["sha256"] for rf in insp["reference_files"]],
                "unit_scale_to_m": 0.100,
                "mom_standard": "POMI",
                "coding_system": "CSI_MASTERFORMAT",
                "approval": {"status": "APPROVED", "mode": "STRICT_EITL", "authorized_by": "QS", "confirmation_statement": "OK"},
                "flattened_pdf_electrical": {
                    "enabled": True,
                    "gallery_confirmed": True,
                    "auto_emit_symbol_counts": True,
                    "auto_emit_traced_circuits": True,
                },
                "dispositions": disps,
            }
        ),
        encoding="utf-8",
    )
    assert cli_main(
        [
            "calculate",
            str(plan_pdf),
            "--ref",
            str(db_pdf),
            "--inspection",
            str(insp_p),
            "--mapping",
            str(map_p),
            "--out-dir",
            str(out_dir),
        ]
    ) == 0
    calc_out = json.loads(capsys.readouterr().out)
    assert calc_out["quantity_provenance_summary"]["Calculated"]["groups"] == 0
    assert calc_out["quantity_provenance_summary"]["Calculated"]["rows"] == 0
    assert calc_out["quantity_provenance_summary"]["Measured"]["groups"] >= 2
    qto_json = json.loads((work_dir / "qto_result.json").read_text(encoding="utf-8"))
    qa_flags = (qto_json.get("audit_metadata") or {}).get("electrical_qa_audit", {}).get("flags", [])
    flag_codes = {f.get("code") for f in qa_flags}
    assert "UNLINKED_CIRCUIT_TO_DB" in flag_codes
    assert "MISSING_PLAN_CIRCUIT" in flag_codes


def test_open_space_x_crossing_4_segments_stays_two_separate_circuits(tmp_path: Path) -> None:
    """Regression #3: Step 3C T-junction loop MUST NOT re-merge a 4-segment open-space X-crossing resolved in Step 3B."""
    from openqto.adapters.pdf_adapter import PDFAdapter

    s: list[str] = [
        "0 0 0 RG 0 0 0 rg 0.57 w\n",
        _pdf_text(20, 220, "LIGHTING LAYOUT - SCALE 1:100", size=9.0),
        # Horizontal circuit 1R/DB-GF-01: (50,100) -> (100,100) -> (150,100) = 100 mm = 10.0 m
        _pdf_circle(50, 100, 1.8),
        _pdf_text(50, 104, "D01", size=5.5),
        _pdf_circle(150, 100, 1.8),
        _pdf_text(150, 104, "D01", size=5.5),
        _pdf_line(50, 100, 100, 100),
        _pdf_line(100, 100, 150, 100),
        _pdf_text(62, 95, "1R/DB-GF-01", size=5.5),
        # Vertical circuit 1Y/DB-GF-01: (100,50) -> (100,100) -> (100,150) = 100 mm = 10.0 m (4 segments meet at (100,100))
        _pdf_circle(100, 50, 1.8),
        _pdf_text(104, 50, "D02", size=5.5),
        _pdf_circle(100, 150, 1.8),
        _pdf_text(104, 150, "D02", size=5.5),
        _pdf_line(100, 50, 100, 100),
        _pdf_line(100, 100, 100, 150),
        _pdf_text(103, 128, "1Y/DB-GF-01", size=5.5, deg=90.0),
    ]
    pdf_p = _write_flat_pdf(tmp_path / "X_Crossing_4Seg.pdf", 250.0, 250.0, "".join(s))
    ad = PDFAdapter([pdf_p])
    items, _, texts = ad.extract_entities()
    disc = analyze_flattened_electrical_pdf(
        items=items,
        texts=texts,
        style_signatures=ad.get_style_signatures(),
        unit_scale_to_m=0.100,
        force_active=True,
    )
    assert all(not c.is_ambiguous for c in disc.traced_circuits)
    by_tag = {(c.panel_id, c.circuit_no): c for c in disc.traced_circuits}
    assert ("DB-GF-01", "1 R") in by_tag and ("DB-GF-01", "1 Y") in by_tag
    assert abs(by_tag[("DB-GF-01", "1 R")].drawn_length_m - 10.0) <= 0.05
    assert abs(by_tag[("DB-GF-01", "1 Y")].drawn_length_m - 10.0) <= 0.05


def test_monochrome_black_normal_homerun_stub_never_merges_with_emergency_dashed(tmp_path: Path) -> None:
    """Regression #4: Monochrome BLACK Normal homerun stub touching a shared fixture MUST NOT merge Normal SOLID with Emergency DASHED."""
    from openqto.adapters.pdf_adapter import PDFAdapter

    s: list[str] = [
        "0 0 0 RG 0 0 0 rg 0.57 w\n",
        _pdf_text(20, 220, "LIGHTING LAYOUT - SCALE 1:100", size=9.0),
        # Shared fixture at (60,120) + Normal fixture at (106,120) + Emergency fixture at (60,120)->(60,34)
        _pdf_circle(60, 120, 1.8),
        _pdf_text(63, 123, "D01", size=5.5),
        _pdf_circle(106, 120, 1.8),
        _pdf_text(106, 124, "D01", size=5.5),
        _pdf_circle(60, 34, 1.8),
        _pdf_text(64, 34, "D02", size=5.5),
        # Normal SOLID circuit (4.6 m run + 6 mm BLACK filled homerun stub at shared fixture (60,120), short tag "1R")
        _pdf_line(60, 120, 106, 120),
        _pdf_line(54, 120, 60, 120),
        _pdf_triangle(52.5, 120, 180.0),
        _pdf_text(44, 124, "1R/DB-GF-01", size=5.5),
        # Emergency DASHED circuit (8.6 m exploded-dash) touching the same fixture (60,120)
        _pdf_exploded_dashed_polyline([(60, 120), (60, 34)], dash_mm=1.6, gap_mm=1.4),
        _pdf_text(63, 68, "1R/EDB-GF-01", size=5.5, deg=90.0),
        # Second monochrome shared fixture pair with UNQUALIFIED short tag "3R" (tests 1-edge guard without explicit DB!)
        _pdf_circle(160, 180, 1.8),
        _pdf_text(163, 183, "D01", size=5.5),
        _pdf_circle(206, 180, 1.8),
        _pdf_text(206, 184, "D01", size=5.5),
        _pdf_circle(160, 150, 1.8),
        _pdf_text(163, 150, "D02", size=5.5),
        _pdf_line(160, 180, 206, 180),
        _pdf_line(154, 180, 160, 180),
        _pdf_triangle(152.5, 180, 180.0),
        _pdf_text(147, 184, "3R", size=5.5),
        _pdf_exploded_dashed_polyline([(160, 180), (160, 150)], dash_mm=1.6, gap_mm=1.4),
        _pdf_text(163, 158, "3R/EDB-GF-01", size=5.5, deg=90.0),
        # Also verify an isolated 1-edge short (5 mm) dark emergency arrow stub on a DASHED-only fixture still attaches cleanly!
        _pdf_circle(160, 110, 1.8),
        _pdf_text(160, 114, "D03", size=5.5),
        _pdf_circle(200, 110, 1.8),
        _pdf_text(200, 114, "D03", size=5.5),
        _pdf_exploded_dashed_polyline([(160, 110), (200, 110)], dash_mm=1.6, gap_mm=1.4),
        _pdf_line(155, 110, 160, 110),
        _pdf_triangle(153.5, 110, 180.0),
        _pdf_text(145, 115, "2R/EDB-GF-01", size=5.5),
    ]
    pdf_p = _write_flat_pdf(tmp_path / "Monochrome_Shared_Fixture.pdf", 250.0, 250.0, "".join(s))
    ad = PDFAdapter([pdf_p])
    items, _, texts = ad.extract_entities()
    disc = analyze_flattened_electrical_pdf(
        items=items,
        texts=texts,
        style_signatures=ad.get_style_signatures(),
        unit_scale_to_m=0.100,
        force_active=True,
    )
    assert all(not c.is_ambiguous for c in disc.traced_circuits)
    by_tag = {(c.panel_id, c.circuit_no): c for c in disc.traced_circuits}
    assert ("DB-GF-01", "1 R") in by_tag
    assert ("EDB-GF-01", "1 R") in by_tag
    assert ("EDB-GF-01", "2 R") in by_tag
    assert ("EDB-GF-01", "3 R") in by_tag
    assert any(c.circuit_no == "3 R" and c.wire_style == "SOLID" for c in disc.traced_circuits)
    assert by_tag[("DB-GF-01", "1 R")].wire_style == "SOLID"
    assert by_tag[("EDB-GF-01", "1 R")].wire_style == "DASHED"
    assert abs(by_tag[("DB-GF-01", "1 R")].drawn_length_m - 5.20) <= 0.15
    assert abs(by_tag[("EDB-GF-01", "1 R")].drawn_length_m - 8.60) <= 0.15
    assert by_tag[("EDB-GF-01", "2 R")].has_homerun_arrow is True


def test_compact_text_stream_preserves_cross_chunk_ctm_and_embedded_et_string(tmp_path: Path) -> None:
    """Regression #5: Compact BT..ET projector preserves cross-chunk cm CTM and never truncates on string literal 'ET'."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=200.0 * MM_TO_PT, height=200.0 * MM_TO_PT)
    font_ref = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})})

    # Chunk 1: CTM transform with NO BT and 0 q/Q
    s1 = DecodedStreamObject()
    s1.set_data(b"0.5 0 0 0.5 100 100 cm\n")
    # Chunk 2: BT..ET block containing string literal "ET", escaped parens, and nested parens
    s2 = DecodedStreamObject()
    s2.set_data(
        b"BT /F1 10 Tf 20 20 Td (PANEL ET 01) Tj 0 -15 Td (3B/EDB-GF-02) Tj "
        b"0 -15 Td (A (ET) \\) q) Tj ET\n"
    )
    page[NameObject("/Contents")] = ArrayObject([writer._add_object(s1), writer._add_object(s2)])
    pdf_p = tmp_path / "CrossChunk_CTM_ET.pdf"
    with pdf_p.open("wb") as fh:
        writer.write(fh)

    reader = PdfReader(str(pdf_p))
    cb = tuple(float(x) for x in reader.pages[0].cropbox)
    full_spans = _extract_spans_pypdf_fallback(reader, 1, cb, 1.0, 0)
    compact_bytes = _extract_compact_text_stream_bytes(reader.pages[0])
    compact_spans = _extract_spans_pypdf_fallback(reader, 1, cb, 1.0, 0, compact_stream_bytes=compact_bytes)

    assert len(full_spans) == len(compact_spans) == 3
    for fs, cs in zip(full_spans, compact_spans, strict=True):
        assert fs.text == cs.text
        assert abs(fs.x0_mm - cs.x0_mm) < 0.01
        assert abs(fs.y0_mm - cs.y0_mm) < 0.01
    texts = [s.text for s in compact_spans]
    assert "PANEL ET 01" in texts
    assert "3B/EDB-GF-02" in texts
    assert "A (ET) ) q" in texts


def test_cli_separate_sheet_spec_rtl_localizes_phase2b_boq_rows(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Regression #6: Canonical CLI --sheet-spec with rtl:true (absent from mapping.json) localizes all Phase 2B BOQ rows."""
    pkt = _build_calibrated_multi_wing_flattened_packet(tmp_path)
    out_dir = tmp_path / "QTO_SepSpec_AR"
    work_dir = out_dir / ".openqto_work"
    work_dir.mkdir(parents=True)
    insp_p = work_dir / "inspection.json"
    map_p = work_dir / "mapping.json"
    spec_p = work_dir / "ar_spec.json"

    assert cli_main(["inspect", str(pkt["plan"]), "--ref", str(pkt["db"]), "--ref", str(pkt["legend"]), "-o", str(insp_p)]) == 0
    _ = capsys.readouterr()
    insp = json.loads(insp_p.read_text(encoding="utf-8"))
    disps = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}

    # Explicitly OMIT sheet_spec from mapping.json and pass it strictly via --sheet-spec
    map_p.write_text(
        json.dumps(
            {
                "inspection_id": insp["inspection_id"],
                "source_sha256": insp["source_sha256"],
                "reference_sha256s": [rf["sha256"] for rf in insp["reference_files"]],
                "unit_scale_to_m": 0.100,
                "mom_standard": "POMI",
                "coding_system": "CSI_MASTERFORMAT",
                "electrical_system_split": True,
                "approval": {"status": "APPROVED", "mode": "STRICT_EITL", "authorized_by": "QS", "confirmation_statement": "OK"},
                "flattened_pdf_electrical": {
                    "enabled": True,
                    "gallery_confirmed": True,
                    "zone_db_bindings": {"ZONE_1": "DB-GF-01", "ZONE_2": "DB-GF-02"},
                    "auto_emit_symbol_counts": True,
                    "auto_emit_traced_circuits": True,
                },
                "dispositions": disps,
            }
        ),
        encoding="utf-8",
    )
    spec_p.write_text(
        json.dumps({"rtl": True, "sheet_title": "حصر_الكهرباء", "banner_title": "حصر الإنارة"}, ensure_ascii=False),
        encoding="utf-8",
    )
    assert cli_main(
        [
            "calculate",
            str(pkt["plan"]),
            "--ref",
            str(pkt["db"]),
            "--ref",
            str(pkt["legend"]),
            "--inspection",
            str(insp_p),
            "--mapping",
            str(map_p),
            "--sheet-spec",
            str(spec_p),
            "--out-dir",
            str(out_dir),
        ]
    ) == 0
    _ = capsys.readouterr()

    qto_res = json.loads((work_dir / "qto_result.json").read_text(encoding="utf-8"))
    p2b_groups = [g for g in qto_res["groups"] if (g.get("metadata") or {}).get("phase2b_auto_group")]
    assert len(p2b_groups) >= 8
    for g in p2b_groups:
        assert g["discipline"] == "أعمال كهربائية", f"Unlocalized discipline: {g}"
        assert g["location_storey"] != "Main Level", f"Unlocalized location: {g}"
        assert re.search(r"[\u0600-\u06FF]", g["title"]), f"Unlocalized Phase 2B title: {g['title']}"
        assert re.search(r"[\u0600-\u06FF]", g["dimension_source"]), f"Unlocalized dim source: {g['dimension_source']}"
        assert re.search(r"[\u0600-\u06FF]", g["decision_source"]), f"Unlocalized dec source: {g['decision_source']}"


def test_outlined_text_zero_bt_pdf_skips_pypdf_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression #8: Pure-vector 0-BT CAD PDF under 6 MB MUST skip _extract_spans_pypdf_fallback (call_count == 0)."""
    import openqto.pdf_text as pdf_text_mod

    vec_stream = "0 0 0 RG 0.5 w\n" + "".join(_pdf_line(10.0, 10.0 + i * 2.0, 150.0, 10.0 + i * 2.0) for i in range(40))
    pdf_p = _write_flat_pdf(tmp_path / "PureVector_NoText.pdf", 200.0, 200.0, vec_stream)
    reader = PdfReader(str(pdf_p))
    cb = tuple(float(x) for x in reader.pages[0].cropbox)

    call_count = 0
    orig_fn = pdf_text_mod._extract_spans_pypdf_fallback

    def _spy(*args: object, **kwargs: object) -> list[object]:
        nonlocal call_count
        call_count += 1
        return orig_fn(*args, **kwargs)  # type: ignore[arg-type,return-value]

    monkeypatch.setattr(pdf_text_mod, "_extract_spans_pypdf_fallback", _spy)
    spans, decoded, _ = extract_pdf_page_texts(pdf_p, reader, 1, cb, 1.0, 0)
    assert spans == []
    assert decoded == []
    assert call_count == 0


def test_db_family_key_never_collides_distinct_normal_dbs() -> None:
    """Regression #9: Distinct Normal DBs sharing a trailing digit (DB-N-01 vs DB-S-01) stay separate zones."""
    from openqto._geom_compat import LineString
    from openqto.intelligence import DecodedTextEntity

    assert _db_family_key("DB-N-01") != _db_family_key("DB-S-01")
    assert _db_family_key("DB-N-01") == _db_family_key("EDB-N-01")
    assert _db_family_key("DB-GF-01") == _db_family_key("EDB-GF-01")
    assert _db_family_key("DB-1") == _db_family_key("CBS-01")

    texts = [
        DecodedTextEntity(
            handle="T1", layer="PDF_TEXT", text="DB-N-01", x=60.0, y=150.0, height=3.0,
            is_readable=True, is_arabic=False, encoding_method="test",
        ),
        DecodedTextEntity(
            handle="T2", layer="PDF_TEXT", text="DB-S-01", x=260.0, y=150.0, height=3.0,
            is_readable=True, is_arabic=False, encoding_method="test",
        ),
    ]
    divider = LineString([(160.0, 20.0), (160.0, 260.0)])
    zones, seeds = detect_db_zones(texts, [divider])
    assert len(zones) == 2
    norm_dbs = {z.proposed_normal_db for z in zones}
    assert norm_dbs == {"DB-N-01", "DB-S-01"}

    # Short tag in North wing without engineer confirmation MUST NOT fire SINGLE_DB_INFERRED!
    pid, zid, status = resolve_short_tag_zone_binding((80.0, 120.0), "SOLID", zones, seeds, [divider])
    assert pid == ""
    assert zid != ""
    assert status == "ZONE_PROPOSED_UNCONFIRMED"

    # Also verify two distinct Normal panels that normalize similarly (DB-1 vs NDB-1) never merge into one zone
    texts_same = [
        DecodedTextEntity(
            handle="T3", layer="PDF_TEXT", text="DB-1", x=60.0, y=150.0, height=3.0,
            is_readable=True, is_arabic=False, encoding_method="test",
        ),
        DecodedTextEntity(
            handle="T4", layer="PDF_TEXT", text="NDB-1", x=260.0, y=150.0, height=3.0,
            is_readable=True, is_arabic=False, encoding_method="test",
        ),
    ]
    zones_same, _ = detect_db_zones(texts_same, [divider])
    assert len(zones_same) == 2
    assert {z.proposed_normal_db for z in zones_same} == {"DB-1", "NDB-1"}


def test_paginated_visual_gallery_and_arabic_compound_mixing_localization(tmp_path: Path) -> None:
    """Regressions QA-02 & QA-05: gallery paginates >16 clusters with 0 hidden tiles; Arabic mixing strings fully localized."""
    from openqto.electrical_pdf import (
        DiscoveredSymbolCluster,
        DiscoveredSymbolInstance,
        FlattenedElectricalDiscoveryResult,
        SymbolDescriptor,
    )
    from openqto.excel_renderer import _localize_electrical_system
    from openqto.visualizer import render_flattened_electrical_proofs

    assert _localize_electrical_system("Normal (SOLID) on Emergency", is_rtl=True) == "عادي (متصل) على طوارئ"
    assert _localize_electrical_system("Emergency (DASHED) on Normal", is_rtl=True) == "طوارئ (متقطع) على عادي"
    assert _localize_electrical_system("CBS on Emergency", is_rtl=True) == "بطارية مركزية (CBS) على طوارئ"

    desc = SymbolDescriptor(4.0, 4.0, 1.0, 1, 1, 12.0, 12.0, 0.05, 0.2, False, False, 0.0)
    clusters = []
    instances = []
    for k in range(1, 21):
        cid = f"SYM_U{k:02d}"
        iid = f"SYMI_{k:04d}"
        clusters.append(
            DiscoveredSymbolCluster(
                cluster_id=cid,
                cluster_no=k,
                label=f"Untagged Fixture ({cid})",
                type_code="",
                count=2,
                is_switch=False,
                is_panel=False,
                discovery_mode="VISUAL_GALLERY",
                representative_descriptor=desc,
                instance_ids=[iid],
            )
        )
        instances.append(
            DiscoveredSymbolInstance(
                instance_id=iid,
                cluster_id=cid,
                label=f"Untagged Fixture ({cid})",
                type_code="",
                is_switch=False,
                is_panel=False,
                centroid_mm=(k * 10.0, 20.0),
                bbox_mm=(k * 10.0 - 2.0, 18.0, k * 10.0 + 2.0, 22.0),
                rotation_deg=0.0,
                descriptor=desc,
                item_handles=[],
            )
        )
    disc = FlattenedElectricalDiscoveryResult(
        active=True,
        discovery_mode="VISUAL_GALLERY",
        unit_scale_to_m=0.100,
        symbol_clusters=clusters,
        symbol_instances=instances,
    )
    imgs = render_flattened_electrical_proofs(all_items=[], discovery=disc, unit_scale_to_m=0.100, out_dir=tmp_path)
    assert "symbol_gallery" in imgs and Path(imgs["symbol_gallery"]).is_file()
    assert "symbol_gallery_p2" in imgs and Path(imgs["symbol_gallery_p2"]).is_file()
