"""PDF text extraction, Arabic RTL & Imperial fraction normalization, sheet-role classification, and schedule parsing.

Supports both bordered vector-grid tables and borderless column-aligned schedules/BOQs, using pypdfium2
(BSD-3-Clause / Apache-2.0) when available with a 100% pure-Python pypdf (BSD-3-Clause) fallback.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict, deque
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
    "panel", "db", "smdb", "mdb", "msb", "distribution", "circuit", "ckt", "cir", "phase", "sec",
    "breaker", "rcbo", "feeder", "cable", "wire", "conductor", "conduit", "cpc", "earth", "mcb", "mccb",
    "load", "watt", "amps", "controlled",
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
    """100% pure-Python pypdf positioned text extractor fallback for Tier 0 offline sandboxes.

    Tracks per-operator (Tj/TJ/'/\") coordinates via ``visitor_operand_before`` so multi-column
    table rows exported by Excel/CAD on a single baseline are split at real column boundaries
    instead of collapsing into column 1.
    """
    page = reader.pages[page_index_1based - 1]
    mat, _, _ = build_page_to_upright_mm_matrix(crop_box_pt, user_unit=user_unit, rotate_deg=rotate_deg)
    spans: list[PDFTextSpan] = []
    op_queue: deque[tuple[float, float, list[float], list[float], int]] = deque()

    def _op_non_ws_len(op: bytes, operands: Any) -> int:
        pieces: list[Any] = []
        if op in (b"Tj", b"'") and operands:
            pieces = [operands[0]]
        elif op == b'"' and len(operands) >= 3:
            pieces = [operands[2]]
        elif op == b"TJ" and operands and isinstance(operands[0], (list, tuple)):
            pieces = [el for el in operands[0] if isinstance(el, (str, bytes))]
        total_non_ws = 0
        for p in pieces:
            if isinstance(p, bytes):
                total_non_ws += sum(1 for b in p if b not in (32, 9, 10, 13, 0))
            elif isinstance(p, str):
                total_non_ws += sum(1 for ch in p if not ch.isspace() and ch != "\x00")
        return total_non_ws

    def _visitor_before(op: Any, operands: Any, cm: list[float], tm: list[float]) -> None:
        if op in (b"Tj", b"TJ", b"'", b'"'):
            nlen = _op_non_ws_len(op, operands)
            if nlen > 0:
                tx = float(tm[4]) * float(cm[0]) + float(tm[5]) * float(cm[2]) + float(cm[4])
                ty = float(tm[4]) * float(cm[1]) + float(tm[5]) * float(cm[3]) + float(cm[5])
                op_queue.append((tx, ty, [float(v) for v in cm], [float(v) for v in tm], nlen))

    def _effective_fs_pt(cm: list[float], tm: list[float], font_size: float) -> float:
        scale_tm = max(math.hypot(float(tm[0]), float(tm[1])), math.hypot(float(tm[2]), float(tm[3])), 1e-3)
        scale_cm = max(math.hypot(float(cm[0]), float(cm[1])), math.hypot(float(cm[2]), float(cm[3])), 1e-3)
        return max(2.0, abs(float(font_size or 8.0)) * scale_tm * scale_cm)

    def _emit_span(txt_s: str, tx: float, ty: float, cm: list[float], tm: list[float], font_size: float) -> None:
        s_clean = (txt_s or "").strip()
        if not s_clean:
            return
        fs_pt = _effective_fs_pt(cm, tm, font_size)
        w_pt = max(fs_pt * 0.5, len(s_clean) * fs_pt * 0.52)
        ux0, uy0, ux1, uy1 = _transform_bbox_with_matrix(tx, ty, tx + w_pt, ty + fs_pt, mat)
        s_fixed = _fix_imperial_stacked_fractions(s_clean)
        dec = normalize_pdf_text(s_fixed)
        spans.append(
            PDFTextSpan(
                text=dec.text,
                raw_text=s_fixed,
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

    def _visitor(text: str, cm: list[float], tm: list[float], _font_dict: Any, font_size: float) -> None:
        raw_s = (text or "").strip()
        if not raw_s:
            return
        tx = float(tm[4]) * float(cm[0]) + float(tm[5]) * float(cm[2]) + float(cm[4])
        ty = float(tm[4]) * float(cm[1]) + float(tm[5]) * float(cm[3]) + float(cm[5])
        fs_pt = _effective_fs_pt(cm, tm, font_size)
        y_tol = max(1.5, fs_pt * 0.6)

        eff_a = float(tm[0]) * float(cm[0]) + float(tm[1]) * float(cm[2])
        eff_b = float(tm[0]) * float(cm[1]) + float(tm[1]) * float(cm[3])
        is_horiz = abs(eff_a) >= abs(eff_b)

        dec_non_ws = sum(1 for ch in raw_s if not ch.isspace())
        matched_ops: list[tuple[float, float, list[float], list[float], int]] = []
        if is_horiz and op_queue:
            while op_queue and abs(op_queue[0][1] - ty) > y_tol and abs(op_queue[0][0] - tx) > y_tol:
                if len(op_queue) == 1:
                    break
                op_queue.popleft()
            acc_len = 0
            while op_queue and abs(op_queue[0][1] - ty) <= y_tol:
                if matched_ops and acc_len >= dec_non_ws and abs(op_queue[0][0] - tx) > 0.5:
                    break
                op_item = op_queue.popleft()
                matched_ops.append(op_item)
                acc_len += op_item[4]
        else:
            acc_len = 0

        if len(matched_ops) <= 1:
            _emit_span(raw_s, tx, ty, cm, tm, font_size)
            return

        if acc_len == dec_non_ws:
            bpc = 1
        elif acc_len == 2 * dec_non_ws and all(m[4] % 2 == 0 for m in matched_ops):
            bpc = 2
        else:
            _emit_span(raw_s, tx, ty, cm, tm, font_size)
            return

        idx_s = 0
        n_s = len(raw_s)
        op_chunks: list[tuple[float, float, list[float], list[float], str]] = []
        for o_tx, o_ty, o_cm, o_tm, o_nlen in matched_ops:
            need = o_nlen // bpc
            while idx_s < n_s and raw_s[idx_s].isspace():
                idx_s += 1
            start_i = idx_s
            got = 0
            while idx_s < n_s and got < need:
                if not raw_s[idx_s].isspace():
                    got += 1
                idx_s += 1
            chunk_txt = raw_s[start_i:idx_s].strip()
            if chunk_txt:
                op_chunks.append((o_tx, o_ty, o_cm, o_tm, chunk_txt))

        if not op_chunks:
            _emit_span(raw_s, tx, ty, cm, tm, font_size)
            return

        cur_x, cur_y, cur_cm, cur_tm, cur_txt = op_chunks[0]
        cur_end_x = cur_x + max(fs_pt * 0.5, len(cur_txt) * fs_pt * 0.52)
        for o_tx, o_ty, o_cm, o_tm, o_txt in op_chunks[1:]:
            gap = o_tx - cur_end_x
            if -fs_pt * 0.5 <= gap <= fs_pt * 1.8:
                sep = " " if gap > fs_pt * 0.2 else ""
                cur_txt = f"{cur_txt}{sep}{o_txt}"
                cur_end_x = max(cur_end_x, o_tx + max(fs_pt * 0.5, len(o_txt) * fs_pt * 0.52))
            else:
                _emit_span(cur_txt, cur_x, cur_y, cur_cm, cur_tm, font_size)
                cur_x, cur_y, cur_cm, cur_tm, cur_txt = o_tx, o_ty, o_cm, o_tm, o_txt
                cur_end_x = cur_x + max(fs_pt * 0.5, len(o_txt) * fs_pt * 0.52)
        _emit_span(cur_txt, cur_x, cur_y, cur_cm, cur_tm, font_size)

    try:
        page.extract_text(visitor_operand_before=_visitor_before, visitor_text=_visitor)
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

    # 1. Bordered Vector Line-Grid Tables (handles PDF paper-mm coordinates & Excel merged-cell partial rules cleanly)
    raw_horiz_segs: list[tuple[float, float, float]] = []
    raw_vert_segs: list[tuple[float, float, float]] = []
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
                if dy <= max(0.3, dx * 0.01) and dx >= 10.0:
                    raw_horiz_segs.append(((y1 + y2) * 0.5, min(x1, x2), max(x1, x2)))
                elif dx <= max(0.3, dy * 0.01) and dy >= 8.0:
                    raw_vert_segs.append(((x1 + x2) * 0.5, min(y1, y2), max(y1, y2)))

    # Merge collinear touching/overlapping horizontal and vertical segments (handles segmented Excel PDF gridlines)
    def _merge_axis_segments(segs: list[tuple[float, float, float]], coord_tol: float = 0.6, gap_tol: float = 1.0) -> list[tuple[float, float, float]]:
        if not segs:
            return []
        s_sorted = sorted(segs, key=lambda t: (t[0], t[1]))
        clusters: list[list[tuple[float, float, float]]] = []
        for c, a, b in s_sorted:
            if clusters and abs(c - clusters[-1][0][0]) <= coord_tol:
                clusters[-1].append((c, a, b))
            else:
                clusters.append([(c, a, b)])
        merged: list[tuple[float, float, float]] = []
        for cl in clusters:
            avg_c = sum(t[0] for t in cl) / len(cl)
            intervals = sorted((t[1], t[2]) for t in cl)
            cur_a, cur_b = intervals[0]
            for a, b in intervals[1:]:
                if a <= cur_b + gap_tol:
                    cur_b = max(cur_b, b)
                else:
                    merged.append((avg_c, cur_a, cur_b))
                    cur_a, cur_b = a, b
            merged.append((avg_c, cur_a, cur_b))
        return merged

    horiz_segs = [s for s in _merge_axis_segments(raw_horiz_segs) if (s[2] - s[1]) >= 15.0]
    vert_segs = [s for s in _merge_axis_segments(raw_vert_segs) if (s[2] - s[1]) >= 10.0]

    span_groups: dict[tuple[int, int], list[tuple[float, float, float]]] = defaultdict(list)
    for y, xmin, xmax in horiz_segs:
        w = xmax - xmin
        tol = max(1.5, w * 0.03)
        span_groups[(round(xmin / tol), round(xmax / tol))].append((y, xmin, xmax))

    def _disambig_grid_headers(raw_hdrs: list[str]) -> list[str]:
        seen_h: dict[str, int] = {}
        out_h: list[str] = []
        for idx_h, h_txt in enumerate(raw_hdrs, start=1):
            base = h_txt.strip() or f"Col_{idx_h}"
            cnt = seen_h.get(base, 0) + 1
            seen_h[base] = cnt
            out_h.append(base if cnt == 1 else f"{base}_{cnt}")
        return out_h

    def _row_kw_hits(row_vals: list[str]) -> int:
        joined = " ".join(v.lower() for v in row_vals if v)
        if not joined:
            return 0
        return sum(
            1
            for kw in SCHEDULE_HEADER_KEYWORDS
            if (re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", joined) if kw.isascii() else kw in joined)
        )

    def _looks_like_banner_row(row_vals: list[str]) -> bool:
        non_empty = [v.strip() for v in row_vals if v.strip()]
        if not non_empty:
            return True
        if len(non_empty) == 1:
            return True
        joined = " ".join(non_empty)
        if re.search(
            r"\b(?:location|isolator|main\s+breaker|fed\s+from|incomer|supply|voltage|project)\s*:",
            joined,
            re.IGNORECASE,
        ) and not re.search(r"\b(?:circuit|ckt|cir\.?|wire|cable|rcbo|mcb|description|points)\b", joined, re.IGNORECASE):
            return True
        if re.search(r"\b(?:location|isolator|main\s+breaker|fed\s+from|incomer|supply|voltage|project)\b", joined, re.IGNORECASE) and _row_kw_hits(non_empty) <= 1:
            return True
        return len(non_empty) <= 2 and _row_kw_hits(non_empty) == 0

    _subheader_part_re = re.compile(
        r"^(?:"
        r"[RYB]|L[123]|N|PE|BY|NO\.?|NOS\.?|QTY\.?|PHASE|PH\.?|UNIT|REF\.?|ID|"
        r"SIZE|TYPE|RATING|LOAD|TOTAL|AMPS?|WATTS?|KW|KVA|VA|MM|MM2|MM²|M|M2|M3|CM|FT|IN|"
        r"CU/PVC|CU/XLPE|PVC|XLPE|SWA|EMT|CPC|ECC|EARTH|CONDUIT|WIRE|CABLE|"
        r"[1234]P|SP|DP|TP|TPN|\d+mA|"
        r"\([A-Za-z0-9/.,\- ]{1,18}\)|"
        r"الطور|فاز|مقاس|العدد|الوحدة|أمبير|امبير|وات|مم2|مم²|م"
        r")$",
        re.IGNORECASE,
    )
    _strict_unit_phase_cell_re = re.compile(
        r"^(?:[RYB]|L[123]|N|PE|\([A-Za-z0-9/.,\- ]{1,18}\)|MM|MM2|MM²|M|M2|M3|CM|FT|IN|"
        r"AMPS?|WATTS?|KW|KVA|VA|NO\.?|NOS\.?|QTY\.?|UNIT|PHASE|PH\.?|الطور|فاز|الوحدة|مم2|مم²|م)$",
        re.IGNORECASE,
    )

    def _is_subheader_cell(val: str) -> bool:
        parts = re.findall(r"\([^)]+\)|[^\s,;]+", val.strip())
        if not parts or len(parts) > 4:
            return False
        return all(bool(_subheader_part_re.fullmatch(p)) for p in parts)

    def _looks_like_subheader_row(row_vals: list[str], hdr_cells: list[str] | None = None) -> bool:
        non_empty = [v.strip() for v in row_vals if v.strip()]
        if not non_empty:
            return False
        joined = " ".join(non_empty)
        # Never treat a real circuit/schedule data row (amps rating + mm2/wire value, or wattage numbers) as a sub-header
        if re.search(r"\b\d+(?:\.\d+)?\s*(?:mm2|mm²|a\b|kw\b|kva\b)", joined, re.IGNORECASE) and not re.search(
            r"\(\s*(?:mm2|mm²|amps?|watt|kva|kw)\s*\)", joined, re.IGNORECASE
        ):
            return False
        if any(re.fullmatch(r"\d+(?:\.\d+)?", v) for v in non_empty):
            return False
        sub_tokens = sum(1 for v in non_empty if _is_subheader_cell(v))
        if hdr_cells is not None and len(hdr_cells) == len(row_vals):
            fills_blank_parent = any(
                row_vals[ci].strip() and not str(hdr_cells[ci] or "").strip() for ci in range(len(row_vals))
            )
            if len(non_empty) == len(row_vals) and not fills_blank_parent:
                # Full-width row completely overlapping populated parent headers: accept ONLY pure unit/phase rows
                return sub_tokens == len(non_empty) and all(
                    bool(_strict_unit_phase_cell_re.fullmatch(v)) for v in non_empty
                )
        return sub_tokens >= max(1, math.ceil(len(non_empty) * 0.75))

    grid_bubble_re = re.compile(r"^(?:[A-Z]{1,2}|\d{1,2})$")
    bordered_candidates: list[tuple[float, Polygon, ExtractedSchedule]] = []

    for entries in span_groups.values():
        if len(entries) < 3:
            continue
        xmin = min(e[1] for e in entries)
        xmax = max(e[2] for e in entries)
        w = xmax - xmin
        ymin_base = min(e[0] for e in entries)
        ymax_base = max(e[0] for e in entries)
        h_base = ymax_base - ymin_base
        if h_base < 8.0:
            continue

        # Pull in partial inner row horizontal dividers (e.g. Excel merged SEC./CONTROLLED BY cells starting at Col 2)
        # spanning >= 55% of the table width inside [xmin, xmax] x [ymin_base, ymax_base]!
        inner_y_entries = [
            e[0]
            for e in horiz_segs
            if (ymin_base - 0.8) <= e[0] <= (ymax_base + 0.8)
            and e[1] >= (xmin - w * 0.04)
            and e[2] <= (xmax + w * 0.04)
            and (e[2] - e[1]) >= w * 0.55
        ]
        ys_raw = sorted(inner_y_entries or [e[0] for e in entries], reverse=True)
        ys: list[float] = []
        for y in ys_raw:
            if not ys or abs(y - ys[-1]) > 1.2:
                ys.append(y)
        if len(ys) < 3 or len(ys) > 160:
            continue
        ymin, ymax = ys[-1], ys[0]
        h = ymax - ymin
        if h < 8.0:
            continue

        # General physical filter: real engineering schedule rows are 3-22 mm tall on paper;
        # giant bays (median > 22 mm, sparse bays > 45 mm, or huge empty drawing gaps > 60 mm) are floor plans / frames!
        row_heights = [ys[ri] - ys[ri + 1] for ri in range(len(ys) - 1)]
        med_row_h = sorted(row_heights)[len(row_heights) // 2]
        if med_row_h > 22.0 or max(row_heights) > 60.0 or (len(row_heights) <= 6 and max(row_heights) > 45.0):
            continue

        # Require vertical column borders covering >= 45% of table height (prevents merging separate stacked tables or plan walls);
        # compact tables (h <= 85 mm) with full-height outer box walls (>= 85% of h) may have top banners + totals leaving ~35-44% inner column height.
        has_full_outer_walls = (
            any(abs(vx - xmin) <= max(1.5, w * 0.04) and (min(vy1, ymax) - max(vy0, ymin)) >= 0.85 * h for vx, vy0, vy1 in vert_segs)
            and any(abs(vx - xmax) <= max(1.5, w * 0.04) and (min(vy1, ymax) - max(vy0, ymin)) >= 0.85 * h for vx, vy0, vy1 in vert_segs)
        )
        min_vert_frac = 0.35 if (h <= 85.0 and has_full_outer_walls) else 0.45
        xs_raw = sorted(
            vx
            for vx, vy0, vy1 in vert_segs
            if (xmin - w * 0.04) <= vx <= (xmax + w * 0.04) and (min(vy1, ymax) - max(vy0, ymin)) >= min_vert_frac * h
        )
        xs: list[float] = []
        for vx in xs_raw:
            if not xs or abs(vx - xs[-1]) > 1.2:
                xs.append(vx)
        if len(xs) < 3 or len(xs) > 25:
            continue

        # Collect cell texts (preserving top-to-bottom, left-to-right reading order; split multi-word spans straddling column lines!)
        cell_spans: dict[tuple[int, int], list[tuple[float, float, str]]] = defaultdict(list)
        titles_above: list[tuple[float, str]] = []
        footer_titles: list[tuple[float, str]] = []
        for sp in spans:
            if not sp.is_readable:
                continue
            txt_s = sp.text.strip()
            if not txt_s:
                continue
            if xs[0] - 5 <= sp.cx_mm <= xs[-1] + 5 and ymax < sp.cy_mm <= ymax + max(25.0, h * 0.30):
                titles_above.append((sp.cy_mm, txt_s))
                continue
            if xs[0] - 5 <= sp.cx_mm <= xs[-1] + 5 and ymin - 35.0 <= sp.cy_mm < ymin:
                footer_titles.append((sp.cy_mm, txt_s))
                continue
            if not (xs[0] - 1.5 <= sp.cx_mm <= xs[-1] + 1.5 and ys[-1] - 1.0 <= sp.cy_mm <= ys[0] + 1.0):
                continue
            r_idx = next((ri for ri in range(len(ys) - 1) if ys[ri + 1] - 0.5 <= sp.cy_mm <= ys[ri] + 0.5), -1)
            if r_idx < 0:
                continue

            # Check whether this multi-word span straddles an internal vertical column line (common in compact PDF tables)
            crossed_vxs = [vx for vx in xs[1:-1] if sp.x0_mm < vx - 0.4 and sp.x1_mm > vx + 0.4]
            words = txt_s.split()
            if crossed_vxs and len(words) >= 2 and (sp.x1_mm - sp.x0_mm) > 1e-3:
                total_len = max(1, len(txt_s))
                pos_ch = 0
                span_w = sp.x1_mm - sp.x0_mm
                for w_tok in words:
                    w_start = txt_s.find(w_tok, pos_ch)
                    if w_start < 0:
                        w_start = pos_ch
                    w_mid_frac = (w_start + len(w_tok) * 0.5) / total_len
                    w_cx = sp.x0_mm + w_mid_frac * span_w
                    pos_ch = w_start + len(w_tok)
                    ci = next((c for c in range(len(xs) - 1) if xs[c] - 0.5 <= w_cx <= xs[c + 1] + 0.5), -1)
                    if ci >= 0:
                        cell_spans[(r_idx, ci)].append((sp.cy_mm, w_cx, w_tok))
            else:
                c_idx = next((ci for ci in range(len(xs) - 1) if xs[ci] - 0.5 <= sp.cx_mm <= xs[ci + 1] + 0.5), -1)
                if c_idx >= 0:
                    cell_spans[(r_idx, c_idx)].append((sp.cy_mm, sp.x0_mm, txt_s))

        if len(cell_spans) < 4:
            continue

        # Reject page-spanning low-occupancy drawing borders / structural frames
        total_cells = max(1, (len(ys) - 1) * (len(xs) - 1))
        occ_ratio = len(cell_spans) / total_cells
        grid_area = (xs[-1] - xs[0]) * (ys[0] - ys[-1])
        if page_area_mm2 > 0.0 and (grid_area / page_area_mm2) > 0.55 and occ_ratio < 0.35:
            continue
        if occ_ratio < 0.18:
            continue

        matrix: list[list[str]] = []
        for ri in range(len(ys) - 1):
            row_vals: list[str] = []
            for ci in range(len(xs) - 1):
                pieces = cell_spans.get((ri, ci), [])
                if not pieces:
                    row_vals.append("")
                else:
                    # Group pieces on similar Y lines (top to bottom) and left to right within each line
                    pieces_sorted = sorted(pieces, key=lambda t: (-round(t[0] / 1.5), t[1]))
                    row_vals.append(" ".join(t[2] for t in pieces_sorted).strip())
            if any(row_vals):
                matrix.append(row_vals)
        if len(matrix) < 2:
            continue

        # Consume leading banner/panel-title/location/isolator rows inside the outer table box
        banner_parts: list[str] = []
        start_r = 0
        while start_r < min(4, len(matrix) - 2) and _looks_like_banner_row(matrix[start_r]):
            b_txt = " ".join(v for v in matrix[start_r] if v).strip()
            if b_txt:
                banner_parts.append(b_txt)
            start_r += 1

        # Build header row (and merge an immediate continuation sub-header row if present)
        hdr_cells = list(matrix[start_r])
        data_start_r = start_r + 1
        if data_start_r < len(matrix) - 1 and _looks_like_subheader_row(matrix[data_start_r], hdr_cells):
            sub_row = matrix[data_start_r]
            # Inherit parent group header (e.g. "LOAD (WATT)") across adjacent R/Y/B child sub-columns when blank above
            for ci in range(len(hdr_cells)):
                if sub_row[ci]:
                    if hdr_cells[ci]:
                        hdr_cells[ci] = f"{hdr_cells[ci]} {sub_row[ci]}".strip()
                    else:
                        hdr_cells[ci] = sub_row[ci].strip()
            data_start_r += 1

        headers = _disambig_grid_headers(hdr_cells)
        # Construct title from table banner rows + above-table title lines (preferring panel/schedule banners!)
        titles_above_sorted = [t for _, t in sorted(titles_above, key=lambda p: p[0])]
        title_parts: list[str] = []
        if banner_parts:
            title_parts.append(banner_parts[0])
            if len(banner_parts) > 1 and not any(re.search(r"\b(?:DB|NDB|EDB|LDB|SMDB|MDB|CBS)\b", banner_parts[0], re.I) for _ in (0,)):
                title_parts.append(banner_parts[1])
        if titles_above_sorted and not title_parts:
            title_parts.append(titles_above_sorted[0])
        elif titles_above_sorted:
            # Append above-table title if it carries a panel ID not already in banner_parts
            joined_bp = " ".join(title_parts)
            for ta in titles_above_sorted:
                if re.search(r"\b(?:S?MDB|MSB|EMDB|EDB|NDB|CBS|LDB|DB)[\-_][A-Z0-9]", ta, re.I) and ta not in joined_bp:
                    title_parts.insert(0, ta)
                    break
        if not title_parts and footer_titles:
            for _, ft in sorted(footer_titles, key=lambda p: -p[0]):
                if re.search(r"(?:schedule|loads|panel|db)", ft, re.I):
                    title_parts.append(ft)
                    break
        title = " - ".join(title_parts)

        # Reject structural grid-axis frames (header cells dominated by single-token bubbles like A, B, C, 1, 2, 3)
        hdr_non_empty = [v for v in hdr_cells if v]
        bubble_hits = sum(1 for v in hdr_non_empty if grid_bubble_re.match(v.strip()))
        hdr_kw_hits = _row_kw_hits([title] + hdr_non_empty)
        if hdr_non_empty and (bubble_hits / len(hdr_non_empty)) >= 0.45 and hdr_kw_hits == 0:
            continue

        data_rows = [
            {headers[i]: rv[i] for i in range(len(headers))}
            for rv in matrix[data_start_r:]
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

    # Prefer well-classified/wider inner schedule tables over partial sub-grids that only cover 3 columns of a wider table!
    # Keep smaller inner tables when outer box is an unpopulated sheet frame, EXCEPT prefer a valid ELECTRICAL_DB / richer
    # table over a narrower partial fragment (e.g. isolated LOAD R/Y/B sub-columns inside a TPN DB schedule).
    bordered_candidates.sort(key=lambda t: (0 if t[2].schedule_type == "ELECTRICAL_DB" else 1, -len(t[2].headers), t[0]))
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
