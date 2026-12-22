"""Dynamic AI-Authored Single-Sheet QTO Excel Renderer: Pure Basic Black & White Style & True Dynamic Row Heights."""

from __future__ import annotations

import math
import os
import re
import tempfile
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import range_boundaries

from .licensing import LicenseInfo, resolve_active_license
from .models import QTOEntityRow, QTOResult


def _portable_proof_href(target_path: Path, xlsx_path: Path) -> str:
    """Computes a portable forward-slash relative hyperlink from the workbook folder to a proof image."""
    try:
        rel = os.path.relpath(target_path.resolve(), xlsx_path.resolve().parent)
        return rel.replace("\\", "/")
    except ValueError:
        return str(target_path.resolve()).replace("\\", "/")


def package_qto_deliverable_zip(
    xlsx_path: Path,
    proofs_dir: Path | None,
    zip_out_path: Path,
) -> Path:
    """Bundles the QTO workbook and its visual proofs folder into a portable ZIP preserving relative hyperlinks."""
    xlsx_abs = xlsx_path.resolve()
    base_dir = xlsx_abs.parent
    zip_abs = zip_out_path.resolve()
    zip_abs.parent.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(str(zip_abs), "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(str(xlsx_abs), arcname=xlsx_abs.name)
        if proofs_dir is not None and proofs_dir.exists():
            proofs_abs = proofs_dir.resolve()
            for img in sorted(proofs_abs.rglob("*")):
                if not img.is_file():
                    continue
                try:
                    arc = img.relative_to(base_dir).as_posix()
                except ValueError:
                    arc = f"proofs/{img.relative_to(proofs_abs).as_posix()}"
                zf.write(str(img), arcname=arc)
    return zip_abs


AVAILABLE_FIELD_META: dict[str, dict[str, Any]] = {
    "row_id": {"default_label": "ID", "kind": "text", "min_w": 8, "max_w": 14},
    "code": {"default_label": "Code", "kind": "text", "min_w": 12, "max_w": 30},
    "discipline": {"default_label": "Discipline", "kind": "text", "min_w": 12, "max_w": 22},
    "location_storey": {"default_label": "Storey / Location", "kind": "text", "min_w": 14, "max_w": 28},
    "grid_ref": {"default_label": "Grid", "kind": "text", "min_w": 10, "max_w": 18},
    "room_ref": {"default_label": "Room / Zone", "kind": "text", "min_w": 14, "max_w": 26},
    "group_title": {"default_label": "Description", "kind": "text", "min_w": 22, "max_w": 42},
    "layer_or_class": {"default_label": "Layer / IFC Class", "kind": "text", "min_w": 16, "max_w": 34},
    "entity_handle_or_id": {"default_label": "Handle / GlobalId", "kind": "text", "min_w": 14, "max_w": 30},
    "entity_type": {"default_label": "Entity Type", "kind": "text", "min_w": 13, "max_w": 26},
    "count": {"default_label": "Count", "kind": "numeric", "fmt": "#,##0.00", "min_w": 9, "max_w": 14},
    "length_m": {"default_label": "Length (m)", "kind": "numeric", "fmt": "#,##0.000", "min_w": 11, "max_w": 16},
    "width_or_thk_m": {"default_label": "Width/Thk (m)", "kind": "numeric", "fmt": "#,##0.000", "min_w": 12, "max_w": 16},
    "height_m": {"default_label": "Height (m)", "kind": "numeric", "fmt": "#,##0.000", "min_w": 11, "max_w": 16},
    "gross_qty": {"default_label": "Gross Qty", "kind": "numeric", "fmt": "#,##0.000", "min_w": 12, "max_w": 16},
    "deduction_qty": {"default_label": "Deductions", "kind": "numeric", "fmt": "#,##0.000", "min_w": 12, "max_w": 16},
    "net_qty": {"default_label": "Net Qty", "kind": "numeric", "fmt": "#,##0.000", "min_w": 12, "max_w": 16},
    "unit": {"default_label": "Unit", "kind": "text", "min_w": 8, "max_w": 12},
    "dimension_source": {"default_label": "Measurement Basis", "kind": "text", "min_w": 18, "max_w": 38},
    "decision_source": {"default_label": "Source", "kind": "text", "min_w": 16, "max_w": 30},
    "notes": {"default_label": "Notes", "kind": "text", "min_w": 16, "max_w": 38},
    "proof_link": {"default_label": "Visual Proof", "kind": "text", "min_w": 14, "max_w": 22},
}

MAX_DETAIL_ROWS_PER_GROUP = 120


def _enforce_monochrome_theme_xml(xlsx_path: Path) -> None:
    """Patches OOXML theme1.xml so hyperlink (hlink) and followed-hyperlink (folHlink) render strictly in #000000 black across Excel & LibreOffice."""
    tmp_fd, tmp_name = tempfile.mkstemp(suffix=".xlsx", dir=str(xlsx_path.parent))
    tmp_p = Path(tmp_name)
    try:
        import os

        os.close(tmp_fd)
        with zipfile.ZipFile(str(xlsx_path), "r") as zin, zipfile.ZipFile(str(tmp_p), "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                raw = zin.read(item.filename)
                if item.filename == "xl/theme/theme1.xml":
                    xml_txt = raw.decode("utf-8")
                    xml_txt = re.sub(
                        r"(<a:hlink>)\s*<a:[^/]+/>\s*(</a:hlink>)",
                        r'\1<a:srgbClr val="000000"/>\2',
                        xml_txt,
                    )
                    xml_txt = re.sub(
                        r"(<a:folHlink>)\s*<a:[^/]+/>\s*(</a:folHlink>)",
                        r'\1<a:srgbClr val="000000"/>\2',
                        xml_txt,
                    )
                    raw = xml_txt.encode("utf-8")
                zout.writestr(item, raw)
        tmp_p.replace(xlsx_path)
    finally:
        if tmp_p.exists():
            tmp_p.unlink(missing_ok=True)


def _format_handle_ref(raw_id: str) -> str:
    """Ensures pure numeric CAD hex handles (e.g. '71') carry '#' prefix so Excel treats them strictly as text IDs."""
    s = (raw_id or "").strip()
    if not s:
        return ""
    if s.isdigit() or (all(c in "0123456789ABCDEFabcdef," for c in s) and len(s) <= 16 and not s.startswith("#")):
        return f"#{s}"
    return s


def _compact_high_density_rows(g_rows: list[QTOEntityRow]) -> list[QTOEntityRow]:
    if len(g_rows) <= MAX_DETAIL_ROWS_PER_GROUP:
        return g_rows

    buckets: dict[str, list[QTOEntityRow]] = defaultdict(list)
    for idx, r in enumerate(g_rows):
        key = r.grid_ref or r.room_ref or f"Zone_{(idx // 100) + 1:02d}"
        buckets[key].append(r)

    compacted: list[QTOEntityRow] = []
    for b_idx, (b_key, b_rows) in enumerate(sorted(buckets.items()), start=1):
        first = b_rows[0]
        handles = [_format_handle_ref(x.entity_handle_or_id) for x in b_rows[:3]]
        h_summary = f"{','.join(handles)} (+{len(b_rows)-3})" if len(b_rows) > 3 else ",".join(handles)
        compacted.append(
            QTOEntityRow(
                row_id=f"{first.row_id}_B{b_idx}",
                group_key=first.group_key,
                group_title=first.group_title,
                code=first.code,
                discipline=first.discipline,
                location_storey=first.location_storey,
                grid_ref=first.grid_ref or b_key,
                room_ref=first.room_ref,
                layer_or_class=first.layer_or_class,
                entity_handle_or_id=h_summary,
                entity_type=f"BATCH({len(b_rows)}x {first.entity_type})",
                measurement_mode="batched_aggregate",
                count=round(sum(x.count for x in b_rows), 4),
                length_m=round(sum(x.length_m for x in b_rows), 4),
                width_or_thk_m=first.width_or_thk_m,
                height_m=first.height_m,
                gross_qty=round(sum(x.gross_qty for x in b_rows), 4),
                deduction_qty=round(sum(x.deduction_qty for x in b_rows), 4),
                net_qty=round(sum(x.net_qty for x in b_rows), 4),
                unit=first.unit,
                dimension_source=first.dimension_source,
                decision_source=first.decision_source,
                proof_image_rel=first.proof_image_rel,
                notes=f"{len(b_rows)} entities in {b_key}",
            )
        )
    return compacted


def build_adaptive_default_sheet_spec(result: QTOResult) -> dict[str, Any]:
    rows = result.ledger_rows
    has_code = any(bool(r.code.strip()) for r in rows)
    has_grid = any(bool(r.grid_ref.strip()) for r in rows)
    has_room = any(bool(r.room_ref.strip()) for r in rows)
    has_len = any(r.length_m > 0 for r in rows)
    has_w = any(r.width_or_thk_m > 0 for r in rows)
    has_h = any(r.height_m > 0 for r in rows)
    has_ded = any(r.deduction_qty > 0 for r in rows)
    has_proofs = any(bool(g.proof_images) for g in result.groups)

    cols: list[dict[str, str]] = []
    if has_code:
        cols.append({"field": "code", "label": "Code"})
    cols.append({"field": "location_storey", "label": "Storey / Location"})
    if has_grid:
        cols.append({"field": "grid_ref", "label": "Grid"})
    if has_room:
        cols.append({"field": "room_ref", "label": "Room / Zone"})
    cols.append({"field": "group_title", "label": "Element Description"})
    cols.append({"field": "entity_handle_or_id", "label": "Handle / GlobalId"})
    cols.append({"field": "count", "label": "Count"})
    if has_len:
        cols.append({"field": "length_m", "label": "Length (m)"})
    if has_w:
        cols.append({"field": "width_or_thk_m", "label": "Width/Thk (m)"})
    if has_h:
        cols.append({"field": "height_m", "label": "Height (m)"})
    if has_ded:
        cols.append({"field": "gross_qty", "label": "Gross Qty"})
        cols.append({"field": "deduction_qty", "label": "Deductions"})
    cols.append({"field": "net_qty", "label": "Net Qty"})
    cols.append({"field": "unit", "label": "Unit"})
    cols.append({"field": "dimension_source", "label": "Measurement Basis"})
    if has_proofs:
        cols.append({"field": "proof_link", "label": "Visual Proof"})

    src_names = ", ".join(Path(p).name for p in result.source_files)
    return {
        "sheet_title": "QTO_Sheet",
        "rtl": False,
        "banner_title": f"Quantity Take-Off (QTO) - {src_names}",
        "banner_subtitle": (
            f"MOM: {result.mom_standard} | Scale to m: {result.unit_scale_to_m} | "
            f"Coding: {result.coding_system} | Mode: {result.approval_mode} | SHA-256: {result.source_sha256[:12]}"
        ),
        "collapse_detail_rows": False,
        "columns": cols,
    }


def _style_merged_range(
    ws: openpyxl.worksheet.worksheet.Worksheet,
    cell_range: str,
    font: Font | None = None,
    fill: PatternFill | None = None,
    alignment: Alignment | None = None,
    border: Border | None = None,
) -> None:
    min_col, min_row, max_col, max_row = range_boundaries(cell_range)
    for row in ws.iter_rows(min_row=min_row, max_row=max_row, min_col=min_col, max_col=max_col):
        for cell in row:
            if font is not None:
                cell.font = font
            if fill is not None:
                cell.fill = fill
            if alignment is not None:
                cell.alignment = alignment
            if border is not None:
                cell.border = border


def _estimate_wrapped_lines(text: str, col_width: float) -> int:
    """Computes exact number of wrapped lines for a text cell given its actual assigned column width."""
    if not text:
        return 1
    usable_chars = max(7, math.floor((col_width - 3.0) * 0.88))
    total_lines = 0
    for paragraph in text.splitlines() or [""]:
        p = paragraph.strip()
        if not p:
            total_lines += 1
        else:
            total_lines += max(1, math.ceil(len(p) / usable_chars))
    return max(1, total_lines)


def render_single_sheet_qto_excel(
    result: QTOResult,
    out_xlsx_path: Path,
    sheet_spec: dict[str, Any] | None = None,
    proofs_dir: Path | None = None,
    license_info: LicenseInfo | None = None,
) -> dict[str, Any]:
    """Renders a pure Black & White Basic-Style single-sheet QTO workbook (no color fills except Light Grey header, dynamic tight row heights)."""
    _ = proofs_dir
    active_license = license_info if license_info is not None else resolve_active_license()
    spec = sheet_spec or build_adaptive_default_sheet_spec(result)
    cols_cfg = list(spec.get("columns") or build_adaptive_default_sheet_spec(result)["columns"])
    if not any(c.get("field") == "net_qty" for c in cols_cfg):
        cols_cfg.append({"field": "net_qty", "label": "Net Qty"})

    # Drop any legacy proof_preview thumbnail column so rows stay 100% tight & dynamic
    active_cols: list[dict[str, Any]] = []
    for c in cols_cfg:
        fld = str(c.get("field", "")).strip()
        if fld == "proof_preview" or fld not in AVAILABLE_FIELD_META:
            continue
        meta = dict(AVAILABLE_FIELD_META[fld])
        meta["field"] = fld
        meta["label"] = str(c.get("label") or meta["default_label"]).strip()
        active_cols.append(meta)

    if any(bool(g.proof_images) for g in result.groups) and not any(c["field"] == "proof_link" for c in active_cols):
        m_link = dict(AVAILABLE_FIELD_META["proof_link"])
        m_link["field"] = "proof_link"
        m_link["label"] = "صورة الإثبات" if spec.get("rtl") else "Visual Proof"
        active_cols.append(m_link)

    last_col_letter = get_column_letter(len(active_cols))

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = str(spec.get("sheet_title") or "QTO_Sheet").strip()[:31]
    ws.views.sheetView[0].showGridLines = True
    ws.sheet_view.rightToLeft = bool(spec.get("rtl", False))
    ws.sheet_properties.outlinePr.summaryBelow = False

    # STRICT BASIC MONOCHROME PALETTE:
    # - All cells (including hyperlinks): NO FILL, pure BLACK text (#000000)
    # - ONLY Table Header Row: Light Grey fill (#E5E5E5), Bold BLACK text (#000000)
    HEADER_GREY = "E5E5E5"
    BLACK = "000000"
    GRID_GREY = "BFBFBF"
    DARK_BORDER = "404040"

    font_family = "Calibri"
    no_fill = PatternFill(fill_type=None)
    header_fill = PatternFill(fill_type="solid", start_color=HEADER_GREY, end_color=HEADER_GREY)

    thin_grid = Side(style="thin", color=GRID_GREY)
    thin_dark = Side(style="thin", color=DARK_BORDER)
    double_dark = Side(style="double", color=BLACK)

    data_border = Border(left=thin_grid, right=thin_grid, top=thin_grid, bottom=thin_grid)
    header_border = Border(left=thin_dark, right=thin_dark, top=thin_dark, bottom=thin_dark)
    subtotal_border = Border(left=thin_grid, right=thin_grid, top=thin_dark, bottom=double_dark)
    meta_bottom_border = Border(bottom=thin_dark)

    title_font = Font(name=font_family, size=12, bold=True, color=BLACK)
    meta_font = Font(name=font_family, size=9.5, bold=False, color=BLACK)
    hdr_font = Font(name=font_family, size=10, bold=True, color=BLACK)
    group_font = Font(name=font_family, size=10, bold=True, color=BLACK)
    data_font = Font(name=font_family, size=10, bold=False, color=BLACK)
    link_group_font = Font(name=font_family, size=9.5, bold=True, underline="single", color=BLACK)
    link_data_font = Font(name=font_family, size=9.5, bold=False, underline="single", color=BLACK)

    text_align_wrap = Alignment(horizontal="left", vertical="center", wrap_text=True)
    num_align = Alignment(horizontal="right", vertical="center")

    # Row 1: Simple Uncolored Title Line (Black Bold Text, No Fill)
    ws.merge_cells(f"A1:{last_col_letter}1")
    ws["A1"].value = str(spec.get("banner_title") or "Engineering Quantity Take-Off (QTO)").strip()
    _style_merged_range(
        ws,
        f"A1:{last_col_letter}1",
        font=title_font,
        fill=no_fill,
        alignment=Alignment(horizontal="left", vertical="center"),
    )

    # Row 2: Simple Uncolored Project Metadata Line (Black Text, No Fill, Thin Bottom Rule)
    ws.merge_cells(f"A2:{last_col_letter}2")
    ws["A2"].value = str(
        spec.get("banner_subtitle")
        or f"MOM: {result.mom_standard} | Scale: {result.unit_scale_to_m} | SHA-256: {result.source_sha256[:16]}"
    ).strip()
    _style_merged_range(
        ws,
        f"A2:{last_col_letter}2",
        font=meta_font,
        fill=no_fill,
        alignment=Alignment(horizontal="left", vertical="center"),
        border=meta_bottom_border,
    )

    # Row 3: Clean 1-Row Blank Spacer (No KPI Cards, No Banners)
    table_header_row = 4
    field_to_col: dict[str, int] = {c["field"]: idx for idx, c in enumerate(active_cols, start=1)}

    # Row 4: Main QTO Table Header Row (Light Grey Fill #E5E5E5 + Bold Black Text #000000)
    for c_idx, c_meta in enumerate(active_cols, start=1):
        cell = ws.cell(row=table_header_row, column=c_idx, value=c_meta["label"])
        cell.fill = header_fill
        cell.font = hdr_font
        cell.border = header_border
        cell.alignment = text_align_wrap
    ws.freeze_panes = f"A{table_header_row + 1}"
    ws.print_title_rows = f"{table_header_row}:{table_header_row}"

    rows_by_group: dict[str, list[QTOEntityRow]] = {}
    for r in result.ledger_rows:
        rows_by_group.setdefault(r.group_key, []).append(r)

    cur_row = table_header_row + 1
    formula_parity_checks = 0
    formula_mismatches = 0
    rendered_detail_rows = 0
    collapse_details = bool(spec.get("collapse_detail_rows", False))

    for grp in result.groups:
        raw_g_rows = rows_by_group.get(grp.group_key, [])
        if not raw_g_rows:
            continue
        g_rows = _compact_high_density_rows(raw_g_rows)
        rendered_detail_rows += len(g_rows)

        grp_row_idx = cur_row
        first_child_row = grp_row_idx + 1
        last_child_row = grp_row_idx + len(g_rows)

        # Group Subtotal Row: NO FILL, Bold Black Text, Classic Top Thin + Bottom Double Border
        for c_idx, c_meta in enumerate(active_cols, start=1):
            fld = c_meta["field"]
            cell = ws.cell(row=grp_row_idx, column=c_idx)
            cell.font = group_font
            cell.fill = no_fill
            cell.border = subtotal_border

            if fld in ("count", "gross_qty", "deduction_qty", "net_qty"):
                col_let = get_column_letter(c_idx)
                cell.value = f"=SUBTOTAL(9,{col_let}{first_child_row}:{col_let}{last_child_row})"
                cell.number_format = c_meta["fmt"]
                cell.alignment = num_align
            elif fld in ("length_m", "width_or_thk_m", "height_m"):
                cell.value = None
                cell.alignment = num_align
            elif fld == "group_title":
                cell.value = f"{grp.title} [{grp.item_count}]"
                cell.alignment = text_align_wrap
            elif fld == "code":
                cell.value = grp.code or None
                cell.alignment = text_align_wrap
            elif fld == "discipline":
                cell.value = grp.discipline
                cell.alignment = text_align_wrap
            elif fld == "location_storey":
                cell.value = grp.location_storey
                cell.alignment = text_align_wrap
            elif fld == "layer_or_class":
                cell.value = grp.layer_or_class
                cell.alignment = text_align_wrap
            elif fld == "unit":
                cell.value = grp.unit
                cell.alignment = text_align_wrap
            elif fld == "dimension_source":
                cell.value = grp.dimension_source
                cell.alignment = text_align_wrap
            elif fld == "decision_source":
                cell.value = grp.decision_source
                cell.alignment = text_align_wrap
            elif fld == "proof_link":
                if grp.proof_images:
                    p_path = Path(grp.proof_images[0])
                    label_txt = "فتح الإثبات" if spec.get("rtl") else "Open Proof"
                    target_ref = _portable_proof_href(p_path, out_xlsx_path).replace('"', '""')
                    cell.value = f'=HYPERLINK("{target_ref}","{label_txt}")'
                    cell.font = link_group_font
                cell.alignment = text_align_wrap
            else:
                cell.value = None
                cell.alignment = text_align_wrap

        cur_row += 1

        # Detail Rows: NO FILL, Regular Black Text, Thin Grey Grid
        for row_obj in g_rows:
            r_idx = cur_row

            c_cnt = field_to_col.get("count")
            c_len = field_to_col.get("length_m")
            c_hgt = field_to_col.get("height_m")
            c_grs = field_to_col.get("gross_qty")
            c_ded = field_to_col.get("deduction_qty")

            gross_formula: str | float = round(row_obj.gross_qty, 4)
            evaluated_gross = row_obj.gross_qty

            if row_obj.measurement_mode in ("raw_length", "paired_centerline_length") and c_cnt and c_len:
                calc_g = round(row_obj.count * row_obj.length_m, 3)
                if abs(calc_g - row_obj.gross_qty) <= 0.01:
                    gross_formula = f"=ROUND({get_column_letter(c_cnt)}{r_idx}*{get_column_letter(c_len)}{r_idx},3)"
                    evaluated_gross = calc_g
            elif row_obj.measurement_mode == "vertical_wall_area" and c_cnt and c_len and c_hgt:
                calc_g = round(row_obj.count * row_obj.length_m * row_obj.height_m, 3)
                if abs(calc_g - row_obj.gross_qty) <= 0.02:
                    gross_formula = (
                        f"=ROUND({get_column_letter(c_cnt)}{r_idx}*"
                        f"{get_column_letter(c_len)}{r_idx}*"
                        f"{get_column_letter(c_hgt)}{r_idx},3)"
                    )
                    evaluated_gross = calc_g
            elif row_obj.measurement_mode in ("block_count", "ifc_count") and c_cnt:
                gross_formula = f"=ROUND({get_column_letter(c_cnt)}{r_idx},3)"
                evaluated_gross = round(row_obj.count, 3)

            if c_grs and c_ded:
                net_formula: str | float = f"=ROUND({get_column_letter(c_grs)}{r_idx}-{get_column_letter(c_ded)}{r_idx},3)"
                evaluated_net = round(evaluated_gross - row_obj.deduction_qty, 3)
            elif c_grs:
                net_formula = f"=ROUND({get_column_letter(c_grs)}{r_idx},3)"
                evaluated_net = round(evaluated_gross, 3)
            elif isinstance(gross_formula, str):
                net_formula = gross_formula
                evaluated_net = round(evaluated_gross, 3)
            else:
                net_formula = f"=ROUND({round(row_obj.gross_qty, 4)}-{round(row_obj.deduction_qty, 4)},3)"
                evaluated_net = round(row_obj.gross_qty - row_obj.deduction_qty, 3)

            formula_parity_checks += 1
            if abs(evaluated_net - row_obj.net_qty) > 0.02:
                formula_mismatches += 1
                net_formula = f"=ROUND({round(row_obj.gross_qty, 4)}-{round(row_obj.deduction_qty, 4)},3)"

            for c_idx, c_meta in enumerate(active_cols, start=1):
                fld = c_meta["field"]
                cell = ws.cell(row=r_idx, column=c_idx)
                cell.font = data_font
                cell.fill = no_fill
                cell.border = data_border

                if fld == "gross_qty":
                    cell.value = gross_formula
                    cell.number_format = c_meta["fmt"]
                    cell.alignment = num_align
                elif fld == "net_qty":
                    cell.value = net_formula
                    cell.number_format = c_meta["fmt"]
                    cell.alignment = num_align
                elif fld == "proof_link":
                    if row_obj.proof_image_rel and grp.proof_images:
                        p_target = Path(grp.proof_images[0]).parent / row_obj.proof_image_rel
                        p_rel = _portable_proof_href(p_target, out_xlsx_path).replace('"', '""')
                        label_txt = "عرض الإثبات" if spec.get("rtl") else "View Proof"
                        cell.value = f'=HYPERLINK("{p_rel}","{label_txt}")'
                        cell.font = link_data_font
                    cell.alignment = text_align_wrap
                elif c_meta["kind"] == "numeric":
                    raw_num = float(getattr(row_obj, fld, 0.0) or 0.0)
                    cell.value = round(raw_num, 4)
                    cell.number_format = c_meta["fmt"]
                    cell.alignment = num_align
                elif fld == "entity_handle_or_id":
                    h_txt = _format_handle_ref(row_obj.entity_handle_or_id)
                    cell.value = h_txt if h_txt else None
                    cell.alignment = text_align_wrap
                else:
                    s_val = str(getattr(row_obj, fld, "") or "").strip()
                    cell.value = s_val if s_val else None
                    cell.alignment = text_align_wrap

            ws.row_dimensions[r_idx].outlineLevel = 1
            if collapse_details:
                ws.row_dimensions[r_idx].hidden = True
            cur_row += 1

    last_table_row = cur_row - 1

    # Audit Notes Footer (2 Blank Rows below Table: Light Grey Header + Plain Black/White Rows)
    footer_notes: list[str] = []
    if result.quarantined_defects:
        for qd in result.quarantined_defects[:12]:
            footer_notes.append(f"[{qd.code}] {qd.message}")
    if result.deferred_layers:
        footer_notes.append(f"Deferred Layers/Classes ({len(result.deferred_layers)}): {', '.join(result.deferred_layers[:20])}")
    if result.excluded_layers:
        footer_notes.append(f"Excluded Annotation/Background ({len(result.excluded_layers)}): {', '.join(result.excluded_layers[:25])}")

    footer_start_row = cur_row + 2
    footer_end_row = cur_row
    if footer_notes:
        hdr_rng = f"A{footer_start_row}:{last_col_letter}{footer_start_row}"
        ws.merge_cells(hdr_rng)
        ws[f"A{footer_start_row}"].value = "Audit Notes, Quarantined Geometry & Unmeasured Dispositions"
        _style_merged_range(
            ws,
            hdr_rng,
            font=hdr_font,
            fill=header_fill,
            alignment=Alignment(horizontal="left", vertical="center"),
            border=header_border,
        )

        for offset, note_txt in enumerate(footer_notes, start=1):
            nr = footer_start_row + offset
            nr_rng = f"A{nr}:{last_col_letter}{nr}"
            ws.merge_cells(nr_rng)
            ws[f"A{nr}"].value = note_txt
            _style_merged_range(
                ws,
                nr_rng,
                font=meta_font,
                fill=no_fill,
                alignment=text_align_wrap,
                border=data_border,
            )
            footer_end_row = nr

    # Edition / Commercial License Attribution Row (Pure Monochrome: No Fill, #000000 Black Italic Text, Thin Top Rule)
    is_rtl = bool(spec.get("rtl", False))
    license_row = (footer_end_row + 2) if footer_notes else (cur_row + 2)
    license_rng = f"A{license_row}:{last_col_letter}{license_row}"
    license_text = active_license.excel_footer_text(rtl=is_rtl)
    ws.merge_cells(license_rng)
    ws[f"A{license_row}"].value = license_text
    _style_merged_range(
        ws,
        license_rng,
        font=Font(name=font_family, size=8.5, italic=True, color=BLACK),
        fill=no_fill,
        alignment=Alignment(horizontal="right" if is_rtl else "left", vertical="center", wrap_text=True),
        border=Border(top=thin_grid),
    )

    # PASS 1: Auto-Fit Column Widths (Ignoring multi-column merged title/footer rows)
    multi_col_merged = {
        cell.coordinate
        for rng in ws.merged_cells.ranges
        if rng.min_col != rng.max_col
        for row in ws[rng.coord]
        for cell in row
    }

    assigned_widths: dict[int, float] = {}
    for c_idx, c_meta in enumerate(active_cols, start=1):
        col_let = get_column_letter(c_idx)
        max_chars = len(c_meta["label"])
        for r_idx in range(table_header_row + 1, last_table_row + 1):
            cell = ws.cell(row=r_idx, column=c_idx)
            if cell.coordinate in multi_col_merged or cell.value is None:
                continue
            s = str(cell.value)
            if s.startswith("=HYPERLINK("):
                max_chars = max(max_chars, 12)
            elif s.startswith("="):
                max_chars = max(max_chars, 11)
            else:
                max_chars = max(max_chars, len(s))

        target_w = min(max(math.ceil(max_chars * 1.15) + 4, c_meta["min_w"]), min(c_meta["max_w"], 42))
        ws.column_dimensions[col_let].width = target_w
        assigned_widths[c_idx] = float(target_w)

    total_sheet_width = sum(assigned_widths.values())

    # PASS 2: True Dynamic Tight Row Heights (Native Auto-Height for 1-line rows, exact tight multi-line expansion ONLY when wrapped!)
    ws.row_dimensions[1].height = 20
    ws.row_dimensions[2].height = 16
    ws.row_dimensions[3].height = 10

    hdr_lines = max(
        _estimate_wrapped_lines(str(ws.cell(row=table_header_row, column=c_idx).value or ""), assigned_widths[c_idx])
        for c_idx in range(1, len(active_cols) + 1)
    )
    ws.row_dimensions[table_header_row].height = 19 if hdr_lines == 1 else (hdr_lines * 14 + 5)

    for r_idx in range(table_header_row + 1, last_table_row + 1):
        if ws.row_dimensions[r_idx].hidden:
            continue
        max_lines = 1
        for c_idx, c_meta in enumerate(active_cols, start=1):
            if c_meta["kind"] == "numeric":
                continue
            val = ws.cell(row=r_idx, column=c_idx).value
            if val is not None:
                s_val = str(val)
                if not s_val.startswith("="):
                    max_lines = max(max_lines, _estimate_wrapped_lines(s_val, assigned_widths[c_idx]))
        if max_lines <= 1:
            ws.row_dimensions[r_idx].height = None
        else:
            ws.row_dimensions[r_idx].height = round(max_lines * 14.0 + 3.5, 1)

    if footer_notes:
        ws.row_dimensions[footer_start_row].height = 18
        for nr in range(footer_start_row + 1, footer_end_row + 1):
            txt = str(ws.cell(row=nr, column=1).value or "")
            flines = _estimate_wrapped_lines(txt, total_sheet_width)
            ws.row_dimensions[nr].height = None if flines <= 1 else round(flines * 13.5 + 3.0, 1)

    lic_lines = _estimate_wrapped_lines(license_text, total_sheet_width)
    ws.row_dimensions[license_row].height = 16 if lic_lines <= 1 else round(lic_lines * 13.0 + 4.0, 1)

    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.oddFooter.center.text = active_license.print_footer_text(rtl=is_rtl).replace("&", "&&")
    ws.oddFooter.center.size = 8

    out_xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(out_xlsx_path))
    _enforce_monochrome_theme_xml(out_xlsx_path)

    return {
        "excel_path": str(out_xlsx_path.resolve()),
        "sheet_title": ws.title,
        "columns_rendered": [c["field"] for c in active_cols],
        "groups_rendered": len(result.groups),
        "detail_rows_rendered": rendered_detail_rows,
        "total_audited_entities": len(result.ledger_rows),
        "embedded_thumbnails": 0,
        "formula_parity_checks": formula_parity_checks,
        "formula_fallbacks": formula_mismatches,
        "license": active_license.to_public_dict(),
    }
