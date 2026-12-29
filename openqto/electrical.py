"""Deterministic Electrical DB Schedule Parser, Conductor Spec Classifier & Multi-File Reference Inspector.

Implements zero-hallucination parsing for:
- Electrical panel / Distribution Board (DB / SMDB / MDB / MSB) schedules (English & Arabic).
- Single-core conduit wiring vs. multi-core cable classification with strict UNPARSED_CONDUCTOR_SPEC quarantine.
- Read-only multi-file `--ref` reference inspection (SHA-256 bound, zero coordinate-space merging).
"""

from __future__ import annotations

import copy
import math
import re
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ._geom_compat import LineString, Point, box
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
    r"\b((?:S?MDB|MSB|EMDB|ELDB|EMLP|EDB|NDB|NLDB|CBS|CB[\-_]?DB|LDB|DB|LP|PP|MCC|PNL|PANEL)[\-_]?[A-Z0-9]+(?:[\-_][A-Z0-9]+)*)\b",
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
_COL_POINTS = (
    "points",
    "pts",
    "no. of points",
    "no of points",
    "fixtures",
    "fittings",
    "luminaires",
    "lamps",
    "outlets",
    "devices",
    "qty",
    "count",
    "nos",
    "عدد النقاط",
    "النقاط",
    "نقاط",
    "عدد الكشافات",
    "الكشافات",
    "العدد",
)

# Deterministic Normal / Emergency / CBS electrical system markers (zero silent defaulting to Normal).
# Carefully excludes generic CAD discipline prefixes like "E-LTG-WIRE" or "E-PWR-SOCK".
_CBS_MARKER_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])(?:CBS|C\.B\.S\.?|CB[\-_ ]?DB|CENTRAL[\s\-_]+BATTERY)(?![A-Za-z0-9])|"
    r"بطاري(?:ة|ه|ات)\s*مركزي(?:ة|ه)|نظام\s*البطاري(?:ة|ه)\s*المركزي(?:ة|ه))",
    re.IGNORECASE,
)
_EMERGENCY_MARKER_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])(?:E?EMDB|EDB|ELDB|EMLP|EM[\-_ ]?(?:DB|LP|PNL|LTG|L\d+|C\d+|E?\d+)|"
    r"EMERG(?:ENCY)?|EXIT[\s\-_]+SIGN|SELF[\s\-_]*CONTAINED|MAINTAINED)(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])(?:L?DB|LP|PP|PNL)[\-_](?:[A-Z0-9\-_]*(?:\d|[\-_]))?E(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])(?:E[\-_]?(?:EM|EMERG|LTG[\-_]EM|L\d+|E\d+))(?![A-Za-z0-9])|"
    r"طوارئ|إنار(?:ة|ه)\s*طوارئ|انار(?:ة|ه)\s*طوارئ|إضاء(?:ة|ه)\s*طوارئ|اضاء(?:ة|ه)\s*طوارئ|مخرج\s*طوارئ)",
    re.IGNORECASE,
)
_NORMAL_MARKER_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])(?:NDB|NLDB|N[\-_ ]?(?:DB|LP|PNL|LTG|L\d+|C\d+)|NORM(?:AL)?)(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])(?:L?DB|LP|PP|PNL)[\-_](?:[A-Z0-9\-_]*(?:\d|[\-_]))?N(?![A-Za-z0-9])|"
    r"(?:إنار(?:ة|ه)|انار(?:ة|ه)|إضاء(?:ة|ه)|اضاء(?:ة|ه)|قوى|دوائر|لوح(?:ة|ه))\s*(?:عادي(?:ة|ه)?)|"
    r"(?<![\u0600-\u06FF])عادي(?:ة|ه)?(?![\u0600-\u06FF]))",
    re.IGNORECASE,
)

VALID_ELECTRICAL_SYSTEMS = ("Normal", "Emergency", "CBS")

_HOMERUN_TEXT_RE = re.compile(
    r"(?:\b(?:HR|HOME[\s\-]?RUN)\b|\bTO\s+(?:S?MDB|EMDB|EDB|NDB|LDB|CBS|DB|LP|PANEL)[\-_A-Z0-9]*|"
    r"هوم\s*ران|إلى\s*لوح(?:ة|ه)|الى\s*لوح(?:ة|ه)|إلى\s*(?:NDB|EDB|CBS|DB|LDB))",
    re.IGNORECASE,
)
_EXPLICIT_CKT_TAG_RE = re.compile(
    r"(?:\b(?:CKT|CCT|CIRCUIT)[\s:\-#]*([A-Z0-9][A-Z0-9\-_]{0,11})\b)",
    re.IGNORECASE,
)


def normalize_electrical_system_override(raw_value: Any) -> str | None:
    """Normalizes an explicit mapping electrical_system override into Normal, Emergency, or CBS."""
    if raw_value is None:
        return None
    s = _normalize_spec_text(str(raw_value)).lower()
    if not s:
        return None
    if s in ("normal", "norm", "n", "عادي", "عادية", "عاديه", "إنارة عادية", "انارة عادية"):
        return "Normal"
    if s in ("emergency", "emerg", "em", "e", "طوارئ", "إنارة طوارئ", "انارة طوارئ"):
        return "Emergency"
    if s in ("cbs", "central battery", "central battery system", "بطارية مركزية", "نظام البطارية المركزية"):
        return "CBS"
    raise ValueError(
        f"Invalid electrical_system '{raw_value}'. Expected one of: Normal, Emergency, CBS."
    )


