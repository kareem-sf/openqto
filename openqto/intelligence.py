"""Full Drawing Intelligence Extractor: Multi-view clusters, spot levels, CAD schedules, grids, rooms, and dim sanity."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import ezdxf

from ._geom_compat import Point, Polygon, STRtree, box, unary_union
from .arabic_text import decode_cad_text, normalize_arabic_indic_digits, strip_mtext_formatting
from .geometry_ops import ExtractedGeomItem
from .models import (
    DimensionSanityItem,
    DrawingIntelligence,
    ExtractedSchedule,
    GridAxisSystem,
    RoomZoneItem,
    SpotLevelItem,
    ViewCluster,
    ViewType,
)

INSUNITS_MAP: dict[int, tuple[str, float | None]] = {
    0: ("Unitless", None),
    1: ("Inches", 0.0254),
    2: ("Feet", 0.3048),
    3: ("Miles", 1609.344),
    4: ("Millimeters", 0.001),
    5: ("Centimeters", 0.01),
    6: ("Meters", 1.0),
    7: ("Kilometers", 1000.0),
    8: ("Microinches", 2.54e-8),
    9: ("Mils", 2.54e-5),
    10: ("Yards", 0.9144),
    11: ("Angstroms", 1e-10),
    12: ("Nanometers", 1e-9),
    13: ("Microns", 1e-6),
    14: ("Decimeters", 0.1),
    15: ("Decameters", 10.0),
    16: ("Hectometers", 100.0),
    17: ("Gigameters", 1e9),
    18: ("Astronomical Units", 1.495978707e11),
    19: ("Light Years", 9.4607304725808e15),
    20: ("Parsecs", 3.0856775814913673e16),
    21: ("US Survey Feet", 1200.0 / 3937.0),
}

LEVEL_PATTERNS = [
    re.compile(
        r"\b(FFL|SFL|SSL|TOS|BOS|TOC|BOC|TOP|BOP|IL|INV|INVERT|CL|GL|NGL|F\.F\.L|S\.S\.L|م\.ت|منسوب)"
        r"(?:\s*[:=]\s*|\s+)\(?([+\-±]?\s*\d+\.\d+|[+\-±]\s*\d+)\)?",
        re.IGNORECASE,
    ),
    re.compile(r"(?:^|\s)([+-]|±|\+-|-\+)\s*(\d+\.\d{2,3})(?:\s|$|m|م)"),
]

INLINE_CALLOUT_RE = re.compile(
    r"(?:\b(?:t|thk|thickness|سمك|سماكة)\s*[:=]?\s*\d+(?:\.\d+)?\s*(?:mm|cm|m|سم|مم)?|"
    r"\b(?:[CBFWSD]\d+|ك\d+|ع\d+|ق\d+|ب\d+)\s*[\(\-]?\s*\d{2,4}\s*[xX×*]\s*\d{2,4}|"
    r"(?:Ø|DN|DIA)\s*\d{2,4}\s*(?:mm)?|"
    r"\b(?:H|MH|AFFL|MOUNTING|ROUTING|CEILING|SOFFIT)\s*(?:HEIGHT|ELEV(?:ATION)?)?\s*[:=]\s*[+\-]?\d+(?:\.\d+)?\s*(?:m|mm|cm)?|"
    r"(?:ارتفاع\s*(?:التركيب|التمديد)|منسوب\s*(?:التركيب|التمديد))\s*[:=]?\s*[+\-]?\d+(?:\.\d+)?\s*(?:م|سم|مم|m|mm|cm)?)",
    re.IGNORECASE,
)

GRID_LABEL_RE = re.compile(r"^(?:[A-Z]{1,2}\d?|\d{1,2}[A-Z]?)$")

ROOM_KEYWORDS_RE = re.compile(
    r"(?:\b(?:room|office|lobby|reception|corridor|hall|kitchen|bath|bathroom|wc|toilet|store|storage|bedroom|"
    r"living|dining|conference|meeting|stair|shaft|cafeteria|prayer|lounge|parking|garage|balcony|terrace|"
    r"clinic|lab|laboratory|exam|examination|sterilization|waiting|pharmacy|radiology|ward|nurse|classroom|"
    r"auditorium|library|archive|utility|laundry|pantry|mechanical|electrical|server|pump|tank|warehouse|"
    r"workshop|retail|shop|showroom|suite|master|guest|maid|foyer|vestibule|entry|entrance|patio|porch|"
    r"courtyard|closet|wardrobe|dressing|study|gym|studio|janitor|security|guard|phòng|bếp|stue|køkken)\b|"
    r"(?:^|[\s\-/])(?:ال)?(?:غرفة|غرف|مكتب|استقبال|طرقة|ممر|مطبخ|حمام|دورة|مخزن|مستودع|نوم|معيشة|سفرة|صالة|"
    r"بهو|مدخل|سلم|منور|تراس|بلكونة|مصلى|مسجد|عيادة|معمل|مختبر|فحص|كشف|تعقيم|صيدلية|أشعة|عمليات|تمريض|"
    r"انتظار|فصل|قاعة|مكتبة|أرشيف|إدارة|استراحة|غسيل|كهرباء|ميكانيكا|طلمبات|ورشة|معرض|محل|حراسة|أمن)(?=$|[\s\-\d/]))",
    re.IGNORECASE,
)
ROOM_NUMBERED_LABEL_RE = re.compile(
    r"^(?!SCALE\b|FFL\b|SFL\b|TOS\b|BOS\b|SSL\b|LEVEL\b|ELEV\b|SEC\b|GRID\b|AXIS\b|DWG\b|REV\b)"
    r"[^\d\n]{2,28}\s+(?:[A-Z]{0,2}\-?)?\d{2,4}[A-Z]?$",
    re.IGNORECASE,
)

SCHEDULE_TITLE_HINTS = {
    "DOOR_WINDOW": ("door", "window", "opening", "glazing", "أبواب", "ابواب", "شبابيك", "فتحات"),
    "FINISH": ("finish", "finishes", "flooring", "تشطيب", "تشطيبات"),
    "STRUCTURAL": ("column", "beam", "footing", "foundation", "slab", "أعمدة", "اعمدة", "كمرات", "قواعد", "بلاطات"),
    "ELECTRICAL_DB": (
        "panel",
        "db",
        "smdb",
        "mdb",
        "msb",
        "distribution",
        "circuit",
        "breaker",
        "feeder",
        "لوحة",
        "لوحه",
        "توزيع",
        "دوائر",
        "دائرة",
        "قاطع",
        "مغذي",
    ),
    "MEP": ("valve", "pipe", "fixture", "equipment", "luminaire", "مواسير", "محابس", "معدات"),
}

NTS_MARKER_RE = re.compile(
    r"(?:\bN\.?\s*T\.?\s*S\.?\b|\bNOT\s+TO\s+SCALE\b|\bNO\s+SCALE\b|بدون\s+مقياس|غير\s+خاضع\s+للمقياس)",
    re.IGNORECASE,
)
SLD_SCHEMATIC_TITLE_RE = re.compile(
    r"(?:\bsingle[\s\-]+line\s+diagram\b|\bone[\s\-]+line\s+diagram\b|\bschematic\s+(?:riser|diagram)\b|"
    r"\briser\s+(?:diagram|schematic)\b|\bSLD\b|"
    r"مخطط\s+[أا]حادي\s+الخط|مخطط\s+صاعد|رسم\s+تخطيطي\s+كهرب)",
    re.IGNORECASE,
)
SLD_CROSSREF_NOTE_RE = re.compile(r"^\s*(?:see|refer\s+to|per|note\s*\d*[:\.]|راجع|انظر)\b", re.IGNORECASE)


def detect_nts_or_sld_texts(texts: list[str]) -> bool:
    """Detects true NTS markers or Single Line Diagram / Schematic Riser titles without tripping on cross-ref notes."""
    for raw in texts:
        line = str(raw or "").strip()
        if not line:
            continue
        if NTS_MARKER_RE.search(line):
            return True
        if len(line) <= 95 and not SLD_CROSSREF_NOTE_RE.match(line) and SLD_SCHEMATIC_TITLE_RE.search(line):
            return True
    return False


@dataclass
class DecodedTextEntity:
    handle: str
    layer: str
    text: str
    x: float
    y: float
    height: float
    is_readable: bool
    is_arabic: bool
    encoding_method: str


def extract_all_texts(doc: ezdxf.document.Drawing) -> tuple[list[DecodedTextEntity], dict[str, int]]:
    """Extracts and deterministically decodes all Model Space TEXT, MTEXT, and INSERT ATTRIB texts."""
    msp = doc.modelspace()
    codepage = str(doc.header.get("$DWGCODEPAGE", "ANSI_1252"))
    style_fonts: dict[str, str] = {}
    try:
        for st in doc.styles:
            style_fonts[st.dxf.name.lower()] = str(st.dxf.get("font", ""))
    except Exception:
        pass

    results: list[DecodedTextEntity] = []
    stats: dict[str, int] = defaultdict(int)

    def _record(handle: str, layer: str, raw: str, style_name: str, x: float, y: float, h: float) -> None:
        if not raw or not str(raw).strip():
            return
        font = style_fonts.get((style_name or "standard").lower(), "")
        dec = decode_cad_text(str(raw), style_font=font, dwg_codepage=codepage)
        stats["total"] += 1
        stats[dec.encoding_method] += 1
        if dec.is_arabic:
            stats["arabic_count"] += 1
        if not dec.is_readable:
            stats["unreadable_count"] += 1
        results.append(
            DecodedTextEntity(
                handle=handle,
                layer=layer,
                text=dec.text,
                x=x,
                y=y,
                height=h,
                is_readable=dec.is_readable,
                is_arabic=dec.is_arabic,
                encoding_method=dec.encoding_method,
            )
        )

    for e in msp:
        et = e.dxftype()
        if et == "TEXT":
            ins = e.dxf.get("insert", (0.0, 0.0, 0.0))
            _record(
                e.dxf.get("handle", ""),
                e.dxf.get("layer", "0"),
                e.dxf.get("text", ""),
                e.dxf.get("style", "Standard"),
                float(ins[0]),
                float(ins[1]),
                float(e.dxf.get("height", 0.2)),
            )
        elif et == "MTEXT":
            ins = e.dxf.get("insert", (0.0, 0.0, 0.0))
            _record(
                e.dxf.get("handle", ""),
                e.dxf.get("layer", "0"),
                e.text,
                e.dxf.get("style", "Standard"),
                float(ins[0]),
                float(ins[1]),
                float(e.dxf.get("char_height", 0.2)),
            )
        elif et == "INSERT":
            try:
                for att in e.attribs:
                    ins = att.dxf.get("insert", e.dxf.get("insert", (0.0, 0.0, 0.0)))
                    _record(
                        att.dxf.get("handle", e.dxf.get("handle", "")),
                        att.dxf.get("layer", e.dxf.get("layer", "0")),
                        att.dxf.get("text", ""),
                        att.dxf.get("style", "Standard"),
                        float(ins[0]),
                        float(ins[1]),
                        float(att.dxf.get("height", 0.2)),
                    )
            except Exception:
                pass

    return results, dict(stats)


DATUM_ELEVATION_PHRASE_RE = re.compile(
    r"\b(?:finish(?:ed)?\s+surface|surface|floor|spot|datum|invert|grade|ground|slab|top\s+of|bottom\s+of|roof|ceiling|sill|head|base)\s+elevations?\b|"
    r"\belevation\s+(?:relative\s+to|datum|mark|tag|callout|above|below)\b",
    re.IGNORECASE,
)
CODE_SECTION_CITATION_RE = re.compile(
    r"\b(?:per\s+[a-z0-9\-]+\s+)?sections?\s+\d+(?:\.\d+)+(?:\.[a-z0-9]+)*\b|"
    r"\bplans?\s*(?:,\s*elevations?\s*)?(?:and|&)\s+sections?\b|"
    r"\b(?:see|refer\s+to|per)\s+(?:building\s+|code\s+)?sections?\b",
    re.IGNORECASE,
)
# Numbered BIM/Revit storey-level datum bubbles (e.g. "01. Ground Floor", "02. First Floor", "L1 - Ground Floor")
# appear on BOTH elevations/sections AND plans; strip them before plan-title matching so elevation sheets aren't hijacked!
LEVEL_DATUM_MARKER_RE = re.compile(
    r"^\s*(?:level|lvl|l)?\s*0?\d{1,2}\s*[\.\-\:\)]\s*(?:ground|first|second|third|fourth|typical|upper|lower|mezzanine|basement)\s+floor\b",
    re.IGNORECASE,
)
EXPLICIT_PLAN_TITLE_RE = re.compile(
    r"(?:\b(?:floor|building|roof|site|level|ceiling|architectural|structural|demolition|enlarged|foundation|framing|layout|distribution|"
    r"hvac|mep|mechanical|electrical|plumbing|lighting|piping|drainage|fire(?:\s+protection)?|sprinkler)\s+plans?\b|"
    r"grundriss|plantegning|pianta|(?:ال)?مسقط\s+(?:ال)?[أا]فقي|بلان|mặt\s+bằng)",
    re.IGNORECASE,
)


ELEV_LEVEL_CUE_RE = re.compile(
    r"\b(?:ground\s+level|roof\s+level|ridge(?:\s+level)?|parapet(?:\s+level)?|eaves?\s+level|"
    r"finished\s+grade|natural\s+ground\s+level|front\s+elevation|rear\s+elevation|side\s+elevation|"
    r"north\s+elevation|south\s+elevation|east\s+elevation|west\s+elevation)\b",
    re.IGNORECASE,
)
ELEV_LAYER_OR_STEM_RE = re.compile(
    r"(?:^|[\-_\s])(?:front|rear|north|south|east|west|side|building|exterior|main)?[\-_\s]?"
    r"(?:elev|elevation|elevations|facade|façade|ansicht|fassade)(?:$|[\-_\s\d])",
    re.IGNORECASE,
)


def classify_view_type_from_texts(
    texts: list[str],
    *,
    layer_names: list[str] | None = None,
    source_name: str = "",
) -> tuple[ViewType, list[str]]:
    """Classifies a view region into PLAN, ELEVATION, SECTION, DETAIL, or SCHEDULE from title labels."""
    # Strip floor/datum elevation phrases and dotted building-code section citations (e.g. "SECTION 703.6", "CBC SECTION 907.2.10.3")
    cleaned_texts = [CODE_SECTION_CITATION_RE.sub(" ", DATUM_ELEVATION_PHRASE_RE.sub(" ", t)) for t in texts]
    joined = "\n".join(cleaned_texts)
    evidence: list[str] = []

    elev_re = re.compile(
        r"(?:\b(elevation|elevations|facade|façade|front\s+view|rear\s+view|ansicht|fassade|alzado|fachada|elewacja|pohled)\b"
        r"|(?:ال)?واجه[ةه]|mặt\s+đứng)",
        re.IGNORECASE,
    )
    sec_re = re.compile(
        r"(?:\b(section[ \t]+[a-z0-9\-]+|cross[ \t\-]?section|longitudinal[ \t]+section|"
        r"building[ \t]+sections?|wall[ \t]+sections?|typical[ \t]+sections?|sections|"
        r"schnitt(?:e)?(?:\s+[a-z0-9\-]+)?|querschnitt|coupe(?:\s+[a-z0-9\-]+)?|corte(?:s)?(?:\s+[a-z0-9\-]+)?|"
        r"sección|przekrój|řez(?:\s+[a-z0-9\-]+)?)\b"
        r"|قطاع[ \t]+(?:نمطي|رأسي|راسي|عرضي|طولي|في|أ|ب|[A-Za-z0-9])|mặt\s+cắt)",
        re.IGNORECASE,
    )
    plan_re = re.compile(
        r"(?:\b((?:floor|building|roof|site|level|ceiling|architectural|structural|demolition|enlarged|foundation|framing|layout|distribution|"
        r"hvac|mep|mechanical|electrical|plumbing|lighting|piping|drainage|fire(?:\s+protection)?|sprinkler)\s+plans?|"
        r"ground\s+floor|first\s+floor|typical\s+floor|working\s+drawing|grundriss|plantegning|pianta)\b"
        r"|(?:ال)?مسقط\s+(?:ال)?[أا]فقي|بلان|لوح[ةه]\s+(?:ال)?[أا]ساسات|^(?:ال)?[أا]ساسات$|تسليح\s+(?:ال)?دور|mặt\s+bằng)",
        re.IGNORECASE | re.MULTILINE,
    )
    sched_re = re.compile(
        r"(?:\b(schedule\s+of|door\s+schedule|window\s+schedule|finish\s+schedule|column\s+schedule|beam\s+schedule|"
        r"footing\s+schedule|door\s+and\s+window\s+schedule|joist\s+(?:and|&)\s+girder\s+schedule|"
        r"girder\s+schedule|joist\s+schedule|equipment\s+schedule|panel(?:board)?\s+schedule|db\s+schedule|"
        r"distribution\s+board\s+schedule|smdb\s+schedule|mdb\s+schedule|msb\s+schedule|feeder\s+schedule|"
        r"cable\s+schedule|circuit\s+schedule|load\s+schedule|fixture\s+schedule|"
        r"slab\s+schedule|wall\s+schedule|pile\s+schedule|lintel\s+schedule|mechanical\s+schedule|air\s+handler\s+schedule)\b"
        r"|danh\s+mục\s+bản\s+vẽ|thống\s+kê\s+vật\s+liệu|bảng\s+khối\s+lượng|bảng\s+thống\s+kê"
        r"|(?:ج?دول)\s*(?:نماذج|القواعد|الاعمد[ةه]|الأعمد[ةه]|السملات|الكمرات|ال:مرات|الأبواب|الابواب|الشبابيك|التشطيبات|لوح[ةه]|لوحات|توزيع|دوائر|أحمال|احمال|كابلات))",
        re.IGNORECASE,
    )
    det_re = re.compile(
        r"(?:\b(detail\s+[0-9a-z]+|typical\s+details?|connection\s+details?|enlarged\s+detail)\b"
        r"|chi\s+tiết|تفصيل[ةه]|تفاصيل)",
        re.IGNORECASE,
    )

    plan_ev: list[str] = []
    explicit_plan_ev: list[str] = []
    sec_ev: list[str] = []
    elev_ev: list[str] = []
    elev_level_ev: list[str] = []
    det_ev: list[str] = []
    sched_ev: list[str] = []

    for orig_line, line in zip(texts, cleaned_texts, strict=True):
        s = line.strip()
        orig_s = orig_line.strip()
        if not s or len(orig_s) > 120:
            continue
        matched = False
        s_for_plan = LEVEL_DATUM_MARKER_RE.sub("", s).strip()
        if s_for_plan and plan_re.search(s_for_plan):
            plan_ev.append(orig_s)
            if EXPLICIT_PLAN_TITLE_RE.search(s_for_plan):
                explicit_plan_ev.append(orig_s)
            matched = True
        if elev_re.search(s):
            elev_ev.append(orig_s)
            matched = True
        elif ELEV_LEVEL_CUE_RE.search(orig_s):
            elev_level_ev.append(orig_s)
            matched = True
        if sec_re.search(s):
            sec_ev.append(orig_s)
            matched = True
        if det_re.search(s):
            det_ev.append(orig_s)
            matched = True
        if sched_re.search(s):
            sched_ev.append(orig_s)
            matched = True
        if matched:
            evidence.append(orig_s)

    joined_for_plan = "\n".join(LEVEL_DATUM_MARKER_RE.sub("", t) for t in cleaned_texts)
    has_plan = bool(plan_ev or plan_re.search(joined_for_plan))
    has_explicit_plan = bool(explicit_plan_ev or EXPLICIT_PLAN_TITLE_RE.search(joined_for_plan))
    has_elev = bool(elev_ev or elev_re.search(joined))
    has_sec = bool(sec_ev or sec_re.search(joined))
    has_sched = bool(sched_ev or sched_re.search(joined))
    has_det = bool(det_ev or det_re.search(joined))

    if has_sched and not has_explicit_plan and len(sched_ev) >= max(1, len(elev_ev)):
        return "SCHEDULE", (sched_ev + evidence)[:5]
    if has_elev and (not has_plan or (not has_explicit_plan and len(elev_ev) >= 2)):
        return "ELEVATION", (elev_ev + evidence)[:5]
    if has_sec and (not has_plan or (not has_explicit_plan and len(sec_ev) >= 2)):
        return "SECTION", (sec_ev + evidence)[:5]
    if has_plan:
        return "PLAN", (plan_ev + evidence)[:5]
    if has_sched and not (has_plan or has_elev or has_sec):
        return "SCHEDULE", (sched_ev + evidence)[:5]
    if has_det:
        return "DETAIL", (det_ev + evidence)[:5]
    if elev_level_ev:
        return "ELEVATION", elev_level_ev[:5]
    if layer_names:
        elev_layers = [ln for ln in layer_names if ELEV_LAYER_OR_STEM_RE.search(ln)]
        if elev_layers and not any(re.search(r"(?:room|door|furn|floor|plan)", ln, re.I) for ln in layer_names):
            return "ELEVATION", [f"layer:{elev_layers[0]}"]
    if source_name and ELEV_LAYER_OR_STEM_RE.search(source_name):
        return "ELEVATION", [f"file:{source_name}"]
    return "PLAN" if texts else "UNKNOWN", evidence[:5]


def detect_views_and_clusters(
    doc: ezdxf.document.Drawing,
    items: list[ExtractedGeomItem],
    texts: list[DecodedTextEntity],
    extents_bbox: list[float],
    *,
    source_name: str = "",
) -> list[ViewCluster]:
    """Detects distinct drawing regions via Paper Space Viewports or Model Space spatial clustering."""
    geom_items = [it for it in items if it.geom is not None and not it.geom.is_empty]
    total_geom = len(geom_items)
    geom_tree = STRtree([it.geom for it in geom_items]) if geom_items else None
    all_layers_doc = sorted({it.layer for it in geom_items if it.layer})

    # 1. Check Paper Space Layout Viewports mapped back to Model Space crop boxes
    raw_vps: list[tuple[str, str, Polygon, set[int], list[str], list[float], list[str]]] = []
    min_vp_ents = max(5, int(total_geom * 0.05)) if total_geom >= 20 else 1
    try:
        for layout in doc.layouts:
            if layout.name.lower() == "model":
                continue
            vps = [e for e in layout if e.dxftype() == "VIEWPORT" and int(e.dxf.get("id", 1)) > 1]
            for idx, vp in enumerate(vps, start=1):
                vc = vp.dxf.get("view_center_point", (0.0, 0.0, 0.0))
                vh = float(vp.dxf.get("view_height", 0.0))
                pw = float(vp.dxf.get("width", 1.0))
                ph = float(vp.dxf.get("height", 1.0))
                if vh <= 1e-6 or ph <= 1e-6 or geom_tree is None:
                    continue
                vw = vh * (pw / ph)
                tx = float(vp.dxf.get("view_target_point", (0.0, 0.0, 0.0))[0]) + float(vc[0])
                ty = float(vp.dxf.get("view_target_point", (0.0, 0.0, 0.0))[1]) + float(vc[1])
                vbox = [round(tx - vw / 2, 3), round(ty - vh / 2, 3), round(tx + vw / 2, 3), round(ty + vh / 2, 3)]
                rpoly = box(*vbox)
                ent_ids = {int(ci) for ci in geom_tree.query(rpoly) if rpoly.intersects(geom_items[int(ci)].geom)}
                if len(ent_ids) < min_vp_ents:
                    continue
                vtexts = [t.text for t in texts if rpoly.contains(Point(t.x, t.y))]
                vlayers = sorted({geom_items[ci].layer for ci in ent_ids if geom_items[ci].layer})
                raw_vps.append((layout.name, f"VP_{layout.name}_{idx}", rpoly, ent_ids, vtexts, vbox, vlayers))
    except Exception:
        pass

    # Deduplicate identical, >=90% overlapping, or cross-layout strictly nested Paper Space viewports
    raw_vps.sort(key=lambda rec: (-len(rec[3]), rec[2].area))
    kept_vp_recs: list[tuple[str, str, Polygon, set[int], list[str], list[float], list[str]]] = []
    for rec in raw_vps:
        lay_name, _vid, rpoly, ent_ids, _vtexts, _vbox, _vlayers = rec
        is_dup = False
        for k_lay, _kvid, kpoly, k_ents, _kt, _kb, _kl in kept_vp_recs:
            inter_a = rpoly.intersection(kpoly).area
            min_a = min(rpoly.area, kpoly.area)
            union_a = rpoly.area + kpoly.area - inter_a
            iou = inter_a / union_a if union_a > 1e-9 else 0.0
            contain = inter_a / min_a if min_a > 1e-9 else 0.0
            ent_union = len(ent_ids | k_ents)
            ent_jaccard = len(ent_ids & k_ents) / ent_union if ent_union > 0 else 0.0
            if iou >= 0.90 or ent_jaccard >= 0.90 or (lay_name != k_lay and contain >= 0.95):
                is_dup = True
                break
        if not is_dup:
            kept_vp_recs.append(rec)

    views: list[ViewCluster] = []
    for lay_name, vid, _rpoly, ent_ids, vtexts, vbox, vlayers in kept_vp_recs:
        vtype, ev = classify_view_type_from_texts(vtexts, layer_names=vlayers, source_name=source_name)
        views.append(
            ViewCluster(
                view_id=vid,
                view_type=vtype,
                title=ev[0] if ev else f"{lay_name} Viewport {vid.rsplit('_', 1)[-1]}",
                bbox=vbox,
                entity_count=len(ent_ids),
                detected_from="viewport",
                evidence_texts=ev,
                is_nts=detect_nts_or_sld_texts(vtexts),
            )
        )

    union_vp_ents: set[int] = set()
    for rec in kept_vp_recs:
        union_vp_ents.update(rec[3])

    if len(views) >= 2 and total_geom > 0 and len(union_vp_ents) >= int(total_geom * 0.25):
        return views

    # If duplicate/nested Paper Space viewports across layouts collapsed to a single viewport framing >=85% of Model Space
    # (e.g. Lab01/Lab07/10_Commercial), treat Model Space as a single cohesive drawing unless explicit title frames exist.
    single_full_vp = (
        len(raw_vps) >= 2
        and len(kept_vp_recs) == 1
        and total_geom > 0
        and len(kept_vp_recs[0][3]) >= int(total_geom * 0.85)
    )

    # 2. Detect separated spatial clusters / large rectangular sheet frames in Model Space
    total_w = extents_bbox[2] - extents_bbox[0]
    total_h = extents_bbox[3] - extents_bbox[1]
    if total_w <= 1e-6 or total_h <= 1e-6 or not items:
        all_t = [t.text for t in texts]
        vt, ev = classify_view_type_from_texts(all_t, layer_names=all_layers_doc, source_name=source_name)
        return [
            ViewCluster(
                view_id="MODEL_MAIN",
                view_type=vt,
                title=ev[0] if ev else "Model Space Main View",
                bbox=extents_bbox,
                entity_count=len(items),
                detected_from="model_extents",
                evidence_texts=ev,
                is_nts=detect_nts_or_sld_texts(all_t),
            )
        ]

    # Look for large title-block rectangles each enclosing >= 5% of total canvas area
    frame_candidates: list[Polygon] = []
    canvas_area = total_w * total_h
    for it in items:
        if it.geom_kind == "closed_poly" and isinstance(it.geom, Polygon):
            b = it.geom.bounds
            bw, bh = b[2] - b[0], b[3] - b[1]
            b_area = bw * bh
            if 0.06 * canvas_area <= b_area <= 0.85 * canvas_area:
                rect_ratio = it.geom.area / b_area if b_area > 0 else 0.0
                if rect_ratio >= 0.96:
                    frame_candidates.append(box(*b))

    # Keep non-overlapping distinct frames
    frame_candidates.sort(key=lambda g: g.area, reverse=True)
    distinct_frames: list[Polygon] = []
    for fc in frame_candidates:
        if all(fc.intersection(df).area / min(fc.area, df.area) < 0.25 for df in distinct_frames):
            ecount = sum(1 for it in items if it.geom is not None and fc.intersects(it.geom))
            if ecount >= max(15, int(len(items) * 0.05)):
                distinct_frames.append(fc)

    if len(distinct_frames) >= 2:
        out_clusters: list[ViewCluster] = []
        for idx, df in enumerate(sorted(distinct_frames, key=lambda g: (g.bounds[0], -g.bounds[1])), start=1):
            b = [round(v, 3) for v in df.bounds]
            vtexts = [t.text for t in texts if df.contains(Point(t.x, t.y))]
            ecount = sum(1 for it in items if it.geom is not None and df.intersects(it.geom))
            vtype, ev = classify_view_type_from_texts(vtexts)
            out_clusters.append(
                ViewCluster(
                    view_id=f"FRAME_{idx}",
                    view_type=vtype,
                    title=ev[0] if ev else f"Drawing Sheet Frame {idx}",
                    bbox=b,
                    entity_count=ecount,
                    detected_from="title_frame",
                    evidence_texts=ev,
                    is_nts=detect_nts_or_sld_texts(vtexts),
                )
            )
        return out_clusters

    # 3. Spatial density clustering inside a single shared title-block sheet (e.g. combined Arch + Struct CAD sheets)
    gitems = geom_items
    if not single_full_vp and len(gitems) >= 80:
        xs = sorted((it.geom.bounds[0] + it.geom.bounds[2]) * 0.5 for it in gitems)
        ys = sorted((it.geom.bounds[1] + it.geom.bounds[3]) * 0.5 for it in gitems)
        n_g = len(xs)
        cx0, cx1 = xs[int(n_g * 0.02)], xs[int(n_g * 0.98)]
        cy0, cy1 = ys[int(n_g * 0.02)], ys[int(n_g * 0.98)]
        core_w = max(1e-3, cx1 - cx0)
        core_h = max(1e-3, cy1 - cy0)
        core_box = box(cx0 - 0.1 * core_w, cy0 - 0.1 * core_h, cx1 + 0.1 * core_w, cy1 + 0.1 * core_h)

        local_items: list[ExtractedGeomItem] = []
        local_bounds: list[tuple[float, float, float, float]] = []
        for it in gitems:
            b = it.geom.bounds
            bw = b[2] - b[0]
            bh = b[3] - b[1]
            if (bw > 0.55 * core_w and bh > 0.55 * core_h) or bw > 0.75 * core_w or bh > 0.75 * core_h:
                is_side_by_side_wall = (core_w > 1.8 * core_h) and (bw <= 0.35 * core_w)
                is_stacked_wall = (core_h > 1.8 * core_w) and (bh <= 0.35 * core_h)
                if not (is_side_by_side_wall or is_stacked_wall):
                    continue
            if not core_box.intersects(it.geom):
                continue
            local_items.append(it)
            local_bounds.append((float(b[0]), float(b[1]), float(b[2]), float(b[3])))

        if len(local_bounds) >= 60:
            gap = max(1e-3, min(core_w, core_h) * 0.015)
            m = len(local_bounds)
            parent = list(range(m))

            def _find(i: int) -> int:
                while parent[i] != i:
                    parent[i] = parent[parent[i]]
                    i = parent[i]
                return i

            def _union(i: int, j: int) -> None:
                ri, rj = _find(i), _find(j)
                if ri != rj:
                    parent[ri] = rj

            # Pure-Python sweep-line Union-Find on dilated AABBs (zero external deps, O(n log n))
            order = sorted(range(m), key=lambda idx: local_bounds[idx][0])
            for pos_a in range(m):
                ia = order[pos_a]
                _ax0, ay0, ax1, ay1 = local_bounds[ia]
                lim_x = ax1 + 2.0 * gap
                ay0_g, ay1_g = ay0 - gap, ay1 + gap
                for pos_b in range(pos_a + 1, m):
                    ib = order[pos_b]
                    bx0, by0, _bx1, by1 = local_bounds[ib]
                    if bx0 > lim_x:
                        break
                    if by1 + gap >= ay0_g and by0 - gap <= ay1_g:
                        _union(ia, ib)

            comp_boxes: dict[int, list[float]] = {}
            comp_counts: dict[int, int] = {}
            comp_layers: dict[int, set[str]] = defaultdict(set)
            for idx, (x0, y0, x1, y1) in enumerate(local_bounds):
                root = _find(idx)
                if local_items[idx].layer:
                    comp_layers[root].add(local_items[idx].layer)
                if root not in comp_boxes:
                    comp_boxes[root] = [x0, y0, x1, y1]
                    comp_counts[root] = 1
                else:
                    cb = comp_boxes[root]
                    cb[0] = min(cb[0], x0)
                    cb[1] = min(cb[1], y0)
                    cb[2] = max(cb[2], x1)
                    cb[3] = max(cb[3], y1)
                    comp_counts[root] += 1

            min_ent = max(20, int(m * 0.02))
            kept_comps = [
                (comp_counts[r], [round(v, 3) for v in cb], sorted(comp_layers.get(r, set())))
                for r, cb in comp_boxes.items()
                if comp_counts[r] >= min_ent and cb[2] > cb[0] and cb[3] > cb[1]
            ]
            kept_comps.sort(key=lambda pair: (round(pair[1][1], 1), round(pair[1][0], 1)))

            spatial_clusters: list[ViewCluster] = []
            for ecount, sb, cl_layers in kept_comps:
                # Include title/datum labels placed just below, above, or beside the view boundary
                sb_w = sb[2] - sb[0]
                sb_h = sb[3] - sb[1]
                tx_pad = max(gap * 4.0, sb_w * 0.05)
                ty_bot = max(gap * 5.0, sb_h * 0.35)
                ty_top = max(gap * 3.0, sb_h * 0.25)
                tbox = box(sb[0] - tx_pad, sb[1] - ty_bot, sb[2] + tx_pad, sb[3] + ty_top)
                vtexts = [t.text for t in texts if tbox.contains(Point(t.x, t.y))]
                vtype, ev = classify_view_type_from_texts(vtexts, layer_names=cl_layers, source_name=source_name)
                spatial_clusters.append(
                    ViewCluster(
                        view_id=f"VIEW_{len(spatial_clusters) + 1}",
                        view_type=vtype,
                        title=ev[0] if ev else f"Drawing Region {len(spatial_clusters) + 1}",
                        bbox=sb,
                        entity_count=ecount,
                        detected_from="spatial_cluster",
                        evidence_texts=ev,
                        is_nts=detect_nts_or_sld_texts(vtexts),
                    )
                )

            non_schedule_views = [vc for vc in spatial_clusters if vc.view_type != "SCHEDULE"]
            if len(non_schedule_views) >= 2:
                return spatial_clusters

    all_t = [t.text for t in texts]
    vt, ev = classify_view_type_from_texts(all_t, layer_names=all_layers_doc, source_name=source_name)
    return [
        ViewCluster(
            view_id="MODEL_MAIN",
            view_type=vt,
            title=ev[0] if ev else "Model Space Main View",
            bbox=extents_bbox,
            entity_count=len(items),
            detected_from="model_extents",
            evidence_texts=ev,
            is_nts=detect_nts_or_sld_texts(all_t),
        )
    ]


def _level_tag_family(level_tag: str) -> str:
    """Groups spot-level tags into physically compatible families so GL/IL/FFL never cross-subtract."""
    t = (level_tag or "").upper().replace(".", "")
    if t in ("IL", "INV", "INVERT"):
        return "INVERT"
    if t in ("GL", "NGL"):
        return "GROUND"
    if t in ("TOC", "BOC", "TOP", "BOP", "CL"):
        return "UTILITY_PIPE"
    return "ARCHITECTURAL_STRUCTURAL"


def extract_spot_levels(texts: list[DecodedTextEntity], views: list[ViewCluster]) -> tuple[list[SpotLevelItem], list[dict[str, Any]]]:
    """Parses architectural, structural, and infrastructure spot/section elevation levels and deltas."""
    levels: list[SpotLevelItem] = []
    view_boxes = [(v.view_id, box(*v.bbox)) for v in views if len(v.bbox) == 4]

    for t in texts:
        if not t.is_readable:
            continue
        for idx, pat in enumerate(LEVEL_PATTERNS):
            matched_any = False
            for m in pat.finditer(t.text):
                if idx == 0:
                    tag = m.group(1).upper()
                    val_str = m.group(2).replace(" ", "").replace("±", "0")
                else:
                    sign = m.group(1)
                    tag = "DATUM"
                    val_str = ("-" if sign == "-" else "") + m.group(2)
                try:
                    val = float(val_str)
                except ValueError:
                    continue
                if abs(val) > 5000:
                    continue
                vid = "MODEL_MAIN"
                pt = Point(t.x, t.y)
                for v_id, vb in view_boxes:
                    if vb.contains(pt):
                        vid = v_id
                        break
                levels.append(
                    SpotLevelItem(
                        raw_text=t.text[:60],
                        elevation_value=round(val, 4),
                        level_tag=tag,
                        position=[round(t.x, 3), round(t.y, 3)],
                        view_id=vid,
                        layer=t.layer,
                    )
                )
                matched_any = True
            if matched_any:
                break

    # Compute meaningful height deltas strictly within compatible tag families per view
    deltas: list[dict[str, Any]] = []
    by_view_fam: dict[tuple[str, str], list[float]] = defaultdict(list)
    for lv in levels:
        by_view_fam[(lv.view_id, _level_tag_family(lv.level_tag))].append(lv.elevation_value)

    for (vid, fam), vals in by_view_fam.items():
        uniq = sorted({round(v, 3) for v in vals})
        for i in range(len(uniq) - 1):
            diff = round(uniq[i + 1] - uniq[i], 4)
            if diff > 0.15:
                deltas.append({
                    "view_id": vid,
                    "tag_family": fam,
                    "from_level": uniq[i],
                    "to_level": uniq[i + 1],
                    "delta": diff,
                })
    return levels, deltas[:20]


def _extract_native_acad_tables(
    doc: ezdxf.document.Drawing,
    start_idx: int,
    classify_fn: Any,
) -> tuple[list[ExtractedSchedule], int]:
    """Parses unexploded AutoCAD ACAD_TABLE entities directly from AcDbTable DXF tags (R2004 & R2007+) with alignment validation."""
    from ezdxf.lldxf.tags import Tags, group_tags

    msp = doc.modelspace()
    codepage = str(doc.header.get("$DWGCODEPAGE", "ANSI_1252"))
    tables_out: list[ExtractedSchedule] = []
    sched_idx = start_idx

    def _decode_cell(raw_val: str) -> str:
        if not raw_val or not str(raw_val).strip():
            return ""
        dec = decode_cad_text(str(raw_val), dwg_codepage=codepage)
        cleaned = re.sub(r"\s+", " ", dec.text.replace("\n", " ")).strip()
        return cleaned

    def _extract_cell_text_from_tags(cell_tags: Tags) -> tuple[str, bool]:
        merged = int(cell_tags.get_first_value(173, 0) or 0) != 0
        # R2007+ format: prefer 302 (formatted/display string) or 300 (raw string) inside CELL_VALUE block
        val_302 = [str(t.value) for t in cell_tags if t.code == 302 and str(t.value).strip()]
        if val_302:
            return _decode_cell(" ".join(val_302)), merged
        val_300 = [str(t.value) for t in cell_tags if t.code == 300 and str(t.value).strip()]
        if val_300:
            return _decode_cell(" ".join(val_300)), merged
        # R2004 / BricsCAD format: text chunks in group codes (2, ..., 1) or (3, ..., 1)
        chunks = [str(t.value) for t in cell_tags if 1 <= t.code <= 3]
        if chunks:
            return _decode_cell("".join(chunks)), merged
        return "", merged

    for entity in msp:
        if entity.dxftype() != "ACAD_TABLE":
            continue

        grid_matrix: list[list[str]] = []
        bbox = [0.0, 0.0, 0.0, 0.0]

        try:
            xtags = getattr(entity, "xtags", None)
            acdb_table = xtags.get_subclass("AcDbTable") if xtags is not None else None
        except Exception:
            acdb_table = None

        if acdb_table is not None:
            nrows = int(acdb_table.get_first_value(91, 0) or 0)
            ncols = int(acdb_table.get_first_value(92, 0) or 0)
            row_heights = [float(t.value) for t in acdb_table if t.code == 141]
            col_widths = [float(t.value) for t in acdb_table if t.code == 142]
            try:
                ins = (
                    entity.get_insert_location()
                    if hasattr(entity, "get_insert_location")
                    else entity.dxf.get("insert", (0.0, 0.0, 0.0))
                )
                ix, iy = float(ins[0]), float(ins[1])
            except Exception:
                ix, iy = 0.0, 0.0
            total_w = sum(w for w in col_widths if w > 0)
            total_h = sum(h for h in row_heights if h > 0)
            if total_w > 0 and total_h > 0:
                bbox = [round(ix, 3), round(iy - total_h, 3), round(ix + total_w, 3), round(iy, 3)]

            # Split cells strictly by group code 171 (every ACAD_TABLE cell begins with 171=cell_type),
            # preserving exact nrows*ncols alignment even when cells are empty or merged!
            cell_groups_171 = [g for g in group_tags(acdb_table, splitcode=171) if g and g[0].code == 171]

            chosen_groups = cell_groups_171
            if not chosen_groups and acdb_table.has_tag(301):
                g301 = [g for g in group_tags(acdb_table, splitcode=301) if g and g[0].code == 301]
                if nrows > 0 and ncols > 0 and len(g301) == nrows * ncols:
                    chosen_groups = g301

            if nrows > 0 and ncols > 0 and len(chosen_groups) >= nrows * ncols:
                flat_cells = [_extract_cell_text_from_tags(Tags(g)) for g in chosen_groups[: nrows * ncols]]
                for r_i in range(nrows):
                    slice_cells = flat_cells[r_i * ncols : (r_i + 1) * ncols]
                    row_vals = [c[0] for c in slice_cells]
                    if any(row_vals):
                        grid_matrix.append(row_vals)

        # Fallback: reconstruct from anonymous *T... virtual_entities if AcDbTable tags were empty
        if len(grid_matrix) < 2 and hasattr(entity, "virtual_entities"):
            try:
                v_texts: list[tuple[float, float, str]] = []
                for ve in entity.virtual_entities():
                    vet = ve.dxftype()
                    if vet == "TEXT":
                        p = ve.dxf.get("insert", (0.0, 0.0, 0.0))
                        txt = _decode_cell(ve.dxf.get("text", ""))
                        if txt:
                            v_texts.append((float(p[0]), float(p[1]), txt))
                    elif vet == "MTEXT":
                        p = ve.dxf.get("insert", (0.0, 0.0, 0.0))
                        txt = _decode_cell(ve.text)
                        if txt:
                            v_texts.append((float(p[0]), float(p[1]), txt))
                if len(v_texts) >= 4:
                    xs_all = [t[0] for t in v_texts]
                    ys_all = [t[1] for t in v_texts]
                    bbox = [round(min(xs_all), 3), round(min(ys_all), 3), round(max(xs_all), 3), round(max(ys_all), 3)]
                    v_texts.sort(key=lambda t: (-t[1], t[0]))
                    row_buckets: list[list[tuple[float, float, str]]] = []
                    y_span = max(1.0, max(ys_all) - min(ys_all))
                    y_tol = max(0.05, y_span * 0.025)
                    for vt in v_texts:
                        if row_buckets and abs(vt[1] - row_buckets[-1][0][1]) <= y_tol:
                            row_buckets[-1].append(vt)
                        else:
                            row_buckets.append([vt])
                    anchor_row = max(row_buckets, key=len)
                    col_xs = sorted(t[0] for t in anchor_row)
                    if len(col_xs) >= 2:
                        for rb in row_buckets:
                            row_vals = [""] * len(col_xs)
                            for tx, _ty, tval in sorted(rb, key=lambda t: t[0]):
                                best_c = min(range(len(col_xs)), key=lambda ci: abs(tx - col_xs[ci]))
                                row_vals[best_c] = (row_vals[best_c] + " " + tval).strip()
                            if any(row_vals):
                                grid_matrix.append(row_vals)
            except Exception:
                pass

        if len(grid_matrix) < 2:
            continue

        # Detect up to 2 merged title banner rows at top (single non-empty cell)
        title_parts: list[str] = []
        start_row = 0
        while start_row < min(2, len(grid_matrix) - 2):
            non_empty = [v for v in grid_matrix[start_row] if v]
            if len(non_empty) == 1:
                title_parts.append(non_empty[0])
                start_row += 1
            else:
                break
        title = " - ".join(title_parts) if title_parts else ""

        raw_headers = grid_matrix[start_row]
        seen_h: dict[str, int] = {}
        headers: list[str] = []
        for c_i, h_val in enumerate(raw_headers):
            base = h_val.strip() if h_val.strip() else f"Col_{c_i + 1}"
            cnt = seen_h.get(base, 0) + 1
            seen_h[base] = cnt
            headers.append(base if cnt == 1 else f"{base}_{cnt}")

        data_rows: list[dict[str, str]] = []
        for r_vals in grid_matrix[start_row + 1 :]:
            if len(r_vals) != len(headers):
                r_vals = list(r_vals[: len(headers)]) + [""] * max(0, len(headers) - len(r_vals))
            if any(r_vals):
                data_rows.append({headers[i]: r_vals[i] for i in range(len(headers))})

        if not data_rows:
            continue

        skind = classify_fn(f"{title} {' '.join(headers)}")
        tables_out.append(
            ExtractedSchedule(
                schedule_id=f"ACAD_TABLE_{sched_idx}",
                title=title or f"AutoCAD Table {sched_idx}",
                schedule_type=skind,
                headers=headers,
                rows=data_rows,
                bbox=bbox,
                source_kind="ACAD_TABLE",
            )
        )
        sched_idx += 1

    return tables_out, sched_idx


def reconstruct_cad_schedules(
    doc: ezdxf.document.Drawing,
    items: list[ExtractedGeomItem],
    texts: list[DecodedTextEntity],
) -> list[ExtractedSchedule]:
    """Reconstructs schedules from both native ACAD_TABLE and hand-drawn LINE/POLYLINE grids + TEXT cells."""
    from .electrical import enrich_electrical_schedules, is_electrical_db_schedule

    schedules: list[ExtractedSchedule] = []

    def _classify_sched(title_and_headers: str) -> str:
        if is_electrical_db_schedule(title_and_headers, []):
            return "ELECTRICAL_DB"
        low = title_and_headers.lower()
        for skind, words in SCHEDULE_TITLE_HINTS.items():
            if any(w in low for w in words):
                return skind
        return "GENERIC"

    # 0. Parse native unexploded AutoCAD ACAD_TABLE entities first
    acad_tables, sched_idx = _extract_native_acad_tables(doc, start_idx=1, classify_fn=_classify_sched)
    schedules.extend(acad_tables)

    # 1. Reconstruct hand-drawn orthogonal line-grid tables
    horiz_segments: list[tuple[float, float, float]] = []  # (y, x_min, x_max)
    vert_segments: list[tuple[float, float, float]] = []   # (x, y_min, y_max)

    for it in items:
        if it.geom is None:
            continue
        coords_list = []
        if it.geom.geom_type == "LineString":
            coords_list.append(list(it.geom.coords))
        elif it.geom.geom_type == "Polygon":
            coords_list.append(list(it.geom.exterior.coords))
        for coords in coords_list:
            for i in range(len(coords) - 1):
                x1, y1 = coords[i][0], coords[i][1]
                x2, y2 = coords[i + 1][0], coords[i + 1][1]
                dx, dy = abs(x2 - x1), abs(y2 - y1)
                if dy <= max(1e-3, dx * 0.01) and dx > 0.1:
                    horiz_segments.append(((y1 + y2) * 0.5, min(x1, x2), max(x1, x2)))
                elif dx <= max(1e-3, dy * 0.01) and dy > 0.1:
                    vert_segments.append(((x1 + x2) * 0.5, min(y1, y2), max(y1, y2)))

    # Cluster horizontal lines with similar [x_min, x_max] span (>= 4 rows & >= 3 vertical dividers = table!)
    span_groups: dict[tuple[int, int], list[float]] = defaultdict(list)
    for y, xmin, xmax in horiz_segments:
        w = xmax - xmin
        tol = max(0.05, w * 0.03)
        key = (round(xmin / tol), round(xmax / tol))
        span_groups[key].append((y, xmin, xmax))

    for entries in span_groups.values():
        if len(entries) < 4:
            continue
        xmin = min(e[1] for e in entries)
        xmax = max(e[2] for e in entries)
        w = xmax - xmin
        y_tol = max(1e-3, w * 0.005)
        ys_raw = sorted((e[0] for e in entries), reverse=True)
        ys: list[float] = []
        for y in ys_raw:
            if not ys or abs(y - ys[-1]) > y_tol:
                ys.append(y)
        if len(ys) < 3 or len(ys) > 120:
            continue

        ymin, ymax = ys[-1], ys[0]
        h = ymax - ymin
        if h <= 1e-4:
            continue

        # Find vertical dividers spanning at least 50% of [ymin, ymax] inside [xmin, xmax]
        xs_raw = sorted(
            vx for vx, vy0, vy1 in vert_segments
            if (xmin - w * 0.05) <= vx <= (xmax + w * 0.05)
            and (min(vy1, ymax) - max(vy0, ymin)) >= 0.45 * h
        )
        xs: list[float] = []
        x_tol = max(1e-3, w * 0.01)
        for vx in xs_raw:
            if not xs or abs(vx - xs[-1]) > x_tol:
                xs.append(vx)
        if len(xs) < 3 or len(xs) > 25:
            continue

        # Assign texts falling inside table bounding box into (row, col) cells
        cell_texts: dict[tuple[int, int], list[str]] = defaultdict(list)
        title_candidates: list[str] = []
        for t in texts:
            if not t.is_readable:
                continue
            # Title slightly above ymax or inside merged top banner
            if xmin <= t.x <= xmax and ymax < t.y <= ymax + h * 0.25:
                title_candidates.append(t.text.strip())
                continue
            if not (xs[0] <= t.x <= xs[-1] and ys[-1] <= t.y <= ys[0]):
                continue
            r_idx = -1
            for ri in range(len(ys) - 1):
                if ys[ri + 1] <= t.y <= ys[ri]:
                    r_idx = ri
                    break
            c_idx = -1
            for ci in range(len(xs) - 1):
                if xs[ci] <= t.x <= xs[ci + 1]:
                    c_idx = ci
                    break
            if r_idx >= 0 and c_idx >= 0:
                cell_texts[(r_idx, c_idx)].append(t.text.strip())

        if len(cell_texts) < 4:
            continue

        n_rows = len(ys) - 1
        n_cols = len(xs) - 1
        grid_matrix: list[list[str]] = []
        for ri in range(n_rows):
            row_vals = [" ".join(cell_texts.get((ri, ci), [])).strip() for ci in range(n_cols)]
            if any(row_vals):
                grid_matrix.append(row_vals)

        if len(grid_matrix) < 2:
            continue

        # Detect if row 0 is a single-cell title banner
        title = title_candidates[0] if title_candidates else ""
        start_row = 0
        non_empty_r0 = [v for v in grid_matrix[0] if v]
        if len(non_empty_r0) == 1 and len(grid_matrix) >= 3:
            if not title:
                title = non_empty_r0[0]
            start_row = 1

        headers = [h_val if h_val else f"Col_{i+1}" for i, h_val in enumerate(grid_matrix[start_row])]
        data_rows: list[dict[str, str]] = []
        for r_vals in grid_matrix[start_row + 1 :]:
            if any(r_vals):
                data_rows.append({headers[i]: r_vals[i] for i in range(len(headers))})

        if not data_rows:
            continue

        skind = _classify_sched(f"{title} {' '.join(headers)}")
        schedules.append(
            ExtractedSchedule(
                schedule_id=f"SCHED_{sched_idx}",
                title=title or f"CAD Table {sched_idx}",
                schedule_type=skind,
                headers=headers,
                rows=data_rows,
                bbox=[round(xs[0], 3), round(ys[-1], 3), round(xs[-1], 3), round(ys[0], 3)],
                source_kind="GRID_LINES_TEXT",
            )
        )
        sched_idx += 1

    enrich_electrical_schedules(schedules)
    return schedules


def _grid_token_family_and_ord(raw_lbl: str) -> tuple[str, int] | None:
    """Classifies a compact multilingual grid axis label into (script_family, ordinal) with zero stopwords."""
    lbl = normalize_arabic_indic_digits(raw_lbl).strip()
    if not lbl or len(lbl) > 4:
        return None
    if re.match(r"^\d{1,2}$", lbl):
        return ("NUM", int(lbl))
    if re.match(r"^[A-Z]$", lbl):
        return ("LAT1", ord(lbl) - ord("A"))
    if re.match(r"^[A-Z]\d$", lbl):
        return (f"LAT1N_{lbl[0]}", int(lbl[1]))
    if re.match(r"^\d{1,2}[A-Z]$", lbl):
        return ("NUM", int(lbl[:-1]))
    if re.match(r"^[A-Z]{2}$", lbl):
        return (f"LAT2_{lbl[0]}", ord(lbl[1]) - ord("A"))
    if re.match(r"^[\u0621-\u064A]$", lbl):
        return ("AR1", ord(lbl))
    if re.match(r"^[\u0410-\u042F\u0401]$", lbl):
        return ("CYR1", ord(lbl))
    return None


def extract_grid_axes(items: list[ExtractedGeomItem], texts: list[DecodedTextEntity], extents_bbox: list[float]) -> GridAxisSystem:
    """Detects structural grid axes via TRIZ Collective Lattice Proof (bubbles + collinear ordinal families).

    Eliminates false positives on 'SF', 'DN', 'UP', 'WC', and sheet-border zone letters ('A-F', '1-8') with zero stopwords.
    """
    ex0, ey0, ex1, ey1 = extents_bbox[0], extents_bbox[1], extents_bbox[2], extents_bbox[3]
    total_w = max(1e-6, ex1 - ex0)
    total_h = max(1e-6, ey1 - ey0)

    # Exclude sheet-border margin zone strip (outer 3.2% of page extents) ONLY when an outer sheet border
    # exists or on PDF paper sheets, and never exclude texts on explicit grid/axis layers.
    canvas_area = total_w * total_h
    is_pdf_sheet = any(it.dxftype.startswith("PDF_") for it in items[:25])
    has_outer_sheet_border = False
    if not is_pdf_sheet and canvas_area > 1e-6:
        for it in items:
            if it.geom_kind == "closed_poly" and isinstance(it.geom, Polygon):
                b = it.geom.bounds
                ba = (b[2] - b[0]) * (b[3] - b[1])
                if ba >= 0.78 * canvas_area and (it.geom.area / max(ba, 1e-9)) >= 0.94:
                    has_outer_sheet_border = True
                    break

    apply_margin_filter = is_pdf_sheet or has_outer_sheet_border
    margin_x = total_w * 0.032
    margin_y = total_h * 0.032

    grid_texts: list[tuple[DecodedTextEntity, str, int]] = []
    for t in texts:
        if not t.is_readable:
            continue
        is_explicit_grid_txt = any(k in (t.layer or "").lower() for k in ("grid", "axis", "axes", "محاور", "محور"))
        if (
            apply_margin_filter
            and not is_explicit_grid_txt
            and (t.x < ex0 + margin_x or t.x > ex1 - margin_x or t.y < ey0 + margin_y or t.y > ey1 - margin_y)
        ):
            continue
        fo = _grid_token_family_and_ord(t.text)
        if fo is not None:
            grid_texts.append((t, fo[0], fo[1]))
    if len(grid_texts) < 2:
        return GridAxisSystem()

    med_h = sorted(max(t.height, 1e-3) for t, _, _ in grid_texts)[len(grid_texts) // 2]

    # Pre-index small circular/compact grid bubbles (compactness 4*pi*A/P^2 >= 0.60)
    bubble_polys: list[Polygon] = []
    for it in items:
        if it.geom_kind == "closed_poly" and isinstance(it.geom, Polygon) and it.raw_area > 1e-6:
            bx0, by0, bx1, by1 = it.geom.bounds
            bw, bh = bx1 - bx0, by1 - by0
            if 0.65 <= (bw / max(bh, 1e-6)) <= 1.55 and (med_h * 1.1) <= max(bw, bh) <= max(med_h * 6.5, total_w * 0.04):
                per = max(float(it.geom.length), 1e-6)
                if (4.0 * math.pi * float(it.geom.area)) / (per * per) >= 0.60:
                    bubble_polys.append(it.geom)
    bubble_tree = STRtree(bubble_polys) if bubble_polys else None

    def _has_bubble(gt: DecodedTextEntity) -> bool:
        if bubble_tree is None:
            return False
        pt = Point(gt.x, gt.y)
        return any(bubble_polys[int(bi)].contains(pt) for bi in bubble_tree.query(pt))

    # Collect raw vertical and horizontal axis candidates: (label, axis_coord, baseline_coord, family, ordinal, has_bubble, dist_score)
    v_cands: list[tuple[str, float, float, str, int, bool, float]] = []
    h_cands: list[tuple[str, float, float, str, int, bool, float]] = []

    for it in items:
        if it.geom is None or it.geom.geom_type != "LineString":
            continue
        c = list(it.geom.coords)
        if len(c) != 2:
            continue
        (x1, y1), (x2, y2) = c[0], c[1]
        dx, dy = abs(x2 - x1), abs(y2 - y1)
        is_grid_layer = any(k in it.layer.lower() for k in ("grid", "axis", "axes", "محاور", "محور"))

        if dx <= max(1e-3, dy * 0.01) and (dy >= 0.30 * total_h or (is_grid_layer and dy >= 0.14 * total_h)):
            x_mid = (x1 + x2) * 0.5
            max_end_d = max(med_h * 4.5, total_h * 0.045)
            max_trans = max(med_h * 1.8, total_w * 0.016)
            best_hit: tuple[float, str, float, str, int, bool] | None = None
            for gt, fam, ord_k in grid_texts:
                if abs(gt.x - x_mid) > max_trans:
                    continue
                d_end = min(math.hypot(gt.x - x1, gt.y - y1), math.hypot(gt.x - x2, gt.y - y2))
                if d_end <= max_end_d and (best_hit is None or d_end < best_hit[0]):
                    best_hit = (d_end, gt.text.strip(), gt.y, fam, ord_k, _has_bubble(gt))
            if best_hit is not None:
                v_cands.append((best_hit[1], round(x_mid, 4), best_hit[2], best_hit[3], best_hit[4], best_hit[5], best_hit[0]))

        elif dy <= max(1e-3, dx * 0.01) and (dx >= 0.30 * total_w or (is_grid_layer and dx >= 0.14 * total_w)):
            y_mid = (y1 + y2) * 0.5
            max_end_d = max(med_h * 4.5, total_w * 0.045)
            max_trans = max(med_h * 1.8, total_h * 0.016)
            best_hit = None
            for gt, fam, ord_k in grid_texts:
                if abs(gt.y - y_mid) > max_trans:
                    continue
                d_end = min(math.hypot(gt.x - x1, gt.y - y1), math.hypot(gt.x - x2, gt.y - y2))
                if d_end <= max_end_d and (best_hit is None or d_end < best_hit[0]):
                    best_hit = (d_end, gt.text.strip(), gt.x, fam, ord_k, _has_bubble(gt))
            if best_hit is not None:
                h_cands.append((best_hit[1], round(y_mid, 4), best_hit[2], best_hit[3], best_hit[4], best_hit[5], best_hit[0]))

    def _filter_collective_lattice(
        cands: list[tuple[str, float, float, str, int, bool, float]],
        span_perp: float,
    ) -> dict[str, float]:
        if not cands:
            return {}
        # Deduplicate by label keeping best (has_bubble desc, dist asc)
        by_lbl: dict[str, tuple[str, float, float, str, int, bool, float]] = {}
        for c_item in cands:
            prev = by_lbl.get(c_item[0])
            if prev is None or (c_item[5] and not prev[5]) or (c_item[5] == prev[5] and c_item[6] < prev[6]):
                by_lbl[c_item[0]] = c_item
        uniq = list(by_lbl.values())

        # Group by shared script family + collinear baseline band
        base_tol = max(med_h * 3.0, span_perp * 0.035)
        accepted: dict[str, float] = {}
        by_fam: dict[str, list[tuple[str, float, float, str, int, bool, float]]] = defaultdict(list)
        for u in uniq:
            by_fam[u[3]].append(u)

        for fam, grp in by_fam.items():
            # Single-axis candidate accepted ONLY if physically enclosed in a grid bubble
            if len(grp) == 1:
                if grp[0][5]:
                    accepted[grp[0][0]] = grp[0][1]
                continue
            # Cluster by collinear baseline coordinate
            grp.sort(key=lambda u: u[2])
            clusters: list[list[tuple[str, float, float, str, int, bool, float]]] = [[grp[0]]]
            for u in grp[1:]:
                if abs(u[2] - clusters[-1][0][2]) <= base_tol:
                    clusters[-1].append(u)
                else:
                    clusters.append([u])
            for cl in clusters:
                if len(cl) == 1:
                    if cl[0][5]:
                        accepted[cl[0][0]] = cl[0][1]
                    continue
                cl.sort(key=lambda u: u[1])
                ords = [u[4] for u in cl]
                all_bubbled = all(u[5] for u in cl)
                # For 2-letter Latin tokens (e.g. SF, DN vs AA, AB), require bubble OR monotonic step <= 2
                steps = [ords[k + 1] - ords[k] for k in range(len(ords) - 1)]
                inc_ok = all(1 <= st <= 4 for st in steps)
                dec_ok = all(-4 <= st <= -1 for st in steps)
                if all_bubbled or inc_ok or dec_ok or (not fam.startswith("LAT2_") and len(cl) >= 3 and sum(1 for st in steps if abs(st) <= 4) >= len(steps) - 1):
                    for u in cl:
                        accepted[u[0]] = u[1]
        return accepted

    vert_axes = _filter_collective_lattice(v_cands, total_h)
    horiz_axes = _filter_collective_lattice(h_cands, total_w)

    v_list = [{"label": k, "x": v} for k, v in sorted(vert_axes.items(), key=lambda kv: kv[1])]
    h_list = [{"label": k, "y": v} for k, v in sorted(horiz_axes.items(), key=lambda kv: kv[1])]
    return GridAxisSystem(vertical_axes=v_list, horizontal_axes=h_list)


def locate_on_grid(grid: GridAxisSystem, bbox: list[float]) -> str:
    """Returns a human-readable structural grid location string like 'Axis A-B / 1-2' for an entity bbox."""
    if not grid.vertical_axes and not grid.horizontal_axes:
        return ""
    cx = (bbox[0] + bbox[2]) * 0.5
    cy = (bbox[1] + bbox[3]) * 0.5

    # On multi-page PDFs, axes may carry optional page_x_range=[x0, x1] so distant pages never bleed into grid_ref!
    v_axes = [
        a for a in grid.vertical_axes
        if "page_x_range" not in a or (float(a["page_x_range"][0]) - 5.0 <= cx <= float(a["page_x_range"][1]) + 5.0)
    ]
    h_axes = [
        a for a in grid.horizontal_axes
        if "page_x_range" not in a or (float(a["page_x_range"][0]) - 5.0 <= cx <= float(a["page_x_range"][1]) + 5.0)
    ]

    def _span(axes: list[dict[str, Any]], key: str, val: float) -> str:
        if not axes:
            return ""
        if len(axes) == 1:
            return str(axes[0]["label"])
        coords = [float(a[key]) for a in axes]
        labels = [str(a["label"]) for a in axes]
        span_total = max(1e-6, coords[-1] - coords[0])
        snap_tol = span_total * 0.02
        for c_val, lbl in zip(coords, labels, strict=True):
            if abs(val - c_val) <= snap_tol:
                return lbl
        if val < coords[0]:
            return f"<{labels[0]}"
        if val > coords[-1]:
            return f">{labels[-1]}"
        for i in range(len(coords) - 1):
            if coords[i] <= val <= coords[i + 1]:
                return f"{labels[i]}-{labels[i+1]}"
        return ""

    vx = _span(v_axes, "x", cx)
    hy = _span(h_axes, "y", cy)
    if vx and hy:
        return f"{vx} / {hy}"
    return vx or hy


BORDER_ROOM_LAYER_RE = re.compile(
    r"(?:ttlb|title|border|frame|banda|plankopf|bildrahmen|detail|detl|sched|viewport)",
    re.IGNORECASE,
)


def extract_rooms(
    items: list[ExtractedGeomItem],
    texts: list[DecodedTextEntity],
    extents_bbox: list[float],
    max_single_page_area: float | None = None,
) -> list[RoomZoneItem]:
    """Associates room/space labels with enclosing closed polygons for spatial containment tagging."""
    canvas_area = max(1e-6, (extents_bbox[2] - extents_bbox[0]) * (extents_bbox[3] - extents_bbox[1]))
    ref_area = min(canvas_area, max_single_page_area) if (max_single_page_area and max_single_page_area > 1e-6) else canvas_area
    room_texts = [
        t
        for t in texts
        if t.is_readable
        and (
            ROOM_KEYWORDS_RE.search(t.text)
            or (
                len(t.text.strip()) <= 36
                and ROOM_NUMBERED_LABEL_RE.match(t.text.strip())
                and not INLINE_CALLOUT_RE.search(t.text)
            )
        )
    ]
    if not room_texts:
        return []

    cand_polys = [
        it for it in items
        if it.geom_kind == "closed_poly"
        and isinstance(it.geom, Polygon)
        and not BORDER_ROOM_LAYER_RE.search(it.layer or "")
        and 1e-4 * ref_area <= it.raw_area <= 0.45 * ref_area
    ]
    cand_polys.sort(key=lambda p: p.raw_area)  # Smallest enclosing room polygon wins
    poly_tree = STRtree([cp.geom for cp in cand_polys]) if cand_polys else None

    room_pts = [Point(rt.x, rt.y) for rt in room_texts]
    all_closed_by_layer: dict[str, list[ExtractedGeomItem]] = defaultdict(list)
    for it in items:
        if (
            it.geom_kind == "closed_poly"
            and isinstance(it.geom, Polygon)
            and it.raw_area > 1e-6
            and not BORDER_ROOM_LAYER_RE.search(it.layer or "")
        ):
            all_closed_by_layer[it.layer].append(it)

    rooms: list[RoomZoneItem] = []
    used_poly_idxs: set[int] = set()
    for idx, rt in enumerate(room_texts, start=1):
        if poly_tree is None:
            break
        pt = Point(rt.x, rt.y)
        matched_i: int | None = None
        cand_hits = sorted(int(ci) for ci in poly_tree.query(pt))
        for ci in cand_hits:
            if ci in used_poly_idxs:
                continue
            if cand_polys[ci].geom.contains(pt):
                matched_i = ci
                break
        if matched_i is not None:
            used_poly_idxs.add(matched_i)
            matched = cand_polys[matched_i]
            matched_poly = matched.geom
            net_area = float(matched.raw_area)
            # Deduct strictly contained interior island polygons (columns/shafts) on the same layer
            # that do not themselves carry a separate room label.
            m_b = matched_poly.bounds
            islands: list[Polygon] = []
            for cand_in in all_closed_by_layer.get(matched.layer, ()):
                if cand_in is matched or cand_in.raw_area >= net_area * 0.50:
                    continue
                ib = cand_in.geom.bounds
                if ib[0] < m_b[0] - 1e-6 or ib[1] < m_b[1] - 1e-6 or ib[2] > m_b[2] + 1e-6 or ib[3] > m_b[3] + 1e-6:
                    continue
                try:
                    inter_a = matched_poly.intersection(cand_in.geom).area
                except Exception:
                    continue
                if inter_a >= 0.99 * cand_in.geom.area and not any(cand_in.geom.contains(rpt) for rpt in room_pts):
                    islands.append(cand_in.geom)
            if islands:
                try:
                    isl_union = unary_union(islands)
                    net_area = max(0.0, float(matched_poly.area) - float(isl_union.area))
                except Exception:
                    pass
            c = matched_poly.centroid
            rooms.append(
                RoomZoneItem(
                    room_id=f"RM_{idx}",
                    name=rt.text.replace("\n", " ").strip()[:60],
                    bbox=[round(v, 3) for v in matched_poly.bounds],
                    area_raw=round(net_area, 4),
                    perimeter_raw=round(matched.raw_length, 4),
                    centroid=[round(c.x, 3), round(c.y, 3)],
                    layer=matched.layer,
                )
            )
    return rooms


def _resolve_dimension_lfac(doc: ezdxf.document.Drawing, entity: Any, header_dimlfac: float) -> float:
    """Resolves effective DIMLFAC from per-entity DSTYLE XDATA (code 144), DIMSTYLE, and $DIMLFAC header."""
    # 1. Explicit per-entity DSTYLE XDATA code 144 override takes highest priority
    try:
        if entity.has_xdata("ACAD"):
            xtags = list(entity.get_xdata("ACAD"))
            in_dstyle = False
            for ti, (code, val) in enumerate(xtags):
                if code == 1000 and str(val).upper() == "DSTYLE":
                    in_dstyle = True
                elif in_dstyle and code == 1070 and int(val) == 144 and ti + 1 < len(xtags):
                    nxt_code, nxt_val = xtags[ti + 1]
                    if nxt_code == 1040:
                        ov_val = float(nxt_val)
                        if math.isfinite(ov_val) and abs(ov_val) > 1e-9:
                            return ov_val
    except Exception:
        pass

    # 2. ezdxf DimStyleOverride (covers both XDATA and dimstyle lookup cleanly)
    try:
        from ezdxf.entities.dimstyleoverride import DimStyleOverride

        dso = DimStyleOverride(entity)
        dso_val = dso.get("dimlfac", None)
        if dso_val is not None:
            fv = float(dso_val)
            if math.isfinite(fv) and abs(fv) > 1e-9 and abs(fv - 1.0) > 1e-6:
                return fv
    except Exception:
        pass

    # 3. Referenced DIMSTYLE table entry
    try:
        ds_name = str(entity.dxf.get("dimstyle", "Standard") or "Standard")
        if ds_name in doc.dimstyles:
            ds = doc.dimstyles.get(ds_name)
            if ds.dxf.hasattr("dimlfac"):
                ds_val = float(ds.dxf.dimlfac)
                if math.isfinite(ds_val) and abs(ds_val) > 1e-9 and abs(ds_val - 1.0) > 1e-6:
                    return ds_val
    except Exception:
        pass

    return header_dimlfac


def check_dimensions_sanity(doc: ezdxf.document.Drawing) -> list[DimensionSanityItem]:
    """Detects fake-scaled drawings or overridden dimensions (DIMLFAC trap) by comparing text vs defpoints."""
    msp = doc.modelspace()
    checks: list[DimensionSanityItem] = []
    num_re = re.compile(r"(\d+(?:\.\d+)?)")

    try:
        header_dimlfac = float(doc.header.get("$DIMLFAC", 1.0) or 1.0)
        if not math.isfinite(header_dimlfac) or abs(header_dimlfac) <= 1e-9:
            header_dimlfac = 1.0
    except Exception:
        header_dimlfac = 1.0

    for e in msp.query("DIMENSION"):
        try:
            dimtype = int(e.dxf.get("dimtype", 0)) & 0x0F
            if dimtype not in (0, 1):  # Linear / Aligned dimensions
                continue
            p2 = e.dxf.get("defpoint2", None)
            p3 = e.dxf.get("defpoint3", None)
            if p2 is None or p3 is None:
                continue
            geom_dist = math.hypot(float(p3[0]) - float(p2[0]), float(p3[1]) - float(p2[1]))
            if geom_dist <= 1e-6:
                continue

            # For orthogonal linear dims (type 0), measurement may project along rotation angle
            actual_meas = float(e.dxf.get("actual_measurement", 0.0) or 0.0)
            base_dist = actual_meas if actual_meas > 1e-6 else geom_dist

            eff_dimlfac = _resolve_dimension_lfac(doc, e, header_dimlfac)
            raw_txt = str(e.dxf.get("text", "") or "").strip()
            clean_txt = strip_mtext_formatting(raw_txt)

            if not clean_txt or clean_txt == "<>" or "<>" in clean_txt:
                displayed = base_dist * abs(eff_dimlfac)
            else:
                m = num_re.search(clean_txt.replace(",", ""))
                if m:
                    displayed = float(m.group(1))
                else:
                    continue

            if displayed <= 1e-6:
                continue

            # Note: aligned distance vs rotated linear projection only triggers mismatch if displayed != actual_meas or DIMLFAC != 1
            ref_dist = actual_meas if actual_meas > 1e-6 else geom_dist
            ref_ratio = displayed / ref_dist
            is_bad = abs(ref_ratio - 1.0) > 0.025 and not (abs(ref_ratio - 100.0) < 1.0 or abs(ref_ratio - 1000.0) < 5.0)
            checks.append(
                DimensionSanityItem(
                    handle=e.dxf.get("handle", ""),
                    layer=e.dxf.get("layer", "0"),
                    displayed_value=round(displayed, 4),
                    measured_distance=round(ref_dist, 4),
                    ratio=round(ref_ratio, 4),
                    is_mismatch=is_bad,
                )
            )
        except Exception:
            continue
    return checks


CIVIL_CORRIDOR_TEXT_RE = re.compile(r"\b(?:CH|STA)\s*\d+\+\d+", re.IGNORECASE)


def infer_unit_evidence(
    insunits_code: int,
    extents_bbox: list[float],
    texts: list[DecodedTextEntity],
    items: list[ExtractedGeomItem],
) -> dict[str, Any]:
    """Cross-checks $INSUNITS header against drawing span, text heights, and typical door block sizes."""
    unit_name, header_scale = INSUNITS_MAP.get(insunits_code, (f"Code_{insunits_code}", None))
    span_x = max(0.0, extents_bbox[2] - extents_bbox[0])
    span_y = max(0.0, extents_bbox[3] - extents_bbox[1])
    max_span = max(span_x, span_y)
    min_span = min(span_x, span_y)
    aspect = max_span / max(min_span, 1e-6) if max_span > 0 else 1.0

    text_heights = sorted(t.height for t in texts if t.height > 1e-5)
    median_text_h = text_heights[len(text_heights) // 2] if text_heights else 0.0

    has_civil_chainage = any(t.is_readable and CIVIL_CORRIDOR_TEXT_RE.search(t.text) for t in texts[:200])
    is_metric_civil_corridor = (
        insunits_code == 6
        and max_span >= 800.0
        and (
            has_civil_chainage
            or (0.05 <= median_text_h <= 0.60)
            or (aspect >= 4.0 and min_span <= 250.0 and median_text_h <= 12.0)
        )
    )

    # Heuristic geometric scale suggestion (strictly advisory evidence for EITL confirmation!)
    heuristic_guess_unit = "UNKNOWN"
    heuristic_scale_to_m: float | None = None
    if is_metric_civil_corridor:
        heuristic_guess_unit = "Meters"
        heuristic_scale_to_m = 1.0
    elif median_text_h > 0:
        if 0.05 <= median_text_h <= 0.60 and 3.0 <= max_span <= 800.0:
            heuristic_guess_unit = "Meters"
            heuristic_scale_to_m = 1.0
        elif 5.0 <= median_text_h <= 45.0 and 300.0 <= max_span <= 80000.0:
            heuristic_guess_unit = "Centimeters_or_Inches"
            heuristic_scale_to_m = 0.01
        elif 50.0 <= median_text_h <= 600.0 and max_span >= 1500.0:
            heuristic_guess_unit = "Millimeters"
            heuristic_scale_to_m = 0.001
    elif max_span > 0:
        if 4.0 <= max_span <= 500.0:
            heuristic_guess_unit = "Meters"
            heuristic_scale_to_m = 1.0
        elif max_span >= 3000.0:
            heuristic_guess_unit = "Millimeters"
            heuristic_scale_to_m = 0.001

    suspected_mismatch = (
        header_scale is not None
        and heuristic_scale_to_m is not None
        and abs(math.log10(header_scale / heuristic_scale_to_m)) >= 0.8
    )

    return {
        "insunits_code": insunits_code,
        "insunits_name": unit_name,
        "header_scale_to_m": header_scale,
        "drawing_span_raw": [round(span_x, 3), round(span_y, 3)],
        "median_text_height_raw": round(median_text_h, 4),
        "heuristic_evidence_unit": heuristic_guess_unit,
        "heuristic_evidence_scale_to_m": heuristic_scale_to_m,
        "suspected_header_mismatch": suspected_mismatch,
    }


def build_drawing_intelligence(
    doc: ezdxf.document.Drawing,
    items: list[ExtractedGeomItem],
    texts: list[DecodedTextEntity],
    views: list[ViewCluster],
    extents_bbox: list[float],
    insunits_code: int,
) -> DrawingIntelligence:
    """Runs the complete deterministic CAD semantic intelligence pipeline."""
    spot_levels, level_deltas = extract_spot_levels(texts, views)
    schedules = reconstruct_cad_schedules(doc, items, texts)
    grids = extract_grid_axes(items, texts, extents_bbox)
    rooms = extract_rooms(items, texts, extents_bbox)
    dim_checks = check_dimensions_sanity(doc)
    unit_ev = infer_unit_evidence(insunits_code, extents_bbox, texts, items)

    inline_callouts: list[dict[str, Any]] = []
    for t in texts:
        if t.is_readable and INLINE_CALLOUT_RE.search(t.text):
            inline_callouts.append({
                "text": t.text.replace("\n", " ").strip()[:80],
                "layer": t.layer,
                "position": [round(t.x, 3), round(t.y, 3)],
                "handle": t.handle,
            })

    return DrawingIntelligence(
        spot_levels=spot_levels[:60],
        inferred_level_deltas=level_deltas,
        schedules=schedules,
        grid_system=grids,
        rooms=rooms[:100],
        inline_callouts=inline_callouts[:80],
        dimension_checks=dim_checks[:60],
        unit_evidence=unit_ev,
    )
