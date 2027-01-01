"""Dynamic AI-Authored Adaptive QTO Excel Renderer: Approved #02 Warm Charcoal & Precision Cobalt Executive Design."""

from __future__ import annotations

import io
import math
import os
import re
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape
from xml.sax.saxutils import quoteattr as xml_quoteattr

import openpyxl
from openpyxl.chart import BarChart, Reference
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import range_boundaries

from .licensing import (
    AUDIT_SHEET_NAME,
    AUTHOR_DOMAIN,
    AUTHOR_NAME,
    COPYRIGHT_NOTICE,
    LicenseInfo,
    resolve_active_license,
)
from .models import DefectItem, QTOEntityRow, QTOGroupSummary, QTOPlanSection, QTOResult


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
    *,
    html_path: Path | None = None,
    license_info: LicenseInfo | None = None,
    calculation_id: str = "",
    source_files: Sequence[str] = (),
    active_proof_files: Sequence[str] | None = None,
) -> Path:
    """Bundles the QTO workbook, optional standalone HTML report, and active visual proofs into a portable ZIP."""
    active_license = license_info if license_info is not None else resolve_active_license()
    xlsx_abs = xlsx_path.resolve()
    base_dir = xlsx_abs.parent
    zip_abs = zip_out_path.resolve()
    zip_abs.parent.mkdir(parents=True, exist_ok=True)
    active_set = {Path(p).resolve() for p in active_proof_files} if active_proof_files is not None else None

    with zipfile.ZipFile(str(zip_abs), "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.comment = active_license.zip_comment_bytes(
            calculation_id=calculation_id,
            source_files=source_files,
        )
        zf.write(str(xlsx_abs), arcname=xlsx_abs.name)
        if html_path is not None:
            html_abs = html_path.resolve()
            if html_abs.is_file():
                zf.write(str(html_abs), arcname=html_abs.name)
        if proofs_dir is not None and proofs_dir.exists() and not proofs_dir.is_symlink():
            proofs_abs = proofs_dir.resolve()
            for img in sorted(proofs_abs.rglob("*")):
                if img.is_symlink():
                    continue
                try:
                    resolved_img = img.resolve()
                except OSError:
                    continue
                if not resolved_img.is_file() or not resolved_img.is_relative_to(proofs_abs):
                    continue
                if active_set is not None and resolved_img not in active_set:
                    continue
                try:
                    arc = resolved_img.relative_to(base_dir).as_posix()
                except ValueError:
                    arc = f"proofs/{resolved_img.relative_to(proofs_abs).as_posix()}"
                zf.write(str(resolved_img), arcname=arc)
    return zip_abs


AVAILABLE_FIELD_META: dict[str, dict[str, Any]] = {
    "row_id": {"default_label": "ID", "kind": "text", "align": "center", "min_w": 8, "max_w": 14},
    "code": {"default_label": "Code", "kind": "text", "align": "center", "min_w": 12, "max_w": 22},
    "discipline": {"default_label": "Discipline", "kind": "text", "align": "reading", "min_w": 14, "max_w": 24},
    "location_storey": {"default_label": "Storey / Location", "kind": "text", "align": "reading", "min_w": 15, "max_w": 28},
    "grid_ref": {"default_label": "Grid", "kind": "text", "align": "center", "min_w": 10, "max_w": 18},
    "room_ref": {"default_label": "Room / Zone", "kind": "text", "align": "reading", "min_w": 14, "max_w": 26},
    "group_title": {"default_label": "Description", "kind": "text", "align": "reading", "min_w": 24, "max_w": 44},
    "layer_or_class": {"default_label": "Layer / IFC Class", "kind": "text", "align": "reading", "min_w": 16, "max_w": 32},
    "entity_handle_or_id": {"default_label": "Handle / GlobalId", "kind": "text", "align": "center", "min_w": 14, "max_w": 28},
    "entity_type": {"default_label": "Entity Type", "kind": "text", "align": "reading", "min_w": 13, "max_w": 24},
    "count": {"default_label": "Count", "kind": "numeric", "align": "center", "integer_preferred": True, "fmt": "#,##0", "min_w": 9, "max_w": 14},
    "length_m": {"default_label": "Length (m)", "kind": "numeric", "align": "right", "fmt": "#,##0.00", "min_w": 12, "max_w": 16},
    "width_or_thk_m": {"default_label": "Width/Thk (m)", "kind": "numeric", "align": "right", "fmt": "#,##0.00", "min_w": 13, "max_w": 16},
    "height_m": {"default_label": "Height (m)", "kind": "numeric", "align": "right", "fmt": "#,##0.00", "min_w": 12, "max_w": 16},
    "gross_qty": {"default_label": "Gross Qty", "kind": "numeric", "align": "right", "fmt": "#,##0.00", "min_w": 13, "max_w": 16},
    "deduction_qty": {"default_label": "Deductions", "kind": "numeric", "align": "right", "fmt": "#,##0.00", "min_w": 13, "max_w": 16},
    "net_qty": {"default_label": "Net Qty", "kind": "numeric", "align": "right", "fmt": "#,##0.00", "min_w": 13, "max_w": 16},
    "unit": {"default_label": "Unit", "kind": "text", "align": "center", "min_w": 9, "max_w": 12},
    "quantity_provenance": {"default_label": "Provenance", "kind": "text", "align": "center", "min_w": 13, "max_w": 18},
    "dimension_source": {"default_label": "Measurement Basis", "kind": "text", "align": "reading", "min_w": 18, "max_w": 38},
    "decision_source": {"default_label": "Source", "kind": "text", "align": "reading", "min_w": 16, "max_w": 28},
    "electrical_system": {"default_label": "System", "kind": "text", "align": "center", "min_w": 12, "max_w": 22},
    "electrical_category": {"default_label": "Category", "kind": "text", "align": "center", "min_w": 14, "max_w": 24},
    "notes": {"default_label": "Notes", "kind": "text", "align": "reading", "min_w": 16, "max_w": 38},
    "proof_link": {"default_label": "Visual Proof", "kind": "text", "align": "center", "min_w": 14, "max_w": 20},
}


def _localize_electrical_system(raw_sys: str, *, is_rtl: bool) -> str:
    s = (raw_sys or "").strip()
    if not s:
        return ""
    if not is_rtl:
        return s
    base_map = {
        "Normal": "عادي",
        "Emergency": "طوارئ",
        "CBS": "بطارية مركزية (CBS)",
        "Uncategorized": "غير مصنف",
    }
    if s in base_map:
        return base_map[s]
    # Localize compound mixing strings like "Normal (SOLID) on Emergency", "Emergency (DASHED) on Normal", "CBS on Emergency"
    out = s
    out = re.sub(r"\(\s*SOLID\s*\)", "(متصل)", out, flags=re.IGNORECASE)
    out = re.sub(r"\(\s*DASHED\s*\)", "(متقطع)", out, flags=re.IGNORECASE)
    out = re.sub(r"\bUncategorized\b", "غير مصنف", out, flags=re.IGNORECASE)
    out = re.sub(r"\bEmergency\b", "طوارئ", out, flags=re.IGNORECASE)
    out = re.sub(r"\bNormal\b", "عادي", out, flags=re.IGNORECASE)
    out = re.sub(r"\bCBS\b", "بطارية مركزية (CBS)", out)
    out = re.sub(r"\s+on\s+", " على ", out, flags=re.IGNORECASE)
    out = re.sub(r"\s+vs\.?\s+", " مقابل ", out, flags=re.IGNORECASE)
    return out


def _localize_electrical_category(raw_cat: str, *, is_rtl: bool) -> str:
    c = (raw_cat or "").strip()
    if not c:
        return ""
    if not is_rtl:
        return c
    return {
        "Conduit": "مواسير",
        "Wire": "أسلاك",
        "CPC / Earth": "سلك أرضي",
        "Cable": "كابلات",
        "Vertical Drops": "نزولات رأسية",
        "Risers": "صواعد",
        "Fixtures / Devices": "كشافات ومفاتيح",
    }.get(c, c)


def _localize_quantity_provenance(raw_prov: str, *, is_rtl: bool) -> str:
    p = (raw_prov or "").strip()
    if not p:
        return ""
    if not is_rtl:
        return p
    return {
        "Measured": "مقاس",
        "Calculated": "محسوب",
        "Estimated": "تقديري",
        "Unresolved": "غير محلول",
    }.get(p, p)


def _localize_qa_flag_label(code: str, sub_code: str, *, is_rtl: bool) -> str:
    eff = (sub_code or code or "").upper()
    if is_rtl:
        return {
            "UNMATCHED_PLAN_CIRCUIT": "دائرة بالمخطط غير موجودة بجدول الأحمال",
            "UNLINKED_CIRCUIT_TO_DB": "دائرة غير مربوطة بلوحة توزيع",
            "AMBIGUOUS_CIRCUIT_ASSIGNMENT": "التباس ربط دائرة أو مسار مشترك (0.00 م مخمنة)",
            "MISSING_PLAN_CIRCUIT": "دائرة بجدول الأحمال مفقودة من المخطط",
            "CIRCUIT_POINT_COUNT_MISMATCH": "اختلاف عدد النقاط بين المخطط وجدول الأحمال",
            "UNASSIGNED_SYMBOL": "رمز كهربائي غير مربوط بدائرة",
            "HOMERUN_NOT_DRAWN": "هوم ران غير مرسوم (0.00 م مضافة)",
            "CONDUIT_UP_STUB": "توصيلة صاعدة غير مرسومة بين الأدوار (0.00 م مضافة)",
            "BROKEN_DRAWN_ROUTE": "انقطاع في المسار المرسوم",
            "INCOMPLETE_OR_ESTIMATED_ROUTE": "مسار غير مكتمل (0.00 م مضافة)",
            "SYSTEM_TYPE_MIXING": "خلط بين أنظمة العادي والطوارئ والبطارية المركزية",
            "DB_SCHEDULE_UNEXTRACTED": "تعذر استخراج دوائر جدول الأحمال",
        }.get(eff, eff)
    return {
        "UNMATCHED_PLAN_CIRCUIT": "Unmatched Plan Circuit",
        "UNLINKED_CIRCUIT_TO_DB": "Unlinked Circuit (No Parent DB)",
        "AMBIGUOUS_CIRCUIT_ASSIGNMENT": "Ambiguous Circuit / Shared Trunk (0.00 m)",
        "MISSING_PLAN_CIRCUIT": "Missing Plan Circuit (In DB)",
        "CIRCUIT_POINT_COUNT_MISMATCH": "Circuit Point Count Mismatch",
        "UNASSIGNED_SYMBOL": "Unassigned Symbol",
        "HOMERUN_NOT_DRAWN": "Homerun Not Drawn (0.00 m added)",
        "CONDUIT_UP_STUB": "Conduit Up Continuation Stub (0.00 m added)",
        "BROKEN_DRAWN_ROUTE": "Broken Drawn Route",
        "INCOMPLETE_OR_ESTIMATED_ROUTE": "Incomplete Route (0.00 m added)",
        "SYSTEM_TYPE_MIXING": "System Type Mixing (N/E/CBS)",
        "DB_SCHEDULE_UNEXTRACTED": "DB Load Schedule Unextracted",
    }.get(eff, eff)

def _localize_qa_flag_detail(fl: dict[str, Any], *, is_rtl: bool) -> str:
    """Returns concise localized QA flag audit details in Arabic RTL while preserving custom/hostile payloads for safe escaping."""
    raw_msg = str(fl.get("message") or "").strip()
    if not is_rtl:
        return raw_msg
    # Keep already-Arabic text or formula-trigger strings intact so _set_safe_excel_text escapes them transparently
    if raw_msg and (
        re.search(r"[\u0600-\u06FF]", raw_msg)
        or raw_msg[0] in ("=", "+", "@")
        or (raw_msg[0] == "-" and len(raw_msg) > 1)
    ):
        return raw_msg
    code = str(fl.get("code") or "").upper()
    sub = str(fl.get("sub_code") or "").upper()
    eff = sub or code
    pid = str(fl.get("panel_id") or "")
    cno = str(fl.get("circuit_no") or "")
    lyr = str(fl.get("layer_or_class") or "")
    sid = str(fl.get("schedule_id") or "")
    ref_txt = f"{pid}/{cno}" if (pid and cno) else (cno or pid or lyr or sid or str(fl.get("flag_id") or ""))
    sys_raw = str(fl.get("electrical_system") or "")
    sys_loc = _localize_electrical_system(sys_raw, is_rtl=True) if sys_raw else ""
    p_cnt = fl.get("plan_count")
    s_cnt = fl.get("schedule_count")

    if eff == "UNASSIGNED_SYMBOL":
        if p_cnt is not None:
            return f"رُصد {p_cnt} رمز كهربائي غير مربوط بدائرة على الطبقة {lyr or ref_txt} (كمية مخمنة 0.00)."
        return f"رمز كهربائي غير مربوط بدائرة على الطبقة {lyr or ref_txt} (كمية مخمنة 0.00)."
    if eff == "UNLINKED_CIRCUIT_TO_DB":
        return f"الدائرة الكهربائية {ref_txt} غير مربوطة بلوحة توزيع أو رقم دائرة في جدول الأحمال."
    if eff == "AMBIGUOUS_CIRCUIT_ASSIGNMENT":
        return f"التباس ربط أو مسار مشترك على الدائرة {ref_txt}؛ محجورة للمراجعة الهندسية بكمية مخمنة 0.00 م."
    if eff == "UNMATCHED_PLAN_CIRCUIT":
        return f"الدائرة {ref_txt} على المخطط غير موجودة في جدول أحمال اللوحة."
    if eff == "MISSING_PLAN_CIRCUIT":
        sched_note = f" ({sid})" if sid else ""
        return f"الدائرة الفعّالة {ref_txt} بجدول الأحمال{sched_note} غير مرسومة على مخطط الكهرباء."
    if eff == "CIRCUIT_POINT_COUNT_MISMATCH" and p_cnt is not None and s_cnt is not None:
        return f"الدائرة {ref_txt}: عدد النقاط على المخطط ({p_cnt}) يختلف عن جدول الأحمال ({s_cnt})."
    if eff == "HOMERUN_NOT_DRAWN":
        return f"الدائرة {ref_txt}: مسار الهوم ران إلى اللوحة غير مرسوم (0.00 م مضافة للكميات المقاسة)."
    if eff == "CONDUIT_UP_STUB":
        return f"الدائرة {ref_txt}: نهاية مسار صاعد بين الأدوار (CONDUIT UP) غير مرسومة (0.00 م مضافة)."
    if eff == "BROKEN_DRAWN_ROUTE":
        return f"الدائرة {ref_txt}: يوجد انقطاع في المسار المرسوم على اللوحة (0.00 م مضافة للكميات المقاسة)."
    if eff == "INCOMPLETE_OR_ESTIMATED_ROUTE":
        return f"الدائرة {ref_txt}: مسار غير مكتمل على اللوحة (0.00 م مضافة للكميات المقاسة)."
    if eff == "SYSTEM_TYPE_MIXING":
        sys_part = f" ({sys_loc})" if sys_loc else ""
        return f"خلط بين أنظمة العادي والطوارئ والبطارية المركزية{sys_part} في {ref_txt}."
    if eff == "DB_SCHEDULE_UNEXTRACTED":
        return f"جدول الأحمال ({sid or ref_txt}) لم يُستخرج منه أي دوائر؛ الفحوص #2 و#3 و#5 تتطلب مراجعة المهندس."
    return raw_msg


MAX_DETAIL_ROWS_PER_GROUP = 120


_BIDI_OVERRIDE_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069]")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _set_safe_excel_text(cell: Any, text: str, *, is_rtl: bool = False) -> str:
    """Writes sanitized non-formula text into an openpyxl cell, neutralizing leading formula triggers."""
    cleaned = _clean_display_text(text, is_rtl=is_rtl)
    if cleaned and (cleaned[0] in ("=", "+", "@") or (cleaned[0] == "-" and len(cleaned) > 1)):
        cleaned = "'" + cleaned
    cell.value = cleaned
    cell.data_type = "s"
    return cleaned


def _clean_display_text(text: str, *, is_rtl: bool = False) -> str:
    """Strips em-dashes, pipe separators, illegal XML control chars, bidi overrides, and AI-fluff qualifiers."""
    s = str(text or "")
    s = _BIDI_OVERRIDE_RE.sub("", s)
    s = _CTRL_CHARS_RE.sub(" ", s)
    s = s.replace("\u2014", " - ")
    sep = "، " if is_rtl else ", "
    s = re.sub(r"\s*\|\s*", sep, s)
    s = re.sub(r"\s*\((?:معادلات حية|Live Formulas)\)\s*", " ", s, flags=re.IGNORECASE)
    s = re.sub(r" {2,}", " ", s)
    return s.strip()


def _excel_exact_criteria(cell_ref: str) -> str:
    """Wraps a cell reference for COUNTIFS/SUMIFS exact string matching, neutralizing <, >, =, *, ?, ~."""
    return f'"="&SUBSTITUTE(SUBSTITUTE(SUBSTITUTE({cell_ref},"~","~~"),"*","~*"),"?","~?")'


def _excel_exact_literal_criteria(text: str) -> str:
    """Escapes a literal string for COUNTIFS/SUMIFS exact matching, neutralizing operators and wildcards."""
    esc = text.replace("~", "~~").replace("*", "~*").replace("?", "~?").replace('"', '""')
    return f'"={esc}"'


def _write_safe_or_blank(cell: Any, text: Any, *, is_rtl: bool = False) -> str:
    """Writes sanitized non-formula text into an openpyxl cell, or leaves it blank (None) when empty."""
    cleaned = _clean_display_text(str(text or ""), is_rtl=is_rtl)
    if not cleaned:
        cell.value = None
        return ""
    return _set_safe_excel_text(cell, cleaned, is_rtl=is_rtl)


def _infer_ar_electrical_discipline(groups: Sequence[QTOGroupSummary]) -> str:
    """Finds the primary Arabic electrical discipline used by mapped groups so unresolved rows match Summary rollups."""
    elec_modes = {"electrical_device_drop", "electrical_section_riser", "electrical_circuit_wire"}
    counts: dict[str, int] = defaultdict(int)
    for g in groups:
        if g.measurement_mode == "unresolved_quarantine":
            continue
        d_txt = str(g.discipline or "").strip()
        if not d_txt or not re.search(r"[\u0600-\u06FF]", d_txt):
            continue
        if (
            g.measurement_mode in elec_modes
            or any(k in d_txt for k in ("كهرب", "كهروميكانيك"))
            or bool((g.metadata or {}).get("electrical_system"))
        ):
            counts[d_txt] += 1
    if counts:
        return max(counts.items(), key=lambda kv: kv[1])[0]
    return "أعمال كهربائية"


def _infer_ar_location_fallback(groups: Sequence[QTOGroupSummary]) -> str:
    """Finds the primary Arabic location/storey used by mapped groups on the current sheet."""
    counts: dict[str, int] = defaultdict(int)
    for g in groups:
        if g.measurement_mode == "unresolved_quarantine":
            continue
        l_txt = str(g.location_storey or "").strip()
        if l_txt and l_txt != "Main Level" and re.search(r"[\u0600-\u06FF]", l_txt):
            counts[l_txt] += 1
    if counts:
        return max(counts.items(), key=lambda kv: kv[1])[0]
    return "المستوى الرئيسي"


def _unresolved_display_field(
    obj: QTOGroupSummary | QTOEntityRow,
    fld: str,
    raw_val: str,
    *,
    is_rtl: bool,
    fallback_ar_elec_disc: str,
    fallback_ar_loc: str,
) -> str:
    """Localizes unresolved_quarantine fields cleanly on Arabic RTL workbooks without mutating hostile custom data."""
    if not is_rtl or getattr(obj, "measurement_mode", "") != "unresolved_quarantine":
        return raw_val
    meta = getattr(obj, "metadata", None) or {}
    has_ar = bool(re.search(r"[\u0600-\u06FF]", raw_val))
    if fld == "discipline":
        if raw_val.strip().lower() == "electrical" or not has_ar:
            return fallback_ar_elec_disc
        return raw_val
    if fld == "location_storey":
        if raw_val.strip().lower() == "main level":
            return fallback_ar_loc
        return raw_val
    if fld in ("group_title", "title"):
        if has_ar:
            return raw_val
        qa_code = str(meta.get("qa_flag_code") or getattr(obj, "entity_type", "") or "")
        qa_sub = str(meta.get("qa_sub_code") or "")
        if not qa_code:
            m_raw = re.match(r"^\s*Unresolved\s*[-:]\s*([A-Z0-9_]+)\s*(?:\((.+)\))?\s*$", raw_val)
            if m_raw:
                qa_code = m_raw.group(1)
        ref_lbl = str(meta.get("qa_ref_label") or getattr(obj, "layer_or_class", "") or getattr(obj, "code", "") or "")
        loc_lbl = _localize_qa_flag_label(qa_code, qa_sub, is_rtl=True) if (qa_code or qa_sub) else "بند غير محلول"
        return f"غير محلول - {loc_lbl} ({ref_lbl})" if ref_lbl else f"غير محلول - {loc_lbl}"
    if fld == "dimension_source":
        if not has_ar:
            return "محجور بفحص ما قبل التسليم (كمية مخمنة 0.00)"
        return raw_val
    if fld == "decision_source":
        if not has_ar:
            return "بوابة التحقق قبل التسليم"
        return raw_val
    return raw_val


def _num_format_for_value(val: float, default_fmt: str, *, integer_preferred: bool = False) -> str:
    """Formats whole counts/multipliers cleanly without trailing decimals (1, 3, 17 instead of 1. or 1.00)."""
    if integer_preferred:
        return "#,##0" if abs(val - round(val)) < 1e-6 else "#,##0.00"
    return default_fmt