def classify_electrical_system(
    *,
    explicit_system: Any = None,
    panel_id: str = "",
    circuit_no: str = "",
    description: str = "",
    layer_name: str = "",
    title: str = "",
    schedule_title: str = "",
) -> dict[str, str]:
    """Deterministically classifies an electrical item into Normal, Emergency, CBS, or Uncategorized.

    Zero silent defaulting to Normal: items without explicit system evidence or with conflicting
    Normal vs. Emergency/CBS markers are strictly returned as 'Uncategorized'.
    """
    if explicit_system is not None and str(explicit_system).strip():
        norm = normalize_electrical_system_override(explicit_system)
        if norm:
            return {"system": norm, "source": "EXPLICIT_MAPPING", "evidence": str(explicit_system).strip()}

    fields = (
        ("circuit_no", str(circuit_no or "").strip()),
        ("panel_id", str(panel_id or "").strip()),
        ("layer", str(layer_name or "").strip()),
        ("description", str(description or "").strip()),
        ("title", str(title or "").strip()),
        ("schedule_title", str(schedule_title or "").strip()),
    )

    hits_cbs: list[str] = []
    hits_em: list[str] = []
    hits_norm: list[str] = []

    for fname, raw_val in fields:
        if not raw_val:
            continue
        val = _normalize_spec_text(raw_val)
        if _CBS_MARKER_RE.search(val):
            hits_cbs.append(f"{fname}:{raw_val}")
        if _EMERGENCY_MARKER_RE.search(val):
            hits_em.append(f"{fname}:{raw_val}")
        if _NORMAL_MARKER_RE.search(val):
            hits_norm.append(f"{fname}:{raw_val}")

    has_cbs = bool(hits_cbs)
    has_em = bool(hits_em)
    has_norm = bool(hits_norm)

    # Conflict between Normal and Emergency/CBS -> strictly quarantine as Uncategorized
    if has_norm and (has_cbs or has_em):
        return {
            "system": "Uncategorized",
            "source": "CONFLICT",
            "evidence": f"Conflicting markers: Normal({', '.join(hits_norm[:2])}) vs Emergency/CBS({', '.join((hits_cbs + hits_em)[:2])})",
        }
    # CBS is a dedicated Central Battery emergency subsystem -> CBS takes precedence over generic Emergency wording
    if has_cbs:
        return {"system": "CBS", "source": "DETERMINISTIC_TAG", "evidence": ", ".join(hits_cbs[:3])}
    if has_em:
        return {"system": "Emergency", "source": "DETERMINISTIC_TAG", "evidence": ", ".join(hits_em[:3])}
    if has_norm:
        return {"system": "Normal", "source": "DETERMINISTIC_TAG", "evidence": ", ".join(hits_norm[:3])}
    return {"system": "Uncategorized", "source": "NONE", "evidence": ""}


def _parse_points_count(raw_val: str) -> int | None:
    s = _normalize_spec_text(raw_val)
    if not s or SPARE_ROW_RE.match(s):
        return None
    m = re.fullmatch(r"(\d+)(?:\s*(?:pts?|points?|nos?\.?|fixtures?|fittings?|نقطة|نقاط|كشاف|كشافات))?", s, re.IGNORECASE)
    if not m:
        return None
    val = int(m.group(1))
    return val if 0 <= val <= 5000 else None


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
    if col_desc:
        used_cols.add(col_desc)
    col_points = _match_column_key(headers, _COL_POINTS, exclude=used_cols)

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
        raw_points = str(row.get(col_points, "") or "").strip() if col_points else ""
        pts_count = _parse_points_count(raw_points)
        sys_cls = classify_electrical_system(
            panel_id=panel_id,
            circuit_no=ckt_no,
            description=raw_desc,
            schedule_title=schedule.title,
        )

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
                    "points_count": pts_count,
                    "electrical_system": sys_cls["system"],
                    "system_source": sys_cls["source"],
                    "system_evidence": sys_cls["evidence"],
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
            "points_count": pts_count,
            "electrical_system": sys_cls["system"],
            "system_source": sys_cls["source"],
            "system_evidence": sys_cls["evidence"],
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


def _norm_ckt_token(val: str) -> str:
    return re.sub(r"[\s]+", "", _normalize_spec_text(val)).upper()


_NON_SYMBOL_LAYER_RE = re.compile(
    r"(?:^|[_\-\s])(?:wire|wiring|cable|cbl|conduit|cond|tray|ladder|trunking|busduct|"
    r"text|txt|anno|annot|dim|dims|grid|border|title|hatch|note|notes|legend|label|tag|"
    r"مواسير|ماسورة|كابل|كابلات|أسلاك|اسلاك|نص|أبعاد)(?:$|[_\-\s0-9])",
    re.IGNORECASE,
)


def _is_electrical_symbol_layer_name(lname: str) -> bool:
    low = (lname or "").lower()
    if _NON_SYMBOL_LAYER_RE.search(low):
        return False
    return bool(
        re.search(
            r"(?:^|[_\-\s])(ltg|light|lum|fix|fixture|lamp|sw|switch|sock|socket|outl|outlet|recept|"
            r"dev|device|sensor|det|detector|alarm|exit|cbs|emerg|em|orphan|unassigned|"
            r"انارة|إنارة|كشاف|مفتاح|بريزة|مخرج|حساس)",
            low,
        )
    )


def _geom_centroid_raw(geom: Any) -> tuple[float, float] | None:
    if geom is None or geom.is_empty:
        return None
    try:
        c = geom.centroid
        return (float(c.x), float(c.y))
    except Exception:
        b = geom.bounds
        return ((b[0] + b[2]) * 0.5, (b[1] + b[3]) * 0.5)


def _extract_open_endpoints(line_geoms: list[Any], tol_raw: float) -> list[tuple[float, float]]:
    """Returns degree-1 open endpoints of a set of drawn 2D LineString geometries."""
    pts: list[tuple[float, float]] = []
    for g in line_geoms:
        if g is None or g.is_empty:
            continue
        if g.geom_type == "LineString":
            coords = list(g.coords)
            if len(coords) >= 2:
                pts.append((float(coords[0][0]), float(coords[0][1])))
                pts.append((float(coords[-1][0]), float(coords[-1][1])))
        elif g.geom_type == "MultiLineString":
            for sub in g.geoms:
                coords = list(sub.coords)
                if len(coords) >= 2:
                    pts.append((float(coords[0][0]), float(coords[0][1])))
                    pts.append((float(coords[-1][0]), float(coords[-1][1])))
    if not pts:
        return []
    tol = max(tol_raw, 1e-4)
    open_pts: list[tuple[float, float]] = []
    for i, p in enumerate(pts):
        deg = 0
        for j, q in enumerate(pts):
            if i != j and math.hypot(p[0] - q[0], p[1] - q[1]) <= tol:
                deg += 1
        if deg == 0:
            open_pts.append(p)
    return open_pts


