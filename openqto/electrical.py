"""Deterministic Electrical DB Schedule Parser, Conductor Spec Classifier & Multi-File Reference Inspector.

Implements zero-hallucination parsing for:
- Electrical panel / Distribution Board (DB / SMDB / MDB / MSB) schedules (English & Arabic).
- Single-core conduit wiring vs. multi-core cable classification with strict UNPARSED_CONDUCTOR_SPEC quarantine.
- Read-only multi-file `--ref` reference inspection (SHA-256 bound, zero coordinate-space merging).
"""

from __future__ import annotations

import copy
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .arabic_text import normalize_arabic_indic_digits
from .models import CanonicalInspection, DefectItem, ExtractedSchedule, ReferenceFileRecord

ELECTRICAL_DB_KEYWORDS: tuple[str, ...] = (
    "panel",
    "db",
    "smdb",
    "mdb",
    "msb",
    "distribution",
    "circuit",
    "breaker",
    "feeder",
    "cable",
    "wire",
    "conductor",
    "conduit",
    "mcb",
    "mccb",
    "لوحة",
    "لوحه",
    "توزيع",
    "دوائر",
    "دائرة",
    "دائره",
    "قاطع",
    "كابل",
    "سلك",
    "أسلاك",
    "اسلاك",
    "مغذي",
)

PANEL_ID_RE = re.compile(
    r"\b((?:S?MDB|MSB|EMDB|DB|LP|PP|MCC|PNL|PANEL)[\-_]?[A-Z0-9]+(?:[\-_][A-Z0-9]+)*)\b",
    re.IGNORECASE,
)

# Ambiguous / placeholder / non-circuit tokens
SPARE_ROW_RE = re.compile(r"^\s*(?:spare|future|blank|space|empty|unused|احتياطي|فارغ|مستقبلي|---|-)\s*$", re.IGNORECASE)
PLACEHOLDER_SPEC_RE = re.compile(
    r"(?:\btbd\b|\btbc\b|\bsee\s+spec\b|\bas\s+per\b|\bby\s+others\b|\bn/?a\b|\bunknown\b|حسب\s+المواصفات|غير\s+محدد)",
    re.IGNORECASE,
)

# Multi-run compound pattern (e.g., "2x(4C x 185mm2)" or "2x(4x240mm2)") -> quarantine in Phase 1;
# keeps single-core notation like "2x(1x4mm2)" valid.
COMPOUND_MULTI_RUN_RE = re.compile(
    r"\b\d+\s*[xX×*]\s*\(\s*(?:[2-9]|[1-9]\d+)\s*(?:C\b|[xX×*])",
    re.IGNORECASE,
)

# Explicit single-core and multi-core classification markers
SINGLE_CORE_EXPLICIT_RE = re.compile(
    r"(?:\b\d+\s*[xX×*]\s*1\s*C\b|\b\d+\s*[xX×*]\s*\(\s*1\s*[xX×*]\s*\d+|\bsingle[\s\-]*core\b|\b1\s*C\b|"
    r"\bwires?\b|\bpvc\s+wire|\bthhn\b|\bthwn\b|\bnyaf\b|\bh07v\b|\bin\s+(?:\d+\s*mm\s*)?(?:pvc|emt|u?pvc|gi|hdpe)?\s*conduit\b|"
    r"قلب\s*واحد|1\s*قلب|أحاد[يى]\s*القلب|احاد[يى]\s*القلب|سلك\s*مفرد|أسلاك\s*مفردة|اسلاك\s*مفردة|أسلاك|اسلاك|داخل\s*ماسورة|بماسورة)",
    re.IGNORECASE,
)
MULTICORE_EXPLICIT_RE = re.compile(
    r"(?:\b([2-9]|[1-9]\d+)\s*C\b|\bmulti[\s\-]*core\b|\bxlpe\b|\bswa\b|\bawa\b|\bsta\b|"
    r"\barmou?red\b|\bnym\b|\bnyy\b|\bn2xy\b|\bcu/xlpe\b|\bfr/xlpe\b|"
    r"متعدد\s*القلوب|كابل\s*مسلح|كابل\s*مدرع|كابل\s+\d+\s*[xX×*])",
    re.IGNORECASE,
)

