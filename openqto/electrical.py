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
    "edb",
    "ndb",
    "emdb",
    "ldb",
    "cbs",
    "panelboard",
    "switchboard",
    "distribution",
    "circuit",
    "ckt",
    "cct",
    "breaker",
    "rcbo",
    "isolator",
    "feeder",
    "cable",
    "wire",
    "conductor",
    "conduit",
    "mcb",
    "mccb",
    "phase",
    "watt",
    "kw",
    "kva",
    "amp",
    "amps",
    "load",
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

_GENERIC_NON_STRICT_DB_KEYWORDS: frozenset[str] = frozenset({"panel", "load", "distribution", "لوحة", "لوحه"})
_NON_ELECTRICAL_SCHED_TITLE_RE = re.compile(
    r"(?:\b(?:precast|structural|concrete|rebar|reinforcement|footing|column|beam|slab|foundation|"
    r"curtain[\s\-]*wall|cladding|glazing|door|window|finish(?:es)?|room|furniture|acoustic|"
    r"gypsum|drywall|hvac|chiller|duct|plumbing|sanitary|drainage)\b)",
    re.IGNORECASE,
)

PANEL_ID_RE = re.compile(
    r"\b("
    r"(?:EM|E|N|L|P|S|M|CB)[\-_](?:L?DB|LP|PP|PNL)(?:[\-_][A-Z0-9]+)*"
    r"|(?:S?MDB|MSB|EMDB|ELDB|EMLP|EDB|NDB|NLDB|CBS|CB[\-_]?DB|LDB|DB|LP|PP|MCC|PNL|PANEL)[\-_]?[A-Z0-9]+(?:[\-_][A-Z0-9]+)*"
    r")\b",
    re.IGNORECASE,
)

# Ambiguous / placeholder / non-circuit tokens
SPARE_ROW_RE = re.compile(
    r"^\s*(?:spare(?:\s+way)?|future(?:\s+load)?|blank|space|empty|unused|احتياطي|فارغ|مستقبلي|---|-)\s*$",
    re.IGNORECASE,
)
DB_SUMMARY_ROW_RE = re.compile(
    r"^\s*(?:total(?:\s+connected\s+load)?\b|grand\s+total\b|connected\s+load\b|tcl\s*=|"
    r"demand\b|diversity\b|\d+(?:\.\d+)?\s*k?w\s*\((?:sum|win|max)\)|الإجمالي|الاجمالي|المجموع)",
    re.IGNORECASE,
)
BARE_MM2_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(?:mm2|mm²|مم2|مم²|sq\.?\s*mm)\s*$", re.IGNORECASE)
HEADER_SINGLE_CORE_RE = re.compile(r"(?:\bwire\b|\bcu/pvc\b|\bthhn\b|\bthwn\b|\b1\s*c\b|سلك|أسلاك|اسلاك)", re.IGNORECASE)
HEADER_MULTICORE_RE = re.compile(r"(?:\bcable\b|\bxlpe\b|\bswa\b|\barmou?red\b|\bmulti[\s\-]*core\b|كابل)", re.IGNORECASE)
SELF_CONTAINED_EMERGENCY_RE = re.compile(
    r"(?:self[\s\-_]*contained|integral[\s\-_]*battery|internal[\s\-_]*battery|battery[\s\-_]*pack|"
    r"autonomous[\s\-_]*emerg|\b[123]\s*h(?:r|rs|our|ours)?\.?\s*battery|"
    r"بطاري(?:ة|ه)\s*مدمج(?:ة|ه)|بطاري(?:ة|ه)\s*ذاتي(?:ة|ه)|شحن\s*ذاتي)",
    re.IGNORECASE,
)
_EXPLICIT_QTY_PREFIX_RE = re.compile(
    r"(?<![\d.])(\d+)\s*(?:nos?\.?|pcs?\.?|pts?\.?|fixtures?|fittings?|luminaires?|units?|sets?|كشاف(?:ات)?|وحد(?:ة|ات|ه)|نقط(?:ة|ه)|نقاط)(?![a-zA-Z])",
    re.IGNORECASE,
)
_COMPOUND_LUM_TERM_3F_RE = re.compile(
    r"(?<![\d.])(\d+)\s*[xX×*]\s*(\d+)\s*[xX×*]\s*(\d+(?:\.\d+)?)(?![\d.])"
    r"(?:\s*(?:w|watts?|va)\b|(?!\s*(?:mm2|mm²|mm|cm|m|ft|in|inch|inches|a|amp|amps|v|kv|hz|lm|k)\b)(?![a-zA-Z]))",
    re.IGNORECASE,
)
_COMPOUND_LUM_TERM_2F_RE = re.compile(
    r"(?<![xX×*] )(?<![\d.xX×*])(\d+)\s*[xX×*]\s*(\d+(?:\.\d+)?)(?![\d.])\s*(?:w|watts?|va)\b",
    re.IGNORECASE,
)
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
    r"(?:\b\d+\s*[xX×*]\s*1\s*C\b|\b\d+\s*[xX×*]\s*\(\s*1\s*(?:[xX×*]|C\s*[xX×*\-\s]*)\s*\d+|\bsingle[\s\-]*core\b|\b1\s*C\b|"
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
    r"(\d+)\s*[xX×*]\s*\(\s*1\s*(?:[xX×*]|C\s*(?:[xX×*\-\s]+)?)\s*(\d+(?:\.\d+)?)\s*(?:mm2|mm²|مم2|مم²|sq\.?\s*mm)?\s*\)",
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
    r"(\d+)\s*(?:[xX×*]|C\s*[xX×*\-\s]*)\s*(\d+(?:\.\d+)?)\s*(?:mm2|mm²|مم2|مم²|sq\.?\s*mm)?\s*\+\s*(\d+)\s*(?:[xX×*]|C\s*[xX×*\-\s]*)\s*(\d+(?:\.\d+)?)\s*(?:mm2|mm²|مم2|مم²|sq\.?\s*mm)",
    re.IGNORECASE,
)

# CPC / Earth suffix separator (require explicit x/C separator when optional core count is present so "35mm2" never splits into "3x5")
_CPC_KW_STR = r"(?:(?<![A-Za-z])(?:cpc|ecc|earth|pe|gnd|e)(?![A-Za-z])|أرضي|ارضي|تأريض|تاريض)"
_CPC_COUNT_SIZE_RE_STR = (
    r"(?<!\d)(?:(\d+)\s*(?:[xX×*]\s*(?:\(\s*1\s*(?:[xX×*]|C\s*(?:[xX×*\-\s]+)?)\s*|1\s*C\s*[xX×*\-\s]*)?|C\s*[xX×*\-\s]*))?"
    r"(\d+(?:\.\d+)?)(?!\s*mm(?!\s*(?:2|²))\b)\s*(?:mm2|mm²|مم2|مم²|sq\.?\s*mm)?\s*\)?"
)
CPC_SPLIT_RE = re.compile(
    r"^\+\s*(?:" + _CPC_KW_STR + r"\s*[:\-]?\s*)?"
    + _CPC_COUNT_SIZE_RE_STR
    + r"\s*(?:" + _CPC_KW_STR + r")?",
    re.IGNORECASE,
)
CPC_BARE_RE = re.compile(
    r"^\+\s*(?:(\d+)\s*(?:[xX×*]\s*(?:1\s*C\s*)?|C\s*)?)?" + _CPC_KW_STR,
    re.IGNORECASE,
)
CPC_KEYWORD_RE = re.compile(_CPC_KW_STR, re.IGNORECASE)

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
_COL_CIRCUIT = ("circuit", "ckt", "cct", "cir", "way", "feeder", "ref", "رقم الدائرة", "الدائرة", "الدائره", "دائرة", "مغذي")
_COL_PHASE = ("phase", "ph", "فاز", "الطور")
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
_COL_BREAKER = ("breaker", "rcbo", "mcb", "mccb", "rating", "amp", "amps", "cb", "قاطع", "أمبير", "امبير")
_COL_DESC = (
    "load description",
    "description",
    "desc",
    "الوصف",
    "البيان",
    "الخدمة",
    "service",
    "area",
    "zone",
    "load",
    "الحمل",
)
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


def is_self_contained_emergency_fixture(
    *,
    explicit_flag: Any = None,
    description: str = "",
    title: str = "",
    layer_name: str = "",
) -> bool:
    """Detects self-contained integral-battery emergency luminaires (permitted on Normal lighting circuits per SIG-OQ-003)."""
    if bool(explicit_flag):
        return True
    blob = _normalize_spec_text(" ".join(str(x or "") for x in (description, title, layer_name)))
    if not blob:
        return False
    return bool(SELF_CONTAINED_EMERGENCY_RE.search(blob))


def parse_compound_luminaire_count(raw_text: str) -> int | None:
    """Deterministically sums luminaire counts from real-world compound DB expressions like '8 x 1 x 40 + 6 x 1 x 25' -> 14.

    Supports:
    - Explicit quantity prefixes: `8 Nos. 2x18W LED` -> 8
    - 3-factor luminaire notation: `<qty> x <lamps_per_fitting> x <wattage>` (e.g., `8 x 1 x 40 + 6 x 1 x 25` -> 14, `10 x 2 x 18W` -> 10)
    - 2-factor explicit wattage notation: `<qty> x <wattage>W` (e.g., `8 x 40W + 6 x 25W` -> 14, `8x40W` -> 8)
    Strictly rejects standalone luminaire lamp-tube ratings (`2x18W`, `3x14W LED`, `4x18W`, `2x36W`),
    cable specs (`4 x 1 x 2.5mm2`), fixture dimensions (`600x600x40W`, `1200 x 300 x 36W`),
    room/physical dimensions (`3 x 4 x 3 m`, `3 x 1 x 400 mm`), and spare labels.
    """
    s = _normalize_spec_text(raw_text)
    if not s or SPARE_ROW_RE.match(s):
        return None
    if re.search(
        r"(?:(?<![a-z])(?:mm2|mm²|sq\.?\s*mm)\b|\b(?:xlpe|swa|pvc\s+wire|cable|conduit)\b)",
        s,
        re.IGNORECASE,
    ):
        return None

    seg_matches: list[tuple[int, str]] = []
    for part in s.split("+"):
        seg = part.strip()
        if not seg:
            continue
        # 1. Explicit quantity prefix ("8 Nos. 2x18W LED", "6 Fixtures 4x18W") takes precedence over lamp-tube rating
        m_qty = _EXPLICIT_QTY_PREFIX_RE.search(seg)
        if m_qty:
            qty = int(m_qty.group(1))
            if 1 <= qty <= 5000:
                seg_matches.append((qty, "explicit_qty"))
                continue
        # 2. Scan all 3-factor terms first and mask every matched span (including rejected physical dimensions
        # like '600x600x40W' or '1200 x 300 x 36W') so 2-factor matching never consumes their trailing pair.
        masked = list(seg)
        seg_matched_3f = False
        for m3 in _COMPOUND_LUM_TERM_3F_RE.finditer(seg):
            qty = int(m3.group(1))
            lamps = int(m3.group(2))
            watts = float(m3.group(3))
            for pos_i in range(m3.start(), m3.end()):
                masked[pos_i] = " "
            if 1 <= qty <= 5000 and 1 <= lamps <= 24 and 1.0 <= watts <= 5000.0:
                seg_matches.append((qty, "3f"))
                seg_matched_3f = True
        if seg_matched_3f:
            continue
        # 3. 2-factor "<N> x <W>W" match on unmasked remainder
        rem_seg = "".join(masked)
        m2 = _COMPOUND_LUM_TERM_2F_RE.search(rem_seg)
        if m2:
            qty = int(m2.group(1))
            watts = float(m2.group(2))
            if 1 <= qty <= 5000 and 1.0 <= watts <= 5000.0:
                seg_matches.append((qty, "2f"))
                continue

    if not seg_matches:
        return None
    # Never interpret a single standalone 1..4 lamp-tube luminaire rating ("2x18W", "3x14W LED", "4x18W", "2x36W")
    # as a circuit fixture quantity count.
    if len(seg_matches) == 1 and seg_matches[0][1] == "2f" and seg_matches[0][0] <= 4:
        return None
    total = sum(q for q, _k in seg_matches)
    return total if total > 0 else None


