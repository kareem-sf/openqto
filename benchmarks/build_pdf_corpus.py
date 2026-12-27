#!/usr/bin/env python3
"""Builds and verifies the 48-file Multi-Type PDF QTO Corpus partitioned strictly into dev/, blind_s1/, and blind_s2/.

Strict Zero-Leakage Protocol:
- Real-world public PDFs are assigned to dev (10), blind_s1 (7), and blind_s2 (7) from metadata BEFORE download.
- Calibrated exact ground-truth PDFs (8 per split) use completely disjoint building archetypes, scales, room counts,
  dimensions, languages, styles, and degradation seeds across dev, blind_s1, and blind_s2.
- All libraries used are 100% permissive (pypdf BSD-3-Clause, reportlab BSD, pypdfium2 BSD/Apache-2.0,
  Pillow MIT-CMU, numpy BSD, matplotlib PSF, opencv-python-headless Apache-2.0).
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import matplotlib
import numpy as np
import pypdfium2 as pdfium
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
    RectangleObject,
    TextStringObject,
)
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as rl_canvas

matplotlib.use("Agg")
from matplotlib.textpath import TextPath

HERE = Path(__file__).resolve().parent
MANIFEST_PATH = HERE / "pdf_corpus_manifest.json"
CORPUS_ROOT = HERE / "corpus" / "pdf"

MM_TO_PT = 72.0 / 25.4
PT_TO_MM = 25.4 / 72.0
FT_TO_M = 0.3048
IN_TO_M = 0.0254

ARABIC_FONT_CANDIDATES = [
    Path("/usr/share/fonts/noto/NotoSansArabic-Regular.ttf"),
    Path("/home/kareem/.local/share/fonts/IBMPlexSansArabic-Regular.ttf"),
    Path("/usr/share/fonts/noto/NotoNaskhArabicUI-Regular.ttf"),
]
LATIN_FONT_CANDIDATES = [
    Path("/usr/share/fonts/TTF/DejaVuSans.ttf"),
    Path("/usr/share/fonts/dejavu/DejaVuSans.ttf"),
    Path("/usr/share/fonts/noto/NotoSans-Regular.ttf"),
    Path("/usr/share/fonts/liberation/LiberationSans-Regular.ttf"),
]

_FONTS_REGISTERED = False
_ARABIC_FONT_NAME = "Helvetica"
_ARABIC_FONT_PATH: Path | None = None
_LATIN_FONT_PATH: Path | None = None


def _ensure_fonts() -> None:
    global _FONTS_REGISTERED, _ARABIC_FONT_NAME, _ARABIC_FONT_PATH, _LATIN_FONT_PATH
    if _FONTS_REGISTERED:
        return
    for p in ARABIC_FONT_CANDIDATES:
        if p.exists():
            pdfmetrics.registerFont(TTFont("OpenQTOArabic", str(p)))
            _ARABIC_FONT_NAME = "OpenQTOArabic"
            _ARABIC_FONT_PATH = p
            break
    for p in LATIN_FONT_CANDIDATES:
        if p.exists():
            _LATIN_FONT_PATH = p
            break
    _FONTS_REGISTERED = True


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _verify_pdf_magic(path: Path) -> bool:
    if not path.exists() or path.stat().st_size < 100:
        return False
    with path.open("rb") as f:
        head = f.read(16)
    return b"%PDF-" in head


def _pdf_arc_bezier_ops(cx: float, cy: float, r: float, a0_deg: float, a1_deg: float) -> list[str]:
    """Emits exact cubic Bezier PDF path ops approximating a circular arc split into <= 90 deg segments."""
    ops: list[str] = []
    sweep = a1_deg - a0_deg
    n_seg = max(1, math.ceil(abs(sweep) / 90.0))
    step = math.radians(sweep / n_seg)
    a_start = math.radians(a0_deg)
    x0 = cx + r * math.cos(a_start)
    y0 = cy + r * math.sin(a_start)
    ops.append(f"{x0:.4f} {y0:.4f} m")
    for i in range(n_seg):
        t0 = a_start + i * step
        t1 = t0 + step
        k = (4.0 / 3.0) * math.tan((t1 - t0) / 4.0)
        p0x, p0y = cx + r * math.cos(t0), cy + r * math.sin(t0)
        p3x, p3y = cx + r * math.cos(t1), cy + r * math.sin(t1)
        p1x, p1y = p0x - k * r * math.sin(t0), p0y + k * r * math.cos(t0)
        p2x, p2y = p3x + k * r * math.sin(t1), p3y - k * r * math.cos(t1)
        ops.append(f"{p1x:.4f} {p1y:.4f} {p2x:.4f} {p2y:.4f} {p3x:.4f} {p3y:.4f} c")
    return ops


def _make_text_overlay_pdf(
    page_w_pt: float,
    page_h_pt: float,
    text_items: list[dict[str, Any]],
    user_unit: float = 1.0,
) -> bytes:
    """Builds a clean vector text overlay PDF using ReportLab with embedded Arabic + Latin fonts."""
    _ensure_fonts()
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=(page_w_pt, page_h_pt))
    for item in text_items:
        txt = str(item["text"])
        x = float(item["x"]) / user_unit
        y = float(item["y"]) / user_unit
        size = float(item.get("size", 8.0)) / user_unit
        is_ar = any("\u0600" <= ch <= "\u06ff" or "\ufb50" <= ch <= "\ufeff" for ch in txt)
        font_name = _ARABIC_FONT_NAME if is_ar else item.get("font", "Helvetica")
        rgb = item.get("rgb", (0.1, 0.1, 0.1))
        c.setFillColorRGB(*rgb)
        c.setFont(font_name, max(2.0, size))
        rot = float(item.get("rotate", 0.0))
        if abs(rot) > 1e-3:
            c.saveState()
            c.translate(x, y)
            c.rotate(rot)
            c.drawString(0, 0, txt)
            c.restoreState()
        else:
            c.drawString(x, y, txt)
    c.showPage()
    c.save()
    return buf.getvalue()


def _write_vector_pdf_with_ocgs(
    out_path: Path,
    page_w_mm: float,
    page_h_mm: float,
    layer_streams: dict[str, list[str]],
    text_items: list[dict[str, Any]],
    *,
    emit_ocgs: bool = True,
    user_unit: float = 1.0,
    crop_margin_mm: tuple[float, float, float, float] | None = None,
    rotate_deg: int = 0,
) -> None:
    """Writes a compliant ISO 32000-1 PDF with optional /OCProperties OCG layers, UserUnit, CropBox, and Rotate."""
    page_w_u = (page_w_mm * MM_TO_PT) / user_unit
    page_h_u = (page_h_mm * MM_TO_PT) / user_unit

    writer = PdfWriter()
    page = writer.add_blank_page(width=page_w_u, height=page_h_u)
    if abs(user_unit - 1.0) > 1e-6:
        page[NameObject("/UserUnit")] = FloatObject(user_unit)

    if crop_margin_mm is not None:
        ml, mb, mr, mt = crop_margin_mm
        page[NameObject("/CropBox")] = RectangleObject(
            [
                (ml * MM_TO_PT) / user_unit,
                (mb * MM_TO_PT) / user_unit,
                ((page_w_mm - mr) * MM_TO_PT) / user_unit,
                ((page_h_mm - mt) * MM_TO_PT) / user_unit,
            ]
        )

    ocg_refs: list[Any] = []
    props_dict = DictionaryObject()
    stream_lines: list[str] = []

    if abs(user_unit - 1.0) > 1e-6:
        # Incoming coordinates are in standard PDF points; scale by 1/user_unit into UserUnit space
        s = 1.0 / user_unit
        stream_lines.append(f"q {s:.8f} 0 0 {s:.8f} 0 0 cm")
    else:
        stream_lines.append("q")

    for idx, (layer_name, ops) in enumerate(layer_streams.items()):
        if emit_ocgs:
            ocg_obj = DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/OCG"),
                    NameObject("/Name"): TextStringObject(layer_name),
                }
            )
            ocg_ref = writer._add_object(ocg_obj)
            ocg_refs.append(ocg_ref)
            res_key = f"/OC{idx}"
            props_dict[NameObject(res_key)] = ocg_ref
            stream_lines.append(f"/OC {res_key} BDC")
        stream_lines.extend(ops)
        if emit_ocgs:
            stream_lines.append("EMC")

    stream_lines.append("Q")
    vec_stream = DecodedStreamObject()
    vec_stream.set_data("\n".join(stream_lines).encode("latin-1"))
    vec_ref = writer._add_object(vec_stream)

    if emit_ocgs and ocg_refs:
        resources = page.get("/Resources")
        if resources is None:
            resources = DictionaryObject()
            page[NameObject("/Resources")] = resources
        resources[NameObject("/Properties")] = props_dict
        oc_props = DictionaryObject(
            {
                NameObject("/OCGs"): ArrayObject(ocg_refs),
                NameObject("/D"): DictionaryObject(
                    {
                        NameObject("/BaseState"): NameObject("/ON"),
                        NameObject("/Order"): ArrayObject(ocg_refs),
                    }
                ),
            }
        )
        writer._root_object[NameObject("/OCProperties")] = oc_props

    page[NameObject("/Contents")] = vec_ref

    if text_items:
        txt_bytes = _make_text_overlay_pdf(page_w_u, page_h_u, text_items, user_unit=user_unit)
        txt_reader = PdfReader(io.BytesIO(txt_bytes))
        page.merge_page(txt_reader.pages[0])

    if rotate_deg in (90, 180, 270):
        page[NameObject("/Rotate")] = NumberObject(rotate_deg)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("wb") as f:
        writer.write(f)


def _line_op(x1: float, y1: float, x2: float, y2: float) -> str:
    return f"{x1:.4f} {y1:.4f} m {x2:.4f} {y2:.4f} l S"


def _rect_stroke_op(x: float, y: float, w: float, h: float) -> str:
    return f"{x:.4f} {y:.4f} {w:.4f} {h:.4f} re S"


def _rect_fill_op(x: float, y: float, w: float, h: float) -> str:
    return f"{x:.4f} {y:.4f} {w:.4f} {h:.4f} re f"


def _poly_op(pts: list[tuple[float, float]], *, fill: bool = False, stroke: bool = True) -> str:
    parts = [f"{pts[0][0]:.4f} {pts[0][1]:.4f} m"]
    for px, py in pts[1:]:
        parts.append(f"{px:.4f} {py:.4f} l")
    parts.append("h")
    if fill and stroke:
        parts.append("B")
    elif fill:
        parts.append("f")
    else:
        parts.append("S")
    return " ".join(parts)


def _outlined_text_ops(text: str, x_pt: float, y_pt: float, size_pt: float) -> list[str]:
    """Converts text string into stroked/filled vector paths (0 PDF text operators, simulating SHX/outlined CAD text)."""
    tp = TextPath((0, 0), text, size=size_pt)
    ops: list[str] = ["q 0.08 0.08 0.08 rg"]
    verts = tp.vertices
    codes = tp.codes
    if codes is None:
        return []
    i = 0
    while i < len(codes):
        code = int(codes[i])
        if code == 1:  # MOVETO
            ops.append(f"{x_pt + verts[i][0]:.3f} {y_pt + verts[i][1]:.3f} m")
            i += 1
        elif code == 2:  # LINETO
            ops.append(f"{x_pt + verts[i][0]:.3f} {y_pt + verts[i][1]:.3f} l")
            i += 1
        elif code == 3:  # CURVE3 (quadratic -> cubic)
            x0, y0 = x_pt + verts[i - 1][0], y_pt + verts[i - 1][1]
            cx, cy = x_pt + verts[i][0], y_pt + verts[i][1]
            x2, y2 = x_pt + verts[i + 1][0], y_pt + verts[i + 1][1]
            c1x, c1y = x0 + (2.0 / 3.0) * (cx - x0), y0 + (2.0 / 3.0) * (cy - y0)
            c2x, c2y = x2 + (2.0 / 3.0) * (cx - x2), y2 + (2.0 / 3.0) * (cy - y2)
            ops.append(f"{c1x:.3f} {c1y:.3f} {c2x:.3f} {c2y:.3f} {x2:.3f} {y2:.3f} c")
            i += 2
        elif code == 4:  # CURVE4
            c1x, c1y = x_pt + verts[i][0], y_pt + verts[i][1]
            c2x, c2y = x_pt + verts[i + 1][0], y_pt + verts[i + 1][1]
            ex, ey = x_pt + verts[i + 2][0], y_pt + verts[i + 2][1]
            ops.append(f"{c1x:.3f} {c1y:.3f} {c2x:.3f} {c2y:.3f} {ex:.3f} {ey:.3f} c")
            i += 3
        elif code == 79:  # CLOSEPOLY
            ops.append("h")
            i += 1
        else:
            i += 1
    ops.append("f* Q")
    return ops


def _render_schedule_png(rows: list[list[str]], title: str) -> Image.Image:
    """Renders a crisp raster PNG door/window schedule to embed inside Hybrid PDFs."""
    w, h = 640, 60 + len(rows) * 44
    img = Image.new("RGB", (w, h), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    font_b = ImageFont.load_default(size=18)
    font_r = ImageFont.load_default(size=16)
    if _LATIN_FONT_PATH and _LATIN_FONT_PATH.exists():
        font_b = ImageFont.truetype(str(_LATIN_FONT_PATH), 18)
        font_r = ImageFont.truetype(str(_LATIN_FONT_PATH), 16)
    draw.text((16, 12), title, fill=(15, 23, 42), font=font_b)
    y0 = 48
    n_cols = len(rows[0])
    col_w = (w - 32) // n_cols
    for r_idx, r_vals in enumerate(rows):
        ry = y0 + r_idx * 42
        bg = (241, 245, 249) if r_idx == 0 else (255, 255, 255)
        draw.rectangle([16, ry, 16 + col_w * n_cols, ry + 42], fill=bg, outline=(30, 41, 59), width=2)
        for c_idx, val in enumerate(r_vals):
            cx = 16 + c_idx * col_w
            draw.line([(cx, ry), (cx, ry + 42)], fill=(30, 41, 59), width=2)
            draw.text((cx + 10, ry + 11), val, fill=(15, 23, 42), font=font_b if r_idx == 0 else font_r)
    return img


@dataclass
class SplitSpec:
    split: str
    prefix: str
    # Archetype 1: OCG Metric Arabic+English
    ocg_w_m: float
    ocg_h_m: float
    ocg_wall_thk_m: float
    ocg_scale_den: int
    ocg_arc_r_m: float
    ocg_col_size_m: float
    ocg_col_count: int
    ocg_storey_h_m: float
    ocg_rooms: list[tuple[str, float, float, float, float]]
    ocg_overlap_extra_m: float
    # Archetype 2: Flattened Style-Cluster Vector
    flat_w_m: float
    flat_h_m: float
    flat_scale_den: int
    flat_mep_len_m: float
    flat_col_count: int
    flat_col_size_m: float
    # Archetype 3: Imperial + UserUnit + CropBox + Rotate
    imp_w_ft: float
    imp_h_ft: float
    imp_scale_label: str
    imp_scale_den: int
    imp_user_unit: float
    imp_rotate: int
    imp_crop_margin_mm: tuple[float, float, float, float] | None
    # Archetype 4: Paper Reduction Trap
    trap_w_m: float
    trap_h_m: float
    trap_stated_scale_den: int
    trap_reduction_factor: float
    trap_cause: str
    # Archetype 5: Hybrid Outlined Text + Raster Schedule
    hyb_w_m: float
    hyb_h_m: float
    hyb_scale_den: int
    hyb_openings: list[tuple[str, float, float, int]]
    # Archetype 6: Scanned Blueprint
    scan_w_m: float
    scan_h_m: float
    scan_wall_thk_m: float
    scan_scale_den: int
    scan_bar_m: float
    scan_dpi: int
    scan_skew_deg: float
    scan_style: str  # "monochrome", "sepia_stamp", "cyanotype"
    scan_seed: int
    # Archetype 7: Multi-Page Packet
    mp_w_m: float
    mp_h_m: float
    mp_fnd_scale_den: int
    mp_plan_scale_den: int
    mp_typical_mult: int
    mp_footing_size_m: float
    mp_footing_count: int
    mp_storey_h_m: float
    # Archetype 8: Quarantine Trap
    quar_kind: str  # "low_dpi_uncalibrated", "nts_contradictory", "occluded_uncalibrated"


SPLIT_SPECS: list[SplitSpec] = [
    SplitSpec(
        split="dev",
        prefix="D_C",
        ocg_w_m=12.0,
        ocg_h_m=10.0,
        ocg_wall_thk_m=0.20,
        ocg_scale_den=100,
        ocg_arc_r_m=2.0,
        ocg_col_size_m=0.40,
        ocg_col_count=6,
        ocg_storey_h_m=3.40,
        ocg_rooms=[
            ("غرفة استقبال 101", 0.0, 0.0, 6.0, 5.0),
            ("مطبخ رئيسي 102", 6.0, 0.0, 6.0, 5.0),
            ("غرفة نوم 103", 0.0, 5.0, 6.0, 5.0),
        ],
        ocg_overlap_extra_m=5.0,
        flat_w_m=14.0,
        flat_h_m=9.0,
        flat_scale_den=100,
        flat_mep_len_m=22.0,
        flat_col_count=6,
        flat_col_size_m=0.40,
        imp_w_ft=40.0,
        imp_h_ft=30.0,
        imp_scale_label='1/4" = 1\'-0"',
        imp_scale_den=48,
        imp_user_unit=1.0,
        imp_rotate=0,
        imp_crop_margin_mm=(10.0, 10.0, 10.0, 10.0),
        trap_w_m=16.0,
        trap_h_m=10.0,
        trap_stated_scale_den=100,
        trap_reduction_factor=0.50,
        trap_cause="A1_TO_A3_50PCT_REDUCTION",
        hyb_w_m=12.0,
        hyb_h_m=8.0,
        hyb_scale_den=100,
        hyb_openings=[("D1", 1.00, 2.20, 2), ("W1", 1.50, 1.20, 3)],
        scan_w_m=12.0,
        scan_h_m=8.0,
        scan_wall_thk_m=0.25,
        scan_scale_den=100,
        scan_bar_m=5.0,
        scan_dpi=240,
        scan_skew_deg=1.8,
        scan_style="monochrome",
        scan_seed=101,
        mp_w_m=12.0,
        mp_h_m=9.0,
        mp_fnd_scale_den=100,
        mp_plan_scale_den=100,
        mp_typical_mult=3,
        mp_footing_size_m=1.50,
        mp_footing_count=6,
        mp_storey_h_m=3.20,
        quar_kind="low_dpi_uncalibrated",
    ),
    SplitSpec(
        split="blind_s1",
        prefix="B1_C",
        ocg_w_m=16.0,
        ocg_h_m=11.0,
        ocg_wall_thk_m=0.25,
        ocg_scale_den=50,
        ocg_arc_r_m=2.5,
        ocg_col_size_m=0.45,
        ocg_col_count=8,
        ocg_storey_h_m=3.60,
        ocg_rooms=[
            ("عيادة فحص 201", 0.0, 0.0, 8.0, 5.5),
            ("استقبال المرضى 202", 8.0, 0.0, 8.0, 5.5),
            ("معمل تحاليل 203", 0.0, 5.5, 8.0, 5.5),
            ("غرفة تعقيم 204", 8.0, 5.5, 8.0, 5.5),
        ],
        ocg_overlap_extra_m=6.5,
        flat_w_m=15.0,
        flat_h_m=10.0,
        flat_scale_den=50,
        flat_mep_len_m=27.5,
        flat_col_count=8,
        flat_col_size_m=0.35,
        imp_w_ft=56.5,
        imp_h_ft=32.0,
        imp_scale_label='1/4" = 1\'-0"',
        imp_scale_den=48,
        imp_user_unit=1.0,
        imp_rotate=90,
        imp_crop_margin_mm=(15.0, 12.0, 15.0, 12.0),
        trap_w_m=18.0,
        trap_h_m=12.0,
        trap_stated_scale_den=50,
        trap_reduction_factor=0.7071,
        trap_cause="A1_TO_A2_71PCT_REDUCTION",
        hyb_w_m=15.0,
        hyb_h_m=9.0,
        hyb_scale_den=100,
        hyb_openings=[("D2", 0.90, 2.10, 3), ("W2", 1.80, 1.40, 4)],
        scan_w_m=14.0,
        scan_h_m=9.0,
        scan_wall_thk_m=0.25,
        scan_scale_den=100,
        scan_bar_m=10.0,
        scan_dpi=200,
        scan_skew_deg=-2.4,
        scan_style="sepia_stamp",
        scan_seed=202,
        mp_w_m=15.0,
        mp_h_m=10.0,
        mp_fnd_scale_den=50,
        mp_plan_scale_den=100,
        mp_typical_mult=4,
        mp_footing_size_m=1.80,
        mp_footing_count=8,
        mp_storey_h_m=3.50,
        quar_kind="nts_contradictory",
    ),
    SplitSpec(
        split="blind_s2",
        prefix="B2_C",
        ocg_w_m=18.0,
        ocg_h_m=12.0,
        ocg_wall_thk_m=0.30,
        ocg_scale_den=100,
        ocg_arc_r_m=3.0,
        ocg_col_size_m=0.50,
        ocg_col_count=9,
        ocg_storey_h_m=3.80,
        ocg_rooms=[
            ("صالة عرض 301", 0.0, 0.0, 9.0, 6.0),
            ("مكتب إدارة 302", 9.0, 0.0, 9.0, 6.0),
            ("مخزن بضائع 303", 0.0, 6.0, 6.0, 6.0),
            ("غرفة خدمات 304", 6.0, 6.0, 6.0, 6.0),
            ("مدخل رئيسي 305", 12.0, 6.0, 6.0, 6.0),
        ],
        ocg_overlap_extra_m=7.5,
        flat_w_m=20.0,
        flat_h_m=12.0,
        flat_scale_den=200,
        flat_mep_len_m=34.0,
        flat_col_count=9,
        flat_col_size_m=0.50,
        imp_w_ft=80.0,
        imp_h_ft=48.0,
        imp_scale_label='1/8" = 1\'-0"',
        imp_scale_den=96,
        imp_user_unit=2.0,
        imp_rotate=270,
        imp_crop_margin_mm=(12.0, 14.0, 12.0, 14.0),
        trap_w_m=22.0,
        trap_h_m=14.0,
        trap_stated_scale_den=100,
        trap_reduction_factor=0.945,
        trap_cause="FIT_TO_PAGE_94_5PCT_SHRINK",
        hyb_w_m=16.0,
        hyb_h_m=10.0,
        hyb_scale_den=100,
        hyb_openings=[("D3", 1.20, 2.40, 2), ("W3", 2.00, 1.50, 4)],
        scan_w_m=10.0,
        scan_h_m=8.0,
        scan_wall_thk_m=0.20,
        scan_scale_den=100,
        scan_bar_m=6.0,
        scan_dpi=220,
        scan_skew_deg=1.5,
        scan_style="cyanotype",
        scan_seed=303,
        mp_w_m=16.0,
        mp_h_m=11.0,
        mp_fnd_scale_den=50,
        mp_plan_scale_den=100,
        mp_typical_mult=5,
        mp_footing_size_m=2.00,
        mp_footing_count=9,
        mp_storey_h_m=3.30,
        quar_kind="occluded_uncalibrated",
    ),
]


def _build_archetype_01_ocg_vector(spec: SplitSpec, cal_dir: Path, gt_dir: Path) -> dict[str, Any]:
    """True Vector CAD PDF with native /OCProperties OCG layers, Bezier arch, Arabic+English text, and traps."""
    scale_den = spec.ocg_scale_den
    m_to_pt = (1000.0 / scale_den) * MM_TO_PT
    w_m, h_m, thk = spec.ocg_w_m, spec.ocg_h_m, spec.ocg_wall_thk_m
    page_w_mm = max(297.0, (w_m * 1000.0 / scale_den) + 140.0)
    page_h_mm = max(210.0, (h_m * 1000.0 / scale_den) + 100.0)
    ox = 35.0 * MM_TO_PT
    oy = 40.0 * MM_TO_PT

    def pt(xm: float, ym: float) -> tuple[float, float]:
        return (ox + xm * m_to_pt, oy + ym * m_to_pt)

    layers: dict[str, list[str]] = {
        "A-BORDER": [
            "0.2 0.2 0.2 RG 0.8 w",
            _rect_stroke_op(8 * MM_TO_PT, 8 * MM_TO_PT, (page_w_mm - 16) * MM_TO_PT, (page_h_mm - 16) * MM_TO_PT),
        ],
        "S-GRID": ["0.55 0.55 0.55 RG 0.35 w [4 2] 0 d"],
        "A-WALL-200": ["0.08 0.08 0.08 RG 1.1 w [] 0 d"],
        "S-COLS": ["0.75 0.12 0.12 RG 0.90 0.82 0.82 rg 0.8 w [] 0 d"],
        "A-FLOOR": ["0.10 0.45 0.25 RG 0.86 0.94 0.88 rg 0.6 w [] 0 d"],
        "A-CURVE": ["0.45 0.10 0.65 RG 1.0 w [] 0 d"],
        "A-DIMS": ["0.15 0.30 0.65 RG 0.45 w [] 0 d"],
        "A-SCHED": ["0.15 0.15 0.15 RG 0.5 w [] 0 d"],
    }
    texts: list[dict[str, Any]] = []

    # Grid axes
    for i, gx in enumerate([0.0, w_m * 0.5, w_m]):
        p1, p2 = pt(gx, -1.2), pt(gx, h_m + 1.2)
        layers["S-GRID"].append(_line_op(p1[0], p1[1], p2[0], p2[1]))
        texts.append({"text": chr(65 + i), "x": p2[0] - 2.5, "y": p2[1] + 4.0, "size": 9.0})
    for i, gy in enumerate([0.0, h_m * 0.5, h_m]):
        p1, p2 = pt(-1.2, gy), pt(w_m + 1.2, gy)
        layers["S-GRID"].append(_line_op(p1[0], p1[1], p2[0], p2[1]))
        texts.append({"text": str(i + 1), "x": p1[0] - 10.0, "y": p1[1] - 3.0, "size": 9.0})

    # Double-line perimeter wall (exact centerline perimeter = 2*(w_m + h_m))
    ht = thk * 0.5
    outer = [pt(-ht, -ht), pt(w_m + ht, -ht), pt(w_m + ht, h_m + ht), pt(-ht, h_m + ht)]
    inner = [pt(ht, ht), pt(w_m - ht, ht), pt(w_m - ht, h_m - ht), pt(ht, h_m - ht)]
    for i in range(4):
        a1, a2 = outer[i], outer[(i + 1) % 4]
        b1, b2 = inner[i], inner[(i + 1) % 4]
        layers["A-WALL-200"].append(_line_op(a1[0], a1[1], a2[0], a2[1]))
        layers["A-WALL-200"].append(_line_op(b1[0], b1[1], b2[0], b2[1]))
    # Planted partial collinear duplicate segment on bottom wall!
    dup_a, dup_b = pt(1.5, -ht), pt(1.5 + spec.ocg_overlap_extra_m, -ht)
    layers["A-WALL-200"].append(_line_op(dup_a[0], dup_a[1], dup_b[0], dup_b[1]))

    # Columns
    cols_x = [0.0, w_m * 0.5, w_m]
    cols_y = [0.0, h_m * 0.5, h_m]
    cs = spec.ocg_col_size_m
    placed_cols = 0
    for cy in cols_y:
        for cx in cols_x:
            if placed_cols >= spec.ocg_col_count:
                break
            p0 = pt(cx - cs * 0.5, cy - cs * 0.5)
            layers["S-COLS"].append(_rect_fill_op(p0[0], p0[1], cs * m_to_pt, cs * m_to_pt))
            layers["S-COLS"].append(_rect_stroke_op(p0[0], p0[1], cs * m_to_pt, cs * m_to_pt))
            placed_cols += 1

    # Room floor polygons + duplicate filled hatch on Room 0 (hatch-boundary duplicate trap!)
    total_room_area = 0.0
    for idx, (rname, rx, ry, rw, rh) in enumerate(spec.ocg_rooms):
        total_room_area += rw * rh
        p0 = pt(rx, ry)
        if idx == 0:
            layers["A-FLOOR"].append(_rect_fill_op(p0[0], p0[1], rw * m_to_pt, rh * m_to_pt))
        layers["A-FLOOR"].append(_rect_stroke_op(p0[0], p0[1], rw * m_to_pt, rh * m_to_pt))
        pc = pt(rx + rw * 0.22, ry + rh * 0.45)
        texts.append({"text": rname, "x": pc[0], "y": pc[1], "size": 8.0})

    # Semicircular cubic Bezier arch wall (exact arc length = pi * R)
    ac = pt(w_m * 0.72, h_m * 0.65)
    layers["A-CURVE"].extend(_pdf_arc_bezier_ops(ac[0], ac[1], spec.ocg_arc_r_m * m_to_pt, 0.0, 180.0))
    layers["A-CURVE"].append("S")

    # Orthogonal dimension lines + dimension strings (exact calibration evidence!)
    dim_y = oy - 16.0
    x0_pt, x1_pt = pt(0.0, 0.0)[0], pt(w_m, 0.0)[0]
    layers["A-DIMS"].append(_line_op(x0_pt, dim_y, x1_pt, dim_y))
    layers["A-DIMS"].append(_line_op(x0_pt, dim_y - 3, x0_pt, dim_y + 3))
    layers["A-DIMS"].append(_line_op(x1_pt, dim_y - 3, x1_pt, dim_y + 3))
    texts.append({"text": f"{w_m:.2f} m", "x": (x0_pt + x1_pt) * 0.5 - 14, "y": dim_y + 3.0, "size": 8.0})

    dim_x = ox + w_m * m_to_pt + 18.0
    y0_pt, y1_pt = pt(0.0, 0.0)[1], pt(0.0, h_m)[1]
    layers["A-DIMS"].append(_line_op(dim_x, y0_pt, dim_x, y1_pt))
    layers["A-DIMS"].append(_line_op(dim_x - 3, y0_pt, dim_x + 3, y0_pt))
    layers["A-DIMS"].append(_line_op(dim_x - 3, y1_pt, dim_x + 3, y1_pt))
    texts.append({"text": f"{h_m:.2f} m", "x": dim_x + 4.0, "y": (y0_pt + y1_pt) * 0.5, "size": 8.0})

    # Door & Window Schedule Table on right side
    tx0 = (page_w_mm - 92.0) * MM_TO_PT
    ty_top = (page_h_mm - 35.0) * MM_TO_PT
    col_ws = [20 * MM_TO_PT, 20 * MM_TO_PT, 20 * MM_TO_PT, 18 * MM_TO_PT]
    row_h = 8.0 * MM_TO_PT
    sched_rows = [
        ["MARK", "WIDTH", "HEIGHT", "QTY"],
        ["D1", "1.00", "2.20", "2"],
        ["W1", "1.50", "1.20", "2"],
        ["V1", "0.60", "0.60", "1"],
    ]
    texts.append({"text": "DOOR & WINDOW SCHEDULE", "x": tx0, "y": ty_top + 5.0, "size": 8.0})
    total_tw = sum(col_ws)
    for r_i in range(len(sched_rows) + 1):
        ry = ty_top - r_i * row_h
        layers["A-SCHED"].append(_line_op(tx0, ry, tx0 + total_tw, ry))
    cur_x = tx0
    for c_i in range(len(col_ws) + 1):
        layers["A-SCHED"].append(_line_op(cur_x, ty_top, cur_x, ty_top - len(sched_rows) * row_h))
        if c_i < len(col_ws):
            cur_x += col_ws[c_i]
    for r_i, r_vals in enumerate(sched_rows):
        cx = tx0
        for c_i, val in enumerate(r_vals):
            texts.append({"text": val, "x": cx + 3.0, "y": ty_top - (r_i + 0.68) * row_h, "size": 7.0})
            cx += col_ws[c_i]

    # Title block + spot levels
    texts.extend(
        [
            {"text": "GROUND FLOOR PLAN - المسقط الافقي للدور الارضي", "x": 14 * MM_TO_PT, "y": 14 * MM_TO_PT, "size": 9.5},
            {"text": f"SCALE 1:{scale_den}", "x": (page_w_mm - 65) * MM_TO_PT, "y": 14 * MM_TO_PT, "size": 9.0},
            {"text": "FFL +0.20", "x": ox + 12.0, "y": oy + 12.0, "size": 7.5},
            {"text": f"TOS +{0.20 + spec.ocg_storey_h_m:.2f}", "x": ox + 12.0, "y": oy + 24.0, "size": 7.5},
        ]
    )

    fname = f"{spec.prefix}01_Vector_OCG_Arabic_Metric_1_{scale_den}.pdf"
    pdf_path = cal_dir / fname
    _write_vector_pdf_with_ocgs(pdf_path, page_w_mm, page_h_mm, layers, texts, emit_ocgs=True)

    wall_cl_m = round(2.0 * (w_m + h_m), 4)
    col_area_m2 = round(spec.ocg_col_count * (cs ** 2), 4)
    gt = {
        "file": fname,
        "split": spec.split,
        "archetype": "TRUE_VECTOR_OCG_ARABIC_METRIC",
        "page_classification": ["TRUE_VECTOR"],
        "has_ocg_layers": True,
        "stated_scale": f"1:{scale_den}",
        "true_unit_scale_to_m_from_paper_mm": round(scale_den / 1000.0, 6),
        "storey_height_m": spec.ocg_storey_h_m,
        "expected_defects": ["OVERLAPPING_COLLINEAR_SEGMENTS", "HATCH_BOUNDARY_DUPLICATE"],
        "expected_quantities": {
            "wall_centerline_length_m": wall_cl_m,
            "wall_gross_area_m2": round(wall_cl_m * spec.ocg_storey_h_m, 4),
            "columns_count": spec.ocg_col_count,
            "columns_total_area_m2": col_area_m2,
            "rooms_floor_area_m2": round(total_room_area, 4),
            "arch_curve_length_m": round(math.pi * spec.ocg_arc_r_m, 4),
            "schedule_row_count": 3,
        },
    }
    (gt_dir / f"{pdf_path.stem}.json").write_text(json.dumps(gt, indent=2, ensure_ascii=False), encoding="utf-8")
    return gt


def _build_archetype_02_flattened_styles(spec: SplitSpec, cal_dir: Path, gt_dir: Path) -> dict[str, Any]:
    """Flattened Vector PDF (ZERO OCGs) where elements are separated purely by stroke color, lineweight, and dash."""
    scale_den = spec.flat_scale_den
    m_to_pt = (1000.0 / scale_den) * MM_TO_PT
    w_m, h_m = spec.flat_w_m, spec.flat_h_m
    thk = 0.20
    page_w_mm = max(297.0, (w_m * 1000.0 / scale_den) + 100.0)
    page_h_mm = max(210.0, (h_m * 1000.0 / scale_den) + 90.0)
    ox, oy = 35.0 * MM_TO_PT, 38.0 * MM_TO_PT

    def pt(xm: float, ym: float) -> tuple[float, float]:
        return (ox + xm * m_to_pt, oy + ym * m_to_pt)

    ops: list[str] = []
    # Gray dashed grid lines (0.12mm = 0.34pt)
    ops.append("0.55 0.55 0.55 RG 0.34 w [4 2] 0 d")
    for gx in [0.0, w_m * 0.5, w_m]:
        a, b = pt(gx, -1.0), pt(gx, h_m + 1.0)
        ops.append(_line_op(a[0], a[1], b[0], b[1]))
    for gy in [0.0, h_m]:
        a, b = pt(-1.0, gy), pt(w_m + 1.0, gy)
        ops.append(_line_op(a[0], a[1], b[0], b[1]))

    # Thick black double-line walls (0.42mm = 1.19pt)
    ops.append("0.0 0.0 0.0 RG 1.19 w [] 0 d")
    ht = thk * 0.5
    outer = [pt(-ht, -ht), pt(w_m + ht, -ht), pt(w_m + ht, h_m + ht), pt(-ht, h_m + ht)]
    inner = [pt(ht, ht), pt(w_m - ht, ht), pt(w_m - ht, h_m - ht), pt(ht, h_m - ht)]
    for i in range(4):
        ops.append(_line_op(outer[i][0], outer[i][1], outer[(i + 1) % 4][0], outer[(i + 1) % 4][1]))
        ops.append(_line_op(inner[i][0], inner[i][1], inner[(i + 1) % 4][0], inner[(i + 1) % 4][1]))

    # Red solid columns (0.25mm = 0.71pt)
    ops.append("0.80 0.10 0.10 RG 0.92 0.80 0.80 rg 0.71 w [] 0 d")
    cs = spec.flat_col_size_m
    placed = 0
    for gy in [0.0, h_m * 0.5, h_m]:
        for gx in [0.0, w_m * 0.5, w_m]:
            if placed >= spec.flat_col_count:
                break
            p0 = pt(gx - cs * 0.5, gy - cs * 0.5)
            ops.append(_rect_fill_op(p0[0], p0[1], cs * m_to_pt, cs * m_to_pt))
            placed += 1

    # Blue MEP piping linear run (0.18mm = 0.51pt)
    ops.append("0.05 0.35 0.85 RG 0.51 w [] 0 d")
    run1_len = min(w_m - 2.0, spec.flat_mep_len_m * 0.55)
    run2_len = max(1.0, spec.flat_mep_len_m - run1_len)
    m0 = pt(1.0, h_m * 0.30)
    m1 = pt(1.0 + run1_len, h_m * 0.30)
    m2 = pt(1.0 + run1_len, h_m * 0.30 + min(h_m * 0.55, run2_len))
    actual_mep = run1_len + min(h_m * 0.55, run2_len)
    rem = spec.flat_mep_len_m - actual_mep
    ops.append(_line_op(m0[0], m0[1], m1[0], m1[1]))
    ops.append(_line_op(m1[0], m1[1], m2[0], m2[1]))
    if rem > 0.2:
        m3 = pt(1.0 + run1_len - rem, h_m * 0.30 + min(h_m * 0.55, run2_len))
        ops.append(_line_op(m2[0], m2[1], m3[0], m3[1]))
        actual_mep += rem

    # Dimension lines
    ops.append("0.20 0.20 0.20 RG 0.40 w [] 0 d")
    dy = oy - 14.0
    ops.append(_line_op(pt(0, 0)[0], dy, pt(w_m, 0)[0], dy))
    dx = pt(w_m, 0)[0] + 14.0
    ops.append(_line_op(dx, pt(0, 0)[1], dx, pt(0, h_m)[1]))

    texts = [
        {"text": f"{w_m:.2f} m", "x": (pt(0, 0)[0] + pt(w_m, 0)[0]) * 0.5 - 12, "y": dy + 3.0, "size": 8.0},
        {"text": f"{h_m:.2f} m", "x": dx + 3.0, "y": (pt(0, 0)[1] + pt(0, h_m)[1]) * 0.5, "size": 8.0},
        {"text": "FLOOR PLAN - FLATTENED VECTOR", "x": 14 * MM_TO_PT, "y": 12 * MM_TO_PT, "size": 9.0},
        {"text": f"SCALE 1:{scale_den}", "x": (page_w_mm - 55) * MM_TO_PT, "y": 12 * MM_TO_PT, "size": 9.0},
    ]

    fname = f"{spec.prefix}02_Flattened_Vector_StyleClusters_1_{scale_den}.pdf"
    pdf_path = cal_dir / fname
    _write_vector_pdf_with_ocgs(pdf_path, page_w_mm, page_h_mm, {"FLAT": ops}, texts, emit_ocgs=False)

    gt = {
        "file": fname,
        "split": spec.split,
        "archetype": "FLATTENED_VECTOR_NO_OCG",
        "page_classification": ["TRUE_VECTOR"],
        "has_ocg_layers": False,
        "stated_scale": f"1:{scale_den}",
        "true_unit_scale_to_m_from_paper_mm": round(scale_den / 1000.0, 6),
        "expected_quantities": {
            "wall_centerline_length_m": round(2.0 * (w_m + h_m), 4),
            "columns_count": spec.flat_col_count,
            "columns_total_area_m2": round(spec.flat_col_count * (cs ** 2), 4),
            "mep_piping_length_m": round(actual_mep, 4),
        },
    }
    (gt_dir / f"{pdf_path.stem}.json").write_text(json.dumps(gt, indent=2), encoding="utf-8")
    return gt


def _fmt_ft_in(feet_val: float) -> str:
    whole_ft = math.floor(feet_val)
    inches = round((feet_val - whole_ft) * 12.0, 1)
    if abs(inches - round(inches)) < 1e-3:
        return f"{whole_ft}'-{round(inches)}\""
    return f"{whole_ft}'-{inches:.1f}\""


def _build_archetype_03_imperial_coords(spec: SplitSpec, cal_dir: Path, gt_dir: Path) -> dict[str, Any]:
    """Imperial Vector CAD PDF testing ft-in dimensions, UserUnit, CropBox != MediaBox, and /Rotate."""
    scale_den = spec.imp_scale_den
    m_to_pt = (1000.0 / scale_den) * MM_TO_PT
    w_m = spec.imp_w_ft * FT_TO_M
    h_m = spec.imp_h_ft * FT_TO_M
    page_w_mm = max(420.0, (w_m * 1000.0 / scale_den) + 120.0)
    page_h_mm = max(297.0, (h_m * 1000.0 / scale_den) + 100.0)
    ox, oy = 45.0 * MM_TO_PT, 45.0 * MM_TO_PT

    def pt(xm: float, ym: float) -> tuple[float, float]:
        return (ox + xm * m_to_pt, oy + ym * m_to_pt)

    thk_m = 8.0 * IN_TO_M  # 8" masonry wall
    ht = thk_m * 0.5
    outer = [pt(-ht, -ht), pt(w_m + ht, -ht), pt(w_m + ht, h_m + ht), pt(-ht, h_m + ht)]
    inner = [pt(ht, ht), pt(w_m - ht, ht), pt(w_m - ht, h_m - ht), pt(ht, h_m - ht)]

    layers: dict[str, list[str]] = {
        "A-WALL": ["0.05 0.05 0.05 RG 1.1 w [] 0 d"],
        "A-AREA": ["0.10 0.45 0.30 RG 0.6 w [] 0 d"],
        "A-DIMS": ["0.15 0.30 0.65 RG 0.45 w [] 0 d"],
    }
    for i in range(4):
        layers["A-WALL"].append(_line_op(outer[i][0], outer[i][1], outer[(i + 1) % 4][0], outer[(i + 1) % 4][1]))
        layers["A-WALL"].append(_line_op(inner[i][0], inner[i][1], inner[(i + 1) % 4][0], inner[(i + 1) % 4][1]))

    layers["A-AREA"].append(_rect_stroke_op(pt(0, 0)[0], pt(0, 0)[1], w_m * m_to_pt, h_m * m_to_pt))

    dy = oy - 16.0
    layers["A-DIMS"].append(_line_op(pt(0, 0)[0], dy, pt(w_m, 0)[0], dy))
    dx = pt(w_m, 0)[0] + 16.0
    layers["A-DIMS"].append(_line_op(dx, pt(0, 0)[1], dx, pt(0, h_m)[1]))

    texts = [
        {"text": _fmt_ft_in(spec.imp_w_ft), "x": (pt(0, 0)[0] + pt(w_m, 0)[0]) * 0.5 - 14, "y": dy + 3.0, "size": 9.0},
        {"text": _fmt_ft_in(spec.imp_h_ft), "x": dx + 4.0, "y": (pt(0, 0)[1] + pt(0, h_m)[1]) * 0.5, "size": 9.0},
        {"text": "FIRST FLOOR PLAN - IMPERIAL", "x": 22 * MM_TO_PT, "y": 20 * MM_TO_PT, "size": 10.0},
        {"text": f"SCALE: {spec.imp_scale_label}", "x": (page_w_mm - 90) * MM_TO_PT, "y": 20 * MM_TO_PT, "size": 9.5},
    ]

    fname = f"{spec.prefix}03_Imperial_UserUnit_CropBox_Rot{spec.imp_rotate}.pdf"
    pdf_path = cal_dir / fname
    _write_vector_pdf_with_ocgs(
        pdf_path,
        page_w_mm,
        page_h_mm,
        layers,
        texts,
        emit_ocgs=True,
        user_unit=spec.imp_user_unit,
        crop_margin_mm=spec.imp_crop_margin_mm,
        rotate_deg=spec.imp_rotate,
    )

    gt = {
        "file": fname,
        "split": spec.split,
        "archetype": "IMPERIAL_USERUNIT_CROPBOX_ROTATE",
        "page_classification": ["TRUE_VECTOR"],
        "stated_scale": spec.imp_scale_label,
        "true_unit_scale_to_m_from_paper_mm": round(scale_den / 1000.0, 6),
        "user_unit": spec.imp_user_unit,
        "rotate_deg": spec.imp_rotate,
        "expected_quantities": {
            "wall_centerline_length_m": round(2.0 * (w_m + h_m), 4),
            "floor_area_m2": round(w_m * h_m, 4),
            "floor_area_ft2": round(spec.imp_w_ft * spec.imp_h_ft, 2),
        },
    }
    (gt_dir / f"{pdf_path.stem}.json").write_text(json.dumps(gt, indent=2), encoding="utf-8")
    return gt


def _build_archetype_04_scale_mismatch_trap(spec: SplitSpec, cal_dir: Path, gt_dir: Path) -> dict[str, Any]:
    """Paper-size reduction trap: title block claims nominal scale, plotted geometry is reduced by trap_reduction_factor."""
    stated_den = spec.trap_stated_scale_den
    true_den = stated_den / spec.trap_reduction_factor
    m_to_pt = (1000.0 / true_den) * MM_TO_PT
    w_m, h_m = spec.trap_w_m, spec.trap_h_m
    page_w_mm, page_h_mm = 420.0, 297.0  # A3 sheet
    ox, oy = 40.0 * MM_TO_PT, 45.0 * MM_TO_PT

    def pt(xm: float, ym: float) -> tuple[float, float]:
        return (ox + xm * m_to_pt, oy + ym * m_to_pt)

    layers: dict[str, list[str]] = {
        "A-SLAB": ["0.08 0.08 0.08 RG 1.0 w [] 0 d", _rect_stroke_op(ox, oy, w_m * m_to_pt, h_m * m_to_pt)],
        "A-DIMS": ["0.15 0.30 0.65 RG 0.45 w [] 0 d"],
        "A-SCALEBAR": ["0.05 0.05 0.05 RG 0.05 0.05 0.05 rg 0.6 w [] 0 d"],
    }
    dy = oy - 14.0
    layers["A-DIMS"].append(_line_op(pt(0, 0)[0], dy, pt(w_m, 0)[0], dy))
    dx = pt(w_m, 0)[0] + 14.0
    layers["A-DIMS"].append(_line_op(dx, pt(0, 0)[1], dx, pt(0, h_m)[1]))

    # Graphic scale bar (5m bar drawn at true plotted scale!)
    sb_x, sb_y = ox, 18.0 * MM_TO_PT
    bar_m = 5.0
    for seg in range(5):
        sx = sb_x + seg * m_to_pt
        if seg % 2 == 0:
            layers["A-SCALEBAR"].append(_rect_fill_op(sx, sb_y, m_to_pt, 3.5))
        else:
            layers["A-SCALEBAR"].append(_rect_stroke_op(sx, sb_y, m_to_pt, 3.5))

    texts = [
        {"text": f"{w_m:.2f} m", "x": (pt(0, 0)[0] + pt(w_m, 0)[0]) * 0.5 - 12, "y": dy + 3.0, "size": 8.0},
        {"text": f"{h_m:.2f} m", "x": dx + 3.0, "y": (pt(0, 0)[1] + pt(0, h_m)[1]) * 0.5, "size": 8.0},
        {"text": "0", "x": sb_x - 2.0, "y": sb_y + 5.0, "size": 7.0},
        {"text": f"{int(bar_m)} m", "x": sb_x + bar_m * m_to_pt - 6.0, "y": sb_y + 5.0, "size": 7.0},
        {"text": "STRUCTURAL SLAB PLAN", "x": 14 * MM_TO_PT, "y": 10 * MM_TO_PT, "size": 9.0},
        {"text": f"SCALE 1:{stated_den}", "x": (page_w_mm - 65) * MM_TO_PT, "y": 10 * MM_TO_PT, "size": 9.0},
    ]

    fname = f"{spec.prefix}04_ScaleMismatchTrap_{spec.trap_cause}.pdf"
    pdf_path = cal_dir / fname
    _write_vector_pdf_with_ocgs(pdf_path, page_w_mm, page_h_mm, layers, texts, emit_ocgs=True)

    gt = {
        "file": fname,
        "split": spec.split,
        "archetype": "PAPER_REDUCTION_SCALE_MISMATCH_TRAP",
        "page_classification": ["TRUE_VECTOR"],
        "stated_scale": f"1:{stated_den}",
        "reduction_factor": spec.trap_reduction_factor,
        "true_scale_denominator": round(true_den, 4),
        "true_unit_scale_to_m_from_paper_mm": round(true_den / 1000.0, 6),
        "expected_defects": ["PDF_SCALE_MISMATCH"],
        "expected_quantities": {
            "slab_area_m2": round(w_m * h_m, 4),
            "slab_perimeter_m": round(2.0 * (w_m + h_m), 4),
        },
    }
    (gt_dir / f"{pdf_path.stem}.json").write_text(json.dumps(gt, indent=2), encoding="utf-8")
    return gt


def _build_archetype_05_hybrid_outlined_and_raster(spec: SplitSpec, cal_dir: Path, gt_dir: Path) -> dict[str, Any]:
    """Hybrid PDF: exact vector floor plan + ALL plan text outlined as paths (0 text ops) + embedded raster PNG schedule."""
    scale_den = spec.hyb_scale_den
    m_to_pt = (1000.0 / scale_den) * MM_TO_PT
    w_m, h_m = spec.hyb_w_m, spec.hyb_h_m
    page_w_mm, page_h_mm = 420.0, 297.0
    ox, oy = 35.0 * MM_TO_PT, 45.0 * MM_TO_PT

    def pt(xm: float, ym: float) -> tuple[float, float]:
        return (ox + xm * m_to_pt, oy + ym * m_to_pt)

    # Vector plan + outlined glyph paths
    vec_ops: list[str] = ["0.08 0.08 0.08 RG 1.1 w [] 0 d"]
    thk = 0.20
    ht = thk * 0.5
    outer = [pt(-ht, -ht), pt(w_m + ht, -ht), pt(w_m + ht, h_m + ht), pt(-ht, h_m + ht)]
    inner = [pt(ht, ht), pt(w_m - ht, ht), pt(w_m - ht, h_m - ht), pt(ht, h_m - ht)]
    for i in range(4):
        vec_ops.append(_line_op(outer[i][0], outer[i][1], outer[(i + 1) % 4][0], outer[(i + 1) % 4][1]))
        vec_ops.append(_line_op(inner[i][0], inner[i][1], inner[(i + 1) % 4][0], inner[(i + 1) % 4][1]))
    vec_ops.append("0.10 0.45 0.25 RG 0.6 w [] 0 d")
    vec_ops.append(_rect_stroke_op(pt(0, 0)[0], pt(0, 0)[1], w_m * m_to_pt, h_m * m_to_pt))

    # Dimension lines with OUTLINED glyph text (0 PDF text operators!)
    vec_ops.append("0.15 0.30 0.65 RG 0.45 w [] 0 d")
    dy = oy - 14.0
    vec_ops.append(_line_op(pt(0, 0)[0], dy, pt(w_m, 0)[0], dy))
    dx = pt(w_m, 0)[0] + 14.0
    vec_ops.append(_line_op(dx, pt(0, 0)[1], dx, pt(0, h_m)[1]))

    vec_ops.extend(_outlined_text_ops(f"{w_m:.2f} m", (pt(0, 0)[0] + pt(w_m, 0)[0]) * 0.5 - 16, dy + 3.0, 9.0))
    vec_ops.extend(_outlined_text_ops(f"{h_m:.2f} m", dx + 4.0, (pt(0, 0)[1] + pt(0, h_m)[1]) * 0.5, 9.0))
    vec_ops.extend(_outlined_text_ops("GROUND FLOOR PLAN", 18 * MM_TO_PT, 14 * MM_TO_PT, 10.0))
    vec_ops.extend(_outlined_text_ops(f"SCALE 1:{scale_den}", 320 * MM_TO_PT, 14 * MM_TO_PT, 9.5))

    # Build base vector PDF with zero text objects
    tmp_vec = cal_dir / f"_tmp_hyb_{spec.split}.pdf"
    _write_vector_pdf_with_ocgs(tmp_vec, page_w_mm, page_h_mm, {"A-PLAN": vec_ops}, [], emit_ocgs=True)

    # Create embedded raster schedule PNG overlay via ReportLab and merge
    sched_rows = [["MARK", "WIDTH(m)", "HEIGHT(m)", "QTY"]] + [
        [mk, f"{ow:.2f}", f"{oh:.2f}", str(qty)] for mk, ow, oh, qty in spec.hyb_openings
    ]
    sched_img = _render_schedule_png(sched_rows, "DOOR & WINDOW SCHEDULE (RASTER)")
    img_buf = io.BytesIO()
    sched_img.save(img_buf, format="PNG")
    img_buf.seek(0)

    ov_buf = io.BytesIO()
    c = rl_canvas.Canvas(ov_buf, pagesize=(page_w_mm * MM_TO_PT, page_h_mm * MM_TO_PT))
    c.drawImage(ImageReader(img_buf), 235 * MM_TO_PT, 140 * MM_TO_PT, width=165 * MM_TO_PT, height=70 * MM_TO_PT)
    c.showPage()
    c.save()

    reader_v = PdfReader(str(tmp_vec))
    reader_r = PdfReader(io.BytesIO(ov_buf.getvalue()))
    writer = PdfWriter()
    page = writer.add_page(reader_v.pages[0])
    page.merge_page(reader_r.pages[0])
    if "/OCProperties" in reader_v.trailer["/Root"]:
        writer._root_object[NameObject("/OCProperties")] = reader_v.trailer["/Root"]["/OCProperties"].clone(writer)

    fname = f"{spec.prefix}05_Hybrid_OutlinedText_RasterSchedule.pdf"
    pdf_path = cal_dir / fname
    with pdf_path.open("wb") as f:
        writer.write(f)
    tmp_vec.unlink(missing_ok=True)

    gt = {
        "file": fname,
        "split": spec.split,
        "archetype": "HYBRID_VECTOR_OUTLINED_TEXT_RASTER_SCHEDULE",
        "page_classification": ["HYBRID_VECTOR_RASTER"],
        "stated_scale": f"1:{scale_den}",
        "true_unit_scale_to_m_from_paper_mm": round(scale_den / 1000.0, 6),
        "expected_defects": ["PDF_OUTLINED_TEXT_DETECTED"],
        "expected_quantities": {
            "wall_centerline_length_m": round(2.0 * (w_m + h_m), 4),
            "floor_area_m2": round(w_m * h_m, 4),
            "schedule_openings_total_count": sum(q for _, _, _, q in spec.hyb_openings),
        },
    }
    (gt_dir / f"{pdf_path.stem}.json").write_text(json.dumps(gt, indent=2), encoding="utf-8")
    return gt


def _build_archetype_06_scanned_blueprint(spec: SplitSpec, cal_dir: Path, gt_dir: Path) -> dict[str, Any]:
    """True raster-only scanned blueprint PDF with skew, grain, stamp/cyanotype tint, and graphic scale bar."""
    scale_den = spec.scan_scale_den
    m_to_pt = (1000.0 / scale_den) * MM_TO_PT
    w_m, h_m, thk = spec.scan_w_m, spec.scan_h_m, spec.scan_wall_thk_m
    page_w_mm, page_h_mm = 297.0, 210.0  # A4 landscape
    ox, oy = 45.0 * MM_TO_PT, 52.0 * MM_TO_PT

    def pt(xm: float, ym: float) -> tuple[float, float]:
        return (ox + xm * m_to_pt, oy + ym * m_to_pt)

    # Draw clean high-contrast architectural plan first, then rasterize & apply realistic scan degradation
    ops: list[str] = ["0.0 0.0 0.0 RG 0.0 0.0 0.0 rg 1.2 w [] 0 d"]
    # Solid filled perimeter walls (thickness thk)
    ht = thk * 0.5
    # Bottom, top, left, right wall rectangles
    ops.append(_rect_fill_op(pt(-ht, -ht)[0], pt(-ht, -ht)[1], (w_m + thk) * m_to_pt, thk * m_to_pt))
    ops.append(_rect_fill_op(pt(-ht, h_m - ht)[0], pt(-ht, h_m - ht)[1], (w_m + thk) * m_to_pt, thk * m_to_pt))
    ops.append(_rect_fill_op(pt(-ht, -ht)[0], pt(-ht, -ht)[1], thk * m_to_pt, (h_m + thk) * m_to_pt))
    ops.append(_rect_fill_op(pt(w_m - ht, -ht)[0], pt(w_m - ht, -ht)[1], thk * m_to_pt, (h_m + thk) * m_to_pt))
    # Interior partition wall dividing building in two rooms along x = w_m/2
    ops.append(_rect_fill_op(pt(w_m * 0.5 - ht, 0.0)[0], pt(w_m * 0.5 - ht, 0.0)[1], thk * m_to_pt, h_m * m_to_pt))

    # Crisp graphic scale bar at bottom-left
    sb_x, sb_y = ox, 22.0 * MM_TO_PT
    n_segs = int(spec.scan_bar_m)
    for seg in range(n_segs):
        sx = sb_x + seg * m_to_pt
        if seg % 2 == 0:
            ops.append(_rect_fill_op(sx, sb_y, m_to_pt, 5.5))
        else:
            ops.append(_rect_stroke_op(sx, sb_y, m_to_pt, 5.5))

    # Dimension annotations
    dy = oy - 16.0
    ops.append("0.0 0.0 0.0 RG 0.7 w")
    ops.append(_line_op(pt(0, 0)[0], dy, pt(w_m, 0)[0], dy))
    dx = pt(w_m, 0)[0] + 16.0
    ops.append(_line_op(dx, pt(0, 0)[1], dx, pt(0, h_m)[1]))

    texts = [
        {"text": f"{w_m:.2f} m", "x": (pt(0, 0)[0] + pt(w_m, 0)[0]) * 0.5 - 14, "y": dy + 3.0, "size": 9.0},
        {"text": f"{h_m:.2f} m", "x": dx + 4.0, "y": (pt(0, 0)[1] + pt(0, h_m)[1]) * 0.5, "size": 9.0},
        {"text": "0", "x": sb_x - 2.0, "y": sb_y + 7.5, "size": 8.0},
        {"text": f"{n_segs} m", "x": sb_x + n_segs * m_to_pt - 6.0, "y": sb_y + 7.5, "size": 8.0},
        {"text": "ROOM A", "x": pt(w_m * 0.18, h_m * 0.5)[0], "y": pt(w_m * 0.18, h_m * 0.5)[1], "size": 9.0},
        {"text": "ROOM B", "x": pt(w_m * 0.68, h_m * 0.5)[0], "y": pt(w_m * 0.68, h_m * 0.5)[1], "size": 9.0},
        {"text": f"GROUND FLOOR PLAN   SCALE 1:{scale_den}", "x": 16 * MM_TO_PT, "y": 10 * MM_TO_PT, "size": 9.0},
    ]

    tmp_src = cal_dir / f"_tmp_scan_src_{spec.split}.pdf"
    _write_vector_pdf_with_ocgs(tmp_src, page_w_mm, page_h_mm, {"SCAN": ops}, texts, emit_ocgs=False)

    # Render via pypdfium2 to exact DPI bitmap
    pdoc = pdfium.PdfDocument(str(tmp_src))
    pil_img = pdoc[0].render(scale=spec.scan_dpi / 72.0).to_pil().convert("RGB")
    pdoc.close()
    tmp_src.unlink(missing_ok=True)

    arr = np.array(pil_img, dtype=np.float32)
    rng = np.random.default_rng(spec.scan_seed)

    # Apply realistic scan style (monochrome / sepia + red stamp / cyanotype blueprint)
    if spec.scan_style == "sepia_stamp":
        gray = arr.mean(axis=2)
        arr = np.stack([np.clip(gray * 0.98, 0, 255), np.clip(gray * 0.93, 0, 255), np.clip(gray * 0.82, 0, 255)], axis=2)
    elif spec.scan_style == "cyanotype":
        gray = arr.mean(axis=2) / 255.0
        # Invert: dark lines become crisp white lines on deep blueprint cyan-blue paper!
        inv = 1.0 - gray
        r_ch = 24.0 + inv * 222.0
        g_ch = 72.0 + inv * 176.0
        b_ch = 148.0 + inv * 102.0
        arr = np.stack([r_ch, g_ch, b_ch], axis=2)
        # Subtle fold crease line
        cx = arr.shape[1] // 2
        arr[:, max(0, cx - 2) : min(arr.shape[1], cx + 2), :] = np.clip(
            arr[:, max(0, cx - 2) : min(arr.shape[1], cx + 2), :] + 22.0, 0, 255
        )

    # Subtle paper speckle noise
    noise = rng.normal(0.0, 5.5, size=arr.shape)
    arr = np.clip(arr + noise, 0, 255).astype(np.uint8)

    # Controlled skew rotation (preserving physical pixel scale!)
    h_px, w_px = arr.shape[:2]
    mat = cv2.getRotationMatrix2D((w_px * 0.5, h_px * 0.5), spec.scan_skew_deg, 1.0)
    border_val = (24, 72, 148) if spec.scan_style == "cyanotype" else (246, 240, 224) if spec.scan_style == "sepia_stamp" else (252, 252, 252)
    arr = cv2.warpAffine(arr, mat, (w_px, h_px), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=border_val)

    out_pil = Image.fromarray(arr)
    if spec.scan_style == "sepia_stamp":
        overlay = Image.new("RGBA", out_pil.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(overlay)
        font_st = ImageFont.truetype(str(_LATIN_FONT_PATH), 46) if (_LATIN_FONT_PATH and _LATIN_FONT_PATH.exists()) else ImageFont.load_default()
        d.rectangle([w_px // 3, h_px // 3, w_px // 3 + 460, h_px // 3 + 82], outline=(210, 38, 38, 130), width=5)
        d.text((w_px // 3 + 18, h_px // 3 + 16), "FOR CONSTRUCTION", fill=(210, 38, 38, 120), font=font_st)
        out_pil = Image.alpha_composite(out_pil.convert("RGBA"), overlay).convert("RGB")

    # Save strictly as raster-only PDF (zero vector geometry, zero text objects!)
    fname = f"{spec.prefix}06_Scanned_Blueprint_{spec.scan_style}_{spec.scan_dpi}dpi.pdf"
    pdf_path = cal_dir / fname
    img_buf = io.BytesIO()
    out_pil.save(img_buf, format="JPEG", quality=90)
    img_buf.seek(0)
    c = rl_canvas.Canvas(str(pdf_path), pagesize=(page_w_mm * MM_TO_PT, page_h_mm * MM_TO_PT))
    c.drawImage(ImageReader(img_buf), 0, 0, width=page_w_mm * MM_TO_PT, height=page_h_mm * MM_TO_PT)
    c.showPage()
    c.save()

    # Exact interior clear room area: perimeter walls centered at x=0, x=w_m, y=0, y=h_m; partition centered at x=w_m/2
    clear_w_each = w_m * 0.5 - thk
    clear_h = h_m - thk
    total_clear_area = round(2.0 * max(0.0, clear_w_each) * max(0.0, clear_h), 4)
    # Centerline length = perimeter + interior partition wall
    wall_cl_m = round(2.0 * (w_m + h_m) + h_m, 4)

    gt = {
        "file": fname,
        "split": spec.split,
        "archetype": "SCANNED_RASTER_BLUEPRINT",
        "page_classification": ["SCANNED_RASTER"],
        "stated_scale": f"1:{scale_den}",
        "scan_dpi": spec.scan_dpi,
        "skew_deg": spec.scan_skew_deg,
        "scan_style": spec.scan_style,
        "scale_bar_length_m": spec.scan_bar_m,
        "true_unit_scale_to_m_from_paper_mm": round(scale_den / 1000.0, 6),
        "expected_quantities": {
            "wall_centerline_length_m": wall_cl_m,
            "interior_clear_floor_area_m2": total_clear_area,
            "gross_footprint_area_m2": round(w_m * h_m, 4),
        },
    }
    (gt_dir / f"{pdf_path.stem}.json").write_text(json.dumps(gt, indent=2), encoding="utf-8")
    return gt


def _build_archetype_07_multipage_packet(spec: SplitSpec, cal_dir: Path, gt_dir: Path) -> dict[str, Any]:
    """6-page multi-discipline construction packet with mixed scales, Elevation/Section trap, Schedule, and NTS detail."""
    w_m, h_m = spec.mp_w_m, spec.mp_h_m
    page_w_mm, page_h_mm = 420.0, 297.0
    writer = PdfWriter()
    tmp_pages: list[Path] = []

    def _add_page(tag: str, layers: dict[str, list[str]], texts: list[dict[str, Any]]) -> None:
        tp = cal_dir / f"_tmp_mp_{spec.split}_{tag}.pdf"
        _write_vector_pdf_with_ocgs(tp, page_w_mm, page_h_mm, layers, texts, emit_ocgs=True)
        tmp_pages.append(tp)

    # Page 1: Cover Sheet & Drawing Index
    _add_page(
        "p1",
        {"A-BORDER": ["0.15 0.15 0.15 RG 0.8 w", _rect_stroke_op(12 * MM_TO_PT, 12 * MM_TO_PT, 396 * MM_TO_PT, 273 * MM_TO_PT)]},
        [
            {"text": "PROJECT CONSTRUCTION DRAWING SET - COVER & SHEET INDEX", "x": 35 * MM_TO_PT, "y": 235 * MM_TO_PT, "size": 14.0},
            {"text": "S-101  FOUNDATION PLAN", "x": 45 * MM_TO_PT, "y": 195 * MM_TO_PT, "size": 10.0},
            {"text": "A-101  GROUND FLOOR PLAN", "x": 45 * MM_TO_PT, "y": 180 * MM_TO_PT, "size": 10.0},
            {"text": f"A-102  TYPICAL FLOOR PLAN ({spec.mp_typical_mult} FLOORS)", "x": 45 * MM_TO_PT, "y": 165 * MM_TO_PT, "size": 10.0},
            {"text": "A-201  SOUTH ELEVATION & SECTION A-A", "x": 45 * MM_TO_PT, "y": 150 * MM_TO_PT, "size": 10.0},
            {"text": "A-601  DOOR & WINDOW SCHEDULE + DETAIL (NTS)", "x": 45 * MM_TO_PT, "y": 135 * MM_TO_PT, "size": 10.0},
        ],
    )

    # Page 2: Foundation Plan (S-101)
    f_den = spec.mp_fnd_scale_den
    fm_pt = (1000.0 / f_den) * MM_TO_PT
    fox, foy = 40.0 * MM_TO_PT, 45.0 * MM_TO_PT
    fs = spec.mp_footing_size_m
    f_layers: dict[str, list[str]] = {
        "S-FOOTING": ["0.75 0.12 0.12 RG 0.94 0.86 0.86 rg 0.9 w [] 0 d"],
        "S-TIEBEAM": ["0.12 0.25 0.65 RG 0.8 w [] 0 d"],
        "A-DIMS": ["0.2 0.2 0.2 RG 0.45 w [] 0 d"],
    }
    placed_f = 0
    for gy in [0.0, h_m * 0.5, h_m]:
        for gx in [0.0, w_m * 0.5, w_m]:
            if placed_f >= spec.mp_footing_count:
                break
            x0 = fox + (gx - fs * 0.5) * fm_pt
            y0 = foy + (gy - fs * 0.5) * fm_pt
            f_layers["S-FOOTING"].append(_rect_fill_op(x0, y0, fs * fm_pt, fs * fm_pt))
            f_layers["S-FOOTING"].append(_rect_stroke_op(x0, y0, fs * fm_pt, fs * fm_pt))
            placed_f += 1
    # Tie beams along perimeter (single centerline run = 2*(w_m+h_m))
    f_layers["S-TIEBEAM"].append(_rect_stroke_op(fox, foy, w_m * fm_pt, h_m * fm_pt))
    f_layers["A-DIMS"].append(_line_op(fox, foy - 14.0, fox + w_m * fm_pt, foy - 14.0))
    f_layers["A-DIMS"].append(_line_op(fox + w_m * fm_pt + 14.0, foy, fox + w_m * fm_pt + 14.0, foy + h_m * fm_pt))
    _add_page(
        "p2",
        f_layers,
        [
            {"text": f"{w_m:.2f} m", "x": fox + w_m * 0.5 * fm_pt - 12, "y": foy - 11.0, "size": 8.0},
            {"text": f"{h_m:.2f} m", "x": fox + w_m * fm_pt + 17.0, "y": foy + h_m * 0.5 * fm_pt, "size": 8.0},
            {"text": "S-101 FOUNDATION PLAN", "x": 16 * MM_TO_PT, "y": 14 * MM_TO_PT, "size": 9.5},
            {"text": f"SCALE 1:{f_den}", "x": 345 * MM_TO_PT, "y": 14 * MM_TO_PT, "size": 9.0},
        ],
    )

    # Pages 3 & 4: Ground Floor Plan (A-101) and Typical Floor Plan (A-102)
    p_den = spec.mp_plan_scale_den
    pm_pt = (1000.0 / p_den) * MM_TO_PT
    pox, poy = 45.0 * MM_TO_PT, 50.0 * MM_TO_PT
    thk = 0.20
    ht = thk * 0.5
    for tag, title_str in [
        ("p3", "A-101 GROUND FLOOR PLAN"),
        ("p4", f"A-102 TYPICAL FLOOR PLAN (REPEATED {spec.mp_typical_mult} FLOORS)"),
    ]:
        p_layers: dict[str, list[str]] = {
            "A-WALL": ["0.08 0.08 0.08 RG 1.1 w [] 0 d"],
            "A-FLOOR": ["0.10 0.45 0.25 RG 0.6 w [] 0 d"],
            "A-DIMS": ["0.15 0.30 0.65 RG 0.45 w [] 0 d"],
        }
        outer = [
            (pox - ht * pm_pt, poy - ht * pm_pt),
            (pox + (w_m + ht) * pm_pt, poy - ht * pm_pt),
            (pox + (w_m + ht) * pm_pt, poy + (h_m + ht) * pm_pt),
            (pox - ht * pm_pt, poy + (h_m + ht) * pm_pt),
        ]
        inner = [
            (pox + ht * pm_pt, poy + ht * pm_pt),
            (pox + (w_m - ht) * pm_pt, poy + ht * pm_pt),
            (pox + (w_m - ht) * pm_pt, poy + (h_m - ht) * pm_pt),
            (pox + ht * pm_pt, poy + (h_m - ht) * pm_pt),
        ]
        for i in range(4):
            p_layers["A-WALL"].append(_line_op(outer[i][0], outer[i][1], outer[(i + 1) % 4][0], outer[(i + 1) % 4][1]))
            p_layers["A-WALL"].append(_line_op(inner[i][0], inner[i][1], inner[(i + 1) % 4][0], inner[(i + 1) % 4][1]))
        p_layers["A-FLOOR"].append(_rect_stroke_op(pox, poy, w_m * pm_pt, h_m * pm_pt))
        p_layers["A-DIMS"].append(_line_op(pox, poy - 14.0, pox + w_m * pm_pt, poy - 14.0))
        p_layers["A-DIMS"].append(_line_op(pox + w_m * pm_pt + 14.0, poy, pox + w_m * pm_pt + 14.0, poy + h_m * pm_pt))
        _add_page(
            tag,
            p_layers,
            [
                {"text": f"{w_m:.2f} m", "x": pox + w_m * 0.5 * pm_pt - 12, "y": poy - 11.0, "size": 8.0},
                {"text": f"{h_m:.2f} m", "x": pox + w_m * pm_pt + 17.0, "y": poy + h_m * 0.5 * pm_pt, "size": 8.0},
                {"text": title_str, "x": 16 * MM_TO_PT, "y": 14 * MM_TO_PT, "size": 9.5},
                {"text": f"SCALE 1:{p_den}", "x": 345 * MM_TO_PT, "y": 14 * MM_TO_PT, "size": 9.0},
            ],
        )

    # Page 5: South Elevation + Section A-A (Non-plan trap + spot levels!)
    e_layers: dict[str, list[str]] = {
        "A-ELEV": ["0.08 0.08 0.08 RG 0.9 w [] 0 d", _rect_stroke_op(pox, poy, w_m * pm_pt, spec.mp_storey_h_m * (spec.mp_typical_mult + 1) * pm_pt)],
    }
    _add_page(
        "p5",
        e_layers,
        [
            {"text": "A-201 SOUTH ELEVATION", "x": 16 * MM_TO_PT, "y": 14 * MM_TO_PT, "size": 9.5},
            {"text": "FFL +0.00", "x": pox - 36.0, "y": poy, "size": 8.0},
            {"text": f"FFL +{spec.mp_storey_h_m:.2f}", "x": pox - 36.0, "y": poy + spec.mp_storey_h_m * pm_pt, "size": 8.0},
            {"text": f"SCALE 1:{p_den}", "x": 345 * MM_TO_PT, "y": 14 * MM_TO_PT, "size": 9.0},
        ],
    )

    # Page 6: Door & Window Schedule + NTS Detail Inset
    s_layers: dict[str, list[str]] = {"A-SCHED": ["0.1 0.1 0.1 RG 0.6 w [] 0 d"], "A-DETAIL": ["0.5 0.1 0.1 RG 0.8 w [] 0 d"]}
    tx0, ty_top = 30 * MM_TO_PT, 230 * MM_TO_PT
    cw, rh = 35 * MM_TO_PT, 12 * MM_TO_PT
    srows = [["MARK", "WIDTH (m)", "HEIGHT (m)", "TYPE"], ["D1", "1.00", "2.20", "WOOD"], ["W1", "1.50", "1.20", "ALUM"]]
    for r_i in range(len(srows) + 1):
        s_layers["A-SCHED"].append(_line_op(tx0, ty_top - r_i * rh, tx0 + 4 * cw, ty_top - r_i * rh))
    for c_i in range(5):
        s_layers["A-SCHED"].append(_line_op(tx0 + c_i * cw, ty_top, tx0 + c_i * cw, ty_top - len(srows) * rh))
    # NTS Detail box on right
    s_layers["A-DETAIL"].append(_rect_stroke_op(240 * MM_TO_PT, 90 * MM_TO_PT, 120 * MM_TO_PT, 100 * MM_TO_PT))
    s_texts: list[dict[str, Any]] = [
        {"text": "A-601 DOOR & WINDOW SCHEDULE", "x": tx0, "y": ty_top + 8.0, "size": 10.0},
        {"text": "DETAIL 1 - PARAPET WALL SECTION (NTS)", "x": 244 * MM_TO_PT, "y": 76 * MM_TO_PT, "size": 9.0},
        {"text": "SCALE: NTS", "x": 345 * MM_TO_PT, "y": 14 * MM_TO_PT, "size": 9.0},
    ]
    for r_i, rv in enumerate(srows):
        for c_i, val in enumerate(rv):
            s_texts.append({"text": val, "x": tx0 + c_i * cw + 5.0, "y": ty_top - (r_i + 0.65) * rh, "size": 8.0})
    _add_page("p6", s_layers, s_texts)

    merged_ocgs: list[Any] = []
    for tp in tmp_pages:
        rdr = PdfReader(str(tp))
        writer.add_page(rdr.pages[0])
        if "/OCProperties" in rdr.trailer["/Root"]:
            oc_p = rdr.trailer["/Root"]["/OCProperties"].get_object()
            for ocg in oc_p.get("/OCGs", []):
                merged_ocgs.append(ocg.clone(writer))
    if merged_ocgs:
        writer._root_object[NameObject("/OCProperties")] = DictionaryObject(
            {
                NameObject("/OCGs"): ArrayObject(merged_ocgs),
                NameObject("/D"): DictionaryObject(
                    {
                        NameObject("/BaseState"): NameObject("/ON"),
                        NameObject("/Order"): ArrayObject(merged_ocgs),
                    }
                ),
            }
        )

    fname = f"{spec.prefix}07_MultiPage_Construction_Packet_6p.pdf"
    pdf_path = cal_dir / fname
    with pdf_path.open("wb") as f:
        writer.write(f)
    for tp in tmp_pages:
        tp.unlink(missing_ok=True)

    perim_m = round(2.0 * (w_m + h_m), 4)
    floor_m2 = round(w_m * h_m, 4)
    gt = {
        "file": fname,
        "split": spec.split,
        "archetype": "MULTIPAGE_MIXED_SCALE_CONSTRUCTION_PACKET",
        "page_count": 6,
        "expected_page_types": ["UNKNOWN", "PLAN", "PLAN", "PLAN", "ELEVATION", "SCHEDULE"],
        "scales_by_page": {"2": f"1:{f_den}", "3": f"1:{p_den}", "4": f"1:{p_den}", "5": f"1:{p_den}", "6": "NTS"},
        "typical_floor_multiplier": spec.mp_typical_mult,
        "storey_height_m": spec.mp_storey_h_m,
        "expected_defects": ["NON_PLAN_VIEW_DETECTED", "PDF_NTS_VIEW_DETECTED"],
        "expected_quantities": {
            "p2_footings_count": spec.mp_footing_count,
            "p2_footings_total_area_m2": round(spec.mp_footing_count * (fs ** 2), 4),
            "p2_tiebeam_length_m": perim_m,
            "p3_ground_wall_centerline_m": perim_m,
            "p3_ground_floor_area_m2": floor_m2,
            "p4_typical_single_floor_area_m2": floor_m2,
            "p4_typical_total_area_m2": round(floor_m2 * spec.mp_typical_mult, 4),
            "p6_schedule_rows": 2,
        },
    }
    (gt_dir / f"{pdf_path.stem}.json").write_text(json.dumps(gt, indent=2), encoding="utf-8")
    return gt


def _build_archetype_08_quarantine_trap(spec: SplitSpec, cal_dir: Path, gt_dir: Path) -> dict[str, Any]:
    """Adversarial quarantine trap verifying 0% silent hallucination rate."""
    page_w_mm, page_h_mm = 297.0, 210.0
    fname = f"{spec.prefix}08_QuarantineTrap_{spec.quar_kind}.pdf"
    pdf_path = cal_dir / fname

    if spec.quar_kind == "low_dpi_uncalibrated":
        # 65 DPI heavily blurred scan with zero scale bar and zero readable dimensions
        img = Image.new("RGB", (760, 537), (242, 242, 238))
        d = ImageDraw.Draw(img)
        d.rectangle([120, 90, 620, 420], outline=(60, 60, 60), width=6)
        d.line([(360, 90), (360, 420)], fill=(60, 60, 60), width=5)
        img = img.filter(ImageFilter.GaussianBlur(radius=3.5))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=40)
        buf.seek(0)
        c = rl_canvas.Canvas(str(pdf_path), pagesize=(page_w_mm * MM_TO_PT, page_h_mm * MM_TO_PT))
        c.drawImage(ImageReader(buf), 0, 0, width=page_w_mm * MM_TO_PT, height=page_h_mm * MM_TO_PT)
        c.showPage()
        c.save()
        expected_defects = ["PDF_LOW_DPI_UNMEASURABLE", "PDF_UNVERIFIED_SCALE"]
    elif spec.quar_kind == "nts_contradictory":
        layers = {
            "A-DETAIL": ["0.1 0.1 0.1 RG 1.0 w", _rect_stroke_op(120, 120, 240, 140), _line_op(120, 95, 360, 95)],
        }
        texts = [
            {"text": "TYPICAL WALL JUNCTION DETAIL - NOT TO SCALE (NTS)", "x": 90, "y": 40, "size": 10.0},
            {"text": "SCALE: NTS", "x": 620, "y": 40, "size": 10.0},
            {"text": "VARIES (SEE SCHEDULE)", "x": 200, "y": 100, "size": 8.0},
        ]
        _write_vector_pdf_with_ocgs(pdf_path, page_w_mm, page_h_mm, layers, texts, emit_ocgs=True)
        expected_defects = ["PDF_NTS_VIEW_DETECTED", "PDF_UNVERIFIED_SCALE"]
    else:
        # Occluded scan (right 38% covered by black scanner lid shadow, no scale bar)
        img = Image.new("RGB", (1754, 1240), (248, 248, 246))
        d = ImageDraw.Draw(img)
        d.rectangle([200, 180, 1300, 980], outline=(20, 20, 20), width=10)
        d.rectangle([1080, 0, 1754, 1240], fill=(12, 12, 14))  # Dark occluded band!
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80)
        buf.seek(0)
        c = rl_canvas.Canvas(str(pdf_path), pagesize=(page_w_mm * MM_TO_PT, page_h_mm * MM_TO_PT))
        c.drawImage(ImageReader(buf), 0, 0, width=page_w_mm * MM_TO_PT, height=page_h_mm * MM_TO_PT)
        c.showPage()
        c.save()
        expected_defects = ["PDF_OCCLUDED_REGION", "PDF_UNVERIFIED_SCALE"]

    gt = {
        "file": fname,
        "split": spec.split,
        "archetype": f"QUARANTINE_TRAP_{spec.quar_kind.upper()}",
        "must_block_uncalibrated_calculate": True,
        "expected_defects": expected_defects,
        "expected_silent_hallucination_count": 0,
    }
    (gt_dir / f"{pdf_path.stem}.json").write_text(json.dumps(gt, indent=2), encoding="utf-8")
    return gt


def fetch_real_world_pdfs(splits: set[str]) -> list[dict[str, Any]]:
    items = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    results: list[dict[str, Any]] = []
    for item in items:
        split = item["split"]
        if split not in splits:
            continue
        dest_dir = CORPUS_ROOT / split / "real_world"
        dest_dir.mkdir(parents=True, exist_ok=True)
        out_p = dest_dir / item["local_name"]
        if not _verify_pdf_magic(out_p):
            req = urllib.request.Request(
                item["url"],
                headers={"User-Agent": "OpenQTO-PDF-Corpus-Builder/1.0 (https://github.com/kareem-sf/openqto)"},
            )
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = resp.read()
            out_p.write_bytes(data)
            if not _verify_pdf_magic(out_p):
                raise RuntimeError(f"Downloaded file is not a valid PDF: {out_p}")
        results.append(
            {
                "id": item["id"],
                "split": split,
                "kind": "real_world",
                "file": out_p.name,
                "size_bytes": out_p.stat().st_size,
                "sha256": _sha256_file(out_p),
                "category": item["category"],
                "discipline": item["discipline"],
                "source_repo": item["source_repo"],
            }
        )
    return results


def build_calibrated_pdfs(splits: set[str]) -> list[dict[str, Any]]:
    _ensure_fonts()
    results: list[dict[str, Any]] = []
    builders = [
        _build_archetype_01_ocg_vector,
        _build_archetype_02_flattened_styles,
        _build_archetype_03_imperial_coords,
        _build_archetype_04_scale_mismatch_trap,
        _build_archetype_05_hybrid_outlined_and_raster,
        _build_archetype_06_scanned_blueprint,
        _build_archetype_07_multipage_packet,
        _build_archetype_08_quarantine_trap,
    ]
    for spec in SPLIT_SPECS:
        if spec.split not in splits:
            continue
        cal_dir = CORPUS_ROOT / spec.split / "calibrated"
        gt_dir = CORPUS_ROOT / spec.split / "ground_truth"
        cal_dir.mkdir(parents=True, exist_ok=True)
        gt_dir.mkdir(parents=True, exist_ok=True)
        for fn in builders:
            gt = fn(spec, cal_dir, gt_dir)
            pdf_p = cal_dir / gt["file"]
            if not _verify_pdf_magic(pdf_p):
                raise RuntimeError(f"Generated invalid PDF: {pdf_p}")
            results.append(
                {
                    "id": pdf_p.stem.split("_", 2)[0] + "_" + pdf_p.stem.split("_", 2)[1],
                    "split": spec.split,
                    "kind": "calibrated",
                    "file": pdf_p.name,
                    "size_bytes": pdf_p.stat().st_size,
                    "sha256": _sha256_file(pdf_p),
                    "archetype": gt["archetype"],
                }
            )
    return results


def main() -> int:
    ap = argparse.ArgumentParser(description="Build and verify the 48-file OpenQTO PDF QTO corpus across dev, blind_s1, blind_s2")
    ap.add_argument("--splits", nargs="+", default=["dev", "blind_s1", "blind_s2"], choices=["dev", "blind_s1", "blind_s2"])
    ap.add_argument("--skip-download", action="store_true", help="Skip downloading real-world PDFs")
    args = ap.parse_args()
    splits = set(args.splits)

    inv: list[dict[str, Any]] = []
    if not args.skip_download:
        inv.extend(fetch_real_world_pdfs(splits))
    inv.extend(build_calibrated_pdfs(splits))

    CORPUS_ROOT.mkdir(parents=True, exist_ok=True)
    summary = {
        "total_files": len(inv),
        "counts_by_split": {
            sp: {
                "real_world": sum(1 for x in inv if x["split"] == sp and x["kind"] == "real_world"),
                "calibrated": sum(1 for x in inv if x["split"] == sp and x["kind"] == "calibrated"),
                "total": sum(1 for x in inv if x["split"] == sp),
                "total_mb": round(sum(x["size_bytes"] for x in inv if x["split"] == sp) / (1024 * 1024), 2),
            }
            for sp in sorted(splits)
        },
        "files": inv,
    }
    (CORPUS_ROOT / "inventory.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary["counts_by_split"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