# Core count x cross-section patterns
NX1C_SIZE_RE = re.compile(
    r"(\d+)\s*[xX×*]\s*1\s*C\s*(?:[xX×*\-\s]+)?(\d+(?:\.\d+)?)\s*(?:mm2|mm²|مم2|مم²|sq\.?\s*mm)?",
    re.IGNORECASE,
)
NX_PAREN_1X_SIZE_RE = re.compile(
    r"(\d+)\s*[xX×*]\s*\(\s*1\s*[xX×*]\s*(\d+(?:\.\d+)?)\s*(?:mm2|mm²|مم2|مم²)?\s*\)",
    re.IGNORECASE,
)
NC_X_SIZE_RE = re.compile(
    r"(\d+)\s*C\s*(?:[xX×*\-\s]+)?(\d+(?:\.\d+)?)\s*(?:mm2|mm²|مم2|مم²|sq\.?\s*mm)",
    re.IGNORECASE,
)
N_X_SIZE_RE = re.compile(
    r"(\d+)\s*[xX×*]\s*(\d+(?:\.\d+)?)\s*(?:mm2|mm²|مم2|مم²|sq\.?\s*mm)",
    re.IGNORECASE,
)
REDUCED_NEUTRAL_RE = re.compile(
    r"(\d+)\s*[xX×*]\s*(\d+(?:\.\d+)?)\s*\+\s*(\d+)\s*[xX×*]\s*(\d+(?:\.\d+)?)\s*(?:mm2|mm²|مم2|مم²)",
    re.IGNORECASE,
)

# CPC / Earth suffix separator (require explicit x/C separator when optional core count is present so "35mm2" never splits into "3x5")
_CPC_COUNT_SIZE_RE_STR = (
    r"(?<!\d)(?:(\d+)\s*(?:[xX×*]\s*(?:1\s*C\s*[xX×*\-\s]*)?|C\s*[xX×*\-\s]*))?"
    r"(\d+(?:\.\d+)?)\s*(?:mm2|mm²|مم2|مم²|sq\.?\s*mm)?"
)
CPC_SPLIT_RE = re.compile(
    r"\+\s*(?:(?:cpc|ecc|earth|pe|gnd|e|أرضي|ارضي|تأريض|تاريض)\s*[:\-]?\s*)?"
    + _CPC_COUNT_SIZE_RE_STR
    + r"\s*(?:cpc|ecc|earth|pe|gnd|e|أرضي|ارضي|تأريض|تاريض)?",
    re.IGNORECASE,
)
CPC_KEYWORD_RE = re.compile(r"(?:\b(?:cpc|ecc|earth|pe|gnd|e)\b|أرضي|ارضي|تأريض|تاريض)", re.IGNORECASE)

# Conduit extraction (e.g., "in 20mm PVC conduit", "25mm EMT", "Ø20mm PVC"); never match cable cross-section "25mm2"!
CONDUIT_RE = re.compile(
    r"(?:(?:in\s+|داخل\s+|ب)?(?:Ø|DIA\.?\s*)?(\d{2,3}\s*mm(?!\s*(?:2|²))\s*(?:u?pvc|emt|gi|rsc|imc|hdpe|conduit|flex|pipe)\b)|"
    r"(?:in\s+|Ø|DIA\.?\s*)(\d{2,3}\s*mm(?!\s*(?:2|²))\b)|"
    r"((?:u?pvc|emt|gi|hdpe)\s*\d{2,3}\s*mm(?!\s*(?:2|²))\b)|"
    r"(ماسورة\s*\d{2,3}\s*(?:مم(?!\s*(?:2|²))|mm(?!\s*(?:2|²)))?))",
    re.IGNORECASE,
)

# Column header recognition maps (English + Arabic)
_COL_PANEL = ("panel", "board", "db", "smdb", "mdb", "msb", "لوحة", "لوحه", "اللوحة", "اسم اللوحة")
_COL_CIRCUIT = ("circuit", "ckt", "cct", "way", "feeder", "ref", "رقم الدائرة", "الدائرة", "الدائره", "دائرة", "مغذي")
_COL_CONDUCTOR = (
    "cable",
    "wire",
    "conductor",
    "wiring",
    "spec",
    "size",
    "كابل",
    "الكابل",
    "مقاس الكابل",
    "سلك",
    "الأسلاك",
    "الاسلاك",
    "الموصل",
    "توصيف",
)
_COL_CPC = ("cpc", "earth", "ecc", "pe", "ground", "earthing", "أرضي", "ارضي", "تأريض", "تاريض")
_COL_CONDUIT = ("conduit", "raceway", "tray", "pipe", "duct", "ماسورة", "مواسير", "مجرى", "مجري")
_COL_BREAKER = ("breaker", "mcb", "mccb", "rating", "amp", "cb", "قاطع", "أمبير", "امبير")
_COL_DESC = ("description", "desc", "load", "service", "area", "zone", "البيان", "الوصف", "الحمل", "الخدمة")