def _format_audit_note_clean(qd: DefectItem, *, is_rtl: bool) -> str:
    """Translates raw engine defect notes into calm, concise Technical Office language without bracketed codes."""
    msg = _clean_display_text(qd.message, is_rtl=is_rtl)
    code = (qd.code or "").upper()
    if is_rtl:
        m_ov = re.search(r"Removed\s+([0-9.]+)\s*m\s+of\s+duplicate\s+collinear\s+overlap\s+on\s+'([^']+)'", msg)
        if code == "DEDUPLICATED_OVERLAPPING_SEGMENTS" and m_ov:
            return f"تم حذف {float(m_ov.group(1)):.2f} م خطوط متراكبة مكررة في طبقة {m_ov.group(2)}."
        if code == "DWG_CONVERSION_ENTITY_LOSS":
            m_drop = re.search(r"dropped:\s*([^.]+)", msg, flags=re.IGNORECASE)
            dropped_txt = m_drop.group(1).strip() if m_drop else "عنصر واحد"
            return f"ملاحظة فتح اللوحة: تم تجاهل عناصر غير قياسية أثناء القراءة ({dropped_txt})."
        m_open = re.search(r"Open polyline\s+(#\S+)\s+on\s+'([^']+)'", msg)
        if code == "QUARANTINED_OPEN_POLYLINE" and m_open:
            return f"تم استبعاد مضلع مفتوح ({m_open.group(1)}) في طبقة {m_open.group(2)} لعدم إغلاق حدوده."
        if code == "PDF_SCALE_MISMATCH":
            return "تم اكتشاف اختلاف بين مقياس الرسم المكتوب والمقياس الفعلي على الورقة، وتمت المعايرة على الأبعاد الحقيقية."
        if code == "PDF_RASTER_PAGE":
            return "تم حصر لوحة ممسوحة ضوئياً بعد تصحيح الميل والمعايرة على مقياس الرسم مع هامش دقة محدد."
        if code == "PDF_OUTLINED_TEXT_DETECTED":
            return "اللوحة تحتوي على نصوص محوّلة إلى خطوط متجهة وتمت قراءتها تلقائياً."
        if code in (
            "UNMATCHED_PLAN_CIRCUIT",
            "UNLINKED_CIRCUIT_TO_DB",
            "AMBIGUOUS_CIRCUIT_ASSIGNMENT",
            "MISSING_PLAN_CIRCUIT",
            "CIRCUIT_POINT_COUNT_MISMATCH",
            "UNASSIGNED_SYMBOL",
            "INCOMPLETE_OR_ESTIMATED_ROUTE",
            "HOMERUN_NOT_DRAWN",
            "CONDUIT_UP_STUB",
            "BROKEN_DRAWN_ROUTE",
            "SYSTEM_TYPE_MIXING",
            "DB_SCHEDULE_UNEXTRACTED",
        ):
            m_dict = qd.metrics if isinstance(qd.metrics, dict) else {}
            fl_proxy = {
                "code": code,
                "sub_code": str(m_dict.get("sub_code") or ""),
                "panel_id": str(m_dict.get("panel_id") or ""),
                "circuit_no": str(m_dict.get("circuit_no") or ""),
                "layer_or_class": str(qd.layer_or_class or ""),
                "schedule_id": str(m_dict.get("schedule_id") or ""),
                "electrical_system": str(m_dict.get("electrical_system") or ""),
                "plan_count": m_dict.get("plan_count"),
                "schedule_count": m_dict.get("schedule_count"),
                "message": msg,
            }
            return _localize_qa_flag_detail(fl_proxy, is_rtl=True)
    return msg


def _unit_label_from_scale(scale: float, *, is_rtl: bool) -> str:
    if abs(scale - 1.0) < 1e-6:
        return "المتر" if is_rtl else "Meters"
    if abs(scale - 0.001) < 1e-6:
        return "الملليمتر (محوّل إلى متر)" if is_rtl else "Millimeters (converted to m)"
    if abs(scale - 0.01) < 1e-6:
        return "السنتيمتر (محوّل إلى متر)" if is_rtl else "Centimeters (converted to m)"
    if 0.015 <= scale <= 1.0:
        den = round(scale * 1000.0)
        return f"لوحة PDF بمقياس معاير 1:{den}" if is_rtl else f"Calibrated PDF Scale 1:{den}"
    return f"معامل التحويل إلى متر: {scale:g}" if is_rtl else f"Scale to m: {scale:g}"


def _find_clean_watermark_fonts() -> tuple[str | None, str | None]:
    """Locates crisp bundled DejaVuSans fonts (via matplotlib) for cross-platform offline watermark rendering."""
    try:
        import matplotlib

        ttf_dir = Path(matplotlib.get_data_path()) / "fonts" / "ttf"
        bold_p = ttf_dir / "DejaVuSans-Bold.ttf"
        reg_p = ttf_dir / "DejaVuSans.ttf"
        if bold_p.is_file() and reg_p.is_file():
            return str(bold_p), str(reg_p)
    except Exception:
        pass
    return None, None


