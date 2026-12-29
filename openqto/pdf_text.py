"""PDF text extraction, Arabic RTL & Imperial fraction normalization, sheet-role classification, and schedule parsing.

Supports both bordered vector-grid tables and borderless column-aligned schedules/BOQs, using pypdfium2
(BSD-3-Clause / Apache-2.0) when available with a 100% pure-Python pypdf (BSD-3-Clause) fallback.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pypdf import PdfReader

from ._geom_compat import Point, Polygon, STRtree, box
from .arabic_text import normalize_arabic_indic_digits, normalize_pdf_text
from .geometry_ops import ExtractedGeomItem
from .intelligence import (
    SCHEDULE_TITLE_HINTS,
    DecodedTextEntity,
    classify_view_type_from_texts,
    detect_nts_or_sld_texts,
)
from .models import ExtractedSchedule, ViewType
from .pdf_stream import PT_TO_MM, build_page_to_upright_mm_matrix

try:
    import pypdfium2 as _pdfium  # type: ignore[import-not-found]

    HAS_PYPDFIUM2 = True
except Exception:
    _pdfium = None
    HAS_PYPDFIUM2 = False


@dataclass
class PDFTextSpan:
    text: str
    raw_text: str
    x0_mm: float
    y0_mm: float
    x1_mm: float
    y1_mm: float
    height_mm: float
    page_index: int
    is_readable: bool
    is_arabic: bool
    encoding_method: str
    source: str = "pdf_vector"

    @property
    def cx_mm(self) -> float:
        return (self.x0_mm + self.x1_mm) * 0.5

    @property
    def cy_mm(self) -> float:
        return (self.y0_mm + self.y1_mm) * 0.5


SCHEDULE_HEADER_KEYWORDS = (
    "mark", "type", "width", "height", "size", "qty", "count", "quantity", "desc", "description",
    "unit", "area", "finish", "material", "rebar", "reinforcement", "footing", "column", "beam",
    "door", "window", "opening", "schedule", "boq", "item", "code", "remarks", "notes",
    "panel", "db", "smdb", "mdb", "msb", "distribution", "circuit", "ckt", "breaker", "feeder",
    "cable", "wire", "conductor", "conduit", "cpc", "earth", "mcb", "mccb", "load",
    "نموذج", "النوع", "العرض", "الارتفاع", "المقاس", "العدد", "الكمية", "البيان", "الوحدة",
    "التسليح", "قواعد", "أعمدة", "كمرات", "أبواب", "شبابيك", "ملاحظات", "جدول",
    "لوحة", "توزيع", "دوائر", "دائرة", "قاطع", "كابل", "سلك", "أسلاك", "مغذي", "أرضي", "ماسورة",
)

COVER_INDEX_RE = re.compile(
    r"(?:\b(sheet\s+index|drawing\s+list|list\s+of\s+drawings?|drawing\s+index|cover\s+sheet|title\s+sheet|"
    r"table\s+of\s+contents|general\s+notes|project\s+construction\s+drawing\s+set|specifications)\b|"
    r"فهرس\s+اللوحات|قائمة\s+اللوحات|ملاحظات\s+عامة|غلاف|HỒ\s+SƠ\s+BẢN\s+VẼ|DANH\s+MỤC\s+BẢN\s+VẼ|TỜ\s+BÌA)",
    re.IGNORECASE,
)

# True NTS markers only: NEVER match standard legal boilerplate "DO NOT SCALE DRAWING" printed on scaled plans!
NTS_RE = re.compile(r"(?:\bN\.?\s*T\.?\s*S\.?\b|\bNOT\s+TO\s+SCALE\b|\bNO\s+SCALE\b|بدون\s+مقياس|غير\s+خاضع\s+للمقياس)", re.IGNORECASE)
IMPERIAL_STACKED_FRAC_RE = re.compile(r"(\d+'\-\d{1,2})\s*(\d)\s+(\d)\"")


def _fix_imperial_stacked_fractions(text: str) -> str:
    """Reconstructs AutoCAD stacked imperial fraction strings like `3'-101 2\"` -> `3'-10 1/2\"`."""
    s = re.sub(r"(\d+'\-\d{1,2})(\d)\s+(\d)\"", r"\1 \2/\3\"", text)
    s = IMPERIAL_STACKED_FRAC_RE.sub(r"\1 \2/\3\"", s)
    return s


def _transform_bbox_with_matrix(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    mat: tuple[float, float, float, float, float, float],
) -> tuple[float, float, float, float]:
    pts = [
        (mat[0] * x0 + mat[2] * y0 + mat[4], mat[1] * x0 + mat[3] * y0 + mat[5]),
        (mat[0] * x1 + mat[2] * y0 + mat[4], mat[1] * x1 + mat[3] * y0 + mat[5]),
        (mat[0] * x1 + mat[2] * y1 + mat[4], mat[1] * x1 + mat[3] * y1 + mat[5]),
        (mat[0] * x0 + mat[2] * y1 + mat[4], mat[1] * x0 + mat[3] * y1 + mat[5]),
    ]
    return (
        min(p[0] for p in pts),
        min(p[1] for p in pts),
        max(p[0] for p in pts),
        max(p[1] for p in pts),
    )


def _extract_spans_pypdfium2(
    pdf_path: Path,
    page_index_1based: int,
    crop_box_pt: tuple[float, float, float, float],
    user_unit: float,
    rotate_deg: int,
) -> list[PDFTextSpan]:
    """Extracts line-grouped text spans with exact upright paper-mm bboxes via pypdfium2 (handles LTR, RTL & fractions)."""
    if not HAS_PYPDFIUM2 or _pdfium is None:
        return []
    mat, _, _ = build_page_to_upright_mm_matrix(crop_box_pt, user_unit=user_unit, rotate_deg=rotate_deg)
    spans: list[PDFTextSpan] = []
    doc = _pdfium.PdfDocument(str(pdf_path))
    try:
        page = doc[page_index_1based - 1]
        tp = page.get_textpage()
        n_chars = tp.count_chars()
        if n_chars <= 0:
            return []

        raw_full = tp.get_text_range(0, n_chars)
        chars: list[tuple[str, float, float, float, float]] = []
        for idx in range(min(n_chars, len(raw_full))):
            ch = raw_full[idx]
            if ch in ("\r", "\n", "\x00"):
                chars.append(("\n", 0.0, 0.0, 0.0, 0.0))
                continue
            try:
                l_pt, b_pt, r_pt, t_pt = tp.get_charbox(idx, loose=True)
            except Exception:
                continue
            if not all(math.isfinite(v) for v in (l_pt, b_pt, r_pt, t_pt)):
                continue
            # PDFium get_charbox returns raw unrotated user-space coords (before UserUnit, CropBox, or Rotate)
            ux0, uy0, ux1, uy1 = _transform_bbox_with_matrix(l_pt, b_pt, r_pt, t_pt, mat)
            chars.append((ch, ux0, uy0, ux1, uy1))

        # Group contiguous characters into logical horizontal OR vertical runs (supports LTR, RTL & 90/270-deg rotated text)
        cur_chars: list[tuple[str, float, float, float, float]] = []
        run_orient: str = ""  # "", "H", or "V"

        def _flush() -> None:
            nonlocal cur_chars, run_orient
            if not cur_chars:
                run_orient = ""
                return
            non_ws = [c for c in cur_chars if not c[0].isspace()]
            if not non_ws:
                cur_chars = []
                run_orient = ""
                return
            x0 = min(c[1] for c in non_ws)
            y0 = min(c[2] for c in non_ws)
            x1 = max(c[3] for c in non_ws)
            y1 = max(c[4] for c in non_ws)
            is_vert = run_orient == "V"
            char_size_mm = max(0.8, (x1 - x0) if is_vert else (y1 - y0))

            # Build string preserving explicit spaces and inserting space only on true word gaps (>= 0.45 * char_size_mm)
            out_s: list[str] = []
            prev_c: tuple[str, float, float, float, float] | None = None
            for ch, cx0, cy0, cx1, cy1 in cur_chars:
                if ch.isspace():
                    if out_s and out_s[-1] != " ":
                        out_s.append(" ")
                    continue
                if prev_c is not None:
                    if is_vert:
                        gap = max(0.0, cy0 - prev_c[4], prev_c[2] - cy1)
                    else:
                        gap = max(0.0, cx0 - prev_c[3], prev_c[1] - cx1)
                    if gap > char_size_mm * 0.45 and out_s and out_s[-1] != " ":
                        out_s.append(" ")
                out_s.append(ch)
                prev_c = (ch, cx0, cy0, cx1, cy1)

            raw_s = "".join(out_s).strip()
            raw_s = re.sub(r"\s{2,}", " ", raw_s)
            if raw_s:
                raw_s = _fix_imperial_stacked_fractions(raw_s)
                dec = normalize_pdf_text(raw_s)
                spans.append(
                    PDFTextSpan(
                        text=dec.text,
                        raw_text=raw_s,
                        x0_mm=round(x0, 3),
                        y0_mm=round(y0, 3),
                        x1_mm=round(x1, 3),
                        y1_mm=round(y1, 3),
                        height_mm=round(char_size_mm, 3),
                        page_index=page_index_1based,
                        is_readable=dec.is_readable,
                        is_arabic=dec.is_arabic,
                        encoding_method=dec.encoding_method,
                        source="pypdfium2_vector",
                    )
                )
            cur_chars = []
            run_orient = ""

        last_non_ws: tuple[str, float, float, float, float] | None = None
        for item in chars:
            ch, x0, y0, x1, y1 = item
            if ch == "\n":
                _flush()
                last_non_ws = None
                continue
            if ch.isspace():
                if cur_chars:
                    cur_chars.append(item)
                continue
            if last_non_ws is not None:
                _, px0, py0, px1, py1 = last_non_ws
                prev_cx, prev_cy = (px0 + px1) * 0.5, (py0 + py1) * 0.5
                cur_cx, cur_cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
                ref_h = max(1.2, py1 - py0, y1 - y0)
                ref_w = max(1.2, px1 - px0, x1 - x0)
                same_line_h = abs(cur_cy - prev_cy) <= ref_h * 0.95
                dist_h = max(0.0, x0 - px1, px0 - x1)
                same_col_v = abs(cur_cx - prev_cx) <= ref_w * 0.95
                dist_v = max(0.0, y0 - py1, py0 - y1)

                is_h_step = same_line_h and dist_h <= ref_h * 2.2
                is_v_step = same_col_v and dist_v <= ref_w * 2.2
                if run_orient == "H":
                    if not is_h_step:
                        _flush()
                elif run_orient == "V":
                    if not is_v_step:
                        _flush()
                else:
                    if is_h_step and (not is_v_step or abs(cur_cx - prev_cx) >= abs(cur_cy - prev_cy)):
                        run_orient = "H"
                    elif is_v_step:
                        run_orient = "V"
                    else:
                        _flush()
            cur_chars.append(item)
            last_non_ws = item
        _flush()
    finally:
        doc.close()
    return spans


def _extract_spans_pypdf_fallback(
    reader: PdfReader,
    page_index_1based: int,
    crop_box_pt: tuple[float, float, float, float],
    user_unit: float,
    rotate_deg: int,
) -> list[PDFTextSpan]:
    """100% pure-Python pypdf positioned text extractor fallback for Tier 0 offline sandboxes."""
    page = reader.pages[page_index_1based - 1]
    mat, _, _ = build_page_to_upright_mm_matrix(crop_box_pt, user_unit=user_unit, rotate_deg=rotate_deg)
    spans: list[PDFTextSpan] = []

    def _visitor(text: str, cm: list[float], tm: list[float], _font_dict: Any, font_size: float) -> None:
        raw_s = (text or "").strip()
        if not raw_s:
            return
        # Effective position in PDF user space: tm translated by cm
        tx = float(tm[4]) * float(cm[0]) + float(tm[5]) * float(cm[2]) + float(cm[4])
        ty = float(tm[4]) * float(cm[1]) + float(tm[5]) * float(cm[3]) + float(cm[5])
        fs_pt = max(2.0, abs(float(font_size or 8.0)) * max(abs(float(tm[3])), abs(float(tm[0])), 1.0))
        w_pt = max(fs_pt * 0.5, len(raw_s) * fs_pt * 0.52)
        ux0, uy0, ux1, uy1 = _transform_bbox_with_matrix(tx, ty, tx + w_pt, ty + fs_pt, mat)
        raw_s = _fix_imperial_stacked_fractions(raw_s)
        dec = normalize_pdf_text(raw_s)
        spans.append(
            PDFTextSpan(
                text=dec.text,
                raw_text=raw_s,
                x0_mm=round(ux0, 3),
                y0_mm=round(uy0, 3),
                x1_mm=round(ux1, 3),
                y1_mm=round(uy1, 3),
                height_mm=round(max(0.8, fs_pt * user_unit * PT_TO_MM), 3),
                page_index=page_index_1based,
                is_readable=dec.is_readable,
                is_arabic=dec.is_arabic,
                encoding_method=dec.encoding_method,
                source="pypdf_pure",
            )
        )

    try:
        page.extract_text(visitor_text=_visitor)
    except Exception:
        pass
    return spans


def extract_pdf_page_texts(
    pdf_path: Path,
    reader: PdfReader,
    page_index_1based: int,
    crop_box_pt: tuple[float, float, float, float],
    user_unit: float,
    rotate_deg: int,
    *,
    x_offset_mm: float = 0.0,
    raw_text_op_count: int | None = None,
) -> tuple[list[PDFTextSpan], list[DecodedTextEntity], dict[str, int]]:
    """Extracts positioned PDF text spans (pypdfium2 primary, pypdf pure-Python fallback) + DecodedTextEntities."""
    # Outlined-text / pure-vector CAD pages with 0 PDF text operators (Tj/TJ/'/") have no embedded PDF text;
    # skipping the pypdf ContentStream AST fallback avoids 3-5s + >500 MB RSS overhead on 1.5M-op CAD sheets.
    if raw_text_op_count == 0:
        return [], [], {}

    spans = _extract_spans_pypdfium2(pdf_path, page_index_1based, crop_box_pt, user_unit, rotate_deg)
    if not spans:
        spans = _extract_spans_pypdf_fallback(reader, page_index_1based, crop_box_pt, user_unit, rotate_deg)

    decoded_entities: list[DecodedTextEntity] = []
    enc_stats: dict[str, int] = defaultdict(int)
    for idx, sp in enumerate(spans, start=1):
        enc_stats["total"] += 1
        enc_stats[sp.encoding_method] += 1
        if sp.is_arabic:
            enc_stats["arabic_count"] += 1
        if not sp.is_readable:
            enc_stats["unreadable_count"] += 1
        decoded_entities.append(
            DecodedTextEntity(
                handle=f"PT{page_index_1based}_{idx}",
                layer="PDF_TEXT",
                text=sp.text,
                x=round(sp.cx_mm + x_offset_mm, 3),
                y=round(sp.cy_mm, 3),
                height=sp.height_mm,
                is_readable=sp.is_readable,
                is_arabic=sp.is_arabic,
                encoding_method=sp.encoding_method,
            )
        )
    return spans, decoded_entities, dict(enc_stats)


def classify_pdf_sheet_role(
    texts: list[str],
    *,
    vector_item_count: int,
    schedules_count: int,
    has_raster_plan: bool,
    layer_entity_counts: dict[str, int] | None = None,
) -> tuple[ViewType, str, list[str], bool]:
    """Classifies a PDF page/viewport into (ViewType, sheet_role, evidence_texts, is_nts)."""
    joined = "\n".join(texts)
    is_nts = bool(NTS_RE.search(joined)) or detect_nts_or_sld_texts(texts)
    vtype, ev = classify_view_type_from_texts(texts)

    # Language-independent CAD OCG layer signal when text evidence did not explicitly prove a PLAN
    if vtype == "PLAN" and not ev and layer_entity_counts:
        elev_cnt = sum(c for k, c in layer_entity_counts.items() if re.search(r"(?:^|[\-_])(elev|ansicht|fassade|facade)", k, re.I))
        sect_cnt = sum(c for k, c in layer_entity_counts.items() if re.search(r"(?:^|[\-_])(sect|schnitt|coupe|corte)", k, re.I))
        detl_cnt = sum(c for k, c in layer_entity_counts.items() if re.search(r"(?:^|[\-_])(detl|detail|detials)", k, re.I))
        wall_cnt = sum(c for k, c in layer_entity_counts.items() if re.search(r"(?:^|[\-_])(wall|flor|area|room|cols)", k, re.I))
        if sect_cnt >= max(10, wall_cnt * 2):
            vtype = "SECTION"
        elif elev_cnt >= max(10, wall_cnt * 2):
            vtype = "ELEVATION"
        elif detl_cnt >= max(10, wall_cnt * 2):
            vtype = "DETAIL"

    cover_hits = [t.strip() for t in texts if COVER_INDEX_RE.search(t)][:4]
    if cover_hits and not has_raster_plan:
        has_drawing_list = any(
            re.search(r"\b(sheet\s+index|drawing\s+list|list\s+of\s+drawings?|drawing\s+index|cover\s+sheet|title\s+sheet|table\s+of\s+contents)\b", h, re.I)
            for h in cover_hits
        )
        if vector_item_count < 150 or (has_drawing_list and vector_item_count < 6000):
            return "UNKNOWN", "COVER_OR_SPEC_TEXT", cover_hits or ev, is_nts

    if vtype == "ELEVATION":
        return "ELEVATION", "ELEVATION_OR_SECTION", ev, is_nts
    if vtype == "SECTION":
        return "SECTION", "ELEVATION_OR_SECTION", ev, is_nts
    if vtype == "DETAIL":
        return "DETAIL", "DETAIL_OR_NTS", ev, is_nts
    if vtype == "SCHEDULE":
        return "SCHEDULE", "SCHEDULE_TABLE_SHEET", ev, is_nts
    if schedules_count > 0 and vtype not in ("PLAN",) and vector_item_count < 250:
        return "SCHEDULE", "SCHEDULE_TABLE_SHEET", ev, is_nts
    if is_nts and vtype != "PLAN":
        return "DETAIL", "DETAIL_OR_NTS", ev, is_nts
    if vtype == "PLAN":
        return "PLAN", "PLAN", ev, is_nts
    if vector_item_count >= 15 or has_raster_plan:
        return "PLAN", "PLAN", ev, is_nts
    if schedules_count > 0:
        return "SCHEDULE", "SCHEDULE_TABLE_SHEET", ev, is_nts
    if vector_item_count >= 1 and len(texts) <= 6:
        return "PLAN", "PLAN", ev, is_nts
    return "UNKNOWN", "COVER_OR_SPEC_TEXT", ev, is_nts


def _classify_schedule_type(title_and_headers: str) -> str:
    from .electrical import is_electrical_db_schedule

    if is_electrical_db_schedule(title_and_headers, []):
        return "ELECTRICAL_DB"
    low = title_and_headers.lower()
    for skind, words in SCHEDULE_TITLE_HINTS.items():
        if any(w in low for w in words):
            return skind
    if any(w in low for w in ("boq", "bill of quantities", "مقايسة", "حصر")):
        return "BOQ"
    return "GENERIC"


def reconstruct_pdf_schedules(
    items: list[ExtractedGeomItem],
    spans: list[PDFTextSpan],
    *,
    page_index_1based: int,
    x_offset_mm: float = 0.0,
    start_id: int = 1,
    paper_w_mm: float = 0.0,
    paper_h_mm: float = 0.0,
) -> list[ExtractedSchedule]:
    """Reconstructs both bordered vector-grid tables AND borderless column-aligned engineering schedules."""
    schedules: list[ExtractedSchedule] = []
    used_bboxes: list[Polygon] = []
    sched_seq = start_id
    page_area_mm2 = max(1.0, paper_w_mm * paper_h_mm) if (paper_w_mm > 0 and paper_h_mm > 0) else 0.0

    # 1. Bordered Vector Line-Grid Tables (handles PDF paper-mm coordinates cleanly)
    horiz_segs: list[tuple[float, float, float]] = []
    vert_segs: list[tuple[float, float, float]] = []
    for it in items:
        if it.geom is None:
            continue
        coords_list: list[list[tuple[float, float]]] = []
        if it.geom.geom_type == "LineString":
            coords_list.append([(float(c[0]) - x_offset_mm, float(c[1])) for c in it.geom.coords])
        elif it.geom.geom_type == "Polygon":
            coords_list.append([(float(c[0]) - x_offset_mm, float(c[1])) for c in it.geom.exterior.coords])
        for coords in coords_list:
            for i in range(len(coords) - 1):
                x1, y1 = coords[i]
                x2, y2 = coords[i + 1]
                dx, dy = abs(x2 - x1), abs(y2 - y1)
                if dy <= max(0.3, dx * 0.01) and dx >= 15.0:
                    horiz_segs.append(((y1 + y2) * 0.5, min(x1, x2), max(x1, x2)))
                elif dx <= max(0.3, dy * 0.01) and dy >= 10.0:
                    vert_segs.append(((x1 + x2) * 0.5, min(y1, y2), max(y1, y2)))

    span_groups: dict[tuple[int, int], list[tuple[float, float, float]]] = defaultdict(list)
    for y, xmin, xmax in horiz_segs:
        w = xmax - xmin
        tol = max(1.5, w * 0.03)
        span_groups[(round(xmin / tol), round(xmax / tol))].append((y, xmin, xmax))

    grid_bubble_re = re.compile(r"^(?:[A-Z]{1,2}|\d{1,2})$")
    bordered_candidates: list[tuple[float, Polygon, ExtractedSchedule]] = []

    for entries in span_groups.values():
        if len(entries) < 3:
            continue
        xmin = min(e[1] for e in entries)
        xmax = max(e[2] for e in entries)
        w = xmax - xmin
        ys_raw = sorted((e[0] for e in entries), reverse=True)
        ys: list[float] = []
        for y in ys_raw:
            if not ys or abs(y - ys[-1]) > 1.5:
                ys.append(y)
        if len(ys) < 3 or len(ys) > 120:
            continue
        ymin, ymax = ys[-1], ys[0]
        h = ymax - ymin
        if h < 8.0:
            continue

        # General physical filter: real engineering schedule rows are 3-22 mm tall on paper;
        # giant bays (median > 22 mm or sparse bays > 45 mm) are structural column grids / sheet frames!
        row_heights = [ys[ri] - ys[ri + 1] for ri in range(len(ys) - 1)]
        med_row_h = sorted(row_heights)[len(row_heights) // 2]
        if med_row_h > 22.0 or (len(row_heights) <= 6 and max(row_heights) > 45.0):
            continue

        xs_raw = sorted(
            vx
            for vx, vy0, vy1 in vert_segs
            if (xmin - w * 0.04) <= vx <= (xmax + w * 0.04) and (min(vy1, ymax) - max(vy0, ymin)) >= 0.45 * h
        )
        xs: list[float] = []
        for vx in xs_raw:
            if not xs or abs(vx - xs[-1]) > 1.5:
                xs.append(vx)
        if len(xs) < 3 or len(xs) > 25:
            continue

        cell_texts: dict[tuple[int, int], list[str]] = defaultdict(list)
        titles: list[str] = []
        for sp in spans:
            if not sp.is_readable:
                continue
            if xs[0] - 5 <= sp.cx_mm <= xs[-1] + 5 and ymax < sp.cy_mm <= ymax + max(18.0, h * 0.30):
                titles.append(sp.text.strip())
                continue
            if not (xs[0] - 1.0 <= sp.cx_mm <= xs[-1] + 1.0 and ys[-1] - 1.0 <= sp.cy_mm <= ys[0] + 1.0):
                continue
            r_idx = next((ri for ri in range(len(ys) - 1) if ys[ri + 1] - 0.5 <= sp.cy_mm <= ys[ri] + 0.5), -1)
            c_idx = next((ci for ci in range(len(xs) - 1) if xs[ci] - 0.5 <= sp.cx_mm <= xs[ci + 1] + 0.5), -1)
            if r_idx >= 0 and c_idx >= 0:
                cell_texts[(r_idx, c_idx)].append(sp.text.strip())

        if len(cell_texts) < 4:
            continue

        # Reject page-spanning low-occupancy drawing borders / structural frames
        total_cells = max(1, (len(ys) - 1) * (len(xs) - 1))
        occ_ratio = len(cell_texts) / total_cells
        grid_area = (xs[-1] - xs[0]) * (ys[0] - ys[-1])
        if page_area_mm2 > 0.0 and (grid_area / page_area_mm2) > 0.55 and occ_ratio < 0.35:
            continue
        if occ_ratio < 0.18:
            continue

        matrix: list[list[str]] = []
        for ri in range(len(ys) - 1):
            row_vals = [" ".join(cell_texts.get((ri, ci), [])).strip() for ci in range(len(xs) - 1)]
            if any(row_vals):
                matrix.append(row_vals)
        if len(matrix) < 2:
            continue

        title = titles[0] if titles else ""
        start_r = 0
        non_empty_0 = [v for v in matrix[0] if v]
        if len(non_empty_0) == 1 and len(matrix) >= 3:
            if not title:
                title = non_empty_0[0]
            start_r = 1

        headers = [hv if hv else f"Col_{i + 1}" for i, hv in enumerate(matrix[start_r])]
        # Reject structural grid-axis frames (header cells dominated by single-token bubbles like A, B, C, 1, 2, 3)
        hdr_non_empty = [v for v in matrix[start_r] if v]
        bubble_hits = sum(1 for v in hdr_non_empty if grid_bubble_re.match(v.strip()))
        hdr_kw_hits = sum(
            1 for kw in SCHEDULE_HEADER_KEYWORDS if kw in f"{title} {' '.join(hdr_non_empty)}".lower()
        )
        if hdr_non_empty and (bubble_hits / len(hdr_non_empty)) >= 0.45 and hdr_kw_hits == 0:
            continue

        data_rows = [
            {headers[i]: rv[i] for i in range(len(headers))}
            for rv in matrix[start_r + 1 :]
            if any(rv)
        ]
        if not data_rows:
            continue

        tb = box(xs[0], ys[-1], xs[-1], ys[0])
        cand_sched = ExtractedSchedule(
            schedule_id="",
            title=title or f"PDF Schedule P{page_index_1based}",
            schedule_type=_classify_schedule_type(f"{title} {' '.join(headers)}"),
            headers=headers,
            rows=data_rows,
            bbox=[round(xs[0] + x_offset_mm, 3), round(ys[-1], 3), round(xs[-1] + x_offset_mm, 3), round(ys[0], 3)],
            source_kind="PDF_VECTOR_GRID",
        )
        bordered_candidates.append((grid_area, tb, cand_sched))

    # Keep true inner schedule tables first; discard outer container frames enclosing any smaller valid schedule!
    bordered_candidates.sort(key=lambda t: t[0])
    for _area, tb, cand_sched in bordered_candidates:
        encloses_or_dups = False
        for ub in used_bboxes:
            if tb.intersects(ub):
                inter = tb.intersection(ub).area
                if inter / max(1e-6, min(tb.area, ub.area)) >= 0.65:
                    encloses_or_dups = True
                    break
        if encloses_or_dups:
            continue
        used_bboxes.append(tb)
        cand_sched.schedule_id = f"PDF_SCHED_{page_index_1based}_{sched_seq}"
        if cand_sched.title == f"PDF Schedule P{page_index_1based}":
            cand_sched.title = f"PDF Schedule P{page_index_1based}-{sched_seq}"
        schedules.append(cand_sched)
        sched_seq += 1

    # 2. Language-Agnostic 2D Cartesian Borderless Schedule Detector (TRIZ Zero-Hardcode Upgrade!)
    # Partitions spans into local 2D spatial blocks BEFORE row grouping so left-side room labels can NEVER
    # merge with right-side titleblocks, checks plan-geometry obstruction, and verifies strict column alignment!
    rem_spans = [
        sp
        for sp in spans
        if sp.is_readable and all(not ub.contains(Point(sp.cx_mm, sp.cy_mm)) for ub in used_bboxes)
    ]
    if len(rem_spans) >= 9:
        # Step 2A: Build local 2D proximity connected components (prevents cross-sheet row bleed!)
        n_rem = len(rem_spans)
        parent_r = list(range(n_rem))

        def _rfind(x: int) -> int:
            while parent_r[x] != x:
                parent_r[x] = parent_r[parent_r[x]]
                x = parent_r[x]
            return x

        def _runion(a: int, b: int) -> None:
            ra, rb = _rfind(a), _rfind(b)
            if ra != rb:
                parent_r[rb] = ra

        # Sweep sorted by cy_mm so dy monotonically increases and stops at max_dy_cap (exact equivalence, O(N log N + kN))
        order_y = sorted(range(n_rem), key=lambda idx: rem_spans[idx].cy_mm)
        max_h_global = max((max(sp.height_mm, 2.0) for sp in rem_spans), default=2.0)
        max_dy_cap = max(14.0, max_h_global * 4.5)
        for pos_a in range(n_rem):
            a_i = order_y[pos_a]
            sa = rem_spans[a_i]
            ha = max(sa.height_mm, 2.0)
            for pos_b in range(pos_a + 1, n_rem):
                b_i = order_y[pos_b]
                sb = rem_spans[b_i]
                dy = sb.cy_mm - sa.cy_mm
                if dy > max_dy_cap:
                    break
                hb = max(sb.height_mm, 2.0)
                hm = ha if ha >= hb else hb
                h_gap = max(0.0, sb.x0_mm - sa.x1_mm, sa.x0_mm - sb.x1_mm)
                if (dy <= max(2.2, hm * 0.85) and h_gap <= max(90.0, hm * 24.0)) or (
                    dy <= max(14.0, hm * 4.5) and (h_gap <= max(10.0, hm * 3.0) or abs(sa.x0_mm - sb.x0_mm) <= max(10.0, hm * 3.0))
                ):
                    _runion(a_i, b_i)

        blocks_map: dict[int, list[PDFTextSpan]] = defaultdict(list)
        for idx_r in range(n_rem):
            blocks_map[_rfind(idx_r)].append(rem_spans[idx_r])

        # Pre-index non-horizontal-rule plan geometry to reject scattered room labels overlaid on floor plans
        plan_geom_items = [
            it.geom
            for it in items
            if it.geom is not None and not it.geom.is_empty and it.layer != "PDF_OUTLINED_TEXT"
        ]
        plan_geom_tree = STRtree(plan_geom_items) if plan_geom_items else None

        def _disambig_headers(raw_hdrs: list[str]) -> list[str]:
            seen_h: dict[str, int] = {}
            out_h: list[str] = []
            for idx_h, h_txt in enumerate(raw_hdrs, start=1):
                base = h_txt.strip() or f"Col_{idx_h}"
                cnt = seen_h.get(base, 0) + 1
                seen_h[base] = cnt
                out_h.append(base if cnt == 1 else f"{base}_{cnt}")
            return out_h

        for blk in blocks_map.values():
            if len(blk) < 9:
                continue
            sorted_sp = sorted(blk, key=lambda s: (-s.cy_mm, s.x0_mm))
            rows_sp: list[list[PDFTextSpan]] = []
            for sp in sorted_sp:
                if rows_sp and abs(sp.cy_mm - rows_sp[-1][0].cy_mm) <= max(2.2, sp.height_mm * 0.75):
                    rows_sp[-1].append(sp)
                else:
                    rows_sp.append([sp])

            i = 0
            while i < len(rows_sp):
                r0 = sorted(rows_sp[i], key=lambda s: s.x0_mm)
                header_joined = " ".join(s.text.lower() for s in r0)
                # Word-boundary header check (avoids substring prose hits like "note", "type", "area" inside sentences!)
                kw_hits = sum(
                    1
                    for kw in SCHEDULE_HEADER_KEYWORDS
                    if re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", header_joined)
                )
                # Reject prose sentences (> 6 words in a single header cell)
                is_compact_hdr = all(len(s.text.split()) <= 6 for s in r0)
                if len(r0) >= 3 and is_compact_hdr and kw_hits >= 2:
                    col_xs = [s.x0_mm for s in r0]
                    col_cxs = [s.cx_mm for s in r0]
                    col_x1s = [s.x1_mm for s in r0]
                    col_spans_w = [max(8.0, (col_xs[ci + 1] - col_xs[ci]) * 0.65) if ci + 1 < len(col_xs) else 40.0 for ci in range(len(col_xs))]
                    headers = _disambig_headers([s.text.strip() for s in r0])
                    block_rows: list[list[PDFTextSpan]] = [r0]
                    j = i + 1
                    while j < len(rows_sp):
                        rj = sorted(rows_sp[j], key=lambda s: s.x0_mm)
                        v_gap = block_rows[-1][0].cy_mm - rj[0].cy_mm
                        if v_gap > max(14.0, r0[0].height_mm * 4.5) or len(rj) < 2:
                            break
                        # Require every cell on row j to align horizontally within at least one column band!
                        aligned_ok = all(
                            any(
                                min(abs(cell.x0_mm - col_xs[ci]), abs(cell.cx_mm - col_cxs[ci]), abs(cell.x1_mm - col_x1s[ci]))
                                <= max(col_spans_w[ci], 18.0)
                                for ci in range(len(col_xs))
                            )
                            for cell in rj
                        )
                        if not aligned_ok:
                            break
                        block_rows.append(rj)
                        j += 1
                    if len(block_rows) >= 3:
                        all_cells = [c for rr in block_rows for c in rr]
                        bx0 = min(c.x0_mm for c in all_cells)
                        by0 = min(c.y0_mm for c in all_cells)
                        bx1 = max(c.x1_mm for c in all_cells)
                        by1 = max(c.y1_mm for c in all_cells)
                        b_area = max(1.0, (bx1 - bx0) * (by1 - by0))
                        # Plan-geometry obstruction guard: reject annotations overlaid on dense floor-plan polygons/walls!
                        obstructed = False
                        if plan_geom_tree is not None and b_area > 50.0:
                            t_box_shifted = box(bx0 + x_offset_mm, by0, bx1 + x_offset_mm, by1)
                            obs_polys = 0
                            obs_len = 0.0
                            for g_idx in plan_geom_tree.query(t_box_shifted):
                                g_ob = plan_geom_items[int(g_idx)]
                                if g_ob.geom_type == "Polygon" and g_ob.area < b_area * 0.85 and t_box_shifted.intersects(g_ob):
                                    obs_polys += 1
                                elif g_ob.geom_type == "LineString":
                                    gb = g_ob.bounds
                                    # Ignore horizontal table separator rules spanning >= 55% of table width
                                    if abs(gb[3] - gb[1]) > 0.6 or (gb[2] - gb[0]) < 0.55 * (bx1 - bx0):
                                        obs_len += float(g_ob.intersection(t_box_shifted).length)
                            if obs_polys >= 4 or (obs_len / math.sqrt(b_area)) > 4.0:
                                obstructed = True

                        if not obstructed:
                            data_rows = []
                            for rj in block_rows[1:]:
                                row_dict = dict.fromkeys(headers, "")
                                for cell in rj:
                                    best_c = min(
                                        range(len(col_xs)),
                                        key=lambda ci: min(abs(cell.x0_mm - col_xs[ci]), abs(cell.cx_mm - col_cxs[ci])),
                                    )
                                    row_dict[headers[best_c]] = (row_dict[headers[best_c]] + " " + cell.text.strip()).strip()
                                if any(row_dict.values()):
                                    data_rows.append(row_dict)
                            # Require >= 50% matrix occupancy and at least one numeric/code column
                            if data_rows:
                                filled = sum(1 for rd in data_rows for v in rd.values() if v)
                                occ = filled / max(1, len(data_rows) * len(headers))
                                has_num_or_code = any(
                                    any(ch.isdigit() for ch in str(v))
                                    for rd in data_rows
                                    for v in rd.values()
                                )
                                if occ >= 0.45 and has_num_or_code:
                                    title_above = next(
                                        (
                                            s.text.strip()
                                            for s in blk
                                            if bx0 - 10 <= s.cx_mm <= bx1 + 10 and by1 < s.cy_mm <= by1 + 20.0
                                        ),
                                        "",
                                    )
                                    schedules.append(
                                        ExtractedSchedule(
                                            schedule_id=f"PDF_SCHED_{page_index_1based}_{sched_seq}",
                                            title=title_above or f"PDF Borderless Schedule P{page_index_1based}-{sched_seq}",
                                            schedule_type=_classify_schedule_type(f"{title_above} {' '.join(headers)}"),
                                            headers=headers,
                                            rows=data_rows,
                                            bbox=[round(bx0 + x_offset_mm, 3), round(by0, 3), round(bx1 + x_offset_mm, 3), round(by1, 3)],
                                            source_kind="PDF_BORDERLESS_TABLE",
                                        )
                                    )
                                    sched_seq += 1
                    i = j
                else:
                    i += 1

    from .electrical import enrich_electrical_schedules

    enrich_electrical_schedules(schedules)
    return schedules


def parse_schedule_opening_lookup(schedules: list[ExtractedSchedule]) -> dict[str, dict[str, float]]:
    """Extracts structured opening dimensions {mark: {width_m, height_m, qty}} from PDF schedules."""
    out: dict[str, dict[str, float]] = {}
    for sc in schedules:
        if sc.schedule_type not in ("DOOR_WINDOW", "GENERIC"):
            continue
        for row in sc.rows:
            low_map = {k.lower(): normalize_arabic_indic_digits(v) for k, v in row.items()}
            mark = ""
            w_val = 0.0
            h_val = 0.0
            q_val = 0.0
            for k, v in low_map.items():
                if any(t in k for t in ("mark", "tag", "code", "نموذج", "رمز")) and v.strip():
                    mark = v.strip().upper()
                elif any(t in k for t in ("size", "dim", "مقاس", "أبعاد", "ابعاد")):
                    m_sz = re.search(r"(\d+(?:\.\d+)?)\s*[xX×*]\s*(\d+(?:\.\d+)?)", v)
                    if m_sz:
                        w_val = float(m_sz.group(1))
                        h_val = float(m_sz.group(2))
                elif any(t in k for t in ("width", "عرض", "w(")) or k == "w":
                    m = re.search(r"\d+(?:\.\d+)?", v)
                    if m:
                        w_val = float(m.group(0))
                elif any(t in k for t in ("height", "ارتفاع", "h(")) or k == "h":
                    m = re.search(r"\d+(?:\.\d+)?", v)
                    if m:
                        h_val = float(m.group(0))
                elif any(t in k for t in ("qty", "count", "no", "عدد")):
                    m = re.search(r"\d+(?:\.\d+)?", v)
                    if m:
                        q_val = float(m.group(0))
            if mark and w_val > 0 and h_val > 0:
                if w_val > 20.0:
                    w_val /= 1000.0
                if h_val > 20.0:
                    h_val /= 1000.0
                entry: dict[str, float] = {"width_m": round(w_val, 4), "height_m": round(h_val, 4)}
                if q_val > 0:
                    entry["qty"] = q_val
                out[mark] = entry
    return out