def is_electrical_db_schedule(title: str, headers: Sequence[str]) -> bool:
    """Deterministically identifies electrical panel/DB/feeder schedules from title and column headers."""
    blob = f"{title} {' '.join(headers)}".lower()
    hits = 0
    for kw in ELECTRICAL_DB_KEYWORDS:
        if kw.isascii():
            if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", blob):
                hits += 1
        elif kw in blob:
            hits += 1
    if hits >= 2:
        return True
    hdr_blob = " ".join(headers).lower()
    has_ckt = any(k in hdr_blob for k in ("circuit", "ckt", "cct", "feeder", "دائرة", "دوائر", "مغذي"))
    has_cond = any(k in hdr_blob for k in ("cable", "wire", "conductor", "كابل", "سلك", "أسلاك"))
    return has_ckt and has_cond


def _normalize_spec_text(raw: str) -> str:
    s = normalize_arabic_indic_digits(str(raw or ""))
    s = s.replace("\u2014", "-").replace("\u2013", "-").replace("\u2212", "-")
    s = s.replace("²", "2").replace("×", "x")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _extract_cpc_part(spec: str, cpc_hint: str = "") -> tuple[str, str, int, float | None]:
    """Splits an explicit trailing CPC/Earth specification from the main conductor string."""
    cpc_spec = ""
    cpc_count = 0
    cpc_size: float | None = None
    main_part = spec

    # First check explicit separate CPC column hint
    norm_hint = _normalize_spec_text(cpc_hint)
    if norm_hint and not SPARE_ROW_RE.match(norm_hint):
        m_h = re.search(_CPC_COUNT_SIZE_RE_STR, norm_hint, re.IGNORECASE)
        if m_h:
            cpc_count = int(m_h.group(1) or 1)
            cpc_size = float(m_h.group(2))
            sz_str = f"{cpc_size:g}"
            cpc_spec = f"{cpc_count}x{sz_str}mm2"

    # Next check trailing inline '+ 1x2.5mm2 CPC' / '+ 35mm2 CPC' / '+ 1C x 35mm2 ECC' / '+ 1x16mm2 E'
    # Split from the right so reduced-neutral cables ("3x70 + 1x35 mm2 XLPE/SWA/PVC + 1x35mm2 CPC") keep their neutral intact!
    # Require explicit CPC/earth keyword on the trailing term so untagged "+ 1x1C 35mm2" is never silently misclassified as CPC.
    if "+" in spec:
        left, right = spec.rsplit("+", 1)
        left, right = left.strip(), right.strip()
        if CPC_KEYWORD_RE.search(right):
            m_c = CPC_SPLIT_RE.search("+" + right)
            if m_c:
                cpc_count = int(m_c.group(1) or 1)
                cpc_size = float(m_c.group(2))
                cpc_spec = f"{cpc_count}x{cpc_size:g}mm2"
                tail_after = right[m_c.end() - 1 :].strip(" ,;()")
                main_part = left + (f" {tail_after}" if tail_after else "")

    return main_part.strip(), cpc_spec, cpc_count, cpc_size