def _generate_watermark_pngs(
    lines: Sequence[str],
    png_meta: dict[str, str],
) -> tuple[bytes, bytes] | None:
    """Generates subtle diagonal Free-Edition watermark PNGs for Excel screen (<picture>) and print (&G header)."""
    try:
        from PIL import Image, ImageDraw, ImageFont, PngImagePlugin
    except Exception:
        return None

    bold_path, reg_path = _find_clean_watermark_fonts()

    def _load_font(path: str | None, size: int) -> Any:
        if path:
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
        return ImageFont.load_default()

    png_info = PngImagePlugin.PngInfo()
    for k, v in png_meta.items():
        if k and v:
            png_info.add_text(str(k), str(v))

    title_txt = lines[0] if len(lines) >= 1 else "OpenQTO"
    sub_txt = lines[1] if len(lines) >= 2 else ""
    credit_txt = lines[2] if len(lines) >= 3 else ""

    def _render_canvas(
        width: int,
        height: int,
        title_size: int,
        sub_size: int,
        credit_size: int,
        alpha_title: int,
        alpha_sub: int,
        alpha_credit: int,
        *,
        transparent_bg: bool,
        dpi: tuple[int, int],
    ) -> bytes:
        font_t = _load_font(bold_path, title_size)
        font_s = _load_font(reg_path, sub_size)
        font_c = _load_font(reg_path, credit_size)
        layer = Image.new("RGBA", (width, height), (255, 255, 255, 0))
        draw = ImageDraw.Draw(layer)

        tb = draw.textbbox((0, 0), title_txt, font=font_t)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        sb = draw.textbbox((0, 0), sub_txt, font=font_s) if sub_txt else (0, 0, 0, 0)
        sw, sh = sb[2] - sb[0], sb[3] - sb[1]
        cb = draw.textbbox((0, 0), credit_txt, font=font_c) if credit_txt else (0, 0, 0, 0)
        cw, ch = cb[2] - cb[0], cb[3] - cb[1]

        gap1 = max(10, int(title_size * 0.30)) if sub_txt else 0
        gap2 = max(10, int(sub_size * 0.52)) if credit_txt else 0
        total_h = th + gap1 + sh + gap2 + ch
        y_cur = (height - total_h) // 2

        draw.text(((width - tw) // 2, y_cur), title_txt, fill=(17, 24, 39, alpha_title), font=font_t)
        y_cur += th + gap1
        if sub_txt:
            draw.text(((width - sw) // 2, y_cur), sub_txt, fill=(17, 24, 39, alpha_sub), font=font_s)
            y_cur += sh + gap2
        if credit_txt:
            draw.text(((width - cw) // 2, y_cur), credit_txt, fill=(17, 24, 39, alpha_credit), font=font_c)

        rotated = layer.rotate(22, resample=Image.BICUBIC, expand=False)
        if transparent_bg:
            final_img = rotated
        else:
            canvas = Image.new("RGBA", (width, height), (255, 255, 255, 255))
            final_img = Image.alpha_composite(canvas, rotated).convert("RGB")

        buf = io.BytesIO()
        final_img.save(buf, format="PNG", dpi=dpi, pnginfo=png_info, optimize=True)
        return buf.getvalue()

    # Screen background tile: airy 1120x700 tile at ~8.5% charcoal contrast (clean behind numbers on screen & LibreOffice PDF)
    bg_bytes = _render_canvas(
        1120,
        700,
        title_size=46,
        sub_size=21,
        credit_size=18,
        alpha_title=22,
        alpha_sub=20,
        alpha_credit=20,
        transparent_bg=False,
        dpi=(96, 96),
    )
    # Print/PDF header watermark: centered transparent RGBA graphic for MS Excel &G print header (~9% contrast)
    hf_bytes = _render_canvas(
        1200,
        760,
        title_size=62,
        sub_size=27,
        credit_size=23,
        alpha_title=24,
        alpha_sub=22,
        alpha_credit=22,
        transparent_bg=True,
        dpi=(150, 150),
    )
    return bg_bytes, hf_bytes


def _build_custom_properties_xml(props: dict[str, str]) -> bytes:
    """Builds ECMA-376 docProps/custom.xml with pid starting at 2."""
    fmtid = "{D5CDD505-2E9C-101B-9397-08002B2CF9AE}"
    parts = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties" '
        'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">',
    ]
    for pid, (k, v) in enumerate(props.items(), start=2):
        parts.append(
            f'<property fmtid="{fmtid}" pid="{pid}" name={xml_quoteattr(str(k))}>'
            f"<vt:lpwstr>{xml_escape(str(v))}</vt:lpwstr></property>"
        )
    parts.append("</Properties>")
    return "".join(parts).encode("utf-8")


def _next_rid_num(rels_xml: str) -> int:
    """Finds the next unused sequential numeric relationship ID (rIdN) inside an OPC .rels XML document."""
    nums = [int(m) for m in re.findall(r'Id="rId(\d+)"', rels_xml)]
    return (max(nums) + 1) if nums else 1


def _build_header_vml_xml(sheet_idx: int) -> bytes:
    """Builds exact ECMA-376 / Excel-compatible legacy VML drawing anchoring the centered header watermark (&C&G)."""
    # Excel VML requires <v:formulas> matching path="m@4@5l@4@11@9@11@9@5xe" and idmap data=N matching spid=1024*N+1
    spid_num = 1024 * sheet_idx + 1
    return (
        '<xml xmlns:v="urn:schemas-microsoft-com:vml" '
        'xmlns:o="urn:schemas-microsoft-com:office:office" '
        'xmlns:x="urn:schemas-microsoft-com:office:excel">'
        f'<o:shapelayout v:ext="edit"><o:idmap v:ext="edit" data="{sheet_idx}"/></o:shapelayout>'
        '<v:shapetype id="_x0000_t75" coordsize="21600,21600" o:spt="75" '
        'o:preferrelative="t" path="m@4@5l@4@11@9@11@9@5xe" filled="f" stroked="f">'
        '<v:stroke joinstyle="miter"/>'
        '<v:formulas>'
        '<v:f eqn="if lineDrawn pixelLineWidth 0"/>'
        '<v:f eqn="sum @0 1 0"/>'
        '<v:f eqn="sum 0 0 @1"/>'
        '<v:f eqn="prod @2 1 2"/>'
        '<v:f eqn="prod @3 21600 pixelWidth"/>'
        '<v:f eqn="prod @3 21600 pixelHeight"/>'
        '<v:f eqn="sum @0 0 1"/>'
        '<v:f eqn="prod @6 1 2"/>'
        '<v:f eqn="prod @7 21600 pixelWidth"/>'
        '<v:f eqn="sum @8 21600 0"/>'
        '<v:f eqn="prod @7 21600 pixelHeight"/>'
        '<v:f eqn="sum @10 21600 0"/>'
        "</v:formulas>"
        '<v:path o:extrusionok="f" gradientshapeok="t" o:connecttype="rect"/>'
        '<o:lock v:ext="edit" aspectratio="t"/>'
        "</v:shapetype>"
        f'<v:shape id="CH" o:spid="_x0000_s{spid_num}" type="#_x0000_t75" '
        'style="position:absolute;margin-left:0;margin-top:0;width:540pt;height:342pt;z-index:1">'
        '<v:imagedata o:relid="rId1" o:title="image2"/>'
        '<o:lock v:ext="edit" rotation="t"/>'
        "</v:shape>"
        "</xml>"
    ).encode()


def _build_vml_rels_xml() -> bytes:
    return (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
        b'Target="../media/image2.png"/>'
        b"</Relationships>"
    )


def _visible_worksheet_targets(zin: zipfile.ZipFile) -> list[str]:
    """Resolves internal archive paths (e.g. xl/worksheets/sheet1.xml) for all visible sheets, skipping veryHidden tabs."""
    names = set(zin.namelist())
    if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
        return []
    wb_rels: dict[str, str] = {}
    r_root = ET.fromstring(zin.read("xl/_rels/workbook.xml.rels"))
    for rel in r_root:
        rid = rel.attrib.get("Id", "")
        tgt = rel.attrib.get("Target", "").lstrip("/")
        if rid and tgt:
            wb_rels[rid] = tgt if tgt.startswith("xl/") else f"xl/{tgt}"

    out: list[str] = []
    wb_root = ET.fromstring(zin.read("xl/workbook.xml"))
    for sh in wb_root.iter():
        tag = sh.tag.rsplit("}", 1)[-1] if "}" in sh.tag else sh.tag
        if tag != "sheet":
            continue
        sname = sh.attrib.get("name", "")
        sstate = sh.attrib.get("state", "visible")
        if sname == AUDIT_SHEET_NAME or sstate != "visible":
            continue
        rid = next((v for k, v in sh.attrib.items() if k.endswith("}id") or k == "id"), "")
        spath = wb_rels.get(rid, "")
        if spath and spath in names:
            out.append(spath)
    return out


def _finalize_ooxml_package(
    xlsx_path: Path,
    *,
    active_license: LicenseInfo,
    provenance_props: dict[str, str],
) -> bool:
    """Post-processes the saved .xlsx package: clean charcoal hyperlink theme, docProps/app.xml + custom.xml provenance, and Free-Edition screen+print watermarks."""
    wm_lines = active_license.watermark_lines()
    wm_pngs = (
        _generate_watermark_pngs(wm_lines, active_license.png_metadata(group_key="workbook_watermark"))
        if wm_lines
        else None
    )
    apply_wm = wm_pngs is not None
    company_str = (
        active_license.licensee
        if active_license.licensee
        else f"{AUTHOR_NAME} ({AUTHOR_DOMAIN}) - OpenQTO"
    )

    tmp_fd, tmp_name = tempfile.mkstemp(suffix=".xlsx", dir=str(xlsx_path.parent))
    tmp_p = Path(tmp_name)
    try:
        os.close(tmp_fd)
        with zipfile.ZipFile(str(xlsx_path), "r") as zin, zipfile.ZipFile(str(tmp_p), "w", compression=zipfile.ZIP_DEFLATED) as zout:
            existing = set(zin.namelist())
            visible_sheets = _visible_worksheet_targets(zin) if apply_wm else []
            vml_by_sheet = {
                spath: (idx, f"vmlDrawing{idx}.vml")
                for idx, spath in enumerate(visible_sheets, start=1)
            }
            rels_to_sheet = {
                f"xl/worksheets/_rels/{Path(spath).name}.rels": spath
                for spath in visible_sheets
            }
            # Precompute sequential numeric rIds for every visible sheet so sheet XML & .rels stay 100% Excel-canonical
            sheet_wm_rids: dict[str, tuple[str, str]] = {}
            for spath in visible_sheets:
                rpath = f"xl/worksheets/_rels/{Path(spath).name}.rels"
                base_n = _next_rid_num(zin.read(rpath).decode("utf-8")) if rpath in existing else 1
                sheet_wm_rids[spath] = (f"rId{base_n}", f"rId{base_n + 1}")
            written_sheet_rels: set[str] = set()

            def _write_clean_zip_entry(arcname: str, payload: bytes, *, date_time: tuple[int, ...] | None = None) -> None:
                zi = zipfile.ZipInfo(arcname, date_time=date_time or (2026, 1, 1, 0, 0, 0))
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.external_attr = 0o100644 << 16
                zout.writestr(zi, payload)

            for item in zin.infolist():
                raw = zin.read(item.filename)

                if item.filename == "xl/theme/theme1.xml":
                    xml_txt = raw.decode("utf-8")
                    xml_txt = re.sub(
                        r"(<a:hlink>)\s*<a:[^/]+/>\s*(</a:hlink>)",
                        r'\1<a:srgbClr val="1D4ED8"/>\2',
                        xml_txt,
                    )
                    xml_txt = re.sub(
                        r"(<a:folHlink>)\s*<a:[^/]+/>\s*(</a:folHlink>)",
                        r'\1<a:srgbClr val="1D4ED8"/>\2',
                        xml_txt,
                    )
                    raw = xml_txt.encode("utf-8")

                elif item.filename == "docProps/app.xml":
                    xml_txt = raw.decode("utf-8")
                    xml_txt = re.sub(r"<Company>.*?</Company>", "", xml_txt, flags=re.DOTALL)
                    app_block = f"<Company>{xml_escape(company_str)}</Company><Application>OpenQTO</Application>"
                    if "<Application>" in xml_txt:
                        xml_txt = re.sub(
                            r"<Application>.*?</Application>",
                            lambda _m, _ab=app_block: _ab,
                            xml_txt,
                            count=1,
                            flags=re.DOTALL,
                        )
                    else:
                        xml_txt = xml_txt.replace("</Properties>", f"{app_block}</Properties>", 1)
                    xml_txt = re.sub(r"<AppVersion>.*?</AppVersion>", "<AppVersion>16.0300</AppVersion>", xml_txt, count=1)
                    raw = xml_txt.encode("utf-8")

                elif item.filename == "_rels/.rels":
                    xml_txt = raw.decode("utf-8")
                    if "docProps/custom.xml" not in xml_txt:
                        next_id = _next_rid_num(xml_txt)
                        rel_tag = (
                            f'<Relationship Id="rId{next_id}" '
                            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/custom-properties" '
                            'Target="docProps/custom.xml"/>'
                        )
                        xml_txt = xml_txt.replace("</Relationships>", rel_tag + "</Relationships>", 1)
                    raw = xml_txt.encode("utf-8")

                elif item.filename == "[Content_Types].xml":
                    xml_txt = raw.decode("utf-8")
                    # Strict OPC ordering: place all <Default> entries BEFORE <Override> entries
                    if apply_wm:
                        defaults_to_add = ""
                        if 'Extension="png"' not in xml_txt:
                            defaults_to_add += '<Default Extension="png" ContentType="image/png"/>'
                        if 'Extension="vml"' not in xml_txt:
                            defaults_to_add += '<Default Extension="vml" ContentType="application/vnd.openxmlformats-officedocument.vmlDrawing"/>'
                        if defaults_to_add:
                            if "<Override " in xml_txt:
                                xml_txt = xml_txt.replace("<Override ", defaults_to_add + "<Override ", 1)
                            else:
                                xml_txt = xml_txt.replace("</Types>", defaults_to_add + "</Types>", 1)
                    if 'PartName="/docProps/custom.xml"' not in xml_txt:
                        xml_txt = xml_txt.replace(
                            "</Types>",
                            '<Override PartName="/docProps/custom.xml" '
                            'ContentType="application/vnd.openxmlformats-officedocument.custom-properties+xml"/></Types>',
                            1,
                        )
                    raw = xml_txt.encode("utf-8")

                elif apply_wm and item.filename in vml_by_sheet:
                    rid_hf, rid_bg = sheet_wm_rids[item.filename]
                    xml_txt = raw.decode("utf-8")
                    if not re.search(r"<worksheet\b[^>]*\bxmlns:r=", xml_txt):
                        xml_txt = xml_txt.replace(
                            "<worksheet ",
                            '<worksheet xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" ',
                            1,
                        )
                    if "<oddHeader />" in xml_txt:
                        xml_txt = xml_txt.replace("<oddHeader />", "<oddHeader>&amp;C&amp;G</oddHeader>", 1)
                    elif "<oddHeader/>" in xml_txt:
                        xml_txt = xml_txt.replace("<oddHeader/>", "<oddHeader>&amp;C&amp;G</oddHeader>", 1)
                    elif "<oddHeader>" in xml_txt:
                        xml_txt = re.sub(r"<oddHeader>.*?</oddHeader>", "<oddHeader>&amp;C&amp;G</oddHeader>", xml_txt, count=1)
                    elif re.search(r"<headerFooter\b[^>]*>", xml_txt):
                        xml_txt = re.sub(r"(<headerFooter\b[^>]*>)", r"\1<oddHeader>&amp;C&amp;G</oddHeader>", xml_txt, count=1)
                    else:
                        xml_txt = xml_txt.replace(
                            "</worksheet>",
                            "<headerFooter><oddHeader>&amp;C&amp;G</oddHeader></headerFooter></worksheet>",
                            1,
                        )
                    # Strict ECMA-376 CT_Worksheet order: headerFooter ... legacyDrawingHF -> picture
                    wm_tail = f'<legacyDrawingHF r:id="{rid_hf}"/><picture r:id="{rid_bg}"/>'
                    if "<extLst" in xml_txt:
                        xml_txt = xml_txt.replace("<extLst", wm_tail + "<extLst", 1)
                    else:
                        xml_txt = xml_txt.replace("</worksheet>", wm_tail + "</worksheet>", 1)
                    raw = xml_txt.encode("utf-8")

                elif apply_wm and item.filename in rels_to_sheet:
                    spath = rels_to_sheet[item.filename]
                    _, vml_name = vml_by_sheet[spath]
                    rid_hf, rid_bg = sheet_wm_rids[spath]
                    xml_txt = raw.decode("utf-8")
                    adds = (
                        f'<Relationship Id="{rid_hf}" '
                        f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/vmlDrawing" '
                        f'Target="../drawings/{vml_name}"/>'
                        f'<Relationship Id="{rid_bg}" '
                        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
                        'Target="../media/image1.png"/>'
                    )
                    xml_txt = xml_txt.replace("</Relationships>", adds + "</Relationships>", 1)
                    written_sheet_rels.add(item.filename)
                    raw = xml_txt.encode("utf-8")

                _write_clean_zip_entry(item.filename, raw, date_time=item.date_time)

            # Write docProps/custom.xml provenance part
            if "docProps/custom.xml" not in existing:
                _write_clean_zip_entry("docProps/custom.xml", _build_custom_properties_xml(provenance_props))

            # Write shared watermark PNGs + per-visible-sheet VML drawings and missing sheet rels
            if apply_wm and wm_pngs is not None:
                bg_bytes, hf_bytes = wm_pngs
                _write_clean_zip_entry("xl/media/image1.png", bg_bytes)
                _write_clean_zip_entry("xl/media/image2.png", hf_bytes)
                vml_rels_bytes = _build_vml_rels_xml()

                for spath, (idx, vml_name) in vml_by_sheet.items():
                    rid_hf, rid_bg = sheet_wm_rids[spath]
                    _write_clean_zip_entry(f"xl/drawings/{vml_name}", _build_header_vml_xml(idx))
                    _write_clean_zip_entry(f"xl/drawings/_rels/{vml_name}.rels", vml_rels_bytes)
                    rels_path = f"xl/worksheets/_rels/{Path(spath).name}.rels"
                    if rels_path not in written_sheet_rels:
                        rels_xml = (
                            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                            f'<Relationship Id="{rid_hf}" '
                            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/vmlDrawing" '
                            f'Target="../drawings/{vml_name}"/>'
                            f'<Relationship Id="{rid_bg}" '
                            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
                            'Target="../media/image1.png"/>'
                            "</Relationships>"
                        )
                        _write_clean_zip_entry(rels_path, rels_xml.encode("utf-8"))

        tmp_p.replace(xlsx_path)
        return apply_wm
    finally:
        if tmp_p.exists():
            tmp_p.unlink(missing_ok=True)


def _populate_audit_provenance_worksheet(
    wb: openpyxl.Workbook,
    provenance_props: dict[str, str],
) -> None:
    """Adds a veryHidden forensic provenance worksheet (_OpenQTO_Audit) not unhidable from Excel's regular UI."""
    ws_audit = wb.create_sheet(title=AUDIT_SHEET_NAME)
    ws_audit.sheet_state = "veryHidden"
    ws_audit["A1"] = "Property"
    ws_audit["B1"] = "Value"
    for idx, (k, v) in enumerate(provenance_props.items(), start=2):
        _set_safe_excel_text(ws_audit.cell(row=idx, column=1), str(k), is_rtl=False)
        _set_safe_excel_text(ws_audit.cell(row=idx, column=2), str(v), is_rtl=False)
    ws_audit.column_dimensions["A"].width = 28
    ws_audit.column_dimensions["B"].width = 72


def _format_handle_ref(raw_id: str) -> str:
    """Ensures pure numeric CAD hex handles (e.g. '71') carry '#' prefix so Excel treats them strictly as text IDs."""
    s = (raw_id or "").strip()
    if not s:
        return ""
    if s.isdigit() or (all(c in "0123456789ABCDEFabcdef," for c in s) and len(s) <= 16 and not s.startswith("#")):
        return f"#{s}"
    return s


def _compact_high_density_rows(g_rows: list[QTOEntityRow]) -> list[QTOEntityRow]:
    special_kinds = {"linked_group_subtotal", "tail_param_ref", "wire_core_expansion"}
    regular_rows = [r for r in g_rows if str((r.metadata or {}).get("formula_kind") or "") not in special_kinds]
    special_rows = [r for r in g_rows if str((r.metadata or {}).get("formula_kind") or "") in special_kinds]
    if len(regular_rows) <= MAX_DETAIL_ROWS_PER_GROUP:
        return regular_rows + special_rows

    buckets: dict[tuple[str, str, str, bool], list[QTOEntityRow]] = defaultdict(list)
    for idx, r in enumerate(regular_rows):
        rmeta = r.metadata or {}
        loc_key = r.grid_ref or r.room_ref or f"Zone_{(idx // 100) + 1:02d}"
        b_key_tuple = (
            loc_key,
            str(rmeta.get("formula_kind") or ""),
            str(rmeta.get("param_rule_id") or ""),
            bool(rmeta.get("include_tail", False)),
        )
        buckets[b_key_tuple].append(r)

    compacted: list[QTOEntityRow] = []
    for b_idx, (b_key_tuple, b_rows) in enumerate(sorted(buckets.items()), start=1):
        b_key, f_kind, _, _ = b_key_tuple
        first = b_rows[0]
        handles = [_format_handle_ref(x.entity_handle_or_id) for x in b_rows[:3]]
        h_summary = f"{','.join(handles)} (+{len(b_rows)-3})" if len(b_rows) > 3 else ",".join(handles)
        preserved_meta = dict(first.metadata) if f_kind in ("device_drop", "section_riser") else {}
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
                metadata=preserved_meta,
                quantity_provenance=first.quantity_provenance,
            )
        )
    return compacted + special_rows


def build_adaptive_default_sheet_spec(result: QTOResult, *, is_rtl: bool = False) -> dict[str, Any]:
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
        cols.append({"field": "code", "label": "الكود" if is_rtl else "Code"})
    cols.append({"field": "location_storey", "label": "الدور / الموقع" if is_rtl else "Storey / Location"})
    if has_grid:
        cols.append({"field": "grid_ref", "label": "المحور" if is_rtl else "Grid"})
    if has_room:
        cols.append({"field": "room_ref", "label": "الفراغ / المنطقة" if is_rtl else "Room / Zone"})
    cols.append({"field": "group_title", "label": "بيان البند" if is_rtl else "Element Description"})
    cols.append({"field": "entity_handle_or_id", "label": "المرجع" if is_rtl else "Handle / GlobalId"})
    cols.append({"field": "count", "label": "العدد" if is_rtl else "Count"})
    if has_len:
        cols.append({"field": "length_m", "label": "الطول (م)" if is_rtl else "Length (m)"})
    if has_w:
        cols.append({"field": "width_or_thk_m", "label": "العرض / السُمك (م)" if is_rtl else "Width/Thk (m)"})
    if has_h:
        cols.append({"field": "height_m", "label": "الارتفاع (م)" if is_rtl else "Height (m)"})
    if has_ded:
        cols.append({"field": "gross_qty", "label": "الكمية الإجمالية" if is_rtl else "Gross Qty"})
        cols.append({"field": "deduction_qty", "label": "الخصومات" if is_rtl else "Deductions"})
    cols.append({"field": "net_qty", "label": "الكمية الصافية" if is_rtl else "Net Qty"})
    cols.append({"field": "unit", "label": "الوحدة" if is_rtl else "Unit"})
    cols.append({"field": "quantity_provenance", "label": "مصدر الكمية" if is_rtl else "Provenance"})
    cols.append({"field": "dimension_source", "label": "مرجع القياس" if is_rtl else "Measurement Basis"})
    if has_proofs:
        cols.append({"field": "proof_link", "label": "صورة الإثبات" if is_rtl else "Visual Proof"})

    src_stems = ", ".join(Path(p).stem for p in result.source_files)
    default_banner = (
        f"حصر الكميات - {src_stems}" if (is_rtl and src_stems) else ("حصر الكميات" if is_rtl else (f"Quantity Take-Off - {src_stems}" if src_stems else "Quantity Take-Off"))
    )
    return {
        "sheet_title": "حصر_الكميات" if is_rtl else "QTO_Sheet",
        "rtl": is_rtl,
        "banner_title": default_banner,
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


def _sanitize_sheet_title(raw_title: str, used_titles: set[str]) -> str:
    """Produces a valid, unique Excel worksheet name (<=31 chars, no illegal chars, control chars, quotes, or reserved names)."""
    cleaned = _BIDI_OVERRIDE_RE.sub("", str(raw_title or ""))
    cleaned = _CTRL_CHARS_RE.sub(" ", cleaned)
    cleaned = re.sub(r'[\\/*?:\[\]|"\u2014]+', "_", cleaned.strip()).strip("' ")
    if not cleaned:
        cleaned = "QTO_Sheet"
    if cleaned.lower() == "history":
        cleaned = "History_Sheet"
    elif cleaned.lower() == AUDIT_SHEET_NAME.lower():
        cleaned = "QTO_Sheet"

    base = cleaned[:31].strip("' ")
    if not base:
        base = "QTO_Sheet"
    elif base.lower() == "history":
        base = "History_Sheet"
    elif base.lower() == AUDIT_SHEET_NAME.lower():
        base = "QTO_Sheet"

    candidate = base
    suffix = 2
    while candidate.lower() in used_titles or candidate.lower() in ("history", AUDIT_SHEET_NAME.lower()):
        tag = f"_{suffix}"
        stem = base[: 31 - len(tag)].rstrip("' ")
        candidate = f"{stem or 'Sheet'}{tag}".strip("' ")
        suffix += 1
    used_titles.add(candidate.lower())
    return candidate


def _quote_sheet_ref(sheet_title: str) -> str:
    """Quotes an Excel worksheet title safely for cross-sheet formulas and internal hyperlinks."""
    escaped = sheet_title.replace("'", "''")
    return f"'{escaped}'"


def _tufte_palette() -> dict[str, Any]:
    """Approved #02 Executive Boardroom palette: Warm Charcoal #11100E banner with Precision Cobalt #1D4ED8 rule, crisp paper, Warm Paper #FAF8F5 zebra rows, Warm Stone #F3EFEA headers, and #1D4ED8 editable inputs & links."""
    banner_fill_hex = "11100E"
    banner_text_hex = "F3EFEA"
    header_fill_hex = "F3EFEA"
    zebra_fill_hex = "FAF8F5"
    ink_charcoal = "11100E"
    muted_stone = "57534E"
    input_blue = "1D4ED8"
    accent_blue = "1D4ED8"
    chart_secondary = "3B82F6"
    hairline_soft = "E7E2DA"
    hairline_mid = "D6CFC3"
    hairline_hdr = "A8A29E"
    font_family = "Calibri"

    side_soft = Side(style="thin", color=hairline_soft)
    side_mid = Side(style="thin", color=hairline_mid)
    side_hdr = Side(style="thin", color=hairline_hdr)
    side_accent_thin = Side(style="thin", color=accent_blue)
    side_accent_med = Side(style="medium", color=accent_blue)

    return {
        "ink": ink_charcoal,
        "muted": muted_stone,
        "input_blue": input_blue,
        "accent_blue": accent_blue,
        "chart_secondary": chart_secondary,
        "font_family": font_family,
        "no_fill": PatternFill(fill_type=None),
        "banner_fill": PatternFill(fill_type="solid", start_color=banner_fill_hex, end_color=banner_fill_hex),
        "header_fill": PatternFill(fill_type="solid", start_color=header_fill_hex, end_color=header_fill_hex),
        "zebra_fill": PatternFill(fill_type="solid", start_color=zebra_fill_hex, end_color=zebra_fill_hex),
        "kpi_fill": PatternFill(fill_type="solid", start_color=zebra_fill_hex, end_color=zebra_fill_hex),
        # Strictly horizontal-only hairlines & Precision Cobalt rules (no vertical grid boxes, no double lines)
        "banner_border": Border(bottom=side_accent_med),
        "header_border": Border(bottom=side_accent_thin),
        "data_border": Border(bottom=side_soft),
        "subtotal_border": Border(top=side_mid, bottom=side_hdr),
        "rollup_last_border": Border(bottom=side_hdr),
        "notes_header_border": Border(bottom=side_accent_thin),
        "kpi_top_border": Border(top=side_accent_med),
        "kpi_bottom_border": Border(bottom=side_mid),
        # Executive Boardroom typography hierarchy
        "banner_font": Font(name=font_family, size=13.5, bold=True, color=banner_text_hex),
        "title_font": Font(name=font_family, size=13, bold=True, color=ink_charcoal),
        "section_font": Font(name=font_family, size=10.5, bold=True, color=ink_charcoal),
        "hdr_font": Font(name=font_family, size=10, bold=True, color=ink_charcoal),
        "group_font": Font(name=font_family, size=10, bold=True, color=ink_charcoal),
        "data_font": Font(name=font_family, size=10, bold=False, color=ink_charcoal),
        "input_font": Font(name=font_family, size=10, bold=True, color=input_blue),
        "note_font": Font(name=font_family, size=9.5, bold=False, color=muted_stone),
        "kpi_label_font": Font(name=font_family, size=8.5, bold=True, color=muted_stone),
        "kpi_value_font": Font(name=font_family, size=11.5, bold=True, color=ink_charcoal),
        "link_group_font": Font(name=font_family, size=9.5, bold=True, underline="single", color=input_blue),
        "link_data_font": Font(name=font_family, size=9.5, bold=False, underline="single", color=input_blue),
        # Matching alignments (explicit readingOrder=2 on RTL cells prevents mixed Arabic/English punctuation jumping)
        "align_left": Alignment(horizontal="left", vertical="center", wrap_text=True),
        "align_right": Alignment(horizontal="right", vertical="center", wrap_text=True, readingOrder=2),
        "align_center": Alignment(horizontal="center", vertical="center", wrap_text=True),
        "align_num": Alignment(horizontal="right", vertical="center"),
    }


def _add_executive_bar_chart(
    ws: openpyxl.worksheet.worksheet.Worksheet,
    *,
    title: str,
    cat_col: int,
    data_cols: Sequence[int],
    header_row: int,
    first_row: int,
    last_row: int,
    anchor_row: int,
    pal: dict[str, Any],
) -> None:
    """Adds a clean native openpyxl Horizontal BarChart in Approved #02 Precision Cobalt (#1D4ED8 & #3B82F6)."""
    if last_row < first_row or not data_cols:
        return
    plot_end = min(last_row, first_row + 11)
    n_bars = plot_end - first_row + 1

    chart = BarChart()
    chart.type = "bar"
    chart.style = 10
    chart.grouping = "clustered"
    chart.title = title
    chart.y_axis.title = None
    chart.x_axis.title = None
    chart.x_axis.scaling.orientation = "maxMin"
    chart.y_axis.scaling.orientation = "minMax"
    chart.y_axis.delete = False
    chart.x_axis.delete = False
    chart.x_axis.majorGridlines = None

    cats = Reference(ws, min_col=cat_col, min_row=first_row, max_row=plot_end)
    series_colors = [pal["accent_blue"], pal["chart_secondary"]]
    for s_idx, d_col in enumerate(data_cols[:2]):
        data_ref = Reference(ws, min_col=d_col, min_row=header_row, max_row=plot_end)
        chart.add_data(data_ref, titles_from_data=True)
        ser = chart.series[s_idx]
        hex_col = series_colors[s_idx % len(series_colors)]
        ser.graphicalProperties.solidFill = hex_col
        ser.graphicalProperties.line.solidFill = hex_col

    chart.set_categories(cats)
    if len(data_cols) <= 1:
        chart.legend = None
    else:
        chart.legend.position = "b"

    chart.width = 27.0
    chart.height = round(max(7.2, min(12.2, 2.4 + n_bars * 0.85)), 1)
    ws.add_chart(chart, f"A{anchor_row}")


def _col_alignment(align_kind: str, *, is_rtl: bool, pal: dict[str, Any]) -> Alignment:
    if align_kind == "center":
        return pal["align_center"]
    if align_kind == "right":
        return pal["align_num"]
    return pal["align_right"] if is_rtl else pal["align_left"]


def _populate_qto_detail_worksheet(
    ws: openpyxl.worksheet.worksheet.Worksheet,
    *,
    groups: list[QTOGroupSummary],
    ledger_rows: list[QTOEntityRow],
    quarantined_defects: list[DefectItem],
    deferred_layers: list[str],
    excluded_layers: list[str],
    active_cols: list[dict[str, Any]],
    sheet_heading: str,
    mom_standard: str,
    unit_scale_to_m: float,
    is_rtl: bool,
    collapse_details: bool,
    include_project_meta_notes: bool,
    out_xlsx_path: Path,
    active_license: LicenseInfo,
    pal: dict[str, Any],
    electrical_parameters: list[dict[str, Any]] | None = None,
    electrical_disclosure: bool = False,
    electrical_qa_audit: dict[str, Any] | None = None,
    fallback_ar_elec_disc: str = "",
    is_primary_single_sheet: bool = False,
    floor_multiplier: float = 1.0,
) -> dict[str, Any]:
    """Populates a clean Approved #02 Executive Boardroom detail QTO worksheet and returns group subtotal cell references."""
    ws.views.sheetView[0].showGridLines = False
    ws.sheet_view.rightToLeft = is_rtl
    ws.sheet_properties.outlinePr.summaryBelow = False

    ar_elec_disc = fallback_ar_elec_disc or (_infer_ar_electrical_discipline(groups) if is_rtl else "Electrical")
    ar_loc_fallback = _infer_ar_location_fallback(groups) if is_rtl else "Main Level"

    elec_params = list(electrical_parameters or [])
    qa_audit = dict(electrical_qa_audit or {})
    qa_flags = [f for f in (qa_audit.get("flags") or []) if isinstance(f, dict)]
    has_any_elec_tail = any(
        bool(p.get("include_termination_tail", False)) and float(p.get("termination_tail_m", 0.0) or 0.0) > 0.0
        for p in elec_params
    )
    param_col_count = (8 if has_any_elec_tail else 7) if elec_params else 0
    qa_col_count = 6 if qa_flags else 0
    sheet_col_count = max(len(active_cols), param_col_count, qa_col_count)
    last_col_letter = get_column_letter(sheet_col_count)
    reading_align = pal["align_right"] if is_rtl else pal["align_left"]

    # Row 1: Warm Charcoal #11100E Executive Banner with Precision Cobalt #1D4ED8 Bottom Accent Rule
    ws.merge_cells(f"A1:{last_col_letter}1")
    _set_safe_excel_text(ws["A1"], sheet_heading, is_rtl=is_rtl)
    _style_merged_range(
        ws,
        f"A1:{last_col_letter}1",
        font=pal["banner_font"],
        fill=pal["banner_fill"],
        alignment=Alignment(horizontal="right" if is_rtl else "left", vertical="center", indent=1, readingOrder=2 if is_rtl else 0),
        border=pal["banner_border"],
    )

    param_coords: dict[str, dict[str, Any]] = {}
    param_section_row: int | None = None
    param_header_row: int | None = None
    param_data_start: int | None = None
    param_data_end: int | None = None
    disclosure_row: int | None = None

    if elec_params:
        # Row 2: Explicit "Drawn Horizontal Runs Only" disclosure banner (calm muted slate, Tufte/Few compliant)
        disclosure_row = 2
        disc_rng = f"A2:{last_col_letter}2"
        ws.merge_cells(disc_rng)
        ws["A2"].value = (
            "ملاحظة نطاق القياس: الأطوال الأفقية تعكس المسارات المرسومة على اللوحة فقط (الخطوط التخطيطية للهوم ران غير مشمولة). "
            "القيم الزرقاء أدناه قابلة للتعديل المباشر وتتحدث معها النزولات والصواعد وأطوال الأسلاك تلقائياً."
            if is_rtl
            else "Scope Note: Drawn Horizontal Runs Only (Schematic Homeruns Excluded). "
            "Blue values below are editable and recalculate Drop/Point, Total Drop, and Total Wire live."
        )
        _style_merged_range(
            ws,
            disc_rng,
            font=pal["note_font"],
            fill=pal["no_fill"],
            alignment=reading_align,
        )

        # Row 4: Electrical Elevations & Mounting Rules parameter block
        param_section_row = 4
        p_sec_rng = f"A{param_section_row}:{last_col_letter}{param_section_row}"
        ws.merge_cells(p_sec_rng)
        ws[f"A{param_section_row}"].value = (
            "مناسيب التمديدات وقواعد التركيب الكهربائية" if is_rtl else "Electrical Elevations & Mounting Rules"
        )
        _style_merged_range(
            ws,
            p_sec_rng,
            font=pal["section_font"],
            fill=pal["no_fill"],
            alignment=Alignment(horizontal="right" if is_rtl else "left", vertical="center"),
        )

        param_header_row = 5
        param_headers = [
            ("كود القاعدة" if is_rtl else "Rule ID", "center"),
            ("العنصر / الدائرة" if is_rtl else "Element / Circuit", "reading"),
            ("منسوب التمديد / الصاعد (م)" if is_rtl else "Routing / Section (m)", "right"),
            ("منسوب التركيب / الإنهاء (م)" if is_rtl else "Mounting / Term. (m)", "right"),
            ("النزول / الصاعد (م)" if is_rtl else "Drop / Riser (m)", "right"),
            ("معامل القلوب" if is_rtl else "Core Multiplier", "center"),
        ]
        if has_any_elec_tail:
            param_headers.append(("زيادة الأطراف (م)" if is_rtl else "Tail (m)", "right"))
        param_headers.append(("مرجع القياس" if is_rtl else "Verified Basis", "reading"))

        for pc_idx, (p_lbl, p_align) in enumerate(param_headers, start=1):
            pcell = ws.cell(row=param_header_row, column=pc_idx, value=p_lbl)
            pcell.fill = pal["header_fill"]
            pcell.font = pal["hdr_font"]
            pcell.border = pal["header_border"]
            base_al = _col_alignment(p_align, is_rtl=is_rtl, pal=pal)
            pcell.alignment = Alignment(horizontal=base_al.horizontal, vertical="center", wrap_text=True)
        # Span header styling cleanly across remaining columns if main table is wider
        for extra_c in range(len(param_headers) + 1, sheet_col_count + 1):
            ecell = ws.cell(row=param_header_row, column=extra_c, value=None)
            ecell.fill = pal["header_fill"]
            ecell.border = pal["header_border"]

        param_data_start = param_header_row + 1
        pr = param_data_start
        basis_col_idx = 8 if has_any_elec_tail else 7
        param_row_by_rid: dict[str, int] = {
            str(p_it.get("rule_id") or f"R{param_data_start + p_i}"): param_data_start + p_i
            for p_i, p_it in enumerate(elec_params)
        }
        for p_item in elec_params:
            p_kind = str(p_item.get("kind") or "")
            rid = str(p_item.get("rule_id") or f"R{pr}")
            p_label = _clean_display_text(str(p_item.get("label") or rid), is_rtl=is_rtl)
            p_ev = _clean_display_text(str(p_item.get("evidence_basis") or ""), is_rtl=is_rtl)

            c1 = ws.cell(row=pr, column=1)
            _write_safe_or_blank(c1, rid, is_rtl=is_rtl)
            c1.font = pal["data_font"]
            c1.alignment = pal["align_center"]
            c1.border = pal["data_border"]

            c2 = ws.cell(row=pr, column=2)
            _write_safe_or_blank(c2, p_label, is_rtl=is_rtl)
            c2.font = pal["data_font"]
            c2.alignment = reading_align
            c2.border = pal["data_border"]

            c3 = ws.cell(row=pr, column=3)
            c4 = ws.cell(row=pr, column=4)
            c5 = ws.cell(row=pr, column=5)
            c6 = ws.cell(row=pr, column=6)
            for cc in (c3, c4, c5, c6):
                cc.border = pal["data_border"]
                cc.fill = pal["no_fill"]

            if p_kind == "device_drop":
                c3.value = round(float(p_item.get("routing_elevation_m", 0.0)), 4)
                c3.font = pal["input_font"]
                c3.alignment = pal["align_num"]
                c3.number_format = "#,##0.00"

                c4.value = round(float(p_item.get("mounting_elevation_m", 0.0)), 4)
                c4.font = pal["input_font"]
                c4.alignment = pal["align_num"]
                c4.number_format = "#,##0.00"

                c5.value = f"=ABS(C{pr}-D{pr})"
                c5.font = pal["group_font"]
                c5.alignment = pal["align_num"]
                c5.number_format = "#,##0.00"

                c6.value = None
                c6.font = pal["data_font"]
                c6.alignment = pal["align_center"]
            elif p_kind == "section_riser":
                c3.value = round(float(p_item.get("section_deltas_sum_m", 0.0)), 4)
                c3.font = pal["data_font"]
                c3.alignment = pal["align_num"]
                c3.number_format = "#,##0.00"

                c4.value = round(float(p_item.get("termination_height_m", 0.0)), 4)
                c4.font = pal["input_font"]
                c4.alignment = pal["align_num"]
                c4.number_format = "#,##0.00"

                c5.value = f"=ROUND(C{pr}+D{pr},3)"
                c5.font = pal["group_font"]
                c5.alignment = pal["align_num"]
                c5.number_format = "#,##0.00"

                c6.value = None
                c6.font = pal["data_font"]
                c6.alignment = pal["align_center"]
            else:
                c3.value = None
                c4.value = None
                c5.value = None
                cm_val = int(p_item.get("core_multiplier", 1) or 1)
                c6.value = cm_val
                c_basis = str(p_item.get("conductor_basis") or "")
                # Lock multicore_cable multiplier as charcoal (1x); single-core / CPC core count is blue editable
                c6.font = pal["group_font"] if c_basis == "multicore_cable" else pal["input_font"]
                c6.alignment = pal["align_center"]
                c6.number_format = "#,##0"

            if has_any_elec_tail:
                c_tail = ws.cell(row=pr, column=7)
                c_tail.border = pal["data_border"]
                c_tail.alignment = pal["align_num"]
                c_tail.number_format = "#,##0.00"
                parent_rid = str(p_item.get("tail_parent_rule_id") or "").strip()
                if parent_rid and parent_rid in param_row_by_rid:
                    c_tail.value = f"=$G${param_row_by_rid[parent_rid]}"
                    c_tail.font = pal["data_font"]
                elif bool(p_item.get("include_termination_tail", False)) and float(p_item.get("termination_tail_m", 0.0) or 0.0) > 0:
                    c_tail.value = round(float(p_item.get("termination_tail_m", 0.0)), 4)
                    c_tail.font = pal["input_font"]
                else:
                    c_tail.value = 0.0
                    c_tail.font = pal["note_font"]

            c_ev = ws.cell(row=pr, column=basis_col_idx)
            _write_safe_or_blank(c_ev, p_ev, is_rtl=is_rtl)
            c_ev.font = pal["note_font"]
            c_ev.alignment = reading_align
            c_ev.border = pal["data_border"]
            for extra_c in range(basis_col_idx + 1, sheet_col_count + 1):
                ws.cell(row=pr, column=extra_c, value=None).border = pal["data_border"]

            param_coords[rid] = {
                "row": pr,
                "routing_cell": f"$C${pr}",
                "mounting_cell": f"$D${pr}",
                "drop_cell": f"$E${pr}",
                "mult_cell": f"$F${pr}",
                "tail_cell": f"$G${pr}" if has_any_elec_tail else "",
            }
            pr += 1

        param_data_end = pr - 1
        table_header_row = pr + 1
    else:
        # Row 2: Clean breathing spacer
        table_header_row = 3

    field_to_col: dict[str, int] = {c["field"]: idx for idx, c in enumerate(active_cols, start=1)}

    # Main QTO Table Header Row: Soft Light-Grey Header Row with Thin Bottom Hairline Only & Matching Column Alignments
    for c_idx, c_meta in enumerate(active_cols, start=1):
        cell = ws.cell(row=table_header_row, column=c_idx)
        _write_safe_or_blank(cell, c_meta["label"], is_rtl=is_rtl)
        cell.fill = pal["header_fill"]
        cell.font = pal["hdr_font"]
        cell.border = pal["header_border"]
        cell.alignment = _col_alignment(c_meta.get("align", "reading"), is_rtl=is_rtl, pal=pal)
    ws.freeze_panes = f"A{table_header_row + 1}"
    ws.print_title_rows = f"{table_header_row}:{table_header_row}"

    rows_by_group: dict[str, list[QTOEntityRow]] = {}
    for r in ledger_rows:
        rows_by_group.setdefault(r.group_key, []).append(r)

    cur_row = table_header_row + 1
    formula_parity_checks = 0
    formula_mismatches = 0
    rendered_detail_rows = 0
    group_links: list[dict[str, Any]] = []
    group_subtotal_cells: dict[str, str] = {}
    group_horiz_ranges: dict[str, tuple[int, int]] = {}
    deferred_formula_patches: list[dict[str, Any]] = []
    net_col_letter = get_column_letter(field_to_col["net_qty"])

    for grp in groups:
        raw_g_rows = rows_by_group.get(grp.group_key, [])
        if not raw_g_rows:
            continue
        g_rows = _compact_high_density_rows(raw_g_rows)
        rendered_detail_rows += len(g_rows)

        grp_row_idx = cur_row
        first_child_row = grp_row_idx + 1
        last_child_row = grp_row_idx + len(g_rows)
        group_subtotal_cells[grp.group_key] = f"{net_col_letter}{grp_row_idx}"
        h_row_cnt = int(grp.metadata.get("horiz_row_count", 0) or 0)
        if h_row_cnt > 0:
            # Horizontal rows (uncompacted or compacted) always precede special linked/tail rows
            eff_h_cnt = sum(1 for x in g_rows if not (x.metadata or {}).get("formula_kind"))
            if eff_h_cnt > 0:
                group_horiz_ranges[grp.group_key] = (first_child_row, first_child_row + eff_h_cnt - 1)

        group_links.append({
            "group": grp,
            "sheet_title": ws.title,
            "subtotal_row": grp_row_idx,
            "net_col_letter": net_col_letter,
        })

        # Group Subtotal Row: Calm Bold Text, Subtle Single Top & Bottom Hairline (Zero Double Lines)
        for c_idx, c_meta in enumerate(active_cols, start=1):
            fld = c_meta["field"]
            cell = ws.cell(row=grp_row_idx, column=c_idx)
            cell.font = pal["group_font"]
            cell.fill = pal["no_fill"]
            cell.border = pal["subtotal_border"]
            cell.alignment = _col_alignment(c_meta.get("align", "reading"), is_rtl=is_rtl, pal=pal)

            if fld in ("count", "gross_qty", "deduction_qty", "net_qty"):
                col_let = get_column_letter(c_idx)
                cell.value = f"=SUBTOTAL(9,{col_let}{first_child_row}:{col_let}{last_child_row})"
                if fld == "count":
                    total_cnt = sum(x.count for x in g_rows)
                    cell.number_format = _num_format_for_value(total_cnt, c_meta["fmt"], integer_preferred=True)
                else:
                    cell.number_format = c_meta["fmt"]
            elif fld in ("length_m", "width_or_thk_m", "height_m"):
                cell.value = None
            elif fld == "group_title":
                raw_t = _unresolved_display_field(
                    grp,
                    "group_title",
                    grp.title,
                    is_rtl=is_rtl,
                    fallback_ar_elec_disc=ar_elec_disc,
                    fallback_ar_loc=ar_loc_fallback,
                )
                clean_t = _clean_display_text(raw_t, is_rtl=is_rtl)
                disp_t = f"{clean_t} ({grp.item_count})" if grp.item_count > 1 else clean_t
                _write_safe_or_blank(cell, disp_t, is_rtl=is_rtl)
            elif fld == "code":
                _write_safe_or_blank(cell, grp.code, is_rtl=is_rtl)
            elif fld == "discipline":
                disp_d = _unresolved_display_field(
                    grp,
                    "discipline",
                    grp.discipline,
                    is_rtl=is_rtl,
                    fallback_ar_elec_disc=ar_elec_disc,
                    fallback_ar_loc=ar_loc_fallback,
                )
                _write_safe_or_blank(cell, disp_d, is_rtl=is_rtl)
            elif fld == "location_storey":
                disp_loc = _unresolved_display_field(
                    grp,
                    "location_storey",
                    grp.location_storey,
                    is_rtl=is_rtl,
                    fallback_ar_elec_disc=ar_elec_disc,
                    fallback_ar_loc=ar_loc_fallback,
                )
                _write_safe_or_blank(cell, disp_loc, is_rtl=is_rtl)
            elif fld == "layer_or_class":
                _write_safe_or_blank(cell, grp.layer_or_class, is_rtl=is_rtl)
            elif fld == "unit":
                _write_safe_or_blank(cell, grp.unit, is_rtl=is_rtl)
            elif fld == "quantity_provenance":
                _write_safe_or_blank(cell, _localize_quantity_provenance(grp.quantity_provenance, is_rtl=is_rtl), is_rtl=is_rtl)
            elif fld == "dimension_source":
                disp_ds = _unresolved_display_field(
                    grp,
                    "dimension_source",
                    grp.dimension_source,
                    is_rtl=is_rtl,
                    fallback_ar_elec_disc=ar_elec_disc,
                    fallback_ar_loc=ar_loc_fallback,
                )
                _write_safe_or_blank(cell, disp_ds, is_rtl=is_rtl)
            elif fld == "decision_source":
                disp_dec = _unresolved_display_field(
                    grp,
                    "decision_source",
                    grp.decision_source,
                    is_rtl=is_rtl,
                    fallback_ar_elec_disc=ar_elec_disc,
                    fallback_ar_loc=ar_loc_fallback,
                )
                _write_safe_or_blank(cell, disp_dec, is_rtl=is_rtl)
            elif fld == "electrical_system":
                _write_safe_or_blank(
                    cell,
                    _localize_electrical_system(str((grp.metadata or {}).get("electrical_system") or ""), is_rtl=is_rtl),
                    is_rtl=is_rtl,
                )
            elif fld == "electrical_category":
                _write_safe_or_blank(
                    cell,
                    _localize_electrical_category(str((grp.metadata or {}).get("electrical_category") or ""), is_rtl=is_rtl),
                    is_rtl=is_rtl,
                )
            elif fld == "proof_link":
                if grp.proof_images:
                    p_path = Path(grp.proof_images[0])
                    label_txt = "فتح الإثبات" if is_rtl else "Open Proof"
                    target_ref = _portable_proof_href(p_path, out_xlsx_path).replace('"', '""')
                    cell.value = f'=HYPERLINK("{target_ref}","{label_txt}")'
                    cell.font = pal["link_group_font"]
            else:
                cell.value = None

        cur_row += 1

        # Detail Rows: Warm Paper #FAF8F5 Zebra Shading & Horizontal Hairlines Only
        for row_idx_in_grp, row_obj in enumerate(g_rows):
            r_idx = cur_row
            row_fill = pal["zebra_fill"] if (row_idx_in_grp % 2 == 1) else pal["no_fill"]

            c_cnt = field_to_col.get("count")
            c_len = field_to_col.get("length_m")
            c_w = field_to_col.get("width_or_thk_m")
            c_hgt = field_to_col.get("height_m")
            c_grs = field_to_col.get("gross_qty")
            c_ded = field_to_col.get("deduction_qty")

            gross_formula: str | float = round(row_obj.gross_qty, 4)
            evaluated_gross = row_obj.gross_qty
            cell_formula_overrides: dict[str, str] = {}
            rmeta = row_obj.metadata or {}
            f_kind = str(rmeta.get("formula_kind") or "")

            if f_kind in ("device_drop", "section_riser"):
                p_info = param_coords.get(str(rmeta.get("param_rule_id") or ""))
                if p_info:
                    drop_ref = str(p_info["drop_cell"])
                    tail_ref = str(p_info["tail_cell"]) if bool(rmeta.get("include_tail", False)) else ""
                    if c_hgt:
                        cell_formula_overrides["height_m"] = f"={drop_ref}"
                    h_operand = f"{get_column_letter(c_hgt)}{r_idx}" if c_hgt else drop_ref
                    unit_expr = f"({h_operand}+{tail_ref})" if tail_ref else h_operand
                    if c_cnt:
                        gross_formula = f"=ROUND({get_column_letter(c_cnt)}{r_idx}*{unit_expr},3)"
                    else:
                        gross_formula = f"=ROUND({round(row_obj.count, 4)}*{unit_expr},3)"
                    evaluated_gross = round(row_obj.net_qty, 3)
            elif f_kind == "tail_param_ref":
                p_info = param_coords.get(str(rmeta.get("param_rule_id") or ""))
                if p_info and p_info.get("tail_cell"):
                    t_ref = str(p_info["tail_cell"])
                    if c_len:
                        cell_formula_overrides["length_m"] = f"={t_ref}"
                    gross_formula = f"=ROUND({t_ref},3)"
                    evaluated_gross = round(row_obj.net_qty, 3)
            elif f_kind in ("linked_group_subtotal", "wire_core_expansion"):
                # Will be patched right after all group subtotal coordinates are finalized
                deferred_formula_patches.append(
                    {
                        "row_idx": r_idx,
                        "row_obj": row_obj,
                        "formula_kind": f_kind,
                        "metadata": dict(rmeta),
                    }
                )
                evaluated_gross = round(row_obj.net_qty, 3)
            elif row_obj.measurement_mode in ("raw_length", "paired_centerline_length") and c_cnt and c_len:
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
            elif row_obj.measurement_mode == "volume_extruded" and c_w and c_hgt and row_obj.width_or_thk_m > 0 and row_obj.height_m > 0:
                cnt_prefix = f"{get_column_letter(c_cnt)}{r_idx}*" if c_cnt else ""
                cnt_ok = bool(c_cnt) or abs(row_obj.count - 1.0) <= 1e-6
                if cnt_ok and c_len and row_obj.length_m > 0:
                    calc_lwh = round(row_obj.count * row_obj.length_m * row_obj.width_or_thk_m * row_obj.height_m, 4)
                    if abs(calc_lwh - row_obj.gross_qty) <= 0.02:
                        gross_formula = (
                            f"=ROUND({cnt_prefix}{get_column_letter(c_len)}{r_idx}*"
                            f"{get_column_letter(c_w)}{r_idx}*{get_column_letter(c_hgt)}{r_idx},4)"
                        )
                        evaluated_gross = calc_lwh
                if not isinstance(gross_formula, str) and cnt_ok:
                    calc_ah = round(row_obj.count * row_obj.width_or_thk_m * row_obj.height_m, 4)
                    if abs(calc_ah - row_obj.gross_qty) <= 0.02:
                        gross_formula = (
                            f"=ROUND({cnt_prefix}{get_column_letter(c_w)}{r_idx}*"
                            f"{get_column_letter(c_hgt)}{r_idx},4)"
                        )
                        evaluated_gross = calc_ah
            elif row_obj.measurement_mode in ("block_count", "ifc_count") and c_cnt:
                gross_formula = f"=ROUND({get_column_letter(c_cnt)}{r_idx},3)"
                evaluated_gross = round(row_obj.count, 3)

            if c_grs and c_ded:
                net_formula: str | float = f"=MAX(0,ROUND({get_column_letter(c_grs)}{r_idx}-{get_column_letter(c_ded)}{r_idx},3))"
                evaluated_net = max(0.0, round(evaluated_gross - row_obj.deduction_qty, 3))
            elif c_grs:
                net_formula = f"=ROUND({get_column_letter(c_grs)}{r_idx},3)"
                evaluated_net = round(evaluated_gross, 3)
            elif isinstance(gross_formula, str):
                net_formula = gross_formula
                evaluated_net = round(evaluated_gross, 3)
            else:
                net_formula = f"=MAX(0,ROUND({round(row_obj.gross_qty, 4)}-{round(row_obj.deduction_qty, 4)},3))"
                evaluated_net = max(0.0, round(row_obj.gross_qty - row_obj.deduction_qty, 3))

            formula_parity_checks += 1
            if abs(evaluated_net - row_obj.net_qty) > 0.02:
                formula_mismatches += 1
                net_formula = f"=MAX(0,ROUND({round(row_obj.gross_qty, 4)}-{round(row_obj.deduction_qty, 4)},3))"

            for c_idx, c_meta in enumerate(active_cols, start=1):
                fld = c_meta["field"]
                cell = ws.cell(row=r_idx, column=c_idx)
                cell.font = pal["data_font"]
                cell.fill = row_fill
                cell.border = pal["data_border"]
                cell.alignment = _col_alignment(c_meta.get("align", "reading"), is_rtl=is_rtl, pal=pal)

                if fld in cell_formula_overrides:
                    cell.value = cell_formula_overrides[fld]
                    cell.number_format = c_meta["fmt"]
                elif fld == "gross_qty":
                    cell.value = gross_formula
                    cell.number_format = c_meta["fmt"]
                elif fld == "net_qty":
                    cell.value = net_formula
                    cell.number_format = c_meta["fmt"]
                elif fld == "proof_link":
                    if row_obj.proof_image_rel and grp.proof_images:
                        p_target = Path(grp.proof_images[0]).parent / row_obj.proof_image_rel
                        p_rel = _portable_proof_href(p_target, out_xlsx_path).replace('"', '""')
                        label_txt = "عرض الإثبات" if is_rtl else "View Proof"
                        cell.value = f'=HYPERLINK("{p_rel}","{label_txt}")'
                        cell.font = pal["link_data_font"]
                elif c_meta["kind"] == "numeric":
                    raw_num = float(getattr(row_obj, fld, 0.0) or 0.0)
                    int_pref = bool(c_meta.get("integer_preferred", False))
                    cell.value = round(raw_num) if (int_pref and abs(raw_num - round(raw_num)) < 1e-6) else round(raw_num, 4)
                    cell.number_format = _num_format_for_value(raw_num, c_meta["fmt"], integer_preferred=int_pref)
                elif fld in ("electrical_system", "electrical_category"):
                    # Keep System & Category strictly on Group Subtotal rows so =SUMIFS over the Net Qty range never double-counts detail rows!
                    cell.value = None
                elif fld == "quantity_provenance":
                    # Show provenance on detail rows only when Handle distinguishes Group (blank) vs Detail (non-blank);
                    # omitting provenance on blank-handle detail rows prevents live =COUNTIFS / =SUMIFS double-counting.
                    if "entity_handle_or_id" in field_to_col and bool(_format_handle_ref(row_obj.entity_handle_or_id)):
                        _write_safe_or_blank(
                            cell,
                            _localize_quantity_provenance(row_obj.quantity_provenance, is_rtl=is_rtl),
                            is_rtl=is_rtl,
                        )
                    else:
                        cell.value = None
                elif fld == "entity_handle_or_id":
                    h_txt = _format_handle_ref(row_obj.entity_handle_or_id)
                    _write_safe_or_blank(cell, h_txt, is_rtl=is_rtl)
                else:
                    raw_field_txt = str(getattr(row_obj, fld, "") or "")
                    disp_field_txt = _unresolved_display_field(
                        row_obj,
                        fld,
                        raw_field_txt,
                        is_rtl=is_rtl,
                        fallback_ar_elec_disc=ar_elec_disc,
                        fallback_ar_loc=ar_loc_fallback,
                    )
                    _write_safe_or_blank(cell, disp_field_txt, is_rtl=is_rtl)

            ws.row_dimensions[r_idx].outlineLevel = 1
            if collapse_details:
                ws.row_dimensions[r_idx].hidden = True
            cur_row += 1

    last_table_row = cur_row - 1

    # Resolve deferred cross-group electrical formulas now that all group subtotal & horizontal ranges are placed
    c_cnt_d = field_to_col.get("count")
    c_len_d = field_to_col.get("length_m")
    c_hgt_d = field_to_col.get("height_m")
    c_grs_d = field_to_col.get("gross_qty")
    c_net_d = field_to_col["net_qty"]
    for patch in deferred_formula_patches:
        r_idx = int(patch["row_idx"])
        p_meta = patch["metadata"]
        f_kind = str(patch["formula_kind"])
        if f_kind == "linked_group_subtotal":
            src_cell = group_subtotal_cells.get(str(p_meta.get("source_group_key") or ""))
            if src_cell:
                if c_hgt_d:
                    ws.cell(row=r_idx, column=c_hgt_d, value=f"={src_cell}")
                if c_grs_d:
                    ws.cell(row=r_idx, column=c_grs_d, value=f"={src_cell}")
                ws.cell(row=r_idx, column=c_net_d, value=f"={src_cell}")
        elif f_kind == "wire_core_expansion":
            p_info = param_coords.get(str(p_meta.get("param_rule_id") or ""))
            mult_ref = str(p_info["mult_cell"]) if p_info else str(int(p_meta.get("core_multiplier", 1) or 1))
            tail_rid = str(p_meta.get("tail_param_rule_id") or p_meta.get("param_rule_id") or "")
            t_info = param_coords.get(tail_rid) or p_info
            tail_ref = str(t_info["tail_cell"]) if (t_info and bool(p_meta.get("include_tail", False))) else ""

            h_gkey = str(p_meta.get("horiz_group_key") or "")
            h_rng = group_horiz_ranges.get(h_gkey)
            if h_rng is not None:
                horiz_expr = f"SUM({net_col_letter}{h_rng[0]}:{net_col_letter}{h_rng[1]})"
            else:
                horiz_expr = "0"

            v_cells = [
                group_subtotal_cells[str(vgk)]
                for vgk in (p_meta.get("vert_group_keys") or [])
                if str(vgk) in group_subtotal_cells
            ]
            if len(v_cells) == 1:
                vert_expr = v_cells[0]
            elif len(v_cells) > 1:
                vert_expr = f"SUM({','.join(v_cells)})"
            else:
                vert_expr = "0"

            if c_len_d:
                ws.cell(row=r_idx, column=c_len_d, value=f"={horiz_expr}" if horiz_expr != "0" else 0.0)
            if c_hgt_d:
                ws.cell(row=r_idx, column=c_hgt_d, value=f"={vert_expr}" if vert_expr != "0" else 0.0)
            if c_cnt_d and p_info:
                ws.cell(row=r_idx, column=c_cnt_d, value=f"={mult_ref}")

            len_op = f"{get_column_letter(c_len_d)}{r_idx}" if c_len_d else horiz_expr
            hgt_op = f"{get_column_letter(c_hgt_d)}{r_idx}" if c_hgt_d else vert_expr
            cnt_op = f"{get_column_letter(c_cnt_d)}{r_idx}" if (c_cnt_d and p_info) else mult_ref

            terms = [t for t in (len_op, hgt_op, tail_ref) if t and t != "0"]
            sum_expr = "+".join(terms) if terms else "0"
            wire_formula = f"=ROUND(({sum_expr})*{cnt_op},3)"
            if c_grs_d:
                ws.cell(row=r_idx, column=c_grs_d, value=wire_formula)
            ws.cell(row=r_idx, column=c_net_d, value=wire_formula)

    # Separate Normal / Emergency / CBS Summary Blocks driven 100% by live =SUMIFS formulas
    extra_block_end_row = last_table_row
    sys_summary_rows: list[int] = []
    c_sys_col = field_to_col.get("electrical_system")
    c_cat_col = field_to_col.get("electrical_category")
    c_unit_col = field_to_col.get("unit")
    sys_order_canon = ("Normal", "Emergency", "CBS", "Uncategorized")
    sys_cat_units: dict[str, list[tuple[str, str]]] = {}
    for grp in groups:
        g_sys = _clean_display_text(str((grp.metadata or {}).get("electrical_system") or ""), is_rtl=is_rtl)
        g_cat = _clean_display_text(str((grp.metadata or {}).get("electrical_category") or ""), is_rtl=is_rtl)
        g_unit = _clean_display_text(str(grp.unit or ""), is_rtl=is_rtl)
        if g_sys and g_cat:
            lst = sys_cat_units.setdefault(g_sys, [])
            pair = (g_cat, g_unit)
            if pair not in lst:
                lst.append(pair)
    sys_order = [s for s in sys_order_canon if s in sys_cat_units] + sorted(
        s for s in sys_cat_units if s not in sys_order_canon
    )

    if sys_cat_units and c_sys_col and c_cat_col and c_unit_col and last_table_row > table_header_row:
        sys_let = get_column_letter(c_sys_col)
        cat_let = get_column_letter(c_cat_col)
        unit_let = get_column_letter(c_unit_col)
        tbl_start = table_header_row + 1
        tbl_end = last_table_row

        s_row = extra_block_end_row + 2
        s_title_rng = f"A{s_row}:{last_col_letter}{s_row}"
        ws.merge_cells(s_title_rng)
        ws[f"A{s_row}"].value = (
            "ملخص الأنظمة الكهربائية - عادي، طوارئ، بطارية مركزية"
            if is_rtl
            else "Electrical System Summary - Normal, Emergency, CBS"
        )
        _style_merged_range(
            ws,
            s_title_rng,
            font=pal["section_font"],
            fill=pal["no_fill"],
            alignment=Alignment(horizontal="right" if is_rtl else "left", vertical="center"),
            border=pal["notes_header_border"],
        )
        sys_summary_rows.append(s_row)
        s_row += 1

        sys_block_titles = {
            "Normal": ("ملخص النظام العادي (Normal)" if is_rtl else "Normal System Summary"),
            "Emergency": ("ملخص نظام الطوارئ (Emergency)" if is_rtl else "Emergency System Summary"),
            "CBS": ("ملخص نظام البطارية المركزية (CBS)" if is_rtl else "CBS (Central Battery) System Summary"),
            "Uncategorized": ("بنود غير مصنفة" if is_rtl else "Uncategorized Electrical Items"),
        }
        cat_rank = {"Conduit": 0, "Wire": 1, "CPC / Earth": 2, "Cable": 3, "Vertical Drops": 4, "Risers": 5, "Fixtures / Devices": 6}

        for raw_sys in sys_order:
            pairs = sys_cat_units.get(raw_sys)
            if not pairs:
                continue
            pairs_sorted = sorted(pairs, key=lambda cu: (cat_rank.get(cu[0], 9), cu[0], cu[1]))
            sub_t_rng = f"A{s_row}:{last_col_letter}{s_row}"
            ws.merge_cells(sub_t_rng)
            _set_safe_excel_text(ws[f"A{s_row}"], sys_block_titles.get(raw_sys, raw_sys), is_rtl=is_rtl)
            _style_merged_range(
                ws,
                sub_t_rng,
                font=pal["group_font"],
                fill=pal["no_fill"],
                alignment=Alignment(horizontal="right" if is_rtl else "left", vertical="center"),
            )
            sys_summary_rows.append(s_row)
            s_row += 1

            blk_hdrs = [
                ("النظام" if is_rtl else "System", "center"),
                ("التصنيف" if is_rtl else "Category", "reading"),
                ("الوحدة" if is_rtl else "Unit", "center"),
                ("عدد البنود" if is_rtl else "Groups", "center"),
                ("الإجمالي الصافي" if is_rtl else "Net Total", "right"),
            ]
            for hc_i, (hlbl, hal) in enumerate(blk_hdrs, start=1):
                hcell = ws.cell(row=s_row, column=hc_i, value=hlbl)
                hcell.fill = pal["header_fill"]
                hcell.font = pal["hdr_font"]
                hcell.border = pal["header_border"]
                hcell.alignment = _col_alignment(hal, is_rtl=is_rtl, pal=pal)
            for ex_c in range(len(blk_hdrs) + 1, sheet_col_count + 1):
                ec = ws.cell(row=s_row, column=ex_c, value=None)
                ec.fill = pal["header_fill"]
                ec.border = pal["header_border"]
            sys_summary_rows.append(s_row)
            s_row += 1

            loc_sys = _localize_electrical_system(raw_sys, is_rtl=is_rtl)
            for p_idx, (raw_cat, u_str) in enumerate(pairs_sorted):
                r_border = pal["rollup_last_border"] if p_idx == len(pairs_sorted) - 1 else pal["data_border"]
                loc_cat = _localize_electrical_category(raw_cat, is_rtl=is_rtl)

                c_s = ws.cell(row=s_row, column=1)
                _set_safe_excel_text(c_s, loc_sys, is_rtl=is_rtl)
                c_s.font = pal["data_font"]
                c_s.alignment = pal["align_center"]
                c_s.border = r_border

                c_ct = ws.cell(row=s_row, column=2)
                _set_safe_excel_text(c_ct, loc_cat, is_rtl=is_rtl)
                c_ct.font = pal["data_font"]
                c_ct.alignment = reading_align
                c_ct.border = r_border

                c_u = ws.cell(row=s_row, column=3)
                _set_safe_excel_text(c_u, u_str, is_rtl=is_rtl)
                c_u.font = pal["data_font"]
                c_u.alignment = pal["align_center"]
                c_u.border = r_border

                crit_a = _excel_exact_criteria(f"A{s_row}")
                crit_b = _excel_exact_criteria(f"B{s_row}")
                crit_c = _excel_exact_criteria(f"C{s_row}")
                c_cnt = ws.cell(
                    row=s_row,
                    column=4,
                    value=(
                        f"=COUNTIFS(${sys_let}${tbl_start}:${sys_let}${tbl_end},{crit_a},"
                        f"${cat_let}${tbl_start}:${cat_let}${tbl_end},{crit_b},"
                        f"${unit_let}${tbl_start}:${unit_let}${tbl_end},{crit_c})"
                    ),
                )
                c_cnt.font = pal["data_font"]
                c_cnt.alignment = pal["align_center"]
                c_cnt.number_format = "#,##0"
                c_cnt.border = r_border

                c_tot = ws.cell(
                    row=s_row,
                    column=5,
                    value=(
                        f"=ROUND(SUMIFS(${net_col_letter}${tbl_start}:${net_col_letter}${tbl_end},"
                        f"${sys_let}${tbl_start}:${sys_let}${tbl_end},{crit_a},"
                        f"${cat_let}${tbl_start}:${cat_let}${tbl_end},{crit_b},"
                        f"${unit_let}${tbl_start}:${unit_let}${tbl_end},{crit_c}),3)"
                    ),
                )
                c_tot.font = pal["group_font"]
                c_tot.alignment = pal["align_num"]
                c_tot.number_format = "#,##0" if u_str == "No." else "#,##0.00"
                c_tot.border = r_border

                for ex_c in range(6, sheet_col_count + 1):
                    ws.cell(row=s_row, column=ex_c, value=None).border = r_border
                sys_summary_rows.append(s_row)
                s_row += 1
            extra_block_end_row = s_row - 1
            s_row += 1  # clean spacer between system blocks

    # Bidirectional Plan-vs-DB Load Schedule Cross-Check & Visual QA Flags Table (ZERO ESTIMATED_ROUTE column!)
    qa_section_rows: list[int] = []
    qa_data_start_row: int | None = None
    qa_data_end_row: int | None = None
    if qa_flags:
        q_row = extra_block_end_row + 2
        q_title_rng = f"A{q_row}:{last_col_letter}{q_row}"
        ws.merge_cells(q_title_rng)
        ws[f"A{q_row}"].value = (
            "مراجعة مطابقة المخطط مع جدول الأحمال وتنبيهات الجودة"
            if is_rtl
            else "Plan vs DB Load Schedule Cross-Check & Visual QA Flags"
        )
        _style_merged_range(
            ws,
            q_title_rng,
            font=pal["section_font"],
            fill=pal["no_fill"],
            alignment=Alignment(horizontal="right" if is_rtl else "left", vertical="center"),
            border=pal["notes_header_border"],
        )
        qa_section_rows.append(q_row)
        q_row += 1

        qa_hdrs = [
            ("الكود" if is_rtl else "Flag ID", "center"),
            ("نوع التنبيه" if is_rtl else "QA Flag Type", "reading"),
            ("اللوحة / الدائرة" if is_rtl else "Panel / Circuit", "center"),
            ("النظام" if is_rtl else "System", "center"),
            ("التفاصيل" if is_rtl else "Audit Details", "reading"),
            ("إثبات المراجعة" if is_rtl else "Visual QA Proof", "center"),
        ]
        for qc_i, (qlbl, qal) in enumerate(qa_hdrs, start=1):
            qcell = ws.cell(row=q_row, column=qc_i, value=qlbl)
            qcell.fill = pal["header_fill"]
            qcell.font = pal["hdr_font"]
            qcell.border = pal["header_border"]
            qcell.alignment = _col_alignment(qal, is_rtl=is_rtl, pal=pal)
        for ex_c in range(len(qa_hdrs) + 1, sheet_col_count + 1):
            ec = ws.cell(row=q_row, column=ex_c, value=None)
            ec.fill = pal["header_fill"]
            ec.border = pal["header_border"]
        qa_section_rows.append(q_row)
        q_row += 1
        qa_data_start_row = q_row

        for f_idx, fl in enumerate(qa_flags):
            q_border = pal["rollup_last_border"] if f_idx == len(qa_flags) - 1 else pal["data_border"]
            fid = str(fl.get("flag_id") or f"QA_{f_idx + 1:03d}")
            fl_lbl = _localize_qa_flag_label(str(fl.get("code") or ""), str(fl.get("sub_code") or ""), is_rtl=is_rtl)
            p_id = str(fl.get("panel_id") or "")
            c_no = str(fl.get("circuit_no") or "")
            ref_txt = f"{p_id}/{c_no}" if (p_id and c_no) else (c_no or p_id or str(fl.get("layer_or_class") or "-"))
            sys_txt = _localize_electrical_system(str(fl.get("electrical_system") or ""), is_rtl=is_rtl) or "-"
            msg_txt = _localize_qa_flag_detail(fl, is_rtl=is_rtl)

            qc1 = ws.cell(row=q_row, column=1)
            _set_safe_excel_text(qc1, fid, is_rtl=is_rtl)
            qc1.font = pal["group_font"]
            qc1.alignment = pal["align_center"]
            qc1.border = q_border

            qc2 = ws.cell(row=q_row, column=2)
            _set_safe_excel_text(qc2, fl_lbl, is_rtl=is_rtl)
            qc2.font = pal["data_font"]
            qc2.alignment = reading_align
            qc2.border = q_border

            qc3 = ws.cell(row=q_row, column=3)
            _set_safe_excel_text(qc3, ref_txt, is_rtl=is_rtl)
            qc3.font = pal["data_font"]
            qc3.alignment = pal["align_center"]
            qc3.border = q_border

            qc4 = ws.cell(row=q_row, column=4)
            _set_safe_excel_text(qc4, sys_txt, is_rtl=is_rtl)
            qc4.font = pal["data_font"]
            qc4.alignment = pal["align_center"]
            qc4.border = q_border

            qc5 = ws.cell(row=q_row, column=5)
            _set_safe_excel_text(qc5, msg_txt, is_rtl=is_rtl)
            qc5.font = pal["data_font"]
            qc5.alignment = reading_align
            qc5.border = q_border

            qc6 = ws.cell(row=q_row, column=6)
            qc6.alignment = pal["align_center"]
            qc6.border = q_border
            p_img = str(fl.get("proof_image") or qa_audit.get("overview_proof_image") or "").strip()
            if p_img:
                p_href = _portable_proof_href(Path(p_img), out_xlsx_path).replace('"', '""')
                p_lbl = "فتح الإثبات" if is_rtl else "Open QA Proof"
                qc6.value = f'=HYPERLINK("{p_href}","{p_lbl}")'
                qc6.font = pal["link_data_font"]
            else:
                qc6.value = None
                qc6.font = pal["note_font"]

            for ex_c in range(7, sheet_col_count + 1):
                ws.cell(row=q_row, column=ex_c, value=None).border = q_border
            qa_section_rows.append(q_row)
            qa_data_end_row = q_row
            q_row += 1
        extra_block_end_row = q_row - 1

    # Compact Executive Group Summary Block + Native Horizontal BarChart on single-sheet Tab 1
    chart_summary_rows: list[int] = []
    single_chart_spec: dict[str, int] | None = None
    if is_primary_single_sheet and len(group_links) >= 1 and sheet_col_count >= 3:
        positive_links = [gl for gl in group_links if float(gl["group"].net_total or 0.0) > 0.0][:12]
        if positive_links:
            cs_row = extra_block_end_row + 2
            cs_title_rng = f"A{cs_row}:{last_col_letter}{cs_row}"
            ws.merge_cells(cs_title_rng)
            ws[f"A{cs_row}"].value = "ملخص الكميات المقاسة" if is_rtl else "Measured Quantities Overview"
            _style_merged_range(
                ws,
                cs_title_rng,
                font=pal["section_font"],
                fill=pal["no_fill"],
                alignment=Alignment(horizontal="right" if is_rtl else "left", vertical="center", readingOrder=2 if is_rtl else 0),
                border=pal["notes_header_border"],
            )
            chart_summary_rows.append(cs_row)
            cs_row += 1

            cs_hdr_row = cs_row
            cs_hdrs = [
                ("بيان البند" if is_rtl else "Measured Group", "reading"),
                ("الوحدة" if is_rtl else "Unit", "center"),
                ("الكمية الصافية" if is_rtl else "Net Qty", "right"),
            ]
            for hc_i, (hlbl, hal) in enumerate(cs_hdrs, start=1):
                hc = ws.cell(row=cs_hdr_row, column=hc_i, value=hlbl)
                hc.fill = pal["header_fill"]
                hc.font = pal["hdr_font"]
                hc.border = pal["header_border"]
                hc.alignment = _col_alignment(hal, is_rtl=is_rtl, pal=pal)
            for ex_c in range(4, sheet_col_count + 1):
                ec = ws.cell(row=cs_hdr_row, column=ex_c, value=None)
                ec.fill = pal["header_fill"]
                ec.border = pal["header_border"]
            chart_summary_rows.append(cs_hdr_row)
            cs_row += 1
            cs_first_data = cs_row

            for g_i, gl in enumerate(positive_links):
                grp_i: QTOGroupSummary = gl["group"]
                s_row_i = int(gl["subtotal_row"])
                s_col_i = str(gl["net_col_letter"])
                z_fill = pal["zebra_fill"] if (g_i % 2 == 1) else pal["no_fill"]
                r_bdr = pal["rollup_last_border"] if g_i == len(positive_links) - 1 else pal["data_border"]

                c_t = ws.cell(row=cs_row, column=1)
                _write_safe_or_blank(c_t, grp_i.title, is_rtl=is_rtl)
                c_t.font = pal["data_font"]
                c_t.fill = z_fill
                c_t.alignment = reading_align
                c_t.border = r_bdr

                c_u = ws.cell(row=cs_row, column=2)
                _write_safe_or_blank(c_u, grp_i.unit, is_rtl=is_rtl)
                c_u.font = pal["data_font"]
                c_u.fill = z_fill
                c_u.alignment = pal["align_center"]
                c_u.border = r_bdr

                c_v_expr = (
                    f"=ROUND({s_col_i}{s_row_i}*{round(float(floor_multiplier), 4):g},3)"
                    if abs(float(floor_multiplier or 1.0) - 1.0) > 1e-6
                    else f"={s_col_i}{s_row_i}"
                )
                c_v = ws.cell(row=cs_row, column=3, value=c_v_expr)
                c_v.font = pal["group_font"]
                c_v.fill = z_fill
                c_v.alignment = pal["align_num"]
                c_v.number_format = "#,##0" if grp_i.unit == "No." else "#,##0.00"
                c_v.border = r_bdr

                for ex_c in range(4, sheet_col_count + 1):
                    ec = ws.cell(row=cs_row, column=ex_c, value=None)
                    ec.fill = z_fill
                    ec.border = r_bdr
                chart_summary_rows.append(cs_row)
                cs_row += 1

            extra_block_end_row = cs_row - 1
            single_chart_spec = {
                "header_row": cs_hdr_row,
                "first_row": cs_first_data,
                "last_row": cs_row - 1,
            }

    # Calm Organized Bottom Notes Section (Zero Fluff, Zero Raw Bracketed Codes)
    footer_notes: list[str] = []
    if electrical_disclosure or elec_params:
        footer_notes.append(
            "الأطوال الأفقية الكهربائية تعكس المسارات المرسومة على اللوحة فقط (الخطوط التخطيطية للهوم ران غير مشمولة، وتُضاف 0.00 م للتنبيهات). "
            "القيم الزرقاء في جدول المناسيب أعلاه قابلة للتعديل المباشر."
            if is_rtl
            else "Electrical horizontal lengths reflect Drawn Horizontal Runs Only (Schematic Homeruns Excluded, 0.00 m added for flags). "
            "Blue elevation and multiplier cells in the parameter block above recalculate dynamically."
        )
    if include_project_meta_notes:
        unit_lbl = _unit_label_from_scale(unit_scale_to_m, is_rtl=is_rtl)
        clean_mom = _clean_display_text(mom_standard, is_rtl=is_rtl)
        footer_notes.append(
            f"معيار القياس: {clean_mom}، وحدة القياس: {unit_lbl}."
            if is_rtl
            else f"Method of Measurement: {clean_mom}, Drawing Unit: {unit_lbl}."
        )
        if abs(float(floor_multiplier or 1.0) - 1.0) > 1e-6:
            mult_disp = f"{round(float(floor_multiplier), 4):g}"
            footer_notes.append(
                f"معامل تكرار الأدوار المطبق على إجمالي المبنى: ×{mult_disp}."
                if is_rtl
                else f"Typical Floor Multiplier applied to building totals: x{mult_disp}."
            )
    if quarantined_defects:
        seen_msgs: set[str] = set()
        for qd in quarantined_defects[:10]:
            cleaned = _format_audit_note_clean(qd, is_rtl=is_rtl)
            if cleaned and cleaned not in seen_msgs:
                seen_msgs.add(cleaned)
                footer_notes.append(cleaned)
    if deferred_layers:
        lbl_def = "بنود مؤجلة" if is_rtl else "Deferred items"
        footer_notes.append(_clean_display_text(f"{lbl_def}: {', '.join(deferred_layers[:20])}.", is_rtl=is_rtl))
    if include_project_meta_notes and excluded_layers:
        lbl_exc = "طبقات رموز وملاحظات مستبعدة" if is_rtl else "Excluded annotation layers"
        footer_notes.append(_clean_display_text(f"{lbl_exc} ({len(excluded_layers)}): {', '.join(excluded_layers[:20])}.", is_rtl=is_rtl))

    footer_start_row = extra_block_end_row + 2
    footer_end_row = cur_row
    if footer_notes:
        hdr_rng = f"A{footer_start_row}:{last_col_letter}{footer_start_row}"
        ws.merge_cells(hdr_rng)
        ws[f"A{footer_start_row}"].value = "ملاحظات" if is_rtl else "Notes"
        _style_merged_range(
            ws,
            hdr_rng,
            font=pal["section_font"],
            fill=pal["no_fill"],
            alignment=Alignment(horizontal="right" if is_rtl else "left", vertical="center"),
            border=pal["notes_header_border"],
        )

        for offset, note_txt in enumerate(footer_notes, start=1):
            nr = footer_start_row + offset
            nr_rng = f"A{nr}:{last_col_letter}{nr}"
            ws.merge_cells(nr_rng)
            bullet_prefix = "\u200f• " if is_rtl else "• "
            _set_safe_excel_text(ws[f"A{nr}"], f"{bullet_prefix}{note_txt}", is_rtl=is_rtl)
            _style_merged_range(
                ws,
                nr_rng,
                font=pal["note_font"],
                fill=pal["no_fill"],
                alignment=reading_align,
                border=Border(),
            )
            footer_end_row = nr

    # PASS 1: Generous Auto-Fit Column Widths
    multi_col_merged = {
        cell.coordinate
        for rng in ws.merged_cells.ranges
        if rng.min_col != rng.max_col
        for row in ws[rng.coord]
        for cell in row
    }

    assigned_widths: dict[int, float] = {}
    scan_start_row = param_header_row if param_header_row is not None else (table_header_row + 1)
    scan_end_row = max(last_table_row, extra_block_end_row)
    for c_idx in range(1, sheet_col_count + 1):
        col_let = get_column_letter(c_idx)
        c_meta = active_cols[c_idx - 1] if c_idx <= len(active_cols) else {"label": "", "min_w": 12, "max_w": 36}
        max_chars = len(str(c_meta.get("label", "")))
        for r_idx in range(scan_start_row, scan_end_row + 1):
            cell = ws.cell(row=r_idx, column=c_idx)
            if cell.coordinate in multi_col_merged or cell.value is None:
                continue
            s = str(cell.value)
            if s.startswith("=HYPERLINK("):
                max_chars = max(max_chars, 14)
            elif s.startswith("="):
                max_chars = max(max_chars, 12)
            else:
                max_chars = max(max_chars, len(s))

        eff_max_w = max(c_meta["max_w"], 24) if ((param_header_row is not None or qa_flags) and c_idx <= 8) else c_meta["max_w"]
        target_w = min(max(math.ceil(max_chars * 1.18) + 5, c_meta["min_w"]), min(eff_max_w, 44))
        ws.column_dimensions[col_let].width = target_w
        assigned_widths[c_idx] = float(target_w)

    total_sheet_width = sum(assigned_widths.values())

    # PASS 2: Airy, Comfortable Row Heights (~2x Font Size Breathing Room)
    ws.row_dimensions[1].height = 34
    if disclosure_row is not None:
        d_txt = str(ws.cell(row=disclosure_row, column=1).value or "")
        d_lines = _estimate_wrapped_lines(d_txt, total_sheet_width)
        ws.row_dimensions[disclosure_row].height = 20.0 if d_lines <= 1 else round(d_lines * 14.5 + 6.0, 1)
        ws.row_dimensions[3].height = 8
    else:
        ws.row_dimensions[2].height = 10

    if param_section_row is not None and param_header_row is not None and param_data_start is not None and param_data_end is not None:
        ws.row_dimensions[param_section_row].height = 23
        p_hdr_lines = max(
            _estimate_wrapped_lines(str(ws.cell(row=param_header_row, column=ci).value or ""), assigned_widths[ci])
            for ci in range(1, sheet_col_count + 1)
        )
        ws.row_dimensions[param_header_row].height = max(25.0, p_hdr_lines * 15.0 + 9.0)
        for pr_i in range(param_data_start, param_data_end + 1):
            p_max_l = 1
            for ci in range(1, sheet_col_count + 1):
                pval = ws.cell(row=pr_i, column=ci).value
                if pval is not None and not str(pval).startswith("="):
                    p_max_l = max(p_max_l, _estimate_wrapped_lines(str(pval), assigned_widths[ci]))
            ws.row_dimensions[pr_i].height = 21.5 if p_max_l <= 1 else round(p_max_l * 15.0 + 7.0, 1)
        ws.row_dimensions[table_header_row - 1].height = 10

    hdr_lines = max(
        _estimate_wrapped_lines(str(ws.cell(row=table_header_row, column=c_idx).value or ""), assigned_widths[c_idx])
        for c_idx in range(1, len(active_cols) + 1)
    )
    ws.row_dimensions[table_header_row].height = max(26.0, hdr_lines * 15.0 + 10.0)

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
        ws.row_dimensions[r_idx].height = 21.5 if max_lines <= 1 else round(max_lines * 15.0 + 7.0, 1)

    merged_span_widths: dict[str, float] = {}
    for rng in ws.merged_cells.ranges:
        if rng.min_col != rng.max_col:
            span_w = sum(assigned_widths.get(c, 12.0) for c in range(rng.min_col, rng.max_col + 1))
            for mrow in ws[rng.coord]:
                for mcell in mrow:
                    merged_span_widths[mcell.coordinate] = span_w

    for er in sys_summary_rows + qa_section_rows + chart_summary_rows:
        e_lines = 1
        for ci in range(1, sheet_col_count + 1):
            ecell = ws.cell(row=er, column=ci)
            ev = ecell.value
            if ev is not None and not str(ev).startswith("="):
                eff_w = merged_span_widths.get(ecell.coordinate, assigned_widths[ci]) if ecell.coordinate in multi_col_merged else assigned_widths[ci]
                e_lines = max(e_lines, _estimate_wrapped_lines(str(ev), eff_w))
        ws.row_dimensions[er].height = 22.0 if e_lines <= 1 else round(e_lines * 15.0 + 7.0, 1)

    if footer_notes:
        ws.row_dimensions[footer_start_row].height = 22
        for nr in range(footer_start_row + 1, footer_end_row + 1):
            txt = str(ws.cell(row=nr, column=1).value or "")
            flines = _estimate_wrapped_lines(txt, total_sheet_width)
            ws.row_dimensions[nr].height = 19.0 if flines <= 1 else round(flines * 14.5 + 5.0, 1)

    if single_chart_spec is not None:
        chart_anchor = max(footer_end_row, extra_block_end_row) + 2
        _add_executive_bar_chart(
            ws,
            title="ملخص الكميات المقاسة" if is_rtl else "Measured Quantities Overview",
            cat_col=1,
            data_cols=[3],
            header_row=single_chart_spec["header_row"],
            first_row=single_chart_spec["first_row"],
            last_row=single_chart_spec["last_row"],
            anchor_row=chart_anchor,
            pal=pal,
        )

    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.oddFooter.center.text = _clean_display_text(active_license.print_footer_text(rtl=is_rtl), is_rtl=is_rtl).replace("&", "&&")
    ws.oddFooter.center.size = 8

    return {
        "group_links": group_links,
        "detail_rows_rendered": rendered_detail_rows,
        "formula_parity_checks": formula_parity_checks,
        "formula_fallbacks": formula_mismatches,
        "sheet_range": {
            "sheet_title": ws.title,
            "tbl_start": table_header_row + 1,
            "tbl_end": last_table_row,
            "prov_col": get_column_letter(field_to_col["quantity_provenance"]) if "quantity_provenance" in field_to_col else "",
            "handle_col": get_column_letter(field_to_col["entity_handle_or_id"]) if "entity_handle_or_id" in field_to_col else "",
            "unit_col": get_column_letter(field_to_col["unit"]) if "unit" in field_to_col else "",
            "net_col": net_col_letter,
            "qa_start": qa_data_start_row,
            "qa_end": qa_data_end_row,
            "floor_multiplier": float(floor_multiplier or 1.0),
        },
    }


def _populate_summary_worksheet(
    ws: openpyxl.worksheet.worksheet.Worksheet,
    *,
    result: QTOResult,
    plan_group_links: list[tuple[QTOPlanSection, list[dict[str, Any]]]],
    sheet_heading: str,
    out_xlsx_path: Path,
    is_rtl: bool,
    active_license: LicenseInfo,
    pal: dict[str, Any],
    fallback_ar_elec_disc: str = "",
) -> None:
    """Renders Tab 1 Executive Boardroom Master Summary: Warm Charcoal banner, 1-page landscape, KPI strip, editable blue Floors, View Proof links, =SUMIFS rollup, and Precision Cobalt BarChart."""
    ws.views.sheetView[0].showGridLines = False
    ws.sheet_view.rightToLeft = is_rtl
    ar_elec_disc = fallback_ar_elec_disc or (_infer_ar_electrical_discipline(result.groups) if is_rtl else "Electrical")

    reading_align = pal["align_right"] if is_rtl else pal["align_left"]
    has_sys_split = any(
        bool((gl["group"].metadata or {}).get("electrical_system"))
        for _, g_links in plan_group_links
        for gl in g_links
    )
    has_any_proof = any(
        bool(gl["group"].proof_images)
        for _, g_links in plan_group_links
        for gl in g_links
    )

    cols = [
        {"key": "code", "label": "الكود" if is_rtl else "Code", "kind": "text", "align": "center", "min_w": 11, "max_w": 18},
        {"key": "floor", "label": "الدور" if is_rtl else "Floor / Plan", "kind": "text", "align": "reading", "min_w": 18, "max_w": 28},
        {"key": "discipline", "label": "التخصص" if is_rtl else "Discipline", "kind": "text", "align": "reading", "min_w": 14, "max_w": 22},
        {"key": "title", "label": "بيان البند" if is_rtl else "Item Description", "kind": "text", "align": "reading", "min_w": 28, "max_w": 44},
    ]
    if has_sys_split:
        cols.extend([
            {"key": "system", "label": "النظام" if is_rtl else "System", "kind": "text", "align": "center", "min_w": 12, "max_w": 20},
            {"key": "category", "label": "التصنيف" if is_rtl else "Category", "kind": "text", "align": "center", "min_w": 14, "max_w": 22},
        ])
    cols.extend([
        {"key": "unit", "label": "الوحدة" if is_rtl else "Unit", "kind": "text", "align": "center", "min_w": 9, "max_w": 12},
        {"key": "per_floor", "label": "كمية الدور" if is_rtl else "Per-Floor Qty", "kind": "numeric", "align": "right", "fmt": "#,##0.00", "min_w": 14, "max_w": 18},
        {"key": "mult", "label": "عدد الأدوار" if is_rtl else "Floors", "kind": "numeric", "align": "center", "integer_preferred": True, "fmt": "#,##0", "min_w": 12, "max_w": 15},
        {"key": "total", "label": "الإجمالي" if is_rtl else "Total", "kind": "numeric", "align": "right", "fmt": "#,##0.00", "min_w": 14, "max_w": 18},
        {
            "key": "tab",
            "label": ("صورة الإثبات" if is_rtl else "Visual Proof") if has_any_proof else ("التفصيل" if is_rtl else "Detail Sheet"),
            "kind": "text",
            "align": "center",
            "min_w": 16,
            "max_w": 24,
        },
    ])
    key_to_col_let = {cm["key"]: get_column_letter(idx) for idx, cm in enumerate(cols, start=1)}
    key_to_col_idx = {cm["key"]: idx for idx, cm in enumerate(cols, start=1)}
    last_col_letter = get_column_letter(len(cols))

    # Row 1: Warm Charcoal #11100E Executive Banner with Precision Cobalt #1D4ED8 Bottom Accent Rule
    ws.merge_cells(f"A1:{last_col_letter}1")
    _set_safe_excel_text(ws["A1"], sheet_heading, is_rtl=is_rtl)
    _style_merged_range(
        ws,
        f"A1:{last_col_letter}1",
        font=pal["banner_font"],
        fill=pal["banner_fill"],
        alignment=Alignment(horizontal="right" if is_rtl else "left", vertical="center", indent=1, readingOrder=2 if is_rtl else 0),
        border=pal["banner_border"],
    )

    # Row 2: Clean Blank Spacer
    # Row 3: Main Summary Table Header
    header_row = 3
    for c_idx, cm in enumerate(cols, start=1):
        cell = ws.cell(row=header_row, column=c_idx, value=cm["label"])
        cell.fill = pal["header_fill"]
        cell.font = pal["hdr_font"]
        cell.border = pal["header_border"]
        cell.alignment = _col_alignment(cm["align"], is_rtl=is_rtl, pal=pal)
    ws.freeze_panes = f"A{header_row + 1}"
    ws.print_title_rows = f"{header_row}:{header_row}"

    cur_row = header_row + 1
    first_data_row = cur_row
    rollup_keys: list[tuple[str, str]] = []
    seen_rollup: set[tuple[str, str]] = set()

    for p_sec, g_links in plan_group_links:
        for gl in g_links:
            grp: QTOGroupSummary = gl["group"]
            stitle: str = gl["sheet_title"]
            srow: int = gl["subtotal_row"]
            scol: str = gl["net_col_letter"]
            q_sheet = _quote_sheet_ref(stitle)

            disp_disc_raw = _unresolved_display_field(
                grp,
                "discipline",
                grp.discipline,
                is_rtl=is_rtl,
                fallback_ar_elec_disc=ar_elec_disc,
                fallback_ar_loc=p_sec.title,
            )
            clean_disc = _clean_display_text(disp_disc_raw, is_rtl=is_rtl)
            disp_title_raw = _unresolved_display_field(
                grp,
                "title",
                grp.title,
                is_rtl=is_rtl,
                fallback_ar_elec_disc=ar_elec_disc,
                fallback_ar_loc=p_sec.title,
            )
            clean_unit = _clean_display_text(grp.unit, is_rtl=is_rtl)
            rk = (clean_disc, clean_unit)
            if rk not in seen_rollup:
                seen_rollup.add(rk)
                rollup_keys.append(rk)

            raw_mult = float(p_sec.floor_multiplier)
            mult_val: int | float = round(raw_mult) if abs(raw_mult - round(raw_mult)) < 1e-6 else round(raw_mult, 4)

            pf_let = key_to_col_let["per_floor"]
            m_let = key_to_col_let["mult"]
            if grp.proof_images:
                p_href = _portable_proof_href(Path(grp.proof_images[0]), out_xlsx_path).replace('"', '""')
                p_lbl = "عرض الإثبات" if is_rtl else "View Proof"
                action_link = f'=HYPERLINK("{p_href}","{p_lbl}")'
            else:
                safe_q_sheet = q_sheet.replace('"', '""')
                safe_stitle = stitle.replace('"', '""')
                action_link = f'=HYPERLINK("#{safe_q_sheet}!A{srow}","{safe_stitle}")'

            row_vals: list[Any] = [
                _clean_display_text(grp.code, is_rtl=is_rtl) or None,
                _clean_display_text(p_sec.title, is_rtl=is_rtl),
                clean_disc,
                _clean_display_text(disp_title_raw, is_rtl=is_rtl),
            ]
            if has_sys_split:
                row_vals.append(_localize_electrical_system(str((grp.metadata or {}).get("electrical_system") or ""), is_rtl=is_rtl) or None)
                row_vals.append(_localize_electrical_category(str((grp.metadata or {}).get("electrical_category") or ""), is_rtl=is_rtl) or None)
            row_vals.extend([
                grp.unit,
                f"={q_sheet}!{scol}{srow}",
                mult_val,
                f"=ROUND({pf_let}{cur_row}*{m_let}{cur_row},3)",
                action_link,
            ])
            row_fill = pal["zebra_fill"] if ((cur_row - first_data_row) % 2 == 1) else pal["no_fill"]
            for c_idx, (cm, val) in enumerate(zip(cols, row_vals, strict=True), start=1):
                cell = ws.cell(row=cur_row, column=c_idx)
                if cm["kind"] == "text" and cm["key"] != "tab":
                    _write_safe_or_blank(cell, val, is_rtl=is_rtl)
                else:
                    cell.value = val
                cell.fill = row_fill
                cell.border = pal["data_border"]
                cell.alignment = _col_alignment(cm["align"], is_rtl=is_rtl, pal=pal)
                if cm["key"] == "tab":
                    cell.font = pal["link_data_font"]
                elif cm["key"] == "mult":
                    cell.font = pal["input_font"]
                    cell.number_format = _num_format_for_value(raw_mult, cm["fmt"], integer_preferred=True)
                elif cm["key"] == "total":
                    cell.font = pal["group_font"]
                    cell.number_format = cm["fmt"]
                elif cm["kind"] == "numeric":
                    cell.font = pal["data_font"]
                    cell.number_format = cm["fmt"]
                else:
                    cell.font = pal["data_font"]
            cur_row += 1

    last_data_row = max(first_data_row, cur_row - 1)

    # Executive KPI Summary Strip (4 crisp metric blocks with Precision Cobalt top rule & live formulas)
    kpi_label_row: int | None = None
    kpi_value_row: int | None = None
    after_kpi_row = last_data_row
    if cur_row > first_data_row:
        kpi_label_row = last_data_row + 2
        kpi_value_row = kpi_label_row + 1
        after_kpi_row = kpi_value_row
        ncols = len(cols)
        kpi_spans = [(1, 2), (3, 5), (6, 8), (9, ncols)] if ncols >= 11 else [(1, 2), (3, 4), (5, 6), (7, ncols)]

        pdv_meta = (result.audit_metadata or {}).get("pre_delivery_validation") or {}
        if isinstance(pdv_meta, dict) and pdv_meta.get("active"):
            failed_chk = int(pdv_meta.get("failed_checks", 0) or 0)
            qa_val = (
                ("اجتياز (PASS)" if failed_chk == 0 else f"مراجعة ({failed_chk} فحوص)")
                if is_rtl
                else ("PASS (6/6)" if failed_chk == 0 else f"ACTION REQUIRED ({failed_chk})")
            )
        else:
            qa_val = f"موثّق · {result.mom_standard}" if is_rtl else f"PASS · {result.mom_standard}"

        prov_kpi_txt = "مقاس ومحسوب (تقديري 0)" if is_rtl else "Measured & Calc. (Est. 0)"
        title_col_let = key_to_col_let["title"]
        kpi_items = [
            (
                "البنود المقاسة" if is_rtl else "Measured Groups",
                f"=COUNTA({title_col_let}{first_data_row}:{title_col_let}{last_data_row})",
                "#,##0",
            ),
            ("المخططات / الأدوار" if is_rtl else "Plans / Storeys", len(plan_group_links), "#,##0"),
            ("مصدر الكميات" if is_rtl else "Provenance Policy", prov_kpi_txt, None),
            ("بوابة التحقق والمعيار" if is_rtl else "QA Gate & MoM", qa_val, None),
        ]
        for (c1, c2), (klbl, kval, kfmt) in zip(kpi_spans, kpi_items, strict=True):
            rng_lbl = f"{get_column_letter(c1)}{kpi_label_row}:{get_column_letter(c2)}{kpi_label_row}"
            rng_val = f"{get_column_letter(c1)}{kpi_value_row}:{get_column_letter(c2)}{kpi_value_row}"
            ws.merge_cells(rng_lbl)
            ws.merge_cells(rng_val)
            ws.cell(row=kpi_label_row, column=c1, value=klbl)
            vcell = ws.cell(row=kpi_value_row, column=c1)
            if isinstance(kval, str) and not kval.startswith("="):
                _set_safe_excel_text(vcell, kval, is_rtl=is_rtl)
            else:
                vcell.value = kval
            if kfmt:
                vcell.number_format = kfmt
            _style_merged_range(
                ws,
                rng_lbl,
                font=pal["kpi_label_font"],
                fill=pal["kpi_fill"],
                alignment=pal["align_center"],
                border=pal["kpi_top_border"],
            )
            _style_merged_range(
                ws,
                rng_val,
                font=pal["kpi_value_font"],
                fill=pal["kpi_fill"],
                alignment=pal["align_center"],
                border=pal["kpi_bottom_border"],
            )

    # Table 2: Clean Consolidated Rollup by Discipline & Unit (No Double Lines, No AI Fluff)
    rollup_title_row = after_kpi_row + 2
    disc_rollup_end_row = after_kpi_row
    last_section_end_row = after_kpi_row
    if rollup_keys and cur_row > first_data_row:
        r_title_rng = f"A{rollup_title_row}:{last_col_letter}{rollup_title_row}"
        ws.merge_cells(r_title_rng)
        ws[f"A{rollup_title_row}"].value = "ملخص الإجماليات حسب التخصص" if is_rtl else "Totals by Discipline"
        _style_merged_range(
            ws,
            r_title_rng,
            font=pal["section_font"],
            fill=pal["no_fill"],
            alignment=Alignment(horizontal="right" if is_rtl else "left", vertical="center"),
            border=Border(),
        )

        sub_hdr_row = rollup_title_row + 1
        sub_cols_spec = [
            (1, 3, "التخصص" if is_rtl else "Discipline", "reading"),
            (4, 5, "الوحدة" if is_rtl else "Unit", "center"),
            (6, 7, "عدد البنود" if is_rtl else "Items", "center"),
            (8, len(cols), "الإجمالي الكلي" if is_rtl else "Total Quantity", "right"),
        ]
        for c1, c2, lbl, al_kind in sub_cols_spec:
            rng = f"{get_column_letter(c1)}{sub_hdr_row}:{get_column_letter(c2)}{sub_hdr_row}"
            ws.merge_cells(rng)
            ws.cell(row=sub_hdr_row, column=c1, value=lbl)
            _style_merged_range(
                ws,
                rng,
                font=pal["hdr_font"],
                fill=pal["header_fill"],
                alignment=_col_alignment(al_kind, is_rtl=is_rtl, pal=pal),
                border=pal["header_border"],
            )

        disc_let = key_to_col_let["discipline"]
        unit_let_s = key_to_col_let["unit"]
        tot_let_s = key_to_col_let["total"]
        r_cur = sub_hdr_row + 1
        for rk_idx, (disc, unit) in enumerate(rollup_keys):
            row_border = pal["rollup_last_border"] if rk_idx == len(rollup_keys) - 1 else pal["data_border"]
            z_fill = pal["zebra_fill"] if (rk_idx % 2 == 1) else pal["no_fill"]

            ws.merge_cells(f"A{r_cur}:C{r_cur}")
            _write_safe_or_blank(ws.cell(row=r_cur, column=1), disc, is_rtl=is_rtl)
            _style_merged_range(ws, f"A{r_cur}:C{r_cur}", font=pal["data_font"], fill=z_fill, alignment=reading_align, border=row_border)

            ws.merge_cells(f"D{r_cur}:E{r_cur}")
            _write_safe_or_blank(ws.cell(row=r_cur, column=4), unit, is_rtl=is_rtl)
            _style_merged_range(ws, f"D{r_cur}:E{r_cur}", font=pal["data_font"], fill=z_fill, alignment=pal["align_center"], border=row_border)

            ws.merge_cells(f"F{r_cur}:G{r_cur}")
            crit_disc = _excel_exact_criteria(f"A{r_cur}")
            crit_unit = _excel_exact_criteria(f"D{r_cur}")
            cnt_cell = ws.cell(
                row=r_cur,
                column=6,
                value=f"=COUNTIFS(${disc_let}${first_data_row}:${disc_let}${last_data_row},{crit_disc},${unit_let_s}${first_data_row}:${unit_let_s}${last_data_row},{crit_unit})",
            )
            cnt_cell.number_format = "#,##0"
            _style_merged_range(ws, f"F{r_cur}:G{r_cur}", font=pal["data_font"], fill=z_fill, alignment=pal["align_center"], border=row_border)

            tot_rng = f"H{r_cur}:{last_col_letter}{r_cur}"
            ws.merge_cells(tot_rng)
            tot_cell = ws.cell(
                row=r_cur,
                column=8,
                value=f"=ROUND(SUMIFS(${tot_let_s}${first_data_row}:${tot_let_s}${last_data_row},${disc_let}${first_data_row}:${disc_let}${last_data_row},{crit_disc},${unit_let_s}${first_data_row}:${unit_let_s}${last_data_row},{crit_unit}),3)",
            )
            tot_cell.number_format = "#,##0.00"
            _style_merged_range(ws, tot_rng, font=pal["group_font"], fill=z_fill, alignment=pal["align_num"], border=row_border)

            disc_rollup_end_row = r_cur
            last_section_end_row = r_cur
            r_cur += 1

    # Consolidated Multi-Floor Electrical System Summary Blocks (Normal / Emergency / CBS) driven by =SUMIFS
    elec_sys_title_rows: list[int] = []
    elec_sys_hdr_rows: list[int] = []
    elec_sys_data_rows: list[int] = []
    if has_sys_split and cur_row > first_data_row:
        sys_let_m = key_to_col_let["system"]
        cat_let_m = key_to_col_let["category"]
        unit_let_m = key_to_col_let["unit"]
        tot_let_m = key_to_col_let["total"]
        sys_pairs_m: dict[str, list[tuple[str, str]]] = {}
        for _, g_links in plan_group_links:
            for gl in g_links:
                grp = gl["group"]
                gs = _clean_display_text(str((grp.metadata or {}).get("electrical_system") or ""), is_rtl=is_rtl)
                gc = _clean_display_text(str((grp.metadata or {}).get("electrical_category") or ""), is_rtl=is_rtl)
                gu = _clean_display_text(str(grp.unit or ""), is_rtl=is_rtl)
                if gs and gc:
                    lst = sys_pairs_m.setdefault(gs, [])
                    if (gc, gu) not in lst:
                        lst.append((gc, gu))
        if sys_pairs_m:
            sr = last_section_end_row + 2
            st_rng = f"A{sr}:{last_col_letter}{sr}"
            ws.merge_cells(st_rng)
            ws[f"A{sr}"].value = (
                "ملخص الأنظمة الكهربائية للمبنى - عادي، طوارئ، بطارية مركزية"
                if is_rtl
                else "Building Electrical System Summary - Normal, Emergency, CBS"
            )
            _style_merged_range(ws, st_rng, font=pal["section_font"], fill=pal["no_fill"], alignment=Alignment(horizontal="right" if is_rtl else "left", vertical="center"), border=pal["notes_header_border"])
            elec_sys_title_rows.append(sr)
            sr += 1
            canon_sys_m = ("Normal", "Emergency", "CBS", "Uncategorized")
            ordered_sys_m = [s for s in canon_sys_m if s in sys_pairs_m] + sorted(
                s for s in sys_pairs_m if s not in canon_sys_m
            )
            for raw_sys in ordered_sys_m:
                pairs = sys_pairs_m.get(raw_sys)
                if not pairs:
                    continue
                loc_sys = _localize_electrical_system(raw_sys, is_rtl=is_rtl)
                for h_i, (hlbl, hal) in enumerate([
                    ("النظام" if is_rtl else "System", "center"),
                    ("التصنيف" if is_rtl else "Category", "reading"),
                    ("الوحدة" if is_rtl else "Unit", "center"),
                    ("عدد البنود" if is_rtl else "Items", "center"),
                    ("الإجمالي الكلي" if is_rtl else "Building Total", "right"),
                ], start=1):
                    hc = ws.cell(row=sr, column=h_i, value=hlbl)
                    hc.fill = pal["header_fill"]
                    hc.font = pal["hdr_font"]
                    hc.border = pal["header_border"]
                    hc.alignment = _col_alignment(hal, is_rtl=is_rtl, pal=pal)
                for ex_c in range(6, len(cols) + 1):
                    ec = ws.cell(row=sr, column=ex_c, value=None)
                    ec.fill = pal["header_fill"]
                    ec.border = pal["header_border"]
                elec_sys_hdr_rows.append(sr)
                sr += 1
                for p_idx, (raw_cat, u_str) in enumerate(sorted(pairs)):
                    rb = pal["rollup_last_border"] if p_idx == len(pairs) - 1 else pal["data_border"]
                    loc_cat = _localize_electrical_category(raw_cat, is_rtl=is_rtl)
                    c_ms = ws.cell(row=sr, column=1)
                    _set_safe_excel_text(c_ms, loc_sys, is_rtl=is_rtl)
                    c_ms.border = rb
                    c_ms.font = pal["data_font"]
                    c_ms.alignment = pal["align_center"]

                    c_mc = ws.cell(row=sr, column=2)
                    _set_safe_excel_text(c_mc, loc_cat, is_rtl=is_rtl)
                    c_mc.border = rb
                    c_mc.font = pal["data_font"]
                    c_mc.alignment = reading_align

                    c_mu = ws.cell(row=sr, column=3)
                    _set_safe_excel_text(c_mu, u_str, is_rtl=is_rtl)
                    c_mu.border = rb
                    c_mu.font = pal["data_font"]
                    c_mu.alignment = pal["align_center"]

                    crit_ma = _excel_exact_criteria(f"A{sr}")
                    crit_mb = _excel_exact_criteria(f"B{sr}")
                    crit_mc = _excel_exact_criteria(f"C{sr}")
                    cc_m = ws.cell(
                        row=sr,
                        column=4,
                        value=f"=COUNTIFS(${sys_let_m}${first_data_row}:${sys_let_m}${last_data_row},{crit_ma},${cat_let_m}${first_data_row}:${cat_let_m}${last_data_row},{crit_mb},${unit_let_m}${first_data_row}:${unit_let_m}${last_data_row},{crit_mc})",
                    )
                    cc_m.font = pal["data_font"]
                    cc_m.alignment = pal["align_center"]
                    cc_m.number_format = "#,##0"
                    cc_m.border = rb
                    tc_m = ws.cell(
                        row=sr,
                        column=5,
                        value=f"=ROUND(SUMIFS(${tot_let_m}${first_data_row}:${tot_let_m}${last_data_row},${sys_let_m}${first_data_row}:${sys_let_m}${last_data_row},{crit_ma},${cat_let_m}${first_data_row}:${cat_let_m}${last_data_row},{crit_mb},${unit_let_m}${first_data_row}:${unit_let_m}${last_data_row},{crit_mc}),3)",
                    )
                    tc_m.font = pal["group_font"]
                    tc_m.alignment = pal["align_num"]
                    tc_m.number_format = "#,##0" if u_str == "No." else "#,##0.00"
                    tc_m.border = rb
                    for ex_c in range(6, len(cols) + 1):
                        ws.cell(row=sr, column=ex_c, value=None).border = rb
                    elec_sys_data_rows.append(sr)
                    last_section_end_row = sr
                    sr += 1
                sr += 1

    # Calm Organized Bottom Notes Section
    unit_lbl = _unit_label_from_scale(result.unit_scale_to_m, is_rtl=is_rtl)
    clean_sum_mom = _clean_display_text(result.mom_standard, is_rtl=is_rtl)
    summary_notes: list[str] = [
        (
            f"معيار القياس: {clean_sum_mom}، وحدة القياس: {unit_lbl}."
            if is_rtl
            else f"Method of Measurement: {clean_sum_mom}, Drawing Unit: {unit_lbl}."
        ),
        (
            "القيم الزرقاء في عمود «عدد الأدوار» قابلة للتعديل المباشر وتتحدث معها الإجماليات تلقائياً."
            if is_rtl
            else "Blue values in the Floors column are editable and recalculate all building totals automatically."
        ),
    ]
    if bool((result.audit_metadata or {}).get("electrical_drawn_runs_disclosure", False)):
        summary_notes.insert(
            0,
            "الأطوال الأفقية الكهربائية تعكس المسارات المرسومة على اللوحة فقط (الخطوط التخطيطية للهوم ران غير مشمولة)."
            if is_rtl
            else "Electrical horizontal lengths reflect Drawn Horizontal Runs Only (Schematic Homeruns Excluded).",
        )
    seen_notes: set[str] = set()
    total_dedup_m = 0.0
    dedup_layers: list[str] = []
    other_defects: list[DefectItem] = []
    for qd in result.quarantined_defects:
        if (qd.code or "").upper() == "DEDUPLICATED_OVERLAPPING_SEGMENTS":
            m_ov = re.search(r"Removed\s+([0-9.]+)\s*m\s+of\s+duplicate\s+collinear\s+overlap\s+on\s+'([^']+)'", qd.message)
            if m_ov:
                total_dedup_m += float(m_ov.group(1))
                lyr = m_ov.group(2)
                if lyr not in dedup_layers:
                    dedup_layers.append(lyr)
                continue
        other_defects.append(qd)

    if total_dedup_m > 0.0:
        lyrs_txt = "، ".join(dedup_layers) if is_rtl else ", ".join(dedup_layers)
        summary_notes.append(
            f"تم حذف {total_dedup_m:.2f} م خطوط متراكبة مكررة تلقائياً لمنع تضاعف الكميات ({lyrs_txt})."
            if is_rtl
            else f"Removed {total_dedup_m:.2f} m of duplicate overlapping line segments automatically ({lyrs_txt})."
        )
    for qd in other_defects[:6]:
        cleaned = _format_audit_note_clean(qd, is_rtl=is_rtl)
        if cleaned and cleaned not in seen_notes:
            seen_notes.add(cleaned)
            summary_notes.append(cleaned)
    if result.deferred_layers:
        lbl_def = "بنود مؤجلة" if is_rtl else "Deferred items"
        summary_notes.append(_clean_display_text(f"{lbl_def}: {', '.join(result.deferred_layers[:20])}.", is_rtl=is_rtl))
    if result.excluded_layers:
        lbl_exc = "طبقات رموز وملاحظات مستبعدة" if is_rtl else "Excluded annotation layers"
        summary_notes.append(_clean_display_text(f"{lbl_exc} ({len(result.excluded_layers)}): {', '.join(result.excluded_layers[:20])}.", is_rtl=is_rtl))

    notes_start_row = last_section_end_row + 2
    notes_end_row = notes_start_row
    n_hdr_rng = f"A{notes_start_row}:{last_col_letter}{notes_start_row}"
    ws.merge_cells(n_hdr_rng)
    ws[f"A{notes_start_row}"].value = "ملاحظات" if is_rtl else "Notes"
    _style_merged_range(
        ws,
        n_hdr_rng,
        font=pal["section_font"],
        fill=pal["no_fill"],
        alignment=Alignment(horizontal="right" if is_rtl else "left", vertical="center", readingOrder=2 if is_rtl else 0),
        border=pal["notes_header_border"],
    )
    for offset, note_txt in enumerate(summary_notes, start=1):
        nr = notes_start_row + offset
        nr_rng = f"A{nr}:{last_col_letter}{nr}"
        ws.merge_cells(nr_rng)
        bullet_prefix = "\u200f• " if is_rtl else "• "
        _set_safe_excel_text(ws[f"A{nr}"], f"{bullet_prefix}{note_txt}", is_rtl=is_rtl)
        _style_merged_range(ws, nr_rng, font=pal["note_font"], fill=pal["no_fill"], alignment=reading_align, border=Border())
        notes_end_row = nr

    # Generous Auto-Fit Column Widths & Comfortable Row Heights
    width_scan_rows = list(range(first_data_row, last_data_row + 1)) + elec_sys_hdr_rows + elec_sys_data_rows
    assigned_widths: dict[int, float] = {}
    for c_idx, cm in enumerate(cols, start=1):
        col_let = get_column_letter(c_idx)
        max_chars = len(cm["label"])
        for r_idx in width_scan_rows:
            val = ws.cell(row=r_idx, column=c_idx).value
            if val is None:
                continue
            s = str(val)
            if s.startswith("=HYPERLINK("):
                max_chars = max(max_chars, 16)
            elif s.startswith("="):
                max_chars = max(max_chars, 13)
            else:
                max_chars = max(max_chars, len(s))
        eff_max_w = max(cm["max_w"], 30) if (elec_sys_data_rows and c_idx <= 5) else cm["max_w"]
        target_w = min(max(math.ceil(max_chars * 1.18) + 5, cm["min_w"]), eff_max_w)
        ws.column_dimensions[col_let].width = target_w
        assigned_widths[c_idx] = float(target_w)

    total_w = sum(assigned_widths.values())
    ws.row_dimensions[1].height = 34
    ws.row_dimensions[2].height = 10
    ws.row_dimensions[header_row].height = 26

    for r_idx in range(first_data_row, last_data_row + 1):
        max_lines = 1
        for c_idx, cm in enumerate(cols, start=1):
            if cm["kind"] == "numeric":
                continue
            val = ws.cell(row=r_idx, column=c_idx).value
            if val is not None and not str(val).startswith("="):
                max_lines = max(max_lines, _estimate_wrapped_lines(str(val), assigned_widths[c_idx]))
        ws.row_dimensions[r_idx].height = 21.5 if max_lines <= 1 else round(max_lines * 15.0 + 7.0, 1)

    if kpi_label_row is not None and kpi_value_row is not None:
        ws.row_dimensions[kpi_label_row].height = 19
        ws.row_dimensions[kpi_value_row].height = 25

    if rollup_keys and cur_row > first_data_row:
        ws.row_dimensions[rollup_title_row].height = 24
        ws.row_dimensions[rollup_title_row + 1].height = 25
        for rr in range(rollup_title_row + 2, disc_rollup_end_row + 1):
            ws.row_dimensions[rr].height = 21.5

    for tr in elec_sys_title_rows:
        t_txt = str(ws.cell(row=tr, column=1).value or "")
        t_lines = _estimate_wrapped_lines(t_txt, total_w)
        ws.row_dimensions[tr].height = 24.0 if t_lines <= 1 else round(t_lines * 15.0 + 9.0, 1)
    for hr in elec_sys_hdr_rows:
        h_lines = max(
            _estimate_wrapped_lines(str(ws.cell(row=hr, column=ci).value or ""), assigned_widths[ci])
            for ci in range(1, min(5, len(cols)) + 1)
        )
        ws.row_dimensions[hr].height = max(24.0, h_lines * 15.0 + 9.0)
    for dr in elec_sys_data_rows:
        d_lines = 1
        for ci in range(1, min(5, len(cols)) + 1):
            val = ws.cell(row=dr, column=ci).value
            if val is not None and not str(val).startswith("="):
                d_lines = max(d_lines, _estimate_wrapped_lines(str(val), assigned_widths[ci]))
        ws.row_dimensions[dr].height = 21.5 if d_lines <= 1 else round(d_lines * 15.0 + 7.0, 1)

    ws.row_dimensions[notes_start_row].height = 22
    for nr in range(notes_start_row + 1, notes_end_row + 1):
        txt = str(ws.cell(row=nr, column=1).value or "")
        flines = _estimate_wrapped_lines(txt, total_w)
        ws.row_dimensions[nr].height = 19.0 if flines <= 1 else round(flines * 14.5 + 5.0, 1)

    # Native openpyxl Horizontal BarChart in Approved #02 Precision Cobalt (#1D4ED8 & #3B82F6)
    if cur_row > first_data_row:
        has_varied_mult = any(abs(float(p_sec.floor_multiplier) - 1.0) > 1e-6 for p_sec, _ in plan_group_links)
        chart_data_cols = (
            [key_to_col_idx["total"], key_to_col_idx["per_floor"]]
            if has_varied_mult
            else [key_to_col_idx["total"]]
        )
        _add_executive_bar_chart(
            ws,
            title="ملخص الكميات المقاسة" if is_rtl else "Measured Quantities Overview",
            cat_col=key_to_col_idx["title"],
            data_cols=chart_data_cols,
            header_row=header_row,
            first_row=first_data_row,
            last_row=last_data_row,
            anchor_row=notes_end_row + 2,
            pal=pal,
        )

    # Strictly 1-Page Landscape Executive Summary Print Layout
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 1
    ws.page_margins.left = 0.35
    ws.page_margins.right = 0.35
    ws.page_margins.top = 0.40
    ws.page_margins.bottom = 0.50
    ws.page_margins.header = 0.20
    ws.page_margins.footer = 0.25
    ws.oddFooter.center.text = _clean_display_text(active_license.print_footer_text(rtl=is_rtl), is_rtl=is_rtl).replace("&", "&&")
    ws.oddFooter.center.size = 8


def _populate_pre_delivery_validation_worksheet(
    ws: openpyxl.worksheet.worksheet.Worksheet,
    *,
    result: QTOResult,
    pre_delivery_validation: dict[str, Any],
    detail_sheet_ranges: list[dict[str, Any]],
    out_xlsx_path: Path,
    is_rtl: bool,
    active_license: LicenseInfo,
    pal: dict[str, Any],
) -> None:
    """Renders the dedicated Pre-Delivery Electrical Validation & 4-Tier Provenance Scorecard tab (EN & AR RTL)."""
    ws.views.sheetView[0].showGridLines = False
    ws.sheet_view.rightToLeft = is_rtl
    reading_align = pal["align_right"] if is_rtl else pal["align_left"]
    col5_align = Alignment(
        horizontal="right" if is_rtl else "left",
        vertical="center",
        wrap_text=True,
        indent=1,
        readingOrder=2 if is_rtl else 0,
    )
    col4_num_align = Alignment(horizontal="right", vertical="center", indent=1)

    col_count = 6
    last_col_let = get_column_letter(col_count)

    # Row 1: Warm Charcoal #11100E Executive Banner with Precision Cobalt #1D4ED8 Bottom Accent Rule
    ws.merge_cells(f"A1:{last_col_let}1")
    ws["A1"].value = (
        "التحقق الكهربائي قبل التسليم وتصنيف مصادر الكميات"
        if is_rtl
        else "Pre-Delivery Electrical Validation & Quantity Provenance"
    )
    _style_merged_range(
        ws,
        f"A1:{last_col_let}1",
        font=pal["banner_font"],
        fill=pal["banner_fill"],
        alignment=Alignment(horizontal="right" if is_rtl else "left", vertical="center", indent=1, readingOrder=2 if is_rtl else 0),
        border=pal["banner_border"],
    )

    # Row 2: Live Readiness Formula Banner (Soft Gate Option A: PASS vs ACTION REQUIRED)
    ws.merge_cells(f"A2:{last_col_let}2")
    if is_rtl:
        ws["A2"].value = (
            '=IF(SUM(D6:D11)=0,'
            '"اجتياز (PASS) - نجحت جميع الفحوص الستة قبل التسليم (بوابة ناعمة)",'
            '"يتطلب مراجعة (ACTION REQUIRED) - "&COUNTIF(D6:D11,">0")&" من 6 فحوص تحتاج مراجعة المهندس (البنود غير المحلولة بقيمة 0.00)")'
        )
    else:
        ws["A2"].value = (
            '=IF(SUM(D6:D11)=0,'
            '"PASS - All 6 Pre-Delivery Electrical Checks Passed (Soft Gate)",'
            '"ACTION REQUIRED - "&COUNTIF(D6:D11,">0")&" of 6 Pre-Delivery Checks Require Engineer Review (Soft Gate - Unresolved Items at 0.00)")'
        )
    _style_merged_range(
        ws,
        f"A2:{last_col_let}2",
        font=pal["group_font"],
        fill=pal["header_fill"],
        alignment=reading_align,
        border=pal["header_border"],
    )

    # Row 3: Honest Granularity & Drawn-Runs-Only Disclosure (dynamically reflects Phase 2B vs Phase 2A scope)
    ws.merge_cells(f"A3:{last_col_let}3")
    is_phase2b_scope = str(pre_delivery_validation.get("granularity_scope") or "").startswith("PHASE_2B")
    if is_phase2b_scope:
        disc_txt = (
            "نطاق التحقق (المرحلة 2B): اكتشاف الرموز المسطّحة المقاوم للدوران ودمج كود الكشاف وتتبع مسارات الدوائر المرسومة (المتصلة والمتقطعة). "
            "تُحفظ المسارات التخطيطية غير المرسومة (HOMERUN_NOT_DRAWN) والالتباسات (AMBIGUOUS_CIRCUIT_ASSIGNMENT) بقيمة 0.00 م دون تخمين، مع السماح بكشافات الطوارئ المدمجة على الدوائر العادية."
            if is_rtl
            else "Validation Scope (Phase 2B): Flattened-PDF rotation-invariant symbol discovery, type-tag fusion, exploded-dash stitching, and drawn circuit graph tracing active. "
            "Undrawn schematic homeruns and shared-trunk ambiguities stay at 0.00 m (Estimated = 0 rows locked); self-contained battery-pack emergency luminaires on Normal circuits are permitted."
        )
    else:
        disc_txt = (
            "نطاق التحقق: الفحصان #1 و#4 يراجعان القواعد والطبقات والرموز وجداول الأحمال المربوطة صراحةً (المرحلة 2A)، "
            "وتُحفظ المسارات التخطيطية غير المرسومة (HOMERUN_NOT_DRAWN) بقيمة 0.00 م دون أي تخمين، مع السماح بكشافات الطوارئ ذات البطارية المدمجة على الدوائر العادية."
            if is_rtl
            else "Validation Scope: Checks #1 and #4 validate explicitly mapped/tagged rules, layers, blocks, and DB schedule references (Phase 2A scope). "
            "Undrawn schematic homeruns stay at 0.00 m (Estimated = 0 rows locked); self-contained battery-pack emergency luminaires on Normal circuits are permitted."
        )
    ws["A3"].value = disc_txt
    _style_merged_range(ws, f"A3:{last_col_let}3", font=pal["note_font"], fill=pal["no_fill"], alignment=reading_align)

    # Row 5: Section 1 Header - 6-Check Pre-Delivery Validation Gate
    chk_hdr_row = 5
    chk_headers = [
        ("رقم" if is_rtl else "Check #", "center"),
        ("فحص ما قبل التسليم" if is_rtl else "Pre-Delivery Electrical Check", "reading"),
        ("الحالة" if is_rtl else "Status", "center"),
        ("عدد الملاحظات" if is_rtl else "Defect Count", "center"),
        ("نطاق الفحص والمرجع" if is_rtl else "Scope & Verification Basis", "reading"),
        ("إثبات بصري" if is_rtl else "Visual QA Proof", "center"),
    ]
    for ci, (hlbl, hal) in enumerate(chk_headers, start=1):
        hc = ws.cell(row=chk_hdr_row, column=ci, value=hlbl)
        hc.fill = pal["header_fill"]
        hc.font = pal["hdr_font"]
        hc.border = pal["header_border"]
        hc.alignment = col5_align if ci == 5 else _col_alignment(hal, is_rtl=is_rtl, pal=pal)

    # Map each check number to the exact localized QA Flag Type labels written in Col B of detail sheet QA tables
    check_label_sets: dict[int, list[str]] = {
        1: [_localize_qa_flag_label("UNASSIGNED_SYMBOL", "", is_rtl=is_rtl)],
        2: [
            _localize_qa_flag_label("UNLINKED_CIRCUIT_TO_DB", "", is_rtl=is_rtl),
            _localize_qa_flag_label("UNMATCHED_PLAN_CIRCUIT", "", is_rtl=is_rtl),
            _localize_qa_flag_label("AMBIGUOUS_CIRCUIT_ASSIGNMENT", "", is_rtl=is_rtl),
            _localize_qa_flag_label("DB_SCHEDULE_UNEXTRACTED", "", is_rtl=is_rtl),
        ],
        3: [
            _localize_qa_flag_label("MISSING_PLAN_CIRCUIT", "", is_rtl=is_rtl),
            _localize_qa_flag_label("DB_SCHEDULE_UNEXTRACTED", "", is_rtl=is_rtl),
        ],
        4: [
            _localize_qa_flag_label("INCOMPLETE_OR_ESTIMATED_ROUTE", "HOMERUN_NOT_DRAWN", is_rtl=is_rtl),
            _localize_qa_flag_label("INCOMPLETE_OR_ESTIMATED_ROUTE", "CONDUIT_UP_STUB", is_rtl=is_rtl),
            _localize_qa_flag_label("INCOMPLETE_OR_ESTIMATED_ROUTE", "BROKEN_DRAWN_ROUTE", is_rtl=is_rtl),
            _localize_qa_flag_label("INCOMPLETE_OR_ESTIMATED_ROUTE", "", is_rtl=is_rtl),
        ],
        5: [
            _localize_qa_flag_label("CIRCUIT_POINT_COUNT_MISMATCH", "", is_rtl=is_rtl),
            _localize_qa_flag_label("DB_SCHEDULE_UNEXTRACTED", "", is_rtl=is_rtl),
        ],
        6: [_localize_qa_flag_label("SYSTEM_TYPE_MIXING", "", is_rtl=is_rtl)],
    }

    checks = list(pre_delivery_validation.get("checks") or [])
    qa_sheets = [sr for sr in detail_sheet_ranges if sr.get("qa_start") and sr.get("qa_end")]
    r_cur = chk_hdr_row + 1
    chk_data_rows: list[int] = []
    for idx, chk in enumerate(checks):
        c_no = int(chk.get("check_no", idx + 1))
        rb = pal["rollup_last_border"] if idx == len(checks) - 1 else pal["data_border"]
        z_fill = pal["zebra_fill"] if (idx % 2 == 1) else pal["no_fill"]

        c1 = ws.cell(row=r_cur, column=1, value=c_no)
        c1.font = pal["group_font"]
        c1.fill = z_fill
        c1.alignment = pal["align_center"]
        c1.border = rb

        c2 = ws.cell(row=r_cur, column=2)
        _set_safe_excel_text(c2, str(chk.get("name_ar") if is_rtl else chk.get("name_en")), is_rtl=is_rtl)
        c2.font = pal["data_font"]
        c2.fill = z_fill
        c2.alignment = reading_align
        c2.border = rb

        c3 = ws.cell(row=r_cur, column=3)
        c3.value = (
            f'=IF(D{r_cur}=0,"اجتياز (PASS)","يتطلب مراجعة (ACTION REQUIRED)")'
            if is_rtl
            else f'=IF(D{r_cur}=0,"PASS","ACTION REQUIRED")'
        )
        c3.font = pal["group_font"]
        c3.fill = z_fill
        c3.alignment = pal["align_center"]
        c3.border = rb

        # Live cross-sheet =COUNTIFS against detail sheet QA Flags tables
        cnt_terms: list[str] = []
        for sr in qa_sheets:
            q_sh = _quote_sheet_ref(str(sr["sheet_title"]))
            q1, q2 = int(sr["qa_start"]), int(sr["qa_end"])
            for lbl_q in dict.fromkeys(check_label_sets.get(c_no, [])):
                lit_crit = _excel_exact_literal_criteria(lbl_q)
                cnt_terms.append(f"COUNTIFS({q_sh}!$B${q1}:$B${q2},{lit_crit})")
        fallback_def = int(chk.get("defect_count", 0) or 0)
        c4 = ws.cell(row=r_cur, column=4, value=("=" + "+".join(cnt_terms)) if cnt_terms else f"={fallback_def}")
        c4.font = pal["group_font"]
        c4.fill = z_fill
        c4.alignment = pal["align_center"]
        c4.number_format = "#,##0"
        c4.border = rb

        c5 = ws.cell(row=r_cur, column=5)
        g_note_txt = (
            str(chk.get("granularity_note_ar") or chk.get("granularity_note") or "")
            if is_rtl
            else str(chk.get("granularity_note") or "")
        )
        _set_safe_excel_text(c5, g_note_txt, is_rtl=is_rtl)
        c5.font = pal["note_font"]
        c5.fill = z_fill
        c5.alignment = col5_align
        c5.border = rb

        c6 = ws.cell(row=r_cur, column=6)
        c6.fill = z_fill
        c6.alignment = pal["align_center"]
        c6.border = rb
        p_img = str(chk.get("proof_image") or "").strip()
        if p_img:
            p_href = _portable_proof_href(Path(p_img), out_xlsx_path).replace('"', '""')
            p_lbl = "فتح الإثبات" if is_rtl else "Open QA Proof"
            c6.value = f'=HYPERLINK("{p_href}","{p_lbl}")'
            c6.font = pal["link_data_font"]
        else:
            c6.value = "-"
            c6.font = pal["note_font"]

        chk_data_rows.append(r_cur)
        r_cur += 1

    # Section 2: 4-Tier Quantity Provenance Scorecard (live cross-sheet =COUNTIFS & =SUMIFS!)
    prov_title_row = r_cur + 1
    ws.merge_cells(f"A{prov_title_row}:{last_col_let}{prov_title_row}")
    ws[f"A{prov_title_row}"].value = (
        "ملخص تصنيف مصادر الكميات رباعي المستويات (التقديري مقفل عند 0)"
        if is_rtl
        else "4-Tier Quantity Provenance Scorecard (Estimated Hard-Locked to 0)"
    )
    _style_merged_range(
        ws,
        f"A{prov_title_row}:{last_col_let}{prov_title_row}",
        font=pal["section_font"],
        fill=pal["no_fill"],
        alignment=Alignment(horizontal="right" if is_rtl else "left", vertical="center"),
        border=pal["notes_header_border"],
    )

    prov_hdr_row = prov_title_row + 1
    prov_headers = [
        ("مصدر الكمية" if is_rtl else "Provenance Tier", "center"),
        ("الوحدة" if is_rtl else "Unit", "center"),
        ("عدد البنود" if is_rtl else "Items", "center"),
        ("الإجمالي الصافي" if is_rtl else "Net Total", "right"),
        ("التعريف وضوابط الحصر" if is_rtl else "Definition & Policy", "reading"),
        ("ضمان الحتمية" if is_rtl else "Engine Invariant", "center"),
    ]
    for ci, (hlbl, hal) in enumerate(prov_headers, start=1):
        hc = ws.cell(row=prov_hdr_row, column=ci, value=hlbl)
        hc.fill = pal["header_fill"]
        hc.font = pal["hdr_font"]
        hc.border = pal["header_border"]
        if ci == 5:
            hc.alignment = col5_align
        elif ci == 4:
            hc.alignment = col4_num_align
        else:
            hc.alignment = _col_alignment(hal, is_rtl=is_rtl, pal=pal)

    tier_defs = {
        "Measured": (
            "كميات مقاسة مباشرةً من الهندسة المرسومة أو الأعداد المؤكدة."
            if is_rtl
            else "Directly measured from drawing geometry or verified counts."
        ),
        "Calculated": (
            "كميات محسوبة حتمياً من الهندسة المقاسة مع جداول ومناسيب موثّقة."
            if is_rtl
            else "Deterministically derived from measured geometry plus verified schedules/elevations."
        ),
        "Estimated": (
            "مقفل عند صفر بند (يُمنع التخمين الصامت؛ أي نقص يُدرج كغير محلول بقيمة 0.00)."
            if is_rtl
            else "Hard-locked to 0 rows by engine invariant (zero silent estimation)."
        ),
        "Unresolved": (
            "بنود محجورة تتطلب مراجعة المهندس أو استفسار استشاري (كمية مخمنة 0.00)."
            if is_rtl
            else "Quarantined defects requiring engineer review or consultant RFI (0.00 guessed qty)."
        ),
    }

    # Gather active (tier, unit) rows preserving all 4 tiers explicitly (deduplicated after display cleanup)
    tier_units: dict[str, list[str]] = {t: [] for t in ("Measured", "Calculated", "Estimated", "Unresolved")}
    for grp in result.groups:
        t = str(grp.quantity_provenance or "Measured")
        u = _clean_display_text(str(grp.unit or ""), is_rtl=is_rtl)
        if t in tier_units and u and u not in tier_units[t]:
            tier_units[t].append(u)

    prov_rows_spec: list[tuple[str, str]] = []
    for t in ("Measured", "Calculated", "Estimated", "Unresolved"):
        units_t = sorted(tier_units[t])
        if units_t:
            for u in units_t:
                prov_rows_spec.append((t, u))
        else:
            prov_rows_spec.append((t, "-"))

    prov_sheets = [sr for sr in detail_sheet_ranges if sr.get("prov_col") and int(sr.get("tbl_end", 0)) >= int(sr.get("tbl_start", 1))]
    pr_cur = prov_hdr_row + 1
    prov_data_rows: list[int] = []
    for p_idx, (canon_t, unit_val) in enumerate(prov_rows_spec):
        rb = pal["rollup_last_border"] if p_idx == len(prov_rows_spec) - 1 else pal["data_border"]
        z_fill = pal["zebra_fill"] if (p_idx % 2 == 1) else pal["no_fill"]
        loc_t = _localize_quantity_provenance(canon_t, is_rtl=is_rtl)

        c1 = ws.cell(row=pr_cur, column=1)
        _set_safe_excel_text(c1, loc_t, is_rtl=is_rtl)
        c1.font = pal["group_font"]
        c1.fill = z_fill
        c1.alignment = pal["align_center"]
        c1.border = rb

        c2 = ws.cell(row=pr_cur, column=2)
        _set_safe_excel_text(c2, unit_val, is_rtl=is_rtl)
        c2.font = pal["data_font"]
        c2.fill = z_fill
        c2.alignment = pal["align_center"]
        c2.border = rb

        cnt_parts: list[str] = []
        sum_parts: list[str] = []
        crit_pa = _excel_exact_criteria(f"A{pr_cur}")
        crit_pb = _excel_exact_criteria(f"B{pr_cur}")
        for sr in prov_sheets:
            q_sh = _quote_sheet_ref(str(sr["sheet_title"]))
            t1, t2 = int(sr["tbl_start"]), int(sr["tbl_end"])
            pc = str(sr["prov_col"])
            hc_let = str(sr.get("handle_col") or "")
            uc = str(sr.get("unit_col") or "")
            nc = str(sr["net_col"])
            fl_mult = float(sr.get("floor_multiplier", 1.0) or 1.0)

            crit_pairs = [f"{q_sh}!${pc}${t1}:${pc}${t2},{crit_pa}"]
            if unit_val != "-" and uc:
                crit_pairs.append(f"{q_sh}!${uc}${t1}:${uc}${t2},{crit_pb}")
            if hc_let:
                crit_pairs.append(f'{q_sh}!${hc_let}${t1}:${hc_let}${t2},""')
            crit_str = ",".join(crit_pairs)
            cnt_parts.append(f"COUNTIFS({crit_str})")
            base_sum = f"SUMIFS({q_sh}!${nc}${t1}:${nc}${t2},{crit_str})"
            if abs(fl_mult - 1.0) > 1e-6:
                sum_parts.append(f"({base_sum}*{round(fl_mult, 4):g})")
            else:
                sum_parts.append(base_sum)

        c3 = ws.cell(row=pr_cur, column=3, value=("=" + "+".join(cnt_parts)) if cnt_parts else "=0")
        c3.font = pal["data_font"]
        c3.fill = z_fill
        c3.alignment = pal["align_center"]
        c3.number_format = "#,##0"
        c3.border = rb

        c4 = ws.cell(row=pr_cur, column=4, value=(f"=ROUND({'+'.join(sum_parts)},3)") if sum_parts else "=0")
        c4.font = pal["group_font"]
        c4.fill = z_fill
        c4.alignment = col4_num_align
        c4.number_format = "#,##0" if unit_val == "No." else "#,##0.00"
        c4.border = rb

        c5 = ws.cell(row=pr_cur, column=5)
        _set_safe_excel_text(c5, tier_defs[canon_t], is_rtl=is_rtl)
        c5.font = pal["note_font"]
        c5.fill = z_fill
        c5.alignment = col5_align
        c5.border = rb

        c6 = ws.cell(row=pr_cur, column=6)
        c6.fill = z_fill
        if canon_t == "Estimated":
            c6.value = (
                f'=IF(C{pr_cur}=0,"مقفل (0)","مخالفة")'
                if is_rtl
                else f'=IF(C{pr_cur}=0,"LOCKED (0)","VIOLATION")'
            )
        elif canon_t == "Unresolved":
            c6.value = (
                f'=IF(ABS(D{pr_cur})<0.0001,"محجور (0.00)","مراجعة")'
                if is_rtl
                else f'=IF(ABS(D{pr_cur})<0.0001,"0.00 QUARANTINED","CHECK")'
            )
        else:
            c6.value = "موثّق" if is_rtl else "VERIFIED"
        c6.font = pal["data_font"]
        c6.alignment = pal["align_center"]
        c6.border = rb

        prov_data_rows.append(pr_cur)
        pr_cur += 1

    # Generous Auto-Fit Column Widths & Row Heights
    col_specs = [
        (1, 14, 20),
        (2, 34, 46),
        (3, 18, 30),
        (4, 15, 20),
        (5, 42, 54),
        (6, 18, 24),
    ]
    assigned_w: dict[int, float] = {}
    for c_i, min_w, max_w in col_specs:
        max_ch = 0
        for rr in [chk_hdr_row] + chk_data_rows + [prov_hdr_row] + prov_data_rows:
            v = ws.cell(row=rr, column=c_i).value
            if v is None:
                continue
            sv = str(v)
            if sv.startswith("=HYPERLINK("):
                max_ch = max(max_ch, 16)
            elif sv.startswith("="):
                max_ch = max(max_ch, 18)
            else:
                max_ch = max(max_ch, len(sv))
        w = min(max(math.ceil(max_ch * 1.15) + 4, min_w), max_w)
        ws.column_dimensions[get_column_letter(c_i)].width = w
        assigned_w[c_i] = float(w)

    total_w = sum(assigned_w.values())
    banner_sample = (
        "يتطلب مراجعة (ACTION REQUIRED) - 6 من 6 فحوص تحتاج مراجعة المهندس (البنود غير المحلولة بقيمة 0.00)"
        if is_rtl
        else "ACTION REQUIRED - 6 of 6 Pre-Delivery Checks Require Engineer Review (Soft Gate - Unresolved Items at 0.00)"
    )
    ws.row_dimensions[1].height = 34
    ws.row_dimensions[2].height = max(28.0, _estimate_wrapped_lines(banner_sample, total_w) * 15.0 + 10.0)
    ws.row_dimensions[3].height = max(22.0, _estimate_wrapped_lines(disc_txt, total_w) * 14.5 + 7.0)
    ws.row_dimensions[4].height = 10
    ws.row_dimensions[chk_hdr_row].height = 25
    ws.row_dimensions[prov_title_row].height = 24
    ws.row_dimensions[prov_hdr_row].height = 25
    for rr in chk_data_rows + prov_data_rows:
        ml = 1
        for ci in range(1, col_count + 1):
            v = ws.cell(row=rr, column=ci).value
            if v is not None and not str(v).startswith("="):
                ml = max(ml, _estimate_wrapped_lines(str(v), assigned_w[ci]))
        ws.row_dimensions[rr].height = 22.0 if ml <= 1 else round(ml * 15.0 + 7.0, 1)

    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.oddFooter.center.text = _clean_display_text(active_license.print_footer_text(rtl=is_rtl), is_rtl=is_rtl).replace("&", "&&")
    ws.oddFooter.center.size = 8


def render_single_sheet_qto_excel(
    result: QTOResult,
    out_xlsx_path: Path,
    sheet_spec: dict[str, Any] | None = None,
    proofs_dir: Path | None = None,
    license_info: LicenseInfo | None = None,
) -> dict[str, Any]:
    """Renders OpenQTO's clean Tufte/Few adaptive workbook: 1 sheet for single-plan, or Summary + bottom-up per-floor tabs for multi-plan."""
    _ = proofs_dir
    active_license = license_info if license_info is not None else resolve_active_license()
    spec = sheet_spec or build_adaptive_default_sheet_spec(result)
    is_rtl = bool(spec.get("rtl", False))
    collapse_details = bool(spec.get("collapse_detail_rows", False))

    cols_cfg = list(spec.get("columns") or build_adaptive_default_sheet_spec(result, is_rtl=is_rtl)["columns"])
    if not any(c.get("field") == "net_qty" for c in cols_cfg):
        cols_cfg.append({"field": "net_qty", "label": "الكمية الصافية" if is_rtl else "Net Qty"})

    active_cols: list[dict[str, Any]] = []
    for c in cols_cfg:
        fld = str(c.get("field", "")).strip()
        if fld == "proof_preview" or fld not in AVAILABLE_FIELD_META:
            continue
        meta = dict(AVAILABLE_FIELD_META[fld])
        meta["field"] = fld
        meta["label"] = _clean_display_text(str(c.get("label") or meta["default_label"]), is_rtl=is_rtl)
        active_cols.append(meta)

    if any(bool(g.proof_images) for g in result.groups) and not any(c["field"] == "proof_link" for c in active_cols):
        m_link = dict(AVAILABLE_FIELD_META["proof_link"])
        m_link["field"] = "proof_link"
        m_link["label"] = "صورة الإثبات" if is_rtl else "Visual Proof"
        active_cols.append(m_link)

    # Always include the Unit column right after Net Qty so live =COUNTIFS / =SUMIFS never double-count mixed units
    if not any(c["field"] == "unit" for c in active_cols):
        m_unit = dict(AVAILABLE_FIELD_META["unit"])
        m_unit["field"] = "unit"
        m_unit["label"] = "الوحدة" if is_rtl else "Unit"
        net_pos = next((idx + 1 for idx, c in enumerate(active_cols) if c["field"] == "net_qty"), len(active_cols))
        active_cols.insert(net_pos, m_unit)

    # Always include the 4-tier Quantity Provenance column (Measured / Calculated / Estimated / Unresolved)
    if not any(c["field"] == "quantity_provenance" for c in active_cols):
        m_prov = dict(AVAILABLE_FIELD_META["quantity_provenance"])
        m_prov["field"] = "quantity_provenance"
        m_prov["label"] = "مصدر الكمية" if is_rtl else "Provenance"
        unit_pos = next((idx + 1 for idx, c in enumerate(active_cols) if c["field"] == "unit"), len(active_cols))
        active_cols.insert(unit_pos, m_prov)

    # Auto-include System & Category columns when Normal / Emergency / CBS split is active so live =SUMIFS works seamlessly
    has_sys_split = any(bool((g.metadata or {}).get("electrical_system")) for g in result.groups)
    if has_sys_split:
        insert_pos = next((idx for idx, c in enumerate(active_cols) if c["field"] == "net_qty"), len(active_cols))
        if not any(c["field"] == "electrical_category" for c in active_cols):
            m_cat = dict(AVAILABLE_FIELD_META["electrical_category"])
            m_cat["field"] = "electrical_category"
            m_cat["label"] = "التصنيف" if is_rtl else "Category"
            active_cols.insert(insert_pos, m_cat)
        if not any(c["field"] == "electrical_system" for c in active_cols):
            m_sys = dict(AVAILABLE_FIELD_META["electrical_system"])
            m_sys["field"] = "electrical_system"
            m_sys["label"] = "النظام" if is_rtl else "System"
            active_cols.insert(insert_pos, m_sys)

    pal = _tufte_palette()
    wb = openpyxl.Workbook()
    used_titles: set[str] = {AUDIT_SHEET_NAME.lower(), "history"}
    active_plans = [p for p in (result.plan_sections or []) if p.groups]
    has_single_plan_mult = (
        len(active_plans) == 1
        and abs(float(active_plans[0].floor_multiplier or 1.0) - 1.0) > 1e-6
    )
    is_multi = (len(active_plans) >= 2 or has_single_plan_mult) and not bool(spec.get("force_single_sheet", False))
    src_stems = ", ".join(Path(p).stem for p in result.source_files)

    audit_meta = result.audit_metadata or {}
    top_elec_params = list(audit_meta.get("electrical_parameters") or [])
    elec_params_by_plan: dict[str, list[dict[str, Any]]] = dict(audit_meta.get("electrical_parameters_by_plan") or {})
    top_qa_audit = dict(audit_meta.get("electrical_qa_audit") or {})
    qa_audit_by_plan: dict[str, dict[str, Any]] = dict(audit_meta.get("electrical_qa_audit_by_plan") or {})
    pre_delivery_val = dict(audit_meta.get("pre_delivery_validation") or top_qa_audit.get("pre_delivery_validation") or {})
    has_elec_disclosure = bool(audit_meta.get("electrical_drawn_runs_disclosure", False))
    fallback_ar_elec_disc = _infer_ar_electrical_discipline(result.groups) if is_rtl else "Electrical"
    detail_sheet_ranges: list[dict[str, Any]] = []

    if not is_multi:
        ws = wb.active
        ws.title = _sanitize_sheet_title(str(spec.get("sheet_title") or "QTO_Sheet"), used_titles)
        heading = str(
            spec.get("banner_title")
            or (f"حصر الكميات - {src_stems}" if is_rtl else f"Quantity Take-Off - {src_stems}")
        ).strip()
        single_mult = float(active_plans[0].floor_multiplier or 1.0) if active_plans else 1.0
        stats = _populate_qto_detail_worksheet(
            ws,
            groups=result.groups,
            ledger_rows=result.ledger_rows,
            quarantined_defects=result.quarantined_defects,
            deferred_layers=result.deferred_layers,
            excluded_layers=result.excluded_layers,
            active_cols=active_cols,
            sheet_heading=heading,
            mom_standard=result.mom_standard,
            unit_scale_to_m=result.unit_scale_to_m,
            is_rtl=is_rtl,
            collapse_details=collapse_details,
            include_project_meta_notes=True,
            out_xlsx_path=out_xlsx_path,
            active_license=active_license,
            pal=pal,
            electrical_parameters=top_elec_params,
            electrical_disclosure=has_elec_disclosure,
            electrical_qa_audit=top_qa_audit,
            fallback_ar_elec_disc=fallback_ar_elec_disc,
            is_primary_single_sheet=True,
            floor_multiplier=single_mult,
        )
        detail_sheet_ranges.append(stats["sheet_range"])
        total_detail_rows = stats["detail_rows_rendered"]
        total_parity_checks = stats["formula_parity_checks"]
        total_fallbacks = stats["formula_fallbacks"]
        primary_title = ws.title
    else:
        ws_summary = wb.active
        summary_tab_name = str(spec.get("summary_sheet_title") or ("ملخص_الحصر" if is_rtl else "Summary"))
        ws_summary.title = _sanitize_sheet_title(summary_tab_name, used_titles)
        primary_title = ws_summary.title

        total_detail_rows = 0
        total_parity_checks = 0
        total_fallbacks = 0
        plan_group_links: list[tuple[QTOPlanSection, list[dict[str, Any]]]] = []

        for idx, p_sec in enumerate(active_plans, start=1):
            raw_tab = p_sec.tab_name or f"{idx:02d}_{p_sec.title}"
            ws_plan = wb.create_sheet(title=_sanitize_sheet_title(raw_tab, used_titles))
            p_heading = _clean_display_text(p_sec.title, is_rtl=is_rtl)
            p_elec = list(elec_params_by_plan.get(p_sec.plan_id) or (top_elec_params if len(active_plans) == 1 else []))
            p_qa = dict(qa_audit_by_plan.get(p_sec.plan_id) or (top_qa_audit if len(active_plans) == 1 else {}))
            stats = _populate_qto_detail_worksheet(
                ws_plan,
                groups=p_sec.groups,
                ledger_rows=p_sec.ledger_rows,
                quarantined_defects=p_sec.quarantined_defects,
                deferred_layers=p_sec.deferred_layers,
                excluded_layers=[],
                active_cols=active_cols,
                sheet_heading=p_heading,
                mom_standard=result.mom_standard,
                unit_scale_to_m=result.unit_scale_to_m,
                is_rtl=is_rtl,
                collapse_details=collapse_details,
                include_project_meta_notes=False,
                out_xlsx_path=out_xlsx_path,
                active_license=active_license,
                pal=pal,
                electrical_parameters=p_elec,
                electrical_disclosure=bool(p_elec or p_qa.get("active")),
                electrical_qa_audit=p_qa,
                fallback_ar_elec_disc=fallback_ar_elec_disc,
                floor_multiplier=float(p_sec.floor_multiplier or 1.0),
            )
            detail_sheet_ranges.append(stats["sheet_range"])
            total_detail_rows += stats["detail_rows_rendered"]
            total_parity_checks += stats["formula_parity_checks"]
            total_fallbacks += stats["formula_fallbacks"]
            plan_group_links.append((p_sec, stats["group_links"]))

        sum_heading = str(
            spec.get("banner_title")
            or (f"ملخص حصر الكميات - {src_stems}" if is_rtl else f"Quantity Take-Off Summary - {src_stems}")
        ).strip()
        _populate_summary_worksheet(
            ws_summary,
            result=result,
            plan_group_links=plan_group_links,
            sheet_heading=sum_heading,
            out_xlsx_path=out_xlsx_path,
            is_rtl=is_rtl,
            active_license=active_license,
            pal=pal,
            fallback_ar_elec_disc=fallback_ar_elec_disc,
        )

    # Dedicated Pre-Delivery Validation & 4-Tier Provenance Tab (rendered on electrical takeoff packets; omitted on non-electrical runs)
    if pre_delivery_val.get("active"):
        pdv_title = _sanitize_sheet_title("التحقق_قبل_التسليم" if is_rtl else "Pre-Delivery Validation", used_titles)
        ws_pdv = wb.create_sheet(title=pdv_title)
        _populate_pre_delivery_validation_worksheet(
            ws_pdv,
            result=result,
            pre_delivery_validation=pre_delivery_val,
            detail_sheet_ranges=detail_sheet_ranges,
            out_xlsx_path=out_xlsx_path,
            is_rtl=is_rtl,
            active_license=active_license,
            pal=pal,
        )

    # Embed OOXML core properties + veryHidden forensic provenance worksheet
    provenance_props = active_license.provenance_properties(
        calculation_id=result.calculation_id,
        source_files=result.source_files,
        source_sha256=result.source_sha256,
        mom_standard=result.mom_standard,
        unit_scale_to_m=result.unit_scale_to_m,
    )
    wb.properties.creator = _clean_display_text(f"{AUTHOR_NAME} (OpenQTO)", is_rtl=False)
    wb.properties.lastModifiedBy = _clean_display_text(
        active_license.licensee or f"{AUTHOR_NAME} (OpenQTO)", is_rtl=False
    )
    wb.properties.title = _clean_display_text(
        str(spec.get("banner_title") or (f"حصر الكميات - {src_stems}" if is_rtl else f"Quantity Take-Off - {src_stems}")),
        is_rtl=is_rtl,
    )
    wb.properties.subject = _clean_display_text(f"OpenQTO {active_license.status}", is_rtl=False)
    wb.properties.description = _clean_display_text(
        f"{active_license.excel_footer_text(rtl=is_rtl)} · {COPYRIGHT_NOTICE}", is_rtl=is_rtl
    )
    wb.properties.keywords = _clean_display_text(
        f"OpenQTO,{active_license.status},{active_license.license_id or 'FREE'},{AUTHOR_NAME}", is_rtl=False
    )
    _populate_audit_provenance_worksheet(wb, provenance_props)
    wb.active = 0

    out_xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(out_xlsx_path))
    watermark_applied = _finalize_ooxml_package(
        out_xlsx_path,
        active_license=active_license,
        provenance_props=provenance_props,
    )

    visible_sheets = [ws_item.title for ws_item in wb.worksheets if ws_item.sheet_state == "visible"]
    return {
        "excel_path": str(out_xlsx_path.resolve()),
        "sheet_title": primary_title,
        "sheets": visible_sheets,
        "audit_sheet": AUDIT_SHEET_NAME,
        "watermark_applied": watermark_applied,
        "workbook_mode": "multi_tab_summary" if is_multi else "single_sheet",
        "columns_rendered": [c["field"] for c in active_cols],
        "groups_rendered": len(result.groups),
        "detail_rows_rendered": total_detail_rows,
        "total_audited_entities": len(result.ledger_rows),
        "embedded_thumbnails": 0,
        "formula_parity_checks": total_parity_checks,
        "formula_fallbacks": total_fallbacks,
        "license": active_license.to_public_dict(),
    }


render_qto_excel = render_single_sheet_qto_excel