def classify_electrical_system(
    *,
    explicit_system: Any = None,
    panel_id: str = "",
    circuit_no: str = "",
    description: str = "",
    layer_name: str = "",
    title: str = "",
    schedule_title: str = "",
    self_contained_emergency: bool = False,
) -> dict[str, str]:
    """Deterministically classifies an electrical item into Normal, Emergency, CBS, or Uncategorized.

    Zero silent defaulting to Normal: items without explicit system evidence or with conflicting
    Normal vs. Emergency/CBS markers are strictly returned as 'Uncategorized'.
    Per locked SIG-OQ-003 Decision #4, self-contained battery-pack emergency luminaires fed from a
    Normal circuit/panel do not trigger a false conflict against Normal.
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

    is_self_contained = is_self_contained_emergency_fixture(
        explicit_flag=self_contained_emergency,
        description=description,
        title=title,
        layer_name=layer_name,
    )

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

    # Self-contained battery-pack emergency luminaire fed from a Normal circuit/panel (without EDB/EMDB/CBS panel):
    # Permitted on Normal circuit by rule (SIG-OQ-003 Decision #4).
    if is_self_contained and has_norm and not has_cbs:
        non_fixture_em = [h for h in hits_em if h.startswith(("panel_id:", "circuit_no:", "schedule_title:"))]
        if not non_fixture_em:
            return {
                "system": "Normal",
                "source": "SELF_CONTAINED_ON_NORMAL",
                "evidence": f"Self-contained emergency luminaire permitted on Normal ({', '.join(hits_norm[:2])})",
            }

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
    """Deterministically identifies electrical panel/DB/feeder schedules from title and column headers.

    Requires at least one strictly electrical keyword (never classifying generic structural/architectural
    tables such as 'PRECAST PANEL LOAD SCHEDULE' with 'LOAD (kN)' as ELECTRICAL_DB).
    """
    title_l = str(title or "").lower()
    hdr_blob = " ".join(str(h or "") for h in headers).lower()
    blob = f"{title_l} {hdr_blob}"

    hits = 0
    strict_hits = 0
    for kw in ELECTRICAL_DB_KEYWORDS:
        matched = False
        if kw.isascii():
            if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", blob):
                matched = True
        elif kw in blob:
            matched = True
        if matched:
            hits += 1
            if kw not in _GENERIC_NON_STRICT_DB_KEYWORDS:
                strict_hits += 1

    # Also recognize an explicit electrical panel ID in the schedule title (e.g., "DB-GF-01", "NDB-L1", "EM-DB")
    has_panel_id = bool(PANEL_ID_RE.search(normalize_arabic_indic_digits(str(title or ""))))
    if has_panel_id and not _NON_ELECTRICAL_SCHED_TITLE_RE.search(title_l):
        strict_hits += 1

    # Reject non-electrical structural/architectural schedule titles unless strong electrical columns exist
    if _NON_ELECTRICAL_SCHED_TITLE_RE.search(title_l) and strict_hits < 2:
        return False

    if strict_hits >= 1 and hits >= 2:
        return True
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
    """Splits an explicit trailing CPC/Earth specification (including bare '+ E' / '+ CPC') from the main conductor string."""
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
        elif CPC_KEYWORD_RE.search(norm_hint):
            cpc_count = 1
            cpc_size = None
            cpc_spec = "1xE"

    # Next check trailing inline '+ 1x2.5mm2 CPC' / '+ 35mm2 CPC' / '+ 1x(1x4mm2) E' / '+1x4mm2E' / bare '+ E'
    # Split from the right so reduced-neutral cables ("3x70 + 1x35 mm2 XLPE/SWA/PVC + 1x35mm2 CPC") keep their neutral intact!
    # Require explicit CPC/earth keyword on the trailing term so untagged "+ 1x1C 35mm2" is never silently misclassified as CPC.
    if "+" in spec:
        left, right = spec.rsplit("+", 1)
        left, right = left.strip(), right.strip()
        if CPC_KEYWORD_RE.search(right):
            m_c = CPC_SPLIT_RE.match("+" + right)
            if m_c:
                cpc_count = int(m_c.group(1) or 1)
                cpc_size = float(m_c.group(2))
                cpc_spec = f"{cpc_count}x{cpc_size:g}mm2"
                tail_after = right[m_c.end() - 1 :].strip(" ,;()")
                main_part = left + (f" {tail_after}" if tail_after else "")
            else:
                m_b = CPC_BARE_RE.match("+" + right)
                if m_b:
                    cpc_count = int(m_b.group(1) or 1)
                    cpc_size = None
                    cpc_spec = f"{cpc_count}xE"
                    tail_after = right[m_b.end() - 1 :].strip(" ,;()")
                    main_part = left + (f" {tail_after}" if tail_after else "")

    return main_part.strip(), cpc_spec, cpc_count, cpc_size


_POLE_TOKEN_RE = re.compile(
    r"\b(3p\+n|4p|tpn|3p|tp|1p\+n|1p|2p|sp|dp)\b",
    re.IGNORECASE,
)
_POLE_SLASH_AMBIG_RE = re.compile(
    r"\b(?:3p\+n|4p|tpn|3p|tp|1p\+n|1p|2p|sp|dp)\s*/\s*(?:3p\+n|4p|tpn|3p|tp|1p\+n|1p|2p|sp|dp)\b",
    re.IGNORECASE,
)


def _infer_cores_from_pole_text(text: str) -> int | None:
    """Extracts conductor core count from explicit pole/breaker notation without guessing.

    When a combined '<header> <row>' string contains both a column-header pole and a trailing
    row-specific pole (e.g. 'RCBO 2P (AMPS) 3P 32A'), honors the trailing row pole.
    Rejects slash alternatives like '2P/3P'.
    """
    if not text or _POLE_SLASH_AMBIG_RE.search(text):
        return None
    matches = _POLE_TOKEN_RE.findall(text)
    if not matches:
        return None
    tok = matches[-1].lower()
    if tok in ("3p+n", "4p", "tpn"):
        return 4
    if tok in ("3p", "tp"):
        return 3
    if tok in ("1p+n", "1p", "2p", "sp", "dp"):
        return 2
    return None


def parse_conductor_spec(
    raw_spec: str,
    *,
    conduit_hint: str = "",
    cpc_hint: str = "",
    header_hint: str = "",
    breaker_hint: str = "",
    breaker_header_hint: str = "",
    phase_hint: str = "",
) -> dict[str, Any]:
    """Deterministically classifies an electrical conductor specification into single_core_wire, multicore_cable, or UNPARSED_CONDUCTOR_SPEC.

    Zero silent guessing: ambiguous specs like bare '3x2.5mm2' without single-core or multi-core evidence
    are strictly quarantined as UNPARSED_CONDUCTOR_SPEC.
    When an Excel-exported TPN schedule places an unambiguous wire header (e.g., 'WIRE SIZE (mm2) CU/PVC')
    over a bare size cell ('2.5mm2'), deterministically inherits single_core_wire ONLY when explicit
    phase or breaker pole count evidence is present (zero silent 2-core guessing).
    """
    raw_clean = str(raw_spec or "").strip()
    norm = _normalize_spec_text(raw_clean)
    conduit_clean = _normalize_spec_text(conduit_hint)
    hdr_norm = _normalize_spec_text(header_hint)
    brk_norm = _normalize_spec_text(breaker_hint)
    brk_hdr_norm = _normalize_spec_text(breaker_header_hint)
    ph_norm = _normalize_spec_text(phase_hint).upper()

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
    elif m_rn and has_multi:
        core_count = int(m_rn.group(1)) + int(m_rn.group(3))
        core_size_mm2 = float(m_rn.group(2))
    elif m_nc:
        n_c = int(m_nc.group(1))
        core_size_mm2 = float(m_nc.group(2))
        if n_c == 1:
            core_count = 1
            has_single = True
        else:
            core_count = n_c
            has_multi = True
    elif m_nx:
        core_count = int(m_nx.group(1))
        core_size_mm2 = float(m_nx.group(2))
    elif cpc_size is not None and re.search(r"(?:mm2|mm²|مم2|مم²|sq\.?\s*mm)", norm, re.IGNORECASE):
        # Shared trailing mm2 unit with CPC term (e.g., "2x2.5 + 1x2.5mm2 CPC in 20mm PVC conduit")
        m_nx_shared = re.search(
            r"(?<!\d)(\d+)\s*[xX×*]\s*(\d+(?:\.\d+)?)(?!\s*(?:mm(?!\s*(?:2|²))|cm|m|w|a|v)\b)",
            main_part,
            re.IGNORECASE,
        )
        if m_nx_shared:
            core_count = int(m_nx_shared.group(1))
            core_size_mm2 = float(m_nx_shared.group(2))

    if core_count is None or core_size_mm2 is None or core_count <= 0 or core_size_mm2 <= 0:
        # Header-inherited bare size cell (e.g., cell '2.5mm2' under unambiguous 'WIRE SIZE (mm2) CU/PVC' header)
        # Strictly requires explicit row pole, single-phase hint, or breaker-column pole evidence (zero silent guessing!).
        m_bare = BARE_MM2_SIZE_RE.match(main_part)
        if m_bare and hdr_norm:
            hdr_single = bool(HEADER_SINGLE_CORE_RE.search(hdr_norm))
            hdr_multi = bool(HEADER_MULTICORE_RE.search(hdr_norm))
            if hdr_single and not hdr_multi:
                bare_sz = float(m_bare.group(1))
                if bare_sz > 0:
                    inferred_cores = _infer_cores_from_pole_text(brk_norm)
                    if inferred_cores is None and ph_norm in ("R", "Y", "B", "L1", "L2", "L3", "1PH", "1-PH", "SP"):
                        inferred_cores = 2
                    if inferred_cores is None:
                        inferred_cores = _infer_cores_from_pole_text(brk_hdr_norm)
                    if inferred_cores is not None:
                        if cpc_count > 0 and cpc_size is None:
                            if bare_sz <= 16.0:
                                cpc_size = bare_sz
                                cpc_spec = f"{cpc_count}x{bare_sz:g}mm2 (E)"
                            else:
                                cpc_spec = f"{cpc_count}xE"
                        return {
                            "conductor_spec_raw": f"{raw_clean} ({hdr_norm})" if hdr_norm else raw_clean,
                            "conductor_basis": "single_core_wire",
                            "core_count": inferred_cores,
                            "core_size_mm2": bare_sz,
                            "cpc_spec": cpc_spec,
                            "cpc_core_count": cpc_count,
                            "cpc_size_mm2": cpc_size,
                            "conduit_size": conduit_val,
                            "parse_status": "PARSED",
                            "parse_reason": "",
                            "spec_inherited_from_header": True,
                        }
                    return _quarantine(
                        f"Bare wire size '{raw_clean}' lacks explicit phase (R/Y/B) or breaker pole count (1P/2P/3P/4P/TPN).",
                        conduit_val,
                    )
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
    # Bare '+ E' / '+ CPC' without explicit size: follow IEC 60364-5-54 same-size rule up to 16mm2,
    # and keep size unset for >16mm2 while preserving cpc_core_count = 1.
    if cpc_count > 0 and cpc_size is None:
        if core_size_mm2 <= 16.0:
            cpc_size = core_size_mm2
            cpc_spec = f"{cpc_count}x{core_size_mm2:g}mm2 (E)"
        else:
            cpc_spec = f"{cpc_count}xE"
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
    """Matches column headers using keyword-priority outer loop so exact columns beat earlier generic columns."""
    excl = exclude or set()
    norm_headers = [(h, normalize_arabic_indic_digits(h).lower().strip()) for h in headers if h not in excl]
    for kw in keywords:
        if kw.isascii():
            pat = re.compile(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])")
            for h, hl in norm_headers:
                if pat.search(hl):
                    return h
        else:
            for h, hl in norm_headers:
                if kw in hl:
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
    col_phase = _match_column_key(headers, _COL_PHASE, exclude=used_cols)
    if not col_phase and col_ckt:
        # Data-driven fallback for narrow/rotated PDF 'PHASE' headers merged with adjacent header text
        phase_toks = {"R", "Y", "B", "L1", "L2", "L3"}
        for h in headers:
            if h in used_cols:
                continue
            vals = [str(r.get(h, "") or "").strip().upper() for r in schedule.rows[:15] if isinstance(r, dict) and str(r.get(h, "") or "").strip()]
            if len(vals) >= 2 and sum(1 for v in vals if v in phase_toks) >= max(2, int(len(vals) * 0.6)):
                col_phase = h
                break
    if col_phase:
        used_cols.add(col_phase)
    col_cpc = _match_column_key(headers, _COL_CPC, exclude=used_cols)
    if col_cpc:
        used_cols.add(col_cpc)
    col_conduit = _match_column_key(headers, _COL_CONDUIT, exclude=used_cols)
    if col_conduit:
        used_cols.add(col_conduit)
    # Match col_breaker BEFORE col_cond so headers like 'BREAKER SIZE (A)' never hijack the conductor column!
    col_breaker = _match_column_key(headers, _COL_BREAKER, exclude=used_cols)
    if col_breaker:
        used_cols.add(col_breaker)
    col_cond = _match_column_key(headers, _COL_CONDUCTOR, exclude=used_cols)
    if col_cond:
        used_cols.add(col_cond)
    col_desc = _match_column_key(headers, _COL_DESC, exclude=used_cols)
    if col_desc:
        used_cols.add(col_desc)
    col_points = _match_column_key(headers, _COL_POINTS, exclude=used_cols)

    # Extract fallback panel_id from table title (e.g., "DISTRIBUTION BOARD SCHEDULE - DB-GF-01" or "DB-L1")
    m_title_panel = PANEL_ID_RE.search(normalize_arabic_indic_digits(schedule.title))
    default_panel_id = m_title_panel.group(1).upper() if m_title_panel else (schedule.title.strip()[:32] or schedule.schedule_id)

    circuits: list[dict[str, Any]] = []
    unparsed: list[dict[str, Any]] = []
    last_cir_num = ""

    for r_idx, row in enumerate(schedule.rows, start=1):
        # Validate row column alignment (zero silent column shift)
        if not isinstance(row, dict) or not any(str(v or "").strip() for v in row.values()):
            continue

        raw_desc = str(row.get(col_desc, "") or "").strip() if col_desc else ""
        raw_cond = str(row.get(col_cond, "") or "").strip() if col_cond else ""
        raw_phase = str(row.get(col_phase, "") or "").strip() if col_phase else ""

        # Skip summary / TCL footer rows regardless of which column holds the total label
        row_non_empty = [str(v or "").strip() for v in row.values() if str(v or "").strip()]
        if any(DB_SUMMARY_ROW_RE.match(v) for v in (raw_desc, raw_cond, row_non_empty[0] if row_non_empty else "")):
            continue

        row_panel = str(row.get(col_panel, "") or "").strip() if col_panel else ""
        panel_id = row_panel or default_panel_id

        ckt_no = str(row.get(col_ckt, "") or "").strip() if col_ckt else ""
        if col_phase and raw_phase:
            if ckt_no:
                base_cir = re.sub(r"[\s\-]*(?:R|Y|B|L1|L2|L3)$", "", ckt_no, flags=re.IGNORECASE).strip()
                last_cir_num = base_cir or ckt_no
            elif last_cir_num and raw_phase.upper() in ("R", "Y", "B", "L1", "L2", "L3"):
                ckt_no = last_cir_num
            if ckt_no:
                if re.search(rf"(?:\d|\s|-){re.escape(raw_phase)}$", ckt_no, re.IGNORECASE):
                    ckt_no = re.sub(rf"(\d)({re.escape(raw_phase)})$", r"\1 \2", ckt_no, flags=re.IGNORECASE)
                else:
                    ckt_no = f"{ckt_no} {raw_phase}".strip()
        if not ckt_no:
            # Fallback to first non-empty identifier column if circuit header was unnamed (Col_1)
            for h in headers[:3]:
                val = str(row.get(h, "") or "").strip()
                if val and h not in (col_cond, col_cpc, col_conduit, col_desc, col_breaker):
                    ckt_no = val
                    break
        if not ckt_no:
            ckt_no = f"ROW_{r_idx}"

        # Skip summary / total footer rows in panel schedules
        if DB_SUMMARY_ROW_RE.match(ckt_no):
            continue

        raw_cpc = str(row.get(col_cpc, "") or "").strip() if col_cpc else ""
        raw_conduit = str(row.get(col_conduit, "") or "").strip() if col_conduit else ""
        raw_breaker = str(row.get(col_breaker, "") or "").strip() if col_breaker else ""
        raw_points = str(row.get(col_points, "") or "").strip() if col_points else ""
        pts_count = _parse_points_count(raw_points)
        if pts_count is None and raw_points:
            pts_count = parse_compound_luminaire_count(raw_points)
        if pts_count is None and raw_desc:
            pts_count = parse_compound_luminaire_count(raw_desc)

        sys_cls = classify_electrical_system(
            panel_id=panel_id,
            circuit_no=ckt_no,
            description=raw_desc,
            schedule_title=schedule.title,
        )

        # Handle spare / future ways cleanly (whether marked in description or conductor cell, including '-' wire + SPARE/FUTURE LOAD)
        is_spare_desc = bool(raw_desc) and bool(SPARE_ROW_RE.match(raw_desc))
        is_spare_cond = bool(raw_cond) and bool(SPARE_ROW_RE.match(raw_cond))
        if (not raw_cond and is_spare_desc) or is_spare_cond or (is_spare_desc and raw_cond in ("", "-", "---")):
            circuits.append(
                {
                    "panel_id": panel_id,
                    "circuit_no": ckt_no,
                    "conductor_spec_raw": raw_cond if (raw_cond and raw_cond not in ("-", "---")) else (raw_desc or "SPARE"),
                    "conductor_basis": "SPARE",
                    "core_count": 0,
                    "core_size_mm2": None,
                    "cpc_spec": "",
                    "cpc_core_count": 0,
                    "cpc_size_mm2": None,
                    "conduit_size": raw_conduit,
                    "parse_status": "SPARE",
                    "parse_reason": "Spare / future unused circuit way.",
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

        parsed = parse_conductor_spec(
            raw_cond,
            conduit_hint=raw_conduit,
            cpc_hint=raw_cpc,
            header_hint=col_cond or "",
            breaker_hint=raw_breaker,
            breaker_header_hint=col_breaker or "",
            phase_hint=raw_phase,
        )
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

        # Phase 2B Dual-Mode Legend Anchoring: if --ref supplies a Legend sheet/schedule or texts,
        # extract legend symbol templates and enrich primary flattened-PDF electrical discovery immediately!
        epd = primary.intelligence.electrical_pdf_discovery
        if isinstance(epd, dict) and epd.get("active"):
            from .electrical_pdf import extract_legend_symbol_templates

            ref_texts: list[Any] = []
            try:
                if hasattr(ref_adapter, "extract_entities"):
                    _, _, ref_texts = ref_adapter.extract_entities()
            except Exception:
                ref_texts = []
            ref_tpls = extract_legend_symbol_templates(
                legend_schedules=ref_insp.intelligence.schedules,
                legend_texts=ref_texts,
                ref_view_titles=[v.title for v in ref_insp.views if getattr(v, "title", None)],
                ref_view_types=[str(getattr(v, "view_type", "") or "") for v in ref_insp.views],
            )
            if ref_tpls:
                merged_tpls = dict(epd.get("legend_templates") or {})
                for tk, tv in ref_tpls.items():
                    # Never overwrite an existing verified table-derived template with a plain-text match
                    if tk not in merged_tpls or (
                        merged_tpls[tk].get("source") != "table" and tv.get("source") == "table"
                    ):
                        merged_tpls[tk] = tv
                epd["legend_templates"] = merged_tpls
                matched_clusters = 0
                for cl in epd.get("symbol_clusters") or []:
                    if not isinstance(cl, dict):
                        continue
                    tc = str(cl.get("type_code") or "").strip().upper()
                    if tc and tc in merged_tpls:
                        tpl = merged_tpls[tc]
                        desc = str(tpl.get("description") or "")
                        cl["legend_description"] = desc
                        cl["label"] = f"{tc} - {desc}" if desc else cl.get("label", tc)
                        if tpl.get("electrical_system_hint"):
                            cl["electrical_system_hint"] = str(tpl["electrical_system_hint"])
                        cl["self_contained_emergency"] = bool(tpl.get("self_contained_emergency", False))
                        if tpl.get("is_switch"):
                            cl["is_switch"] = True
                    if not cl.get("is_panel") and bool(cl.get("legend_description")):
                        matched_clusters += 1
                if matched_clusters >= 1:
                    epd["discovery_mode"] = "LEGEND_ANCHORED"
                    for cl in epd.get("symbol_clusters") or []:
                        if isinstance(cl, dict):
                            cl["discovery_mode"] = "LEGEND_ANCHORED"
                    l_refs = list(epd.get("legend_ref_ids") or [])
                    if ref_id not in l_refs:
                        l_refs.append(ref_id)
                    epd["legend_ref_ids"] = l_refs
                else:
                    epd["discovery_mode"] = "VISUAL_GALLERY"

    return primary


def _norm_panel_token(val: str) -> str:
    return re.sub(r"[\s]+", "", _normalize_spec_text(val)).upper()


def canonicalize_circuit_id(val: str) -> str:
    """Canonicalizes electrical circuit IDs so zero-padded & hyphenated variants reconcile deterministically.

    Examples:
        '01 R' == '1 R' == '1R'   -> '1R'
        'C-01' == 'C01' == 'C1' == 'CKT-01' -> 'C1'
        'L-01' == 'L1'            -> 'L1'
    """
    s = re.sub(r"\s+", "", _normalize_spec_text(val)).upper()
    if not s:
        return ""
    m_ph = re.fullmatch(r"0*(\d+)([RYB])", s)
    if m_ph:
        return f"{int(m_ph.group(1))}{m_ph.group(2)}"
    m_ckt = re.fullmatch(r"(?:CKT|CIR|CCT)[-_]?0*(\d+)([RYB]?)", s)
    if m_ckt:
        return f"C{int(m_ckt.group(1))}{m_ckt.group(2)}"
    m_alnum = re.fullmatch(r"([A-Z]{1,3})[-_]?0*(\d+)([RYB]?)", s)
    if m_alnum:
        return f"{m_alnum.group(1)}{int(m_alnum.group(2))}{m_alnum.group(3)}"
    m_num = re.fullmatch(r"0*(\d+)", s)
    if m_num:
        return str(int(m_num.group(1)))
    return s


def _norm_ckt_token(val: str) -> str:
    return canonicalize_circuit_id(val)


_NON_ELEC_DISC_PREFIX_RE = re.compile(
    r"^(?:a|s|m|p|c|g|i|h|arch|str|struct|mech|hvac|plumb|civ|land|site)[_\-\s]",
    re.IGNORECASE,
)
_NON_SYMBOL_LAYER_RE = re.compile(
    r"(?:^|[_\-\s])(?:wire|wiring|cable|cbl|conduit|cond|tray|ladder|trunking|busduct|"
    r"text|txt|anno|annot|dim|dims|grid|border|title|hatch|note|notes|legend|label|tag|"
    r"pipe|piping|duct|plumb|hvac|stair|stairs|detail|section|elev|wall|slab|col|column|beam|footing|door|window|furn|"
    r"مواسير|ماسورة|كابل|كابلات|أسلاك|اسلاك|نص|أبعاد)(?:$|[_\-\s0-9])",
    re.IGNORECASE,
)
_NON_ELEC_COMPOUND_RE = re.compile(
    r"(?:light[_\-\s]*(?:well|shaft|court)|sky[_\-\s]*light|day[_\-\s]*light|"
    r"exit[_\-\s]*(?:stair|stairs|door|doors|ramp|corridor|route|path|gate|lobby))",
    re.IGNORECASE,
)


def _is_electrical_symbol_layer_name(lname: str) -> bool:
    low = (lname or "").lower().strip()
    if not low:
        return False
    if _NON_ELEC_DISC_PREFIX_RE.search(low) or _NON_SYMBOL_LAYER_RE.search(low) or _NON_ELEC_COMPOUND_RE.search(low):
        return False
    return bool(
        re.search(
            r"(?:^|[_\-\s])(ltg|light|lum|fix|fixture|lamp|sw|switch|sock|socket|outl|outlet|recept|"
            r"dev|device|sensor|detector|alarm|exit[_\-\s]*sign|cbs|emerg|em|orphan|unassigned|"
            r"انارة|إنارة|كشاف|مفتاح|بريزة|مخرج|حساس)(?:$|[_\-\s0-9])",
            low,
        )
        or re.search(r"^(?:e|el|elec|fa)[_\-\s].*(?:^|[_\-\s])(?:det|exit)(?:$|[_\-\s0-9])", low)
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
    phase2b_discovery: Any = None,
) -> tuple[dict[str, Any], dict[str, list[Any]], list[DefectItem]]:
    """Runs automatic bidirectional Plan-vs-DB Load Schedule reconciliation and emits all 5 visual QA defect classes.

    Locked Homerun Policy: Strict Flag Only (HOMERUN_NOT_DRAWN with 0.00 m added; zero ESTIMATED_ROUTE output).
    Returns (qa_audit_json_dict, highlight_geoms_by_flag_id, defect_items).
    """
    all_scheds_raw = [
        s
        for s in (inspection_dict.get("intelligence", {}).get("schedules") or [])
        if isinstance(s, dict)
    ]
    raw_scheds = [s for s in all_scheds_raw if s.get("schedule_type") == "ELECTRICAL_DB"]
    ref_files_raw = [r for r in (inspection_dict.get("reference_files") or []) if isinstance(r, dict)]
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

    # Hard guard (SIG-OQ-003): detect electrical DB schedule files/tables that collapsed to GENERIC with 0 extracted circuits!
    # Strictly avoid matching non-electrical schedules, legends, revision histories, or title blocks.
    _db_ref_file_re = re.compile(
        r"(?:(?<![a-z0-9])(?:n?db|edb|emdb|ldb|smdb|mdb|msb|cbs|panel|panelboard|rcbo|mcb|mccb)(?![a-z0-9])|"
        r"load[\s_\-]*schedule|schedule[\s_\-]*of[\s_\-]*loads|distribution[\s_\-]*board|جدول\s*(?:أحمال|احمال|لوح)|لوحة\s*توزيع)",
        re.IGNORECASE,
    )
    _db_generic_strong_re = re.compile(
        r"(?:\b(?:rcbo|mcb|mccb|breaker|ckt|cct|load[\s_\-]*schedule|schedule[\s_\-]*of[\s_\-]*loads|"
        r"distribution[\s_\-]*board|panel[\s_\-]*schedule|circuit[\s_\-]*(?:no|id|ref))\b|"
        r"(?<![a-z0-9])(?:n?db|edb|emdb|ldb|smdb|mdb|msb|cbs)[\-_][a-z0-9]|"
        r"جدول\s*(?:أحمال|احمال|لوح)|لوحة\s*توزيع|دوائر|قاطع)",
        re.IGNORECASE,
    )
    _db_generic_token_re = re.compile(
        r"(?:\b(?:wire|cable|watt|load|panel|phase|kw|kva|circuit|amp|amps|feeder)\b|"
        r"(?<![a-z0-9])(?:n?db|edb|ldb|smdb|mdb|cbs)(?![a-z0-9])|لوحة|أحمال|احمال)",
        re.IGNORECASE,
    )
    _non_elec_sched_re = re.compile(
        r"(?:\b(?:door|window|opening|finish|footing|column|beam|slab|rebar|reinforcement|structural|architectural|"
        r"legend|symbols?|revision|revs?|title[\s_\-]*block|abbreviations?|key[\s_\-]*plan|"
        r"drawing[\s_\-]*list|sheet[\s_\-]*index|general[\s_\-]*notes?)\b|"
        r"دليل\s*الرموز|مفتاح\s*الرموز|رموز|جدول\s*التعديلات|تعديلات|ملاحظات\s*عامة|خرطوشة|فهرس\s*اللوحات|أبواب|شبابيك|تشطيبات)",
        re.IGNORECASE,
    )
    _non_elec_title_re = re.compile(r"(?:\bnotes?\b|ملاحظات)", re.IGNORECASE)
    extracted_db_src_keys = {
        (str(sc.get("ref_id") or ""), str(sc.get("source_file") or ""))
        for sc in all_scheds_raw
        if sc.get("schedule_type") == "ELECTRICAL_DB" and len(sc.get("electrical_circuits") or []) > 0
    }
    suspected_unextracted_scheds: list[dict[str, Any]] = []
    for sc in all_scheds_raw:
        stype = str(sc.get("schedule_type") or "")
        ckts = sc.get("electrical_circuits") or []
        if stype == "ELECTRICAL_DB" and len(ckts) == 0:
            suspected_unextracted_scheds.append(sc)
        elif stype == "GENERIC" and len(ckts) == 0:
            sc_title = str(sc.get("title") or "")
            sc_src = str(sc.get("source_file") or "")
            tbl_blob = " ".join([sc_title, " ".join(str(h) for h in (sc.get("headers") or []))])
            if _non_elec_sched_re.search(tbl_blob) or _non_elec_title_re.search(sc_title):
                continue
            src_key = (str(sc.get("ref_id") or ""), sc_src)
            src_has_extracted_db = src_key in extracted_db_src_keys
            tok_hits = {m.group(0).lower() for m in _db_generic_token_re.finditer(tbl_blob)}
            has_strong_tbl = bool(_db_generic_strong_re.search(tbl_blob))
            has_unextracted_db_src = (
                not src_has_extracted_db
                and bool(_db_ref_file_re.search(sc_src))
                and not _non_elec_sched_re.search(sc_src)
                and len(tok_hits) >= 1
            )
            if has_strong_tbl or len(tok_hits) >= 2 or has_unextracted_db_src:
                suspected_unextracted_scheds.append(sc)
    suspected_unextracted_refs = [
        rf
        for rf in ref_files_raw
        if _db_ref_file_re.search(str(rf.get("file_name") or ""))
        and not _non_elec_sched_re.search(str(rf.get("file_name") or ""))
        and not any(
            str(sc.get("ref_id") or "") == str(rf.get("ref_id") or "")
            and sc.get("schedule_type") == "ELECTRICAL_DB"
            and len(sc.get("electrical_circuits") or []) > 0
            for sc in all_scheds_raw
        )
    ]

    force_qa = bool((mapping or {}).get("electrical_qa_audit", False))
    phase2b_active = bool(phase2b_discovery is not None and getattr(phase2b_discovery, "active", False))
    has_unextracted_db = bool(suspected_unextracted_scheds or suspected_unextracted_refs)
    if not raw_scheds and not has_unextracted_db and not phase2b_active and not (has_elec_disp and force_qa):
        return {"active": False, "summary": {}, "flags": [], "proof_images": [], "pre_delivery_validation": {"active": False}}, {}, []
    if not has_elec_disp and not force_qa and not phase2b_active:
        return {"active": False, "summary": {}, "flags": [], "proof_images": [], "pre_delivery_validation": {"active": False}}, {}, []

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
            pid = _norm_panel_token(str(ckt.get("panel_id") or ""))
            cno = canonicalize_circuit_id(str(ckt.get("circuit_no") or ""))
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

    # 2. Collect same-file schedule/table exclusion boxes so schedule text on same-page PDFs is never mistaken for plan callouts
    # (Strictly exclude --ref schedules whose coordinates belong to separate reference files!)
    sched_boxes = [
        box(*[float(v) for v in sc["bbox"]])
        for sc in (inspection_dict.get("intelligence", {}).get("schedules") or [])
        if isinstance(sc, dict)
        and not str(sc.get("ref_id") or "").strip()
        and isinstance(sc.get("bbox"), list)
        and len(sc["bbox"]) == 4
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
        norm_t = _norm_panel_token(raw_t)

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
                c_tok = canonicalize_circuit_id(m_pc.group(1))
                if c_tok and (pid, c_tok) not in seen_text_ckts:
                    seen_text_ckts.add((pid, c_tok))
                    plan_text_circuits.append(
                        {"panel_id": pid, "circuit_no": c_tok, "raw_text": raw_t, "pos": [tx, ty]}
                    )
                    matched_panel_tag = True
        if not matched_panel_tag:
            for m_ck in _EXPLICIT_CKT_TAG_RE.finditer(raw_t):
                c_tok = canonicalize_circuit_id(m_ck.group(1))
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
        pid = _norm_panel_token(str(cfg.get("panel_id") or ""))
        cno = canonicalize_circuit_id(str(cfg.get("circuit_no") or ""))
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
        pid = _norm_panel_token(str(cfg.get("panel_id") or ""))
        cno = canonicalize_circuit_id(str(cfg.get("circuit_no") or ""))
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
        sym_cid = str((cfg or {}).get("symbol_cluster_id") or "").strip()
        if sym_cid and phase2b_active:
            cl_geoms: list[Any] = []
            for sym in getattr(phase2b_discovery, "symbol_instances", []) or []:
                if getattr(sym, "cluster_id", "") == sym_cid:
                    bb = getattr(sym, "bbox_mm", None)
                    if bb and len(bb) == 4 and bb[2] > bb[0] and bb[3] > bb[1]:
                        cl_geoms.append(box(float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])))
                    else:
                        c_pt = getattr(sym, "centroid_mm", None)
                        if c_pt and len(c_pt) >= 2:
                            cl_geoms.append(Point(float(c_pt[0]), float(c_pt[1])))
            return cl_geoms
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

    # Compute fallback plan bounds once for schedule-level QA flags without a direct geometry anchor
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

    # --- CHECK 1 & 2 (Plan vs DB): UNMATCHED_PLAN_CIRCUIT & UNLINKED_CIRCUIT_TO_DB + DB_SCHEDULE_UNEXTRACTED ---
    # Emit DB_SCHEDULE_UNEXTRACTED whenever any referenced electrical DB schedule collapsed to 0 circuits (prevents false PASS!)
    if has_unextracted_db:
        unex_sources = sorted(
            {
                str(sc.get("source_file") or sc.get("schedule_id") or "DB Schedule")
                for sc in suspected_unextracted_scheds
            }
            | {str(rf.get("file_name") or rf.get("ref_id") or "DB Schedule") for rf in suspected_unextracted_refs}
        )
        unex_pos = [
            plan_minx + (plan_maxx - plan_minx) * 0.12,
            plan_maxy - (plan_maxy - plan_miny) * 0.10,
        ]
        _add_flag(
            code="DB_SCHEDULE_UNEXTRACTED",
            severity="HIGH",
            schedule_id=", ".join(unex_sources[:3]),
            position_raw=unex_pos,
            message=(
                f"DB load schedule ({', '.join(unex_sources[:3])}) yielded 0 extracted circuits (GENERIC fallback). "
                "Checks #2, #3, and #5 require engineer verification instead of PASS."
            ),
        )

    reported_unmatched: set[tuple[str, str]] = set()
    reported_unlinked_db: set[tuple[str, str, str]] = set()
    for lname, cfg, l_lines in circuit_wire_layers:
        pid = _norm_panel_token(str(cfg.get("panel_id") or ""))
        cno = canonicalize_circuit_id(str(cfg.get("circuit_no") or ""))
        sched_ref = str(cfg.get("schedule_ref") or "").strip()
        pos = _geom_centroid_raw(l_lines[0]) if l_lines else None
        b_all = [g.bounds for g in l_lines]
        bbox_r = [min(b[0] for b in b_all), min(b[1] for b in b_all), max(b[2] for b in b_all), max(b[3] for b in b_all)] if b_all else None
        has_wire_geom = any(float(getattr(g, "length", 0.0) or 0.0) > 1e-6 for g in l_lines)

        if not cno:
            if not pid and not sched_ref:
                ul_key = ("", "", lname)
                if ul_key not in reported_unlinked_db:
                    reported_unlinked_db.add(ul_key)
                    _add_flag(
                        code="UNLINKED_CIRCUIT_TO_DB",
                        severity="HIGH",
                        layer_or_class=lname,
                        position_raw=list(pos) if pos else None,
                        bbox_raw=bbox_r,
                        geoms=l_lines[:30],
                        message=(
                            f"Mapped electrical circuit layer '{lname}' has no parent DB panel or circuit binding."
                        ),
                    )
            continue

        db_match = _lookup_db_circuit(pid, cno)
        if db_match is not None:
            # Guard Check #3: a mapped electrical_circuit_wire layer with 0 drawn wire geometry MUST NOT satisfy Check #3!
            if has_wire_geom:
                matched_db_keys.add((db_match["norm_panel"], db_match["norm_circuit"]))
            if not db_match.get("norm_panel") and not pid:
                ul_key = ("", cno, lname)
                if ul_key not in reported_unlinked_db:
                    reported_unlinked_db.add(ul_key)
                    _add_flag(
                        code="UNLINKED_CIRCUIT_TO_DB",
                        severity="HIGH",
                        circuit_no=cno,
                        layer_or_class=lname,
                        position_raw=list(pos) if pos else None,
                        bbox_raw=bbox_r,
                        geoms=l_lines[:30],
                        message=(
                            f"Plan circuit '{cno}' on layer '{lname}' lacks a verified parent DB panel ID."
                        ),
                    )
        else:
            # Distinguish missing parent DB binding (UNLINKED_CIRCUIT_TO_DB) vs known DB missing circuit (UNMATCHED_PLAN_CIRCUIT)
            if not pid or (known_panels and pid not in known_panels):
                ul_key = (pid, cno, lname)
                if ul_key not in reported_unlinked_db:
                    reported_unlinked_db.add(ul_key)
                    reason_db = (
                        f"panel '{pid}' is not present in any parsed DB schedule"
                        if pid
                        else "no parent DB panel_id is assigned and circuit cannot be uniquely matched to a DB"
                    )
                    _add_flag(
                        code="UNLINKED_CIRCUIT_TO_DB",
                        severity="HIGH",
                        panel_id=pid,
                        circuit_no=cno,
                        layer_or_class=lname,
                        position_raw=list(pos) if pos else None,
                        bbox_raw=bbox_r,
                        geoms=l_lines[:30],
                        message=(
                            f"Plan circuit '{(pid + '/' if pid else '') + cno}' on layer '{lname}' has no verified parent DB ({reason_db})."
                        ),
                    )
            else:
                ukey = (pid, cno)
                if ukey not in reported_unmatched:
                    reported_unmatched.add(ukey)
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
            if not pid or (known_panels and pid not in known_panels):
                ul_key = (pid, cno, "")
                if ul_key not in reported_unlinked_db:
                    reported_unlinked_db.add(ul_key)
                    _add_flag(
                        code="UNLINKED_CIRCUIT_TO_DB",
                        severity="HIGH",
                        panel_id=pid,
                        circuit_no=cno,
                        position_raw=ptc["pos"],
                        message=(
                            f"Plan circuit callout '{ptc['raw_text']}' ({(pid + '/' if pid else '') + cno}) "
                            "is not linked to any verified parent DB panel."
                        ),
                    )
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

    # --- PHASE 2B PLUG-IN: Traced Flattened-PDF Circuit Graph, Ambiguity Quarantine, Homeruns & Style Checks ---
    p2b_fixture_counts_by_db_key: dict[tuple[str, str], tuple[int, list[Any], list[str]]] = {}
    p2b_sc_permitted = 0
    p2b_mixing_flags: list[tuple[str, str, str, str, list[float] | None, list[Any], str]] = []
    if phase2b_active:
        p2b_inst_by_id = {s.instance_id: s for s in getattr(phase2b_discovery, "symbol_instances", [])}
        p2b_edge_by_id = {e.edge_id: e for e in getattr(phase2b_discovery, "wire_edges", [])}
        p2b_traced = list(getattr(phase2b_discovery, "traced_circuits", []))
        sheet_has_dashed_emerg = any(tc.wire_style == "DASHED" for tc in p2b_traced)

        # Prevent false PASS (6/6) on Checks #2, #3, #5 when Phase 2B traces circuits with 0 DB schedules supplied!
        if p2b_traced and not db_circuits_active and not has_unextracted_db:
            unex_pos = [
                plan_minx + (plan_maxx - plan_minx) * 0.12,
                plan_maxy - (plan_maxy - plan_miny) * 0.10,
            ]
            _add_flag(
                code="DB_SCHEDULE_UNEXTRACTED",
                severity="HIGH",
                schedule_id="NO_DB_SCHEDULE_ATTACHED",
                position_raw=unex_pos,
                message=(
                    f"No parsed DB load schedule is attached (--ref DB schedule missing) while {len(p2b_traced)} "
                    "traced electrical plan circuit(s) were discovered. Checks #2, #3, and #5 require DB schedule verification instead of PASS."
                ),
            )

        for tc in p2b_traced:
            w_geoms = [p2b_edge_by_id[eid].to_linestring() for eid in tc.edge_ids if eid in p2b_edge_by_id]
            f_geoms = [
                Point(p2b_inst_by_id[fid].centroid_mm[0], p2b_inst_by_id[fid].centroid_mm[1])
                for fid in tc.fixture_ids
                if fid in p2b_inst_by_id
            ]
            pos_tc = (
                list(tc.junction_pos_mm)
                if tc.junction_pos_mm
                else (list(tc.homerun_pos_mm) if tc.homerun_pos_mm else (_geom_centroid_raw(w_geoms[0]) if w_geoms else None))
            )

            # Ambiguous shared-trunk / crossing / boundary-straddling circuit -> AMBIGUOUS_CIRCUIT_ASSIGNMENT (0.00 m guessed!)
            if tc.is_ambiguous:
                _add_flag(
                    code="AMBIGUOUS_CIRCUIT_ASSIGNMENT",
                    severity="HIGH",
                    panel_id=tc.panel_id,
                    circuit_no=tc.circuit_no or tc.raw_tag,
                    electrical_system="Uncategorized",
                    layer_or_class=tc.circuit_id,
                    position_raw=pos_tc,
                    geoms=(w_geoms[:25] + f_geoms[:15]),
                    extra_metrics={
                        "conflicting_tags": list(tc.conflicting_tags),
                        "wire_style": tc.wire_style,
                        "added_estimated_route_m": 0.0,
                    },
                    message=tc.ambiguity_reason
                    or f"AMBIGUOUS_CIRCUIT_ASSIGNMENT on traced circuit '{tc.circuit_id}' ({tc.raw_tag}); quarantined at 0.00 m guessed.",
                )
            elif tc.binding_status in ("UNLINKED", "ZONE_PROPOSED_UNCONFIRMED") or not tc.circuit_no:
                ul_key = (_norm_panel_token(tc.panel_id), canonicalize_circuit_id(tc.circuit_no), tc.circuit_id)
                if ul_key not in reported_unlinked_db:
                    reported_unlinked_db.add(ul_key)
                    reason_u = (
                        f"short circuit tag '{tc.raw_tag}' in {tc.zone_id} requires engineer zone-to-DB confirmation"
                        if tc.binding_status == "ZONE_PROPOSED_UNCONFIRMED"
                        else "traced wire subgraph has no bound circuit/DB tag"
                    )
                    _add_flag(
                        code="UNLINKED_CIRCUIT_TO_DB",
                        severity="HIGH",
                        panel_id=tc.panel_id,
                        circuit_no=tc.circuit_no or tc.raw_tag,
                        electrical_system=tc.electrical_system_hint,
                        layer_or_class=tc.circuit_id,
                        position_raw=pos_tc,
                        geoms=(w_geoms[:25] + f_geoms[:15]),
                        message=f"Traced circuit '{tc.circuit_id}' ({tc.raw_tag or 'untagged'}) is unlinked to a parent DB ({reason_u}).",
                    )
            else:
                pid_n = _norm_panel_token(tc.panel_id)
                cno_n = canonicalize_circuit_id(tc.circuit_no)
                db_m = _lookup_db_circuit(pid_n, cno_n)
                if db_m is not None:
                    dkey_m = (db_m["norm_panel"], db_m["norm_circuit"])
                    matched_db_keys.add(dkey_m)
                    prev_cnt, prev_g, prev_ids = p2b_fixture_counts_by_db_key.get(dkey_m, (0, [], []))
                    p2b_fixture_counts_by_db_key[dkey_m] = (
                        prev_cnt + int(tc.fixture_count),
                        prev_g + f_geoms,
                        prev_ids + [tc.circuit_id],
                    )
                    # Check #6: wire style + fixture system consistency vs DB schedule (self-contained emergency on Normal permitted!)
                    db_sys_m = str(db_m.get("electrical_system") or "Uncategorized")
                    all_sc_on_norm = True
                    for fid in tc.fixture_ids:
                        sym_f = p2b_inst_by_id.get(fid)
                        if sym_f is None:
                            continue
                        if sym_f.self_contained_emergency and db_sys_m == "Normal" and sym_f.electrical_system_hint != "CBS":
                            p2b_sc_permitted += 1
                            continue
                        all_sc_on_norm = False
                        if (
                            sym_f.electrical_system_hint in VALID_ELECTRICAL_SYSTEMS
                            and db_sys_m in VALID_ELECTRICAL_SYSTEMS
                            and sym_f.electrical_system_hint != db_sys_m
                        ):
                            p2b_mixing_flags.append(
                                (
                                    db_m["norm_panel"],
                                    db_m["norm_circuit"],
                                    f"{sym_f.electrical_system_hint} on {db_sys_m}",
                                    tc.circuit_id,
                                    list(sym_f.centroid_mm),
                                    [Point(sym_f.centroid_mm[0], sym_f.centroid_mm[1])] + w_geoms[:15],
                                    f"SYSTEM_TYPE_MIXING: fixture '{sym_f.label}' ({sym_f.electrical_system_hint}) connected to '{db_sys_m}' circuit '{db_m.get('panel_id')}/{db_m.get('circuit_no')}'.",
                                )
                            )
                    if db_sys_m == "Normal" and tc.wire_style in ("DASHED", "MIXED") and not (tc.fixture_ids and all_sc_on_norm):
                        style_tag = "Emergency (DASHED) on Normal" if tc.wire_style == "DASHED" else "Emergency (MIXED) on Normal"
                        p2b_mixing_flags.append(
                            (
                                db_m["norm_panel"],
                                db_m["norm_circuit"],
                                style_tag,
                                tc.circuit_id,
                                pos_tc,
                                w_geoms[:20],
                                f"SYSTEM_TYPE_MIXING: {tc.wire_style.lower()} emergency wire style traced on Normal DB circuit '{db_m.get('panel_id')}/{db_m.get('circuit_no')}'.",
                            )
                        )
                    elif db_sys_m == "Emergency" and tc.wire_style == "SOLID" and sheet_has_dashed_emerg:
                        p2b_mixing_flags.append(
                            (
                                db_m["norm_panel"],
                                db_m["norm_circuit"],
                                "Normal (SOLID) on Emergency",
                                tc.circuit_id,
                                pos_tc,
                                w_geoms[:20],
                                f"SYSTEM_TYPE_MIXING: solid normal wire style traced on Emergency DB circuit '{db_m.get('panel_id')}/{db_m.get('circuit_no')}'.",
                            )
                        )
                elif db_circuits_active:
                    ukey = (pid_n, cno_n)
                    if ukey not in reported_unmatched:
                        reported_unmatched.add(ukey)
                        _add_flag(
                            code="UNMATCHED_PLAN_CIRCUIT",
                            severity="HIGH",
                            panel_id=tc.panel_id,
                            circuit_no=tc.circuit_no,
                            electrical_system=tc.electrical_system_hint,
                            layer_or_class=tc.circuit_id,
                            position_raw=pos_tc,
                            geoms=(w_geoms[:25] + f_geoms[:15]),
                            message=f"Traced plan circuit '{tc.panel_id}/{tc.circuit_no}' ({tc.circuit_id}) does not match any active circuit in the DB load schedule.",
                        )
                else:
                    ul_key = (pid_n, cno_n, tc.circuit_id)
                    if ul_key not in reported_unlinked_db:
                        reported_unlinked_db.add(ul_key)
                        _add_flag(
                            code="UNLINKED_CIRCUIT_TO_DB",
                            severity="HIGH",
                            panel_id=tc.panel_id,
                            circuit_no=tc.circuit_no or tc.raw_tag,
                            electrical_system=tc.electrical_system_hint,
                            layer_or_class=tc.circuit_id,
                            position_raw=pos_tc,
                            geoms=(w_geoms[:25] + f_geoms[:15]),
                            message=(
                                f"Traced plan circuit '{tc.panel_id}/{tc.circuit_no}' ({tc.circuit_id}) cannot be verified "
                                "against a parent DB load schedule because no DB schedule was attached."
                            ),
                        )

            # Check #4: Terminal schematic homerun arrows (LOCKED: HOMERUN_NOT_DRAWN, 0.00 m added, NO ESTIMATED_ROUTE!)
            if tc.has_homerun_arrow and not tc.is_ambiguous:
                hr_anchor = list(tc.homerun_pos_mm) if tc.homerun_pos_mm else pos_tc
                _add_flag(
                    code="INCOMPLETE_OR_ESTIMATED_ROUTE",
                    sub_code="HOMERUN_NOT_DRAWN",
                    severity="HIGH",
                    panel_id=tc.panel_id,
                    circuit_no=tc.circuit_no or tc.raw_tag,
                    electrical_system=tc.electrical_system_hint,
                    layer_or_class=tc.circuit_id,
                    position_raw=hr_anchor,
                    geoms=([Point(hr_anchor[0], hr_anchor[1])] if hr_anchor else []) + w_geoms[:12],
                    extra_metrics={"homerun_policy": "STRICT_FLAG_ONLY", "added_estimated_route_m": 0.0},
                    message=(
                        f"HOMERUN_NOT_DRAWN on traced circuit '{(tc.panel_id + '/' if tc.panel_id else '') + (tc.circuit_no or tc.circuit_id)}': "
                        "terminal schematic homerun arrow detected; 0.00 m added (drawn inter-fixture runs only)."
                    ),
                )
            if tc.has_conduit_up_stub and not tc.is_ambiguous:
                cu_anchor = list(tc.conduit_up_pos_mm) if tc.conduit_up_pos_mm else pos_tc
                _add_flag(
                    code="INCOMPLETE_OR_ESTIMATED_ROUTE",
                    sub_code="CONDUIT_UP_STUB",
                    severity="MEDIUM",
                    panel_id=tc.panel_id,
                    circuit_no=tc.circuit_no or tc.raw_tag,
                    electrical_system=tc.electrical_system_hint,
                    layer_or_class=tc.circuit_id,
                    position_raw=cu_anchor,
                    geoms=([Point(cu_anchor[0], cu_anchor[1])] if cu_anchor else []) + w_geoms[:10],
                    extra_metrics={"homerun_policy": "STRICT_FLAG_ONLY", "added_estimated_route_m": 0.0},
                    message=(
                        f"CONDUIT_UP_STUB on traced circuit '{(tc.panel_id + '/' if tc.panel_id else '') + (tc.circuit_no or tc.circuit_id)}': "
                        "cross-floor continuation stub not drawn; 0.00 m added."
                    ),
                )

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
            if dkey in p2b_fixture_counts_by_db_key:
                plan_cnt, counted_geoms, tc_ids = p2b_fixture_counts_by_db_key[dkey]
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
                        layer_or_class=",".join(tc_ids),
                        schedule_id=str(rec.get("schedule_id") or ""),
                        plan_count=plan_cnt,
                        schedule_count=int(sched_pts),
                        position_raw=pos,
                        bbox_raw=bbox_r,
                        geoms=counted_geoms[:40],
                        extra_metrics={"delta": delta},
                        message=(
                            f"Traced circuit '{rec.get('panel_id')}/{rec.get('circuit_no')}' has {plan_cnt} discrete point(s) on plan "
                            f"vs {sched_pts} point(s) in DB schedule '{rec.get('schedule_id')}' (delta {delta:+d})."
                        ),
                    )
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

    # 4C. Phase 2B discovered flattened-PDF luminaire instances with zero connected circuit edges (Check #1!)
    if phase2b_active and getattr(phase2b_discovery, "unassigned_symbol_ids", None):
        p2b_inst_by_id = {s.instance_id: s for s in getattr(phase2b_discovery, "symbol_instances", [])}
        unass_by_cluster: dict[str, list[Any]] = defaultdict(list)
        for uid in phase2b_discovery.unassigned_symbol_ids:
            sym_u = p2b_inst_by_id.get(uid)
            if sym_u is not None:
                unass_by_cluster[sym_u.cluster_id].append(sym_u)
        for cid_u, sym_list in sorted(unass_by_cluster.items()):
            pts_u = [Point(s.centroid_mm[0], s.centroid_mm[1]) for s in sym_list]
            xs_u = [s.centroid_mm[0] for s in sym_list]
            ys_u = [s.centroid_mm[1] for s in sym_list]
            bbox_u = [min(xs_u), min(ys_u), max(xs_u), max(ys_u)]
            pos_u = [0.5 * (bbox_u[0] + bbox_u[2]), 0.5 * (bbox_u[1] + bbox_u[3])]
            _add_flag(
                code="UNASSIGNED_SYMBOL",
                severity="MEDIUM",
                layer_or_class=cid_u,
                plan_count=len(sym_list),
                position_raw=pos_u,
                bbox_raw=bbox_u,
                geoms=pts_u[:40],
                message=(
                    f"Found {len(sym_list)} unassigned discovered electrical symbol(s) in cluster '{cid_u}' "
                    f"({sym_list[0].label}) with no connected drawn circuit."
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
        pid = _norm_panel_token(str(cfg.get("panel_id") or ""))
        cno = canonicalize_circuit_id(str(cfg.get("circuit_no") or ""))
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

    # --- CHECK 6: SYSTEM_TYPE_MIXING (Normal / Emergency / CBS cross-contamination; self-contained emergency on Normal permitted) ---
    self_contained_permitted_count = p2b_sc_permitted
    reported_mixing: set[tuple[str, str, str]] = set()
    for mp_id, mc_no, m_sys, m_lyr, m_pos, m_geoms, m_msg in p2b_mixing_flags:
        mkey = (mp_id, mc_no, m_lyr)
        if mkey not in reported_mixing:
            reported_mixing.add(mkey)
            _add_flag(
                code="SYSTEM_TYPE_MIXING",
                severity="HIGH",
                panel_id=mp_id,
                circuit_no=mc_no,
                electrical_system=m_sys,
                layer_or_class=m_lyr,
                position_raw=m_pos,
                geoms=m_geoms,
                message=m_msg,
            )
    flagged_conflict_ckts: set[tuple[str, str]] = set()
    checked_fl_keys: set[tuple[str, str, str]] = set()

    def _resolve_cfg_sys_info(lname_s: str, cfg_s: dict[str, Any]) -> tuple[str, str, bool]:
        is_sc = is_self_contained_emergency_fixture(
            explicit_flag=cfg_s.get("self_contained_emergency"),
            description=str(cfg_s.get("description") or ""),
            title=str(cfg_s.get("title") or ""),
            layer_name=lname_s,
        )
        raw_exp = cfg_s.get("electrical_system")
        try:
            cls_s = classify_electrical_system(
                explicit_system=raw_exp,
                panel_id=str(cfg_s.get("panel_id") or ""),
                circuit_no=str(cfg_s.get("circuit_no") or ""),
                description=str(cfg_s.get("description") or ""),
                layer_name=lname_s,
                title=str(cfg_s.get("title") or ""),
                self_contained_emergency=is_sc,
            )
        except ValueError:
            cls_s = {"system": "Uncategorized", "source": "CONFLICT", "evidence": str(raw_exp or "")}
        return str(cls_s.get("system") or "Uncategorized"), str(cls_s.get("source") or "NONE"), is_sc

    for lname, cfg, l_lines in circuit_wire_layers:
        pid = _norm_panel_token(str(cfg.get("panel_id") or ""))
        cno = canonicalize_circuit_id(str(cfg.get("circuit_no") or ""))
        db_match = _lookup_db_circuit(pid, cno) if cno else None
        eff_panel = pid or (db_match["norm_panel"] if db_match else "")
        wire_sys, wire_src, _ = _resolve_cfg_sys_info(lname, cfg)
        db_sys = str((db_match or {}).get("electrical_system") or "Uncategorized")
        db_src = str((db_match or {}).get("system_source") or "NONE")
        circuit_anchor_sys = db_sys if db_sys in VALID_ELECTRICAL_SYSTEMS else (wire_sys if wire_sys in VALID_ELECTRICAL_SYSTEMS else "")

        # 6A. Wire circuit system contradicts its matched DB schedule circuit system (or internal CONFLICT markers)
        if wire_src == "CONFLICT" or db_src == "CONFLICT":
            mkey = (eff_panel, cno, lname)
            if mkey not in reported_mixing:
                reported_mixing.add(mkey)
                if eff_panel or cno:
                    flagged_conflict_ckts.add((eff_panel, cno))
                pos = _geom_centroid_raw(l_lines[0]) if l_lines else None
                _add_flag(
                    code="SYSTEM_TYPE_MIXING",
                    severity="HIGH",
                    panel_id=eff_panel,
                    circuit_no=cno,
                    electrical_system="Uncategorized",
                    layer_or_class=lname,
                    position_raw=list(pos) if pos else None,
                    geoms=l_lines[:30],
                    message=(
                        f"SYSTEM_TYPE_MIXING on circuit '{(eff_panel + '/' if eff_panel else '') + (cno or lname)}': "
                        "conflicting Normal vs Emergency/CBS system tags detected."
                    ),
                )
        elif wire_sys in VALID_ELECTRICAL_SYSTEMS and db_sys in VALID_ELECTRICAL_SYSTEMS and wire_sys != db_sys:
            mkey = (eff_panel, cno, lname)
            if mkey not in reported_mixing:
                reported_mixing.add(mkey)
                pos = _geom_centroid_raw(l_lines[0]) if l_lines else None
                _add_flag(
                    code="SYSTEM_TYPE_MIXING",
                    severity="HIGH",
                    panel_id=eff_panel,
                    circuit_no=cno,
                    electrical_system=f"{wire_sys} vs {db_sys}",
                    layer_or_class=lname,
                    position_raw=list(pos) if pos else None,
                    geoms=l_lines[:30],
                    message=(
                        f"SYSTEM_TYPE_MIXING on circuit '{(eff_panel + '/' if eff_panel else '') + cno}': "
                        f"plan circuit tagged '{wire_sys}' contradicts parent DB schedule system '{db_sys}'."
                    ),
                )

        # 6B. Linked fixture / drop layers vs circuit & DB system (Locked Decision #4: self-contained battery-pack
        # emergency luminaires fed from a Normal lighting circuit are explicitly PERMITTED!)
        linked_layers = list(
            dict.fromkeys(
                [str(x) for x in (cfg.get("linked_fixture_layers") or [])]
                + [str(x) for x in (cfg.get("linked_drop_layers") or [])]
                + (fixture_layers_by_circuit.get((eff_panel, cno), []) if cno else [])
                + (drop_layers_by_circuit.get((eff_panel, cno), []) if cno else [])
            )
        )
        for fl_name in linked_layers:
            fl_cfg = dispositions.get(fl_name)
            if not isinstance(fl_cfg, dict) or str(fl_cfg.get("status", "")).upper() != "MAPPED":
                continue
            checked_fl_keys.add((eff_panel, cno, fl_name))
            fl_sys, fl_src, fl_is_self_contained = _resolve_cfg_sys_info(fl_name, fl_cfg)
            fl_explicit_sys = str(fl_cfg.get("electrical_system") or "").strip()
            # Check explicit CBS tag even if self_contained flag set
            fl_is_cbs = fl_sys == "CBS" or bool(_CBS_MARKER_RE.search(fl_explicit_sys))
            if fl_is_self_contained and circuit_anchor_sys == "Normal" and not fl_is_cbs:
                self_contained_permitted_count += 1
                continue
            if fl_src == "CONFLICT" or (
                circuit_anchor_sys in VALID_ELECTRICAL_SYSTEMS
                and fl_sys in VALID_ELECTRICAL_SYSTEMS
                and fl_sys != circuit_anchor_sys
            ):
                mkey = (eff_panel, cno, fl_name)
                if mkey not in reported_mixing:
                    reported_mixing.add(mkey)
                    sym_g = _discrete_symbol_geoms(fl_name, fl_cfg)
                    b_all = [g.bounds for g in sym_g]
                    bbox_r = [min(b[0] for b in b_all), min(b[1] for b in b_all), max(b[2] for b in b_all), max(b[3] for b in b_all)] if b_all else None
                    pos = [(bbox_r[0] + bbox_r[2]) * 0.5, (bbox_r[1] + bbox_r[3]) * 0.5] if bbox_r else (_geom_centroid_raw(l_lines[0]) if l_lines else None)
                    _add_flag(
                        code="SYSTEM_TYPE_MIXING",
                        severity="HIGH",
                        panel_id=eff_panel,
                        circuit_no=cno,
                        electrical_system=f"{fl_sys} on {circuit_anchor_sys or wire_sys}",
                        layer_or_class=fl_name,
                        position_raw=list(pos) if pos else None,
                        bbox_raw=bbox_r,
                        geoms=sym_g[:40] or l_lines[:15],
                        message=(
                            f"SYSTEM_TYPE_MIXING: fixture/device layer '{fl_name}' ({fl_sys}) is cross-connected "
                            f"onto '{circuit_anchor_sys or wire_sys}' circuit '{(eff_panel + '/' if eff_panel else '') + (cno or lname)}'."
                        ),
                    )

    # 6C. DB panel internal mixing & DB-circuit CONFLICT rows (e.g. prefixed NDB panel carrying a CBS/Emergency circuit)
    panel_systems_seen: dict[str, set[str]] = defaultdict(set)
    for rec in db_circuits_active:
        p_tok = rec["norm_panel"]
        c_tok = rec["norm_circuit"]
        r_sys = str(rec.get("electrical_system") or "")
        r_src = str(rec.get("system_source") or "")
        if r_src == "CONFLICT":
            rec_desc = str(rec.get("description") or "")
            if (
                is_self_contained_emergency_fixture(description=rec_desc)
                and not _CBS_MARKER_RE.search(rec_desc)
                and not _CBS_MARKER_RE.search(p_tok)
                and not _EMERGENCY_MARKER_RE.search(p_tok)
            ):
                self_contained_permitted_count += 1
                continue
            if (p_tok, c_tok) not in flagged_conflict_ckts:
                mkey = (p_tok, c_tok, "__DB_CONFLICT__")
                if mkey not in reported_mixing:
                    reported_mixing.add(mkey)
                    p_anchors = db_panel_positions.get(p_tok) or []
                    pos = list(p_anchors[0]) if p_anchors else [plan_minx + (plan_maxx - plan_minx) * 0.12, plan_maxy - (plan_maxy - plan_miny) * 0.12]
                    _add_flag(
                        code="SYSTEM_TYPE_MIXING",
                        severity="HIGH",
                        panel_id=str(rec.get("panel_id") or p_tok),
                        circuit_no=str(rec.get("circuit_no") or c_tok),
                        electrical_system="CONFLICT",
                        schedule_id=str(rec.get("schedule_id") or ""),
                        position_raw=pos,
                        message=(
                            f"SYSTEM_TYPE_MIXING on DB circuit '{rec.get('panel_id') or p_tok}/{rec.get('circuit_no') or c_tok}': "
                            f"{rec.get('system_evidence') or 'conflicting Normal vs Emergency/CBS markers inside DB schedule'}."
                        ),
                    )
            continue
        if p_tok and r_sys in VALID_ELECTRICAL_SYSTEMS:
            # Exclude rows whose Emergency wording comes solely from self-contained luminaires on a Normal circuit
            if r_sys == "Emergency" and is_self_contained_emergency_fixture(description=str(rec.get("description") or "")):
                self_contained_permitted_count += 1
                continue
            panel_systems_seen[p_tok].add(r_sys)
    for p_tok, syss in sorted(panel_systems_seen.items()):
        if len(syss) >= 2:
            mkey = (p_tok, "", "__DB_PANEL__")
            if mkey not in reported_mixing:
                reported_mixing.add(mkey)
                p_anchors = db_panel_positions.get(p_tok) or []
                pos = list(p_anchors[0]) if p_anchors else [plan_minx + (plan_maxx - plan_minx) * 0.12, plan_maxy - (plan_maxy - plan_miny) * 0.12]
                _add_flag(
                    code="SYSTEM_TYPE_MIXING",
                    severity="HIGH",
                    panel_id=p_tok,
                    electrical_system=" + ".join(sorted(syss)),
                    position_raw=pos,
                    message=(
                        f"SYSTEM_TYPE_MIXING inside DB panel '{p_tok}': active circuits mix incompatible systems ({', '.join(sorted(syss))})."
                    ),
                )

    # 6D. Standalone mapped discrete fixture/drop layers carrying circuit_no (not already checked via 6B wire links)
    for fl_name, fl_cfg in sorted(dispositions.items()):
        if not isinstance(fl_cfg, dict) or str(fl_cfg.get("status", "")).upper() != "MAPPED":
            continue
        if str(fl_cfg.get("measurement_mode", "")).strip() not in ("entity_count", "block_count", "electrical_device_drop"):
            continue
        pid = _norm_panel_token(str(fl_cfg.get("panel_id") or ""))
        cno = canonicalize_circuit_id(str(fl_cfg.get("circuit_no") or ""))
        if not cno:
            continue
        db_match = _lookup_db_circuit(pid, cno)
        eff_panel = pid or (db_match["norm_panel"] if db_match else "")
        if (eff_panel, cno, fl_name) in checked_fl_keys or (eff_panel, cno, fl_name) in reported_mixing:
            continue
        fl_sys, fl_src, fl_is_self_contained = _resolve_cfg_sys_info(fl_name, fl_cfg)
        db_sys = str((db_match or {}).get("electrical_system") or "Uncategorized")
        db_src = str((db_match or {}).get("system_source") or "NONE")
        fl_explicit_sys = str(fl_cfg.get("electrical_system") or "").strip()
        fl_is_cbs = fl_sys == "CBS" or bool(_CBS_MARKER_RE.search(fl_explicit_sys))
        if fl_is_self_contained and db_sys == "Normal" and not fl_is_cbs:
            self_contained_permitted_count += 1
            continue
        if fl_src == "CONFLICT" or (
            db_sys in VALID_ELECTRICAL_SYSTEMS and fl_sys in VALID_ELECTRICAL_SYSTEMS and fl_sys != db_sys
        ):
            mkey = (eff_panel, cno, fl_name)
            reported_mixing.add(mkey)
            sym_g = _discrete_symbol_geoms(fl_name, fl_cfg)
            b_all = [g.bounds for g in sym_g]
            bbox_r = [min(b[0] for b in b_all), min(b[1] for b in b_all), max(b[2] for b in b_all), max(b[3] for b in b_all)] if b_all else None
            p_anchors = db_panel_positions.get(eff_panel) or []
            pos = (
                [(bbox_r[0] + bbox_r[2]) * 0.5, (bbox_r[1] + bbox_r[3]) * 0.5]
                if bbox_r
                else (list(p_anchors[0]) if p_anchors else [plan_minx + (plan_maxx - plan_minx) * 0.12, plan_maxy - (plan_maxy - plan_miny) * 0.12])
            )
            sys_summary = f"{fl_sys} vs {db_sys}" if (db_sys in VALID_ELECTRICAL_SYSTEMS and fl_sys in VALID_ELECTRICAL_SYSTEMS) else "CONFLICT"
            _add_flag(
                code="SYSTEM_TYPE_MIXING",
                severity="HIGH",
                panel_id=eff_panel,
                circuit_no=cno,
                electrical_system=sys_summary,
                layer_or_class=fl_name,
                position_raw=list(pos) if pos else None,
                bbox_raw=bbox_r,
                geoms=sym_g[:40],
                message=(
                    f"SYSTEM_TYPE_MIXING: standalone fixture/drop layer '{fl_name}' ({fl_sys}) contradicts "
                    f"DB circuit '{(eff_panel + '/' if eff_panel else '') + cno}' ({db_sys if db_src != 'CONFLICT' else 'CONFLICT'})."
                ),
            )

    by_code: dict[str, int] = {
        "UNMATCHED_PLAN_CIRCUIT": 0,
        "UNLINKED_CIRCUIT_TO_DB": 0,
        "AMBIGUOUS_CIRCUIT_ASSIGNMENT": 0,
        "MISSING_PLAN_CIRCUIT": 0,
        "CIRCUIT_POINT_COUNT_MISMATCH": 0,
        "UNASSIGNED_SYMBOL": 0,
        "INCOMPLETE_OR_ESTIMATED_ROUTE": 0,
        "SYSTEM_TYPE_MIXING": 0,
        "DB_SCHEDULE_UNEXTRACTED": 0,
    }
    hr_cnt = 0
    broken_cnt = 0
    for fl in flags:
        by_code[fl["code"]] = by_code.get(fl["code"], 0) + 1
        if fl["sub_code"] == "HOMERUN_NOT_DRAWN":
            hr_cnt += 1
        elif fl["sub_code"] == "BROKEN_DRAWN_ROUTE":
            broken_cnt += 1

    # Unified 6-Check Pre-Delivery Electrical Validation Gate (SIG-OQ-003, Soft Gate Option A; Phase 2B enhanced)
    unex_cnt = by_code["DB_SCHEDULE_UNEXTRACTED"]
    amb_cnt = by_code["AMBIGUOUS_CIRCUIT_ASSIGNMENT"]
    chk1_note_en = (
        "Validates per-instance flattened-PDF discovered symbols and mapped fixture layers against traced circuits (Phase 2B)."
        if phase2b_active
        else "Validates mapped/tagged fixture layers, blocks, and orphan distance (Phase 2A scope)."
    )
    chk1_note_ar = (
        "يراجع كل رمز كهربائي مكتشف على مخطط PDF المسطّح والطبقات المربوطة مقابل الدوائر المتتبَّعة (المرحلة 2B)."
        if phase2b_active
        else "يراجع الطبقات والبلوكات المربوطة صراحةً ومسافة الرموز المعزولة (نطاق المرحلة 2A)."
    )
    chk4_note_en = (
        "Validates traced inter-fixture solid and stitched-dashed paths, terminal homerun arrows, and CONDUIT UP stubs (0.00 m added; Phase 2B)."
        if phase2b_active
        else "Validates drawn circuit paths reach DB anchors without breaks (0.00 m added on flags; Phase 2A scope)."
    )
    chk4_note_ar = (
        "يفحص المسارات المتتبَّعة بين الكشافات (المتصلة والمتقطعة) وأسهم الهوم ران ووصلات CONDUIT UP (0.00 م مضافة، المرحلة 2B)."
        if phase2b_active
        else "يتحقق من وصول المسارات المرسومة للوحة التوزيع دون انقطاع (0.00 م مضافة للتنبيهات، نطاق المرحلة 2A)."
    )
    check_specs = [
        (
            1,
            "CHECK_1_FIXTURE_CIRCUIT_LINK",
            "Every fixture linked to a circuit",
            "ربط كل كشاف وجهاز بدائرة",
            ("UNASSIGNED_SYMBOL",),
            by_code["UNASSIGNED_SYMBOL"],
            chk1_note_en,
            chk1_note_ar,
        ),
        (
            2,
            "CHECK_2_CIRCUIT_DB_LINK",
            "Every circuit linked to a parent DB",
            "ربط كل دائرة بلوحة توزيع",
            ("UNLINKED_CIRCUIT_TO_DB", "UNMATCHED_PLAN_CIRCUIT", "AMBIGUOUS_CIRCUIT_ASSIGNMENT", "DB_SCHEDULE_UNEXTRACTED"),
            by_code["UNLINKED_CIRCUIT_TO_DB"] + by_code["UNMATCHED_PLAN_CIRCUIT"] + amb_cnt + unex_cnt,
            "Verifies every plan circuit binds cleanly to a parsed DB panel and circuit way without shared-trunk ambiguity.",
            "يتحقق من ربط كل دائرة على المخطط بلوحة توزيع ومسار دائرة مستخرج دون التباس مسار مشترك.",
        ),
        (
            3,
            "CHECK_3_DB_CIRCUITS_ON_DRAWING",
            "DB Load Schedule circuits present on drawing",
            "وجود جميع دوائر جدول الأحمال على اللوحة",
            ("MISSING_PLAN_CIRCUIT", "DB_SCHEDULE_UNEXTRACTED"),
            by_code["MISSING_PLAN_CIRCUIT"] + unex_cnt,
            "Checks every active non-SPARE DB load schedule circuit is accounted for on the plan.",
            "يفحص تمثيل كل دائرة فعّالة (غير احتياطية) من جدول الأحمال على مخطط الكهرباء.",
        ),
        (
            4,
            "CHECK_4_ROUTE_COMPLETENESS",
            "Drawn routes complete (no homerun-only or broken paths)",
            "اكتمال المسارات المرسومة (دون هوم ران ناقص أو انقطاع)",
            ("INCOMPLETE_OR_ESTIMATED_ROUTE",),
            by_code["INCOMPLETE_OR_ESTIMATED_ROUTE"],
            chk4_note_en,
            chk4_note_ar,
        ),
        (
            5,
            "CHECK_5_COUNT_VS_SCHEDULE_MATCH",
            "Counted plan points match DB Load Schedule",
            "تطابق عدد النقاط على المخطط مع جدول الأحمال",
            ("CIRCUIT_POINT_COUNT_MISMATCH", "DB_SCHEDULE_UNEXTRACTED"),
            by_code["CIRCUIT_POINT_COUNT_MISMATCH"] + unex_cnt,
            "Reconciles discrete fixture counts against DB Points and compound luminaire expressions.",
            "يطابق عدد الكشافات والأجهزة على المخطط مع عمود النقاط أو تعبيرات الكشافات المركّبة بالجدول.",
        ),
        (
            6,
            "CHECK_6_SYSTEM_SEPARATION",
            "Normal / Emergency / CBS system separation (no mixing)",
            "فصل أنظمة العادي والطوارئ والبطارية المركزية (دون خلط)",
            ("SYSTEM_TYPE_MIXING",),
            by_code["SYSTEM_TYPE_MIXING"],
            "Permits self-contained battery-pack emergency luminaires on Normal circuits; flags Normal vs EDB/CBS mixing.",
            "يسمح بكشافات الطوارئ ذات البطارية المدمجة على الدوائر العادية، ويرصد خلط العادي مع الطوارئ أو البطارية المركزية.",
        ),
    ]
    checks_list: list[dict[str, Any]] = []
    for c_no, c_id, name_en, name_ar, fcodes, d_cnt, g_note, g_note_ar in check_specs:
        checks_list.append(
            {
                "check_no": c_no,
                "check_id": c_id,
                "name_en": name_en,
                "name_ar": name_ar,
                "flag_codes": list(fcodes),
                "status": "PASS" if d_cnt == 0 else "ACTION REQUIRED",
                "defect_count": int(d_cnt),
                "granularity_note": g_note,
                "granularity_note_ar": g_note_ar,
                "proof_image": "",
            }
        )
    passed_checks = sum(1 for c in checks_list if c["status"] == "PASS")
    failed_checks = len(checks_list) - passed_checks
    pre_delivery_validation = {
        "active": True,
        "gate_mode": "SOFT_GATE",
        "overall_status": "PASS" if failed_checks == 0 else "ACTION REQUIRED",
        "passed_checks": passed_checks,
        "failed_checks": failed_checks,
        "total_checks": len(checks_list),
        "granularity_scope": (
            "PHASE_2B_FLATTENED_SYMBOLS_AND_CIRCUIT_GRAPH" if phase2b_active else "PHASE_2A_MAPPED_AND_SCHEDULE_REFS"
        ),
        "granularity_disclosure": (
            "Phase 2B flattened-PDF rotation-invariant symbol discovery, type-tag fusion, exploded-dash stitching, "
            "and drawn circuit graph tracing are active across all 6 checks. Undrawn schematic homeruns and shared-trunk "
            "ambiguities stay quarantined at 0.00 m (Estimated = 0 rows locked)."
            if phase2b_active
            else "Checks #1 (fixture-to-circuit) and #4 (route completeness) validate explicitly mapped/tagged rules, "
            "layers, blocks, and DB schedule references (Phase 2A scope). Flattened-PDF per-instance symbol "
            "matching and single-layer circuit graph tracing arrive in Phase 2B."
        ),
        "db_schedule_health": {
            "schedules_found": len(all_scheds_raw),
            "electrical_db_schedules": len(raw_scheds),
            "active_circuits_extracted": len(db_circuits_active),
            "spare_circuits_extracted": db_spare_count,
            "unextracted_db_schedules": unex_cnt,
        },
        "self_contained_emergency_permitted_count": self_contained_permitted_count,
        "checks": checks_list,
    }

    qa_report = {
        "active": True,
        "summary": {
            "matched_circuits": len(matched_db_keys),
            "db_active_circuits": len(db_circuits_active),
            "db_spare_circuits": db_spare_count,
            "plan_circuits_seen": len({(k[0], k[1]) for k in matched_db_keys} | reported_unmatched | {(k[0], k[1]) for k in reported_unlinked_db if k[1]}),
            "total_flags": len(flags),
            "by_code": by_code,
            "homerun_not_drawn_count": hr_cnt,
            "broken_drawn_route_count": broken_cnt,
            "added_estimated_route_m": 0.0,
            "overall_validation_status": pre_delivery_validation["overall_status"],
            "validation_passed_checks": passed_checks,
            "validation_failed_checks": failed_checks,
        },
        "pre_delivery_validation": pre_delivery_validation,
        "flags": flags,
        "proof_images": [],
    }
    return qa_report, flag_geoms, defects