def parse_conductor_spec(
    raw_spec: str,
    *,
    conduit_hint: str = "",
    cpc_hint: str = "",
) -> dict[str, Any]:
    """Deterministically classifies an electrical conductor specification into single_core_wire, multicore_cable, or UNPARSED_CONDUCTOR_SPEC.

    Zero silent guessing: ambiguous specs like bare '3x2.5mm2' without single-core or multi-core evidence
    are strictly quarantined as UNPARSED_CONDUCTOR_SPEC.
    """
    raw_clean = str(raw_spec or "").strip()
    norm = _normalize_spec_text(raw_clean)
    conduit_clean = _normalize_spec_text(conduit_hint)

    def _quarantine(reason: str, conduit_val: str = "") -> dict[str, Any]:
        return {
            "conductor_spec_raw": raw_clean,
            "conductor_basis": "UNPARSED_CONDUCTOR_SPEC",
            "core_count": None,
            "core_size_mm2": None,
            "cpc_spec": "",
            "cpc_core_count": 0,
            "cpc_size_mm2": None,
            "conduit_size": conduit_val or conduit_clean,
            "parse_status": "UNPARSED_CONDUCTOR_SPEC",
            "parse_reason": reason,
        }

    if not norm:
        return _quarantine("Empty conductor specification.")
    if SPARE_ROW_RE.match(norm):
        return {
            "conductor_spec_raw": raw_clean,
            "conductor_basis": "SPARE",
            "core_count": 0,
            "core_size_mm2": None,
            "cpc_spec": "",
            "cpc_core_count": 0,
            "cpc_size_mm2": None,
            "conduit_size": conduit_clean,
            "parse_status": "SPARE",
            "parse_reason": "Spare / unused circuit way.",
        }
    if PLACEHOLDER_SPEC_RE.search(norm):
        return _quarantine(f"Placeholder or unspecified conductor text '{raw_clean}'.")
    if COMPOUND_MULTI_RUN_RE.search(norm):
        return _quarantine(
            f"Compound parallel multi-run cable spec '{raw_clean}' requires explicit engineer confirmation."
        )

    # Extract optional inline conduit hint before stripping CPC
    conduit_val = conduit_clean
    if not conduit_val:
        m_cond = CONDUIT_RE.search(norm)
        if m_cond:
            conduit_val = next((g.strip() for g in m_cond.groups() if g), "")

    main_part, cpc_spec, cpc_count, cpc_size = _extract_cpc_part(norm, cpc_hint=cpc_hint)

    # Reject ambiguous slash alternatives like "3x1C 2.5mm2 / 4C x 16mm2"
    if re.search(r"\d+(?:\.\d+)?\s*(?:mm2|مم2)\s*/\s*\d+", main_part, re.IGNORECASE):
        return _quarantine(f"Multiple alternative conductor specs in '{raw_clean}'.", conduit_val)

    # Classify main_part basis strictly
    has_single = bool(SINGLE_CORE_EXPLICIT_RE.search(main_part))
    has_multi = bool(MULTICORE_EXPLICIT_RE.search(main_part))
    # Explicit "cable" without "1C"/"single core"/"wire" hints multicore ONLY when paired with valid N x size
    has_bare_cable_word = bool(re.search(r"\bcable\b|كابل", main_part, re.IGNORECASE)) and not has_single
    if has_bare_cable_word:
        has_multi = True

    # Reject conflicting basis signals (e.g., "3x1C 2.5mm2 XLPE/SWA")
    if has_single and has_multi:
        return _quarantine(
            f"Conflicting single-core and multi-core markers in '{raw_clean}'; confirm conductor_basis explicitly.",
            conduit_val,
        )

    # Extract core_count and core_size_mm2
    core_count: int | None = None
    core_size_mm2: float | None = None

    m_1c = NX1C_SIZE_RE.search(main_part)
    m_p1 = NX_PAREN_1X_SIZE_RE.search(main_part)
    m_nc = NC_X_SIZE_RE.search(main_part)
    m_rn = REDUCED_NEUTRAL_RE.search(main_part)
    m_nx = N_X_SIZE_RE.search(main_part)

    if m_1c:
        core_count = int(m_1c.group(1))
        core_size_mm2 = float(m_1c.group(2))
        has_single = True
    elif m_p1:
        core_count = int(m_p1.group(1))
        core_size_mm2 = float(m_p1.group(2))
        has_single = True
    elif m_nc:
        n_c = int(m_nc.group(1))
        core_size_mm2 = float(m_nc.group(2))
        if n_c == 1:
            core_count = 1
            has_single = True
        else:
            core_count = n_c
            has_multi = True
    elif m_rn and has_multi:
        core_count = int(m_rn.group(1)) + int(m_rn.group(3))
        core_size_mm2 = float(m_rn.group(2))
    elif m_nx:
        core_count = int(m_nx.group(1))
        core_size_mm2 = float(m_nx.group(2))

    if core_count is None or core_size_mm2 is None or core_count <= 0 or core_size_mm2 <= 0:
        return _quarantine(
            f"Could not extract core count and cross-section (mm2) from '{raw_clean}'.",
            conduit_val,
        )

    # Final conflict re-check after numeric pattern match
    if has_single and has_multi:
        return _quarantine(
            f"Conflicting single-core and multi-core markers in '{raw_clean}'.",
            conduit_val,
        )

    if not has_single and not has_multi:
        return _quarantine(
            f"Ambiguous conductor spec '{raw_clean}' lacks explicit single-core (1C/wire/conduit) or multi-core (NC/XLPE/SWA/cable) basis.",
            conduit_val,
        )

    basis = "single_core_wire" if has_single else "multicore_cable"
    if basis == "single_core_wire" and "+" in main_part:
        return _quarantine(
            f"Compound or reduced-neutral single-core spec '{raw_clean}' requires explicit confirmation per conductor size.",
            conduit_val,
        )
    return {
        "conductor_spec_raw": raw_clean,
        "conductor_basis": basis,
        "core_count": core_count,
        "core_size_mm2": core_size_mm2,
        "cpc_spec": cpc_spec,
        "cpc_core_count": cpc_count,
        "cpc_size_mm2": cpc_size,
        "conduit_size": conduit_val,
        "parse_status": "PARSED",
        "parse_reason": "",
    }