def reconcile_plan_vs_db_schedules(
    *,
    inspection_dict: dict[str, Any],
    dispositions: dict[str, dict[str, Any]],
    items_by_layer: dict[str, list[Any]],
    brefs_by_layer: dict[str, list[Any]],
    texts: Sequence[Any],
    scope_unit_scale: float,
    crop_poly: Any = None,
    mapping: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, list[Any]], list[DefectItem]]:
    """Runs automatic bidirectional Plan-vs-DB Load Schedule reconciliation and emits all 5 visual QA defect classes.

    Locked Homerun Policy: Strict Flag Only (HOMERUN_NOT_DRAWN with 0.00 m added; zero ESTIMATED_ROUTE output).
    Returns (qa_audit_json_dict, highlight_geoms_by_flag_id, defect_items).
    """
    raw_scheds = [
        s
        for s in (inspection_dict.get("intelligence", {}).get("schedules") or [])
        if isinstance(s, dict) and s.get("schedule_type") == "ELECTRICAL_DB"
    ]
    elec_modes = {"electrical_device_drop", "electrical_section_riser", "electrical_circuit_wire"}
    has_elec_disp = any(
        isinstance(cfg, dict)
        and (
            str(cfg.get("measurement_mode", "")).strip() in elec_modes
            or str(cfg.get("discipline", "")).strip().lower() in ("electrical", "كهرباء", "أعمال كهربائية")
            or bool(cfg.get("electrical_system"))
            or bool(cfg.get("circuit_no"))
        )
        for cfg in dispositions.values()
    )
    force_qa = bool((mapping or {}).get("electrical_qa_audit", False))
    if not raw_scheds and not (has_elec_disp and force_qa):
        return {"active": False, "summary": {}, "flags": [], "proof_images": []}, {}, []
    if not has_elec_disp and not force_qa:
        return {"active": False, "summary": {}, "flags": [], "proof_images": []}, {}, []

    # 1. Index DB circuits from referenced ELECTRICAL_DB schedules (or all ELECTRICAL_DB schedules if none explicitly referenced)
    referenced_sched_ids = {
        str(cfg.get("schedule_ref") or "").strip()
        for cfg in dispositions.values()
        if isinstance(cfg, dict) and str(cfg.get("schedule_ref") or "").strip()
    }
    active_scheds = [s for s in raw_scheds if not referenced_sched_ids or str(s.get("schedule_id") or "") in referenced_sched_ids]
    if not active_scheds:
        active_scheds = raw_scheds

    db_circuits_active: list[dict[str, Any]] = []
    db_spare_count = 0
    db_by_panel_ckt: dict[tuple[str, str], dict[str, Any]] = {}
    db_by_ckt: dict[str, list[dict[str, Any]]] = defaultdict(list)
    known_panels: set[str] = set()

    for sc in active_scheds:
        sid = str(sc.get("schedule_id") or "")
        for ckt in sc.get("electrical_circuits") or []:
            if not isinstance(ckt, dict):
                continue
            pid = _norm_ckt_token(str(ckt.get("panel_id") or ""))
            cno = _norm_ckt_token(str(ckt.get("circuit_no") or ""))
            if not cno:
                continue
            if pid:
                known_panels.add(pid)
            p_status = str(ckt.get("parse_status") or "").upper()
            c_basis = str(ckt.get("conductor_basis") or "").upper()
            if p_status == "SPARE" or c_basis == "SPARE":
                db_spare_count += 1
                continue
            rec = {
                **ckt,
                "schedule_id": sid,
                "norm_panel": pid,
                "norm_circuit": cno,
            }
            db_circuits_active.append(rec)
            if pid:
                db_by_panel_ckt[(pid, cno)] = rec
            db_by_ckt[cno].append(rec)

    # 2. Collect schedule/table exclusion boxes so schedule text on same-page PDFs is never mistaken for plan callouts
    sched_boxes = [
        box(*[float(v) for v in sc["bbox"]])
        for sc in (inspection_dict.get("intelligence", {}).get("schedules") or [])
        if isinstance(sc, dict) and isinstance(sc.get("bbox"), list) and len(sc["bbox"]) == 4
    ]
    plan_texts: list[Any] = []
    for te in texts:
        if not getattr(te, "is_readable", True):
            continue
        txt = str(getattr(te, "text", "") or "").strip()
        if not txt:
            continue
        pt = Point(float(te.x), float(te.y))
        if crop_poly is not None and not crop_poly.intersects(pt):
            continue
        if any(sb.contains(pt) for sb in sched_boxes):
            continue
        plan_texts.append(te)

    # Detect DB panel anchor coordinates & homerun callouts & plan circuit callouts from readable plan texts
    db_panel_positions: dict[str, list[tuple[float, float]]] = defaultdict(list)
    homerun_text_pts: list[tuple[float, float, str]] = []
    plan_text_circuits: list[dict[str, Any]] = []
    seen_text_ckts: set[tuple[str, str]] = set()

    panel_callout_res = [
        (pid, re.compile(rf"(?<![A-Za-z0-9]){re.escape(pid)}\s*[/\-]\s*([A-Z0-9][A-Z0-9\-_]{{0,11}})(?![A-Za-z0-9])", re.IGNORECASE))
        for pid in sorted(known_panels, key=len, reverse=True)
        if len(pid) >= 2
    ]

    for te in plan_texts:
        raw_t = _normalize_spec_text(str(te.text))
        tx, ty = float(te.x), float(te.y)
        norm_t = _norm_ckt_token(raw_t)

        # Panel anchor detection (e.g. "NDB-GF", "PANEL EDB-GF", "DB: CBS-01")
        for pid in known_panels:
            if norm_t == pid or re.fullmatch(rf"(?:PANEL|DB|BOARD|لوحة)?[\s:\-]*{re.escape(pid)}", raw_t, re.IGNORECASE):
                db_panel_positions[pid].append((tx, ty))

        # Homerun annotation detection ("HR", "HOMERUN", "TO NDB-GF", "إلى اللوحة")
        if _HOMERUN_TEXT_RE.search(raw_t):
            homerun_text_pts.append((tx, ty, raw_t))

        # Circuit tag detection on plan: "<PANEL>/<CKT>" or "CKT <ID>"
        matched_panel_tag = False
        for pid, pat in panel_callout_res:
            for m_pc in pat.finditer(raw_t):
                c_tok = _norm_ckt_token(m_pc.group(1))
                if c_tok and (pid, c_tok) not in seen_text_ckts:
                    seen_text_ckts.add((pid, c_tok))
                    plan_text_circuits.append(
                        {"panel_id": pid, "circuit_no": c_tok, "raw_text": raw_t, "pos": [tx, ty]}
                    )
                    matched_panel_tag = True
        if not matched_panel_tag:
            for m_ck in _EXPLICIT_CKT_TAG_RE.finditer(raw_t):
                c_tok = _norm_ckt_token(m_ck.group(1))
                if c_tok and ("", c_tok) not in seen_text_ckts:
                    seen_text_ckts.add(("", c_tok))
                    plan_text_circuits.append(
                        {"panel_id": "", "circuit_no": c_tok, "raw_text": raw_t, "pos": [tx, ty]}
                    )

    # 3. Map plan dispositions by circuit and collect linked/unlinked symbol layers
    flags: list[dict[str, Any]] = []
    flag_geoms: dict[str, list[Any]] = {}
    defects: list[DefectItem] = []
    flag_seq = 0

    def _add_flag(
        *,
        code: str,
        severity: str,
        message: str,
        sub_code: str = "",
        panel_id: str = "",
        circuit_no: str = "",
        electrical_system: str = "",
        layer_or_class: str = "",
        schedule_id: str = "",
        plan_count: int | None = None,
        schedule_count: int | None = None,
        position_raw: list[float] | None = None,
        bbox_raw: list[float] | None = None,
        geoms: list[Any] | None = None,
        extra_metrics: dict[str, Any] | None = None,
    ) -> None:
        nonlocal flag_seq
        flag_seq += 1
        fid = f"QA_{flag_seq:03d}"
        rec: dict[str, Any] = {
            "flag_id": fid,
            "code": code,
            "sub_code": sub_code,
            "severity": severity,
            "panel_id": panel_id,
            "circuit_no": circuit_no,
            "electrical_system": electrical_system,
            "layer_or_class": layer_or_class,
            "schedule_id": schedule_id,
            "plan_count": plan_count,
            "schedule_count": schedule_count,
            "added_measured_length_m": 0.0,
            "position_raw": [round(float(position_raw[0]), 4), round(float(position_raw[1]), 4)] if position_raw else None,
            "bbox_raw": [round(float(v), 4) for v in bbox_raw] if (bbox_raw and len(bbox_raw) == 4) else None,
            "message": message,
            "proof_image": "",
        }
        flags.append(rec)
        if geoms:
            flag_geoms[fid] = [g for g in geoms if g is not None and not g.is_empty]
        elif position_raw:
            flag_geoms[fid] = [Point(float(position_raw[0]), float(position_raw[1]))]
        metrics = {
            "flag_id": fid,
            "sub_code": sub_code,
            "panel_id": panel_id,
            "circuit_no": circuit_no,
            "electrical_system": electrical_system,
            "schedule_id": schedule_id,
            "added_measured_length_m": 0.0,
        }
        if plan_count is not None:
            metrics["plan_count"] = plan_count
        if schedule_count is not None:
            metrics["schedule_count"] = schedule_count
        if extra_metrics:
            metrics.update(extra_metrics)
        defects.append(
            DefectItem(
                code=sub_code or code,
                severity=severity,  # type: ignore[arg-type]
                category="ELECTRICAL_QA",
                message=message,
                layer_or_class=layer_or_class or schedule_id,
                metrics=metrics,
            )
        )

    def _lookup_db_circuit(norm_panel: str, norm_ckt: str) -> dict[str, Any] | None:
        if norm_panel and (norm_panel, norm_ckt) in db_by_panel_ckt:
            return db_by_panel_ckt[(norm_panel, norm_ckt)]
        cands = db_by_ckt.get(norm_ckt, [])
        if len(cands) == 1 and (not norm_panel or not cands[0]["norm_panel"] or cands[0]["norm_panel"] == norm_panel):
            return cands[0]
        if norm_panel:
            for c in cands:
                if c["norm_panel"] == norm_panel:
                    return c
        return None

    matched_db_keys: set[tuple[str, str]] = set()
    linked_symbol_layers: set[str] = set()
    fixture_layers_by_circuit: dict[tuple[str, str], list[str]] = defaultdict(list)
    drop_layers_by_circuit: dict[tuple[str, str], list[str]] = defaultdict(list)
    panel_linked_fixture_ckts: set[tuple[str, str]] = set()
    panel_linked_drop_ckts: set[tuple[str, str]] = set()
    all_drawn_circuit_geoms: list[Any] = []
    circuit_wire_layers: list[tuple[str, dict[str, Any], list[Any]]] = []

    # Pass 1: Collect explicit linked fixture/drop/riser layers first so panel-qualified links
    # take precedence regardless of dictionary key sort order.
    for _lname, cfg in sorted(dispositions.items()):
        if not isinstance(cfg, dict) or str(cfg.get("status", "")).upper() != "MAPPED":
            continue
        pid = _norm_ckt_token(str(cfg.get("panel_id") or ""))
        cno = _norm_ckt_token(str(cfg.get("circuit_no") or ""))
        for ldrop in cfg.get("linked_drop_layers") or []:
            ld_str = str(ldrop)
            linked_symbol_layers.add(ld_str)
            if cno:
                drop_layers_by_circuit[(pid, cno)].append(ld_str)
                if pid:
                    panel_linked_drop_ckts.add((ld_str, cno))
        for lfix in cfg.get("linked_fixture_layers") or []:
            lf_str = str(lfix)
            linked_symbol_layers.add(lf_str)
            if cno:
                fixture_layers_by_circuit[(pid, cno)].append(lf_str)
                if pid:
                    panel_linked_fixture_ckts.add((lf_str, cno))
        for lris in cfg.get("linked_riser_layers") or []:
            linked_symbol_layers.add(str(lris))

    # Pass 2: Index direct symbol/drop/wire layers without polluting ("", cno) for layers
    # already linked by a panel-qualified circuit disposition.
    for lname, cfg in sorted(dispositions.items()):
        if not isinstance(cfg, dict):
            continue
        status = str(cfg.get("status", "")).upper()
        mode = str(cfg.get("measurement_mode", "")).strip()
        if status != "MAPPED":
            continue
        pid = _norm_ckt_token(str(cfg.get("panel_id") or ""))
        cno = _norm_ckt_token(str(cfg.get("circuit_no") or ""))
        if mode in ("entity_count", "block_count") and cno:
            linked_symbol_layers.add(lname)
            if pid or (lname, cno) not in panel_linked_fixture_ckts:
                fixture_layers_by_circuit[(pid, cno)].append(lname)
        elif mode == "electrical_device_drop" and cno:
            linked_symbol_layers.add(lname)
            if pid or (lname, cno) not in panel_linked_drop_ckts:
                drop_layers_by_circuit[(pid, cno)].append(lname)
        if mode == "electrical_circuit_wire" or (mode == "raw_length" and cno):
            l_lines = [
                it.geom
                for it in items_by_layer.get(lname, [])
                if it.geom is not None and not it.geom.is_empty and it.geom_kind in ("curve_or_line", "open_poly", "closed_poly")
            ]
            all_drawn_circuit_geoms.extend(l_lines)
            circuit_wire_layers.append((lname, cfg, l_lines))

    def _discrete_symbol_geoms(lname: str, cfg: dict[str, Any] | None = None) -> list[Any]:
        brefs = brefs_by_layer.get(lname, [])
        if brefs:
            bfilt = (cfg or {}).get("block_filter")
            return [
                br.geom
                for br in brefs
                if br.geom is not None and (not bfilt or (br.effective_block_name or br.block_name) in bfilt)
            ]
        l_its = items_by_layer.get(lname, [])
        closed_its = [it.geom for it in l_its if it.geom is not None and not it.geom.is_empty and it.geom_kind in ("closed_poly", "hatch")]
        if closed_its:
            return closed_its
        return [it.geom for it in l_its if it.geom is not None and not it.geom.is_empty]

    # --- CHECK 1: UNMATCHED_PLAN_CIRCUIT (from mapped dispositions + plan circuit callout texts) ---
    reported_unmatched: set[tuple[str, str]] = set()
    for lname, cfg, l_lines in circuit_wire_layers:
        pid = _norm_ckt_token(str(cfg.get("panel_id") or ""))
        cno = _norm_ckt_token(str(cfg.get("circuit_no") or ""))
        if not cno:
            continue
        db_match = _lookup_db_circuit(pid, cno)
        if db_match is not None:
            matched_db_keys.add((db_match["norm_panel"], db_match["norm_circuit"]))
        else:
            ukey = (pid, cno)
            if ukey not in reported_unmatched:
                reported_unmatched.add(ukey)
                pos = _geom_centroid_raw(l_lines[0]) if l_lines else None
                b_all = [g.bounds for g in l_lines]
                bbox_r = [min(b[0] for b in b_all), min(b[1] for b in b_all), max(b[2] for b in b_all), max(b[3] for b in b_all)] if b_all else None
                _add_flag(
                    code="UNMATCHED_PLAN_CIRCUIT",
                    severity="HIGH",
                    panel_id=pid,
                    circuit_no=cno,
                    layer_or_class=lname,
                    position_raw=list(pos) if pos else None,
                    bbox_raw=bbox_r,
                    geoms=l_lines[:30],
                    message=(
                        f"Plan circuit '{(pid + '/' if pid else '') + cno}' on layer '{lname}' is missing from the DB load schedule."
                    ),
                )

    for ptc in plan_text_circuits:
        pid = ptc["panel_id"]
        cno = ptc["circuit_no"]
        db_match = _lookup_db_circuit(pid, cno)
        if db_match is not None:
            matched_db_keys.add((db_match["norm_panel"], db_match["norm_circuit"]))
        else:
            ukey = (pid, cno)
            if ukey not in reported_unmatched:
                reported_unmatched.add(ukey)
                _add_flag(
                    code="UNMATCHED_PLAN_CIRCUIT",
                    severity="HIGH",
                    panel_id=pid,
                    circuit_no=cno,
                    position_raw=ptc["pos"],
                    message=(
                        f"Plan circuit callout '{ptc['raw_text']}' ({(pid + '/' if pid else '') + cno}) "
                        "does not match any circuit in the parsed DB load schedule."
                    ),
                )

    # Compute fallback plan center for schedule-only missing circuits without a DB panel anchor on the plan
    all_scope_bounds = [
        it.geom.bounds
        for l_its in items_by_layer.values()
        for it in l_its
        if it.geom is not None and not it.geom.is_empty
    ]
    if all_scope_bounds:
        plan_minx = min(b[0] for b in all_scope_bounds)
        plan_miny = min(b[1] for b in all_scope_bounds)
        plan_maxx = max(b[2] for b in all_scope_bounds)
        plan_maxy = max(b[3] for b in all_scope_bounds)
    else:
        plan_minx, plan_miny, plan_maxx, plan_maxy = 0.0, 0.0, 100.0, 100.0

    # --- CHECK 2: MISSING_PLAN_CIRCUIT (active non-SPARE DB circuits absent from plan) ---
    missing_idx = 0
    for rec in db_circuits_active:
        dkey = (rec["norm_panel"], rec["norm_circuit"])
        if dkey in matched_db_keys:
            continue
        p_anchors = db_panel_positions.get(rec["norm_panel"]) or []
        if p_anchors:
            px, py = p_anchors[0]
            pos = [px, py + missing_idx * max(1.0, (plan_maxy - plan_miny) * 0.03)]
        else:
            pos = [
                plan_minx + (plan_maxx - plan_minx) * 0.08,
                plan_maxy - (plan_maxy - plan_miny) * (0.08 + 0.05 * (missing_idx % 8)),
            ]
        missing_idx += 1
        _add_flag(
            code="MISSING_PLAN_CIRCUIT",
            severity="HIGH",
            panel_id=str(rec.get("panel_id") or ""),
            circuit_no=str(rec.get("circuit_no") or ""),
            electrical_system=str(rec.get("electrical_system") or ""),
            schedule_id=str(rec.get("schedule_id") or ""),
            position_raw=pos,
            message=(
                f"Active DB circuit '{rec.get('panel_id')}/{rec.get('circuit_no')}' "
                f"(schedule '{rec.get('schedule_id')}') was not found on the electrical plan."
            ),
        )

    # --- CHECK 3: CIRCUIT_POINT_COUNT_MISMATCH (plan discrete count vs DB schedule Points column) ---
    checked_point_ckts: set[tuple[str, str]] = set()
    for rec in db_circuits_active:
        sched_pts = rec.get("points_count")
        if sched_pts is None:
            continue
        dkey = (rec["norm_panel"], rec["norm_circuit"])
        if dkey not in matched_db_keys or dkey in checked_point_ckts:
            continue
        checked_point_ckts.add(dkey)

        is_unique_ckt = len(db_by_ckt.get(rec["norm_circuit"], [])) == 1
        cand_layers = list(dict.fromkeys(fixture_layers_by_circuit.get(dkey, [])))
        if not cand_layers and is_unique_ckt:
            cand_layers = list(dict.fromkeys(fixture_layers_by_circuit.get(("", rec["norm_circuit"]), [])))
        if not cand_layers:
            cand_layers = list(dict.fromkeys(drop_layers_by_circuit.get(dkey, [])))
            if not cand_layers and is_unique_ckt:
                cand_layers = list(dict.fromkeys(drop_layers_by_circuit.get(("", rec["norm_circuit"]), [])))
        if not cand_layers:
            continue

        counted_geoms: list[Any] = []
        for cl in cand_layers:
            counted_geoms.extend(_discrete_symbol_geoms(cl, dispositions.get(cl)))
        plan_cnt = len(counted_geoms)
        if plan_cnt != int(sched_pts):
            b_all = [g.bounds for g in counted_geoms]
            bbox_r = [min(b[0] for b in b_all), min(b[1] for b in b_all), max(b[2] for b in b_all), max(b[3] for b in b_all)] if b_all else None
            pos = [(bbox_r[0] + bbox_r[2]) * 0.5, (bbox_r[1] + bbox_r[3]) * 0.5] if bbox_r else None
            delta = plan_cnt - int(sched_pts)
            _add_flag(
                code="CIRCUIT_POINT_COUNT_MISMATCH",
                severity="HIGH",
                panel_id=str(rec.get("panel_id") or ""),
                circuit_no=str(rec.get("circuit_no") or ""),
                electrical_system=str(rec.get("electrical_system") or ""),
                layer_or_class=",".join(cand_layers),
                schedule_id=str(rec.get("schedule_id") or ""),
                plan_count=plan_cnt,
                schedule_count=int(sched_pts),
                position_raw=pos,
                bbox_raw=bbox_r,
                geoms=counted_geoms[:40],
                extra_metrics={"delta": delta},
                message=(
                    f"Circuit '{rec.get('panel_id')}/{rec.get('circuit_no')}' has {plan_cnt} discrete point(s) on plan "
                    f"vs {sched_pts} point(s) in DB schedule '{rec.get('schedule_id')}' (delta {delta:+d})."
                ),
            )

    # --- CHECK 4: UNASSIGNED_SYMBOL (unlinked/orphan electrical fixture or switch symbols) ---
    orphan_dist_m = float((mapping or {}).get("orphan_symbol_distance_m", 2.5) or 2.5)
    orphan_dist_raw = orphan_dist_m / max(scope_unit_scale, 1e-9)

    for lname, cfg in sorted(dispositions.items()):
        if not isinstance(cfg, dict):
            continue
        status = str(cfg.get("status", "")).upper()
        mode = str(cfg.get("measurement_mode", "")).strip()
        is_explicit_unassigned = bool(cfg.get("unassigned_symbol_layer", False))
        is_elec_disc = str(cfg.get("discipline", "")).strip().lower() in ("electrical", "كهرباء", "أعمال كهربائية")

        # 4A. Explicitly flagged OR DEFERRED electrical symbol layer OR MAPPED unlinked electrical symbol layer
        if is_explicit_unassigned or (
            status == "DEFERRED" and _is_electrical_symbol_layer_name(lname)
        ) or (
            status == "MAPPED"
            and mode in ("entity_count", "block_count", "electrical_device_drop")
            and (is_elec_disc or _is_electrical_symbol_layer_name(lname))
            and lname not in linked_symbol_layers
            and not str(cfg.get("circuit_no") or "").strip()
            and not str(cfg.get("schedule_ref") or "").strip()
            and not re.search(r"(?:riser|panel|db|smdb|mdb)", lname, re.IGNORECASE)
        ):
            sym_geoms = _discrete_symbol_geoms(lname, cfg)
            if sym_geoms:
                b_all = [g.bounds for g in sym_geoms]
                bbox_r = [min(b[0] for b in b_all), min(b[1] for b in b_all), max(b[2] for b in b_all), max(b[3] for b in b_all)]
                pos = [(bbox_r[0] + bbox_r[2]) * 0.5, (bbox_r[1] + bbox_r[3]) * 0.5]
                _add_flag(
                    code="UNASSIGNED_SYMBOL",
                    severity="MEDIUM",
                    layer_or_class=lname,
                    plan_count=len(sym_geoms),
                    position_raw=pos,
                    bbox_raw=bbox_r,
                    geoms=sym_geoms[:40],
                    message=(
                        f"Found {len(sym_geoms)} unassigned discrete electrical symbol(s) on layer '{lname}' "
                        "with no circuit assignment."
                    ),
                )
        # 4B. Geometrically isolated orphan symbols on a mapped fixture count layer far from all drawn circuit runs
        elif (
            status == "MAPPED"
            and mode in ("entity_count", "block_count")
            and (is_elec_disc or _is_electrical_symbol_layer_name(lname))
            and all_drawn_circuit_geoms
            and not bool(cfg.get("skip_orphan_distance_check", False))
        ):
            sym_geoms = _discrete_symbol_geoms(lname, cfg)
            orphans: list[Any] = []
            for sg in sym_geoms:
                min_d = min(sg.distance(lg) for lg in all_drawn_circuit_geoms)
                if min_d > orphan_dist_raw:
                    orphans.append(sg)
            if orphans:
                b_all = [g.bounds for g in orphans]
                bbox_r = [min(b[0] for b in b_all), min(b[1] for b in b_all), max(b[2] for b in b_all), max(b[3] for b in b_all)]
                pos = [(bbox_r[0] + bbox_r[2]) * 0.5, (bbox_r[1] + bbox_r[3]) * 0.5]
                _add_flag(
                    code="UNASSIGNED_SYMBOL",
                    severity="MEDIUM",
                    panel_id=str(cfg.get("panel_id") or ""),
                    circuit_no=str(cfg.get("circuit_no") or ""),
                    layer_or_class=lname,
                    plan_count=len(orphans),
                    position_raw=pos,
                    bbox_raw=bbox_r,
                    geoms=orphans[:40],
                    message=(
                        f"Found {len(orphans)} isolated orphan symbol(s) on layer '{lname}' "
                        f"more than {orphan_dist_m:.2f} m away from any drawn circuit path."
                    ),
                )

    # --- CHECK 5: INCOMPLETE_OR_ESTIMATED_ROUTE (HOMERUN_NOT_DRAWN & BROKEN_DRAWN_ROUTE; STRICT FLAG ONLY, 0.00 m ADDED) ---
    db_conn_tol_m = float((mapping or {}).get("db_connection_tolerance_m", 2.5) or 2.5)
    db_conn_tol_raw = db_conn_tol_m / max(scope_unit_scale, 1e-9)
    route_gap_tol_m = float((mapping or {}).get("route_gap_tolerance_m", 0.35) or 0.35)
    route_gap_tol_raw = route_gap_tol_m / max(scope_unit_scale, 1e-9)
    hr_near_raw = 2.0 / max(scope_unit_scale, 1e-9)

    for lname, cfg, l_lines in circuit_wire_layers:
        if not l_lines:
            continue
        pid = _norm_ckt_token(str(cfg.get("panel_id") or ""))
        cno = _norm_ckt_token(str(cfg.get("circuit_no") or ""))
        db_match = _lookup_db_circuit(pid, cno) if cno else None
        eff_panel = pid or (db_match["norm_panel"] if db_match else "")
        eff_sys = str(cfg.get("electrical_system") or (db_match.get("electrical_system") if db_match else "") or "")
        open_eps = _extract_open_endpoints(l_lines, tol_raw=route_gap_tol_raw)

        # 5A. Schematic homerun arrow / missing drawn path back to DB (LOCKED: HOMERUN_NOT_DRAWN, 0.00 m added!)
        explicit_hr = bool(cfg.get("homerun_not_drawn", False))
        near_hr_text: tuple[float, float, str] | None = None
        hr_ep: tuple[float, float] | None = None
        for ep in open_eps:
            for hx, hy, htxt in homerun_text_pts:
                if math.hypot(ep[0] - hx, ep[1] - hy) <= hr_near_raw:
                    near_hr_text = (hx, hy, htxt)
                    hr_ep = ep
                    break
            if near_hr_text is not None:
                break

        panel_disconnected = False
        panel_dist_m: float | None = None
        panel_pts = db_panel_positions.get(eff_panel, []) if eff_panel else []
        if panel_pts:
            p_pt = Point(panel_pts[0][0], panel_pts[0][1])
            min_d_raw = min(g.distance(p_pt) for g in l_lines)
            if min_d_raw > db_conn_tol_raw:
                panel_disconnected = True
                panel_dist_m = round(min_d_raw * scope_unit_scale, 2)
                if hr_ep is None and open_eps:
                    hr_ep = min(open_eps, key=lambda ep: math.hypot(ep[0] - p_pt.x, ep[1] - p_pt.y))

        if explicit_hr or near_hr_text is not None or panel_disconnected:
            anchor_pt = hr_ep or _geom_centroid_raw(l_lines[0])
            reason_bits: list[str] = []
            if near_hr_text is not None:
                reason_bits.append(f"schematic homerun tag '{near_hr_text[2]}'")
            if panel_disconnected and panel_dist_m is not None:
                reason_bits.append(f"drawn path stops {panel_dist_m:.2f} m short of DB '{eff_panel}'")
            if explicit_hr and not reason_bits:
                reason_bits.append("marked as schematic homerun not drawn")
            reason_str = "; ".join(reason_bits)
            _add_flag(
                code="INCOMPLETE_OR_ESTIMATED_ROUTE",
                sub_code="HOMERUN_NOT_DRAWN",
                severity="HIGH",
                panel_id=eff_panel,
                circuit_no=cno,
                electrical_system=eff_sys,
                layer_or_class=lname,
                position_raw=list(anchor_pt) if anchor_pt else None,
                geoms=[Point(anchor_pt[0], anchor_pt[1])] + l_lines[:10] if anchor_pt else l_lines[:10],
                extra_metrics={"db_gap_m": panel_dist_m, "homerun_policy": "STRICT_FLAG_ONLY"},
                message=(
                    f"HOMERUN_NOT_DRAWN on circuit '{(eff_panel + '/' if eff_panel else '') + (cno or lname)}' ({reason_str}). "
                    "0.00 m added to measured quantities (drawn runs only)."
                ),
            )

        # 5B. Disconnected broken drawn route within the same circuit layer
        if len(l_lines) >= 2 and not bool(cfg.get("allow_disconnected_branches", False)):
            # Include any linked fixture symbols so conduits stopping at opposite edges of a luminaire stay connected
            bridge_syms: list[Any] = []
            for fl in (
                fixture_layers_by_circuit.get((eff_panel, cno), [])
                + fixture_layers_by_circuit.get(("", cno), [])
                + drop_layers_by_circuit.get((eff_panel, cno), [])
                + drop_layers_by_circuit.get(("", cno), [])
            ):
                bridge_syms.extend(_discrete_symbol_geoms(fl, dispositions.get(fl)))

            n_seg = len(l_lines)
            par = list(range(n_seg))

            def _ufind(x: int, _p: list[int] = par) -> int:
                while _p[x] != x:
                    _p[x] = _p[_p[x]]
                    x = _p[x]
                return x

            for i in range(n_seg):
                for j in range(i + 1, n_seg):
                    if _ufind(i) == _ufind(j):
                        continue
                    if l_lines[i].distance(l_lines[j]) <= route_gap_tol_raw:
                        par[_ufind(j)] = _ufind(i)
            # Bridge through fixture symbols
            sym_tol_raw = max(route_gap_tol_raw, 0.60 / max(scope_unit_scale, 1e-9))
            for sg in bridge_syms:
                touching = [idx for idx, lg in enumerate(l_lines) if lg.distance(sg) <= sym_tol_raw]
                for t_idx in touching[1:]:
                    par[_ufind(t_idx)] = _ufind(touching[0])

            comps: dict[int, list[int]] = defaultdict(list)
            for idx in range(n_seg):
                comps[_ufind(idx)].append(idx)
            if len(comps) >= 2:
                comp_list = list(comps.values())
                best_gap_raw = float("inf")
                best_pair_pts: tuple[tuple[float, float], tuple[float, float]] | None = None
                for ci in range(len(comp_list)):
                    for cj in range(ci + 1, len(comp_list)):
                        for si in comp_list[ci]:
                            ci_c = _geom_centroid_raw(l_lines[si])
                            for sj in comp_list[cj]:
                                d_raw = float(l_lines[si].distance(l_lines[sj]))
                                if d_raw < best_gap_raw:
                                    best_gap_raw = d_raw
                                    cj_c = _geom_centroid_raw(l_lines[sj])
                                    if ci_c and cj_c:
                                        best_pair_pts = (ci_c, cj_c)
                gap_m = round(best_gap_raw * scope_unit_scale, 3)
                if gap_m > route_gap_tol_m:
                    mid_pt = (
                        [(best_pair_pts[0][0] + best_pair_pts[1][0]) * 0.5, (best_pair_pts[0][1] + best_pair_pts[1][1]) * 0.5]
                        if best_pair_pts
                        else None
                    )
                    gap_geoms = [LineString([best_pair_pts[0], best_pair_pts[1]])] if best_pair_pts else l_lines[:10]
                    _add_flag(
                        code="INCOMPLETE_OR_ESTIMATED_ROUTE",
                        sub_code="BROKEN_DRAWN_ROUTE",
                        severity="MEDIUM",
                        panel_id=eff_panel,
                        circuit_no=cno,
                        electrical_system=eff_sys,
                        layer_or_class=lname,
                        position_raw=mid_pt,
                        geoms=gap_geoms,
                        extra_metrics={"gap_m": gap_m, "disconnected_components": len(comps)},
                        message=(
                            f"BROKEN_DRAWN_ROUTE on circuit '{(eff_panel + '/' if eff_panel else '') + (cno or lname)}': "
                            f"{len(comps)} disconnected segments separated by {gap_m:.2f} m (0.00 m added to measured quantities)."
                        ),
                    )

    by_code: dict[str, int] = {
        "UNMATCHED_PLAN_CIRCUIT": 0,
        "MISSING_PLAN_CIRCUIT": 0,
        "CIRCUIT_POINT_COUNT_MISMATCH": 0,
        "UNASSIGNED_SYMBOL": 0,
        "INCOMPLETE_OR_ESTIMATED_ROUTE": 0,
    }
    hr_cnt = 0
    broken_cnt = 0
    for fl in flags:
        by_code[fl["code"]] = by_code.get(fl["code"], 0) + 1
        if fl["sub_code"] == "HOMERUN_NOT_DRAWN":
            hr_cnt += 1
        elif fl["sub_code"] == "BROKEN_DRAWN_ROUTE":
            broken_cnt += 1

    qa_report = {
        "active": True,
        "summary": {
            "matched_circuits": len(matched_db_keys),
            "db_active_circuits": len(db_circuits_active),
            "db_spare_circuits": db_spare_count,
            "plan_circuits_seen": len({(k[0], k[1]) for k in matched_db_keys} | reported_unmatched),
            "total_flags": len(flags),
            "by_code": by_code,
            "homerun_not_drawn_count": hr_cnt,
            "broken_drawn_route_count": broken_cnt,
            "added_estimated_route_m": 0.0,
        },
        "flags": flags,
        "proof_images": [],
    }
    return qa_report, flag_geoms, defects