def _match_column_key(headers: Sequence[str], keywords: tuple[str, ...], *, exclude: set[str] | None = None) -> str | None:
    excl = exclude or set()
    for h in headers:
        if h in excl:
            continue
        hl = normalize_arabic_indic_digits(h).lower().strip()
        for kw in keywords:
            if kw.isascii():
                if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", hl):
                    return h
            elif kw in hl:
                return h
    return None


def extract_electrical_db_circuits(schedule: ExtractedSchedule) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parses normalized electrical circuit records from an ExtractedSchedule; quarantines ambiguous rows."""
    if schedule.schedule_type != "ELECTRICAL_DB" and not is_electrical_db_schedule(schedule.title, schedule.headers):
        return [], []

    headers = list(schedule.headers)
    used_cols: set[str] = set()

    col_panel = _match_column_key(headers, _COL_PANEL)
    if col_panel:
        used_cols.add(col_panel)
    col_ckt = _match_column_key(headers, _COL_CIRCUIT, exclude=used_cols)
    if col_ckt:
        used_cols.add(col_ckt)
    col_cpc = _match_column_key(headers, _COL_CPC, exclude=used_cols)
    if col_cpc:
        used_cols.add(col_cpc)
    col_conduit = _match_column_key(headers, _COL_CONDUIT, exclude=used_cols)
    if col_conduit:
        used_cols.add(col_conduit)
    col_cond = _match_column_key(headers, _COL_CONDUCTOR, exclude=used_cols)
    if col_cond:
        used_cols.add(col_cond)
    col_breaker = _match_column_key(headers, _COL_BREAKER, exclude=used_cols)
    if col_breaker:
        used_cols.add(col_breaker)
    col_desc = _match_column_key(headers, _COL_DESC, exclude=used_cols)

    # Extract fallback panel_id from table title (e.g., "DISTRIBUTION BOARD SCHEDULE - DB-GF-01")
    m_title_panel = PANEL_ID_RE.search(normalize_arabic_indic_digits(schedule.title))
    default_panel_id = m_title_panel.group(1).upper() if m_title_panel else (schedule.title.strip()[:32] or schedule.schedule_id)

    circuits: list[dict[str, Any]] = []
    unparsed: list[dict[str, Any]] = []

    for r_idx, row in enumerate(schedule.rows, start=1):
        # Validate row column alignment (zero silent column shift)
        if not isinstance(row, dict) or not any(str(v or "").strip() for v in row.values()):
            continue

        row_panel = str(row.get(col_panel, "") or "").strip() if col_panel else ""
        panel_id = row_panel or default_panel_id

        ckt_no = str(row.get(col_ckt, "") or "").strip() if col_ckt else ""
        if not ckt_no:
            # Fallback to first non-empty identifier column if circuit header was unnamed (Col_1)
            for h in headers[:2]:
                val = str(row.get(h, "") or "").strip()
                if val and h not in (col_cond, col_cpc, col_conduit):
                    ckt_no = val
                    break
        if not ckt_no:
            ckt_no = f"ROW_{r_idx}"

        # Skip summary / total footer rows in panel schedules
        if re.match(r"^(?:total|grand\s+total|connected\s+load|demand|الإجمالي|الاجمالي|المجموع)\b", ckt_no, re.IGNORECASE):
            continue

        raw_cond = str(row.get(col_cond, "") or "").strip() if col_cond else ""
        raw_cpc = str(row.get(col_cpc, "") or "").strip() if col_cpc else ""
        raw_conduit = str(row.get(col_conduit, "") or "").strip() if col_conduit else ""
        raw_breaker = str(row.get(col_breaker, "") or "").strip() if col_breaker else ""
        raw_desc = str(row.get(col_desc, "") or "").strip() if col_desc else ""

        # Handle spare ways cleanly (whether marked in description or conductor cell)
        if (not raw_cond and SPARE_ROW_RE.match(raw_desc)) or SPARE_ROW_RE.match(raw_cond):
            circuits.append(
                {
                    "panel_id": panel_id,
                    "circuit_no": ckt_no,
                    "conductor_spec_raw": raw_cond or raw_desc or "SPARE",
                    "conductor_basis": "SPARE",
                    "core_count": 0,
                    "core_size_mm2": None,
                    "cpc_spec": "",
                    "cpc_core_count": 0,
                    "cpc_size_mm2": None,
                    "conduit_size": raw_conduit,
                    "parse_status": "SPARE",
                    "parse_reason": "Spare / unused circuit way.",
                    "breaker": raw_breaker,
                    "description": raw_desc,
                    "row_index": r_idx,
                }
            )
            continue

        parsed = parse_conductor_spec(raw_cond, conduit_hint=raw_conduit, cpc_hint=raw_cpc)
        rec = {
            "panel_id": panel_id,
            "circuit_no": ckt_no,
            **parsed,
            "breaker": raw_breaker,
            "description": raw_desc,
            "row_index": r_idx,
        }
        circuits.append(rec)
        if parsed["parse_status"] == "UNPARSED_CONDUCTOR_SPEC":
            unparsed.append(
                {
                    "schedule_id": schedule.schedule_id,
                    "panel_id": panel_id,
                    "circuit_no": ckt_no,
                    "conductor_spec_raw": raw_cond,
                    "reason": parsed["parse_reason"],
                    "row_index": r_idx,
                }
            )

    return circuits, unparsed


def enrich_electrical_schedules(schedules: Sequence[ExtractedSchedule]) -> list[DefectItem]:
    """Enriches all electrical DB schedules in place and returns UNPARSED_CONDUCTOR_SPEC quarantine defects."""
    defects: list[DefectItem] = []
    for sc in schedules:
        if is_electrical_db_schedule(sc.title, sc.headers):
            sc.schedule_type = "ELECTRICAL_DB"
        if sc.schedule_type == "ELECTRICAL_DB":
            circuits, unparsed = extract_electrical_db_circuits(sc)
            sc.electrical_circuits = circuits
            sc.unparsed_rows = unparsed
            for urow in unparsed:
                defects.append(
                    DefectItem(
                        code="UNPARSED_CONDUCTOR_SPEC",
                        severity="HIGH",
                        category="ELECTRICAL_SCHEDULE",
                        message=(
                            f"Schedule '{sc.schedule_id}' ({urow['panel_id']} / circuit '{urow['circuit_no']}') "
                            f"has ambiguous or unparsed conductor spec '{urow['conductor_spec_raw']}': {urow['reason']}"
                        ),
                        layer_or_class=sc.schedule_id,
                        metrics={
                            "schedule_id": sc.schedule_id,
                            "panel_id": urow["panel_id"],
                            "circuit_no": urow["circuit_no"],
                            "conductor_spec_raw": urow["conductor_spec_raw"],
                            "reason": urow["reason"],
                            "source_file": sc.source_file,
                            "ref_id": sc.ref_id,
                        },
                    )
                )
    return defects


def attach_reference_inspections(
    primary: CanonicalInspection,
    ref_paths: Sequence[str | Path],
    *,
    cache_dir: Path | None = None,
) -> CanonicalInspection:
    """Inspects separate reference files (--ref: section/DB schedule DWG/DXF/PDF) without merging CAD coordinate spaces."""
    if not ref_paths:
        return primary

    from .adapters import compute_sha256, create_adapter

    for idx, raw_rp in enumerate(ref_paths, start=1):
        rp = Path(raw_rp).resolve()
        if not rp.exists():
            raise FileNotFoundError(f"Reference file not found: {rp}")
        if rp.suffix.lower() not in (".dwg", ".dxf", ".pdf"):
            raise ValueError(
                f"Unsupported reference file format '{rp.name}'. Reference files (--ref) must be .dwg, .dxf, or .pdf."
            )

        ref_id = f"REF_{idx}"
        ref_sha = compute_sha256([rp])
        ref_adapter = create_adapter([rp], cache_dir=cache_dir)
        ref_insp = ref_adapter.inspect()

        # Tag and append spot_levels, inferred_level_deltas, schedules, and inline_callouts WITHOUT merging geometries/layers/views!
        for lv in ref_insp.intelligence.spot_levels:
            lv_copy = copy.deepcopy(lv)
            lv_copy.source_file = rp.name
            lv_copy.ref_id = ref_id
            lv_copy.view_id = f"{ref_id}:{lv_copy.view_id}" if lv_copy.view_id else ref_id
            primary.intelligence.spot_levels.append(lv_copy)

        for delta in ref_insp.intelligence.inferred_level_deltas:
            d_copy = dict(delta)
            d_copy["source_file"] = rp.name
            d_copy["ref_id"] = ref_id
            d_copy["view_id"] = f"{ref_id}:{d_copy.get('view_id', '')}" if d_copy.get("view_id") else ref_id
            primary.intelligence.inferred_level_deltas.append(d_copy)

        for sc in ref_insp.intelligence.schedules:
            sc_copy = copy.deepcopy(sc)
            old_sid = sc_copy.schedule_id
            new_sid = f"{ref_id}_{old_sid}"
            sc_copy.schedule_id = new_sid
            sc_copy.source_file = rp.name
            sc_copy.ref_id = ref_id
            for urow in sc_copy.unparsed_rows:
                urow["schedule_id"] = new_sid
            primary.intelligence.schedules.append(sc_copy)

        for callout in ref_insp.intelligence.inline_callouts:
            c_copy = dict(callout)
            c_copy["source_file"] = rp.name
            c_copy["ref_id"] = ref_id
            primary.intelligence.inline_callouts.append(c_copy)

        ref_defects_tagged: list[DefectItem] = []
        for d in ref_insp.defects:
            d_copy = copy.deepcopy(d)
            d_copy.metrics = dict(d_copy.metrics or {})
            if not d_copy.metrics.get("source_file"):
                d_copy.metrics["source_file"] = rp.name
            if not d_copy.metrics.get("ref_id"):
                d_copy.metrics["ref_id"] = ref_id
            if d_copy.code == "UNPARSED_CONDUCTOR_SPEC":
                old_s = str(d_copy.metrics.get("schedule_id") or d_copy.layer_or_class)
                new_s = f"{ref_id}_{old_s}" if old_s and not old_s.startswith(f"{ref_id}_") else old_s
                d_copy.metrics["schedule_id"] = new_s
                d_copy.layer_or_class = new_s
                d_copy.message = d_copy.message.replace(f"'{old_s}'", f"'{new_s}'")
                primary.defects.append(d_copy)
            elif d_copy.code == "DWG_CONVERSION_ENTITY_LOSS":
                primary.defects.append(d_copy)
            ref_defects_tagged.append(d_copy)

        primary.reference_files.append(
            ReferenceFileRecord(
                ref_id=ref_id,
                file_path=str(rp),
                file_name=rp.name,
                source_format=ref_insp.source_format,
                sha256=ref_sha,
                views=[
                    {
                        "view_id": v.view_id,
                        "view_type": v.view_type,
                        "title": v.title,
                        "is_nts": v.is_nts,
                    }
                    for v in ref_insp.views
                ],
                spot_levels_count=len(ref_insp.intelligence.spot_levels),
                level_deltas_count=len(ref_insp.intelligence.inferred_level_deltas),
                schedules_count=len(ref_insp.intelligence.schedules),
                defects=ref_defects_tagged,
            )
        )

    return primary
