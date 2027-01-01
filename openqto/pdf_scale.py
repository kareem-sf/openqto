"""Deterministic PDF Scale Parser, Orthogonal Dimension-Pair Cross-Verifier, Scale-Bar Detector & Manual Anchor Calibration.

Catches paper-size reductions (A1->A3 50%, A1->A2 71%, Fit-to-Page 94-97% shrink), anisotropic distortion,
NTS sheets, Metric & Imperial architectural/engineering scales, and supports two-point manual calibration anchors.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from .arabic_text import normalize_arabic_indic_digits
from .geometry_ops import ExtractedGeomItem
from .pdf_text import NTS_RE, PDFTextSpan

FT_TO_M = 0.3048
IN_TO_M = 0.0254

# Metric scale: "SCALE 1:100", "1 : 50", "scala 1:200", "M 1:150", "مقياس 1:100"
METRIC_SCALE_RE = re.compile(
    r"(?:scale|scala|échelle|maßstab|m|مقياس(?:\s+الرسم)?)\s*[:=\-]?\s*1\s*[:/]\s*(\d{1,5})(?!\d|\s*(?:\"|in\.?))",
    re.IGNORECASE,
)
BARE_METRIC_SCALE_RE = re.compile(r"(?<![0-9.])1\s*:\s*(10|20|25|50|75|100|125|150|200|250|300|400|500|1000|2000)\b")

# Imperial architectural scale: 1-1/2" = 1'-0", 1 1/2" = 1'-0", 1/4" = 1'-0", 3/16"=1', 1" = 1'-0"
IMPERIAL_ARCH_SCALE_RE = re.compile(
    r"(?:(\d+)\s*[-\s]\s*)?(\d+)\s*/\s*(\d+)\s*(?:\"|in\.?)\s*=\s*1\s*(?:'|ft\.?)(?:\s*-\s*0\s*\"?)?|"
    r"(\d+(?:\.\d+)?)\s*(?:\"|in\.?)\s*=\s*1\s*(?:'|ft\.?)(?:\s*-\s*0\s*\"?)?",
    re.IGNORECASE,
)
# Imperial engineering scale: 1" = 20', 1" = 40'-0"
IMPERIAL_ENG_SCALE_RE = re.compile(
    r"1\s*(?:\"|in\.?)\s*=\s*(\d+(?:\.\d+)?)\s*(?:'|ft\.?)",
    re.IGNORECASE,
)

# Dimension strings (full-string anchored to prevent prose captions/elevations from matching)
DIM_IMPERIAL_RE = re.compile(
    r"^\s*(\d{1,4})\s*'\s*-?\s*(\d{1,2})(?:\s+(\d{1,2})\s*/\s*(\d{1,2})|(?:\.(\d+)))?\s*\"\s*$",
)
DIM_METRIC_UNIT_RE = re.compile(
    r"^\s*(\d{1,3}(?:,\d{3})+(?:\.\d{1,3})?|\d+(?:[.,]\d{1,3})?)\s*(mm|cm|m|مم|سم|م)\s*$",
    re.IGNORECASE,
)
THOUSANDS_COMMA_RE = re.compile(r"^\d{1,3}(?:,\d{3})+(?:\.\d{1,3})?$")
DIM_BARE_NUM_RE = re.compile(r"^\s*(\d+(?:\.\d{1,3})?)\s*$")
DIM_PROSE_REJECT_RE = re.compile(
    r"(?:\b(?:scale|ffl|tos|ssl|bos|sfl|toc|boc|el\.?|elev|level|page|sheet|paper|papier|druck|inv|fig|table|no\.?|nr\.?)\b|"
    r"[+±]|(?:^|\s)-\s*\d|^\s*[.,]|^\s*0\d|\d\s*[xX×]\s*\d)",
    re.IGNORECASE,
)


@dataclass
class ScaleAnchorEvidence:
    source: str  # "DIM_PAIR_H", "DIM_PAIR_V", "SCALE_BAR", "MANUAL_ANCHOR"
    axis: str  # "X", "Y", "ANY"
    label: str
    real_length_m: float
    paper_length_mm: float
    implied_scale_to_m: float  # meters per paper mm
    p1_mm: list[float] = field(default_factory=list)
    p2_mm: list[float] = field(default_factory=list)


@dataclass
class PDFScaleCalibrationResult:
    page_index: int
    stated_scale_text: str = ""
    stated_scale_den: float | None = None
    stated_scale_to_m: float | None = None  # m per paper mm
    verified_scale_to_m: float | None = None
    verified_scale_den: float | None = None
    verification_method: str = "UNVERIFIED"  # DIM_PAIR_VERIFIED, SCALE_BAR_VERIFIED, STATED_ONLY, MANUAL_ANCHOR, UNVERIFIED, NTS
    is_nts: bool = False
    has_scale_mismatch: bool = False
    mismatch_ratio: float | None = None  # stated / verified (e.g. 0.50 for A1->A3 reduction)
    mismatch_pct: float = 0.0
    mismatch_diagnosis: str = ""
    anisotropic_drift_pct: float = 0.0
    residual_pct: float = 0.0
    calibration_confidence: str = "UNVERIFIED"  # HIGH, MEDIUM, LOW, UNVERIFIED, NTS
    anchors: list[ScaleAnchorEvidence] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_index": self.page_index,
            "stated_scale_text": self.stated_scale_text,
            "stated_scale_den": round(self.stated_scale_den, 3) if self.stated_scale_den else None,
            "stated_scale_to_m": round(self.stated_scale_to_m, 6) if self.stated_scale_to_m else None,
            "verified_scale_to_m": round(self.verified_scale_to_m, 6) if self.verified_scale_to_m else None,
            "verified_scale_den": round(self.verified_scale_den, 3) if self.verified_scale_den else None,
            "verification_method": self.verification_method,
            "calibration_confidence": self.calibration_confidence,
            "is_nts": self.is_nts,
            "has_scale_mismatch": self.has_scale_mismatch,
            "mismatch_ratio": round(self.mismatch_ratio, 4) if self.mismatch_ratio else None,
            "mismatch_pct": round(self.mismatch_pct, 2),
            "mismatch_diagnosis": self.mismatch_diagnosis,
            "anisotropic_drift_pct": round(self.anisotropic_drift_pct, 2),
            "residual_pct": round(self.residual_pct, 2),
            "anchors": [
                {
                    "source": a.source,
                    "axis": a.axis,
                    "label": a.label,
                    "real_length_m": round(a.real_length_m, 4),
                    "paper_length_mm": round(a.paper_length_mm, 3),
                    "implied_scale_to_m": round(a.implied_scale_to_m, 6),
                    "p1_mm": [round(v, 3) for v in a.p1_mm],
                    "p2_mm": [round(v, 3) for v in a.p2_mm],
                }
                for a in self.anchors[:12]
            ],
        }


ANISOTROPIC_DRIFT_BLOCK_PCT = 5.0

SLOPE_OR_MIX_RATIO_RE = re.compile(
    r"\b(?:slope|fall|grade|gradient|pitch|ramp|batter|camber|mix|mortar|concrete|ratio)\b",
    re.IGNORECASE,
)


def parse_scale_expression(text: str) -> tuple[str, float | None, bool]:
    """Parses metric/imperial architectural/engineering scales or NTS from text.

    Returns (clean_label, scale_denominator, is_nts). Note: unit_scale_to_m (m/paper_mm) = scale_denominator / 1000.0.
    """
    norm = normalize_arabic_indic_digits(text or "")
    if NTS_RE.search(norm):
        return "NTS", None, True

    m_imp = IMPERIAL_ARCH_SCALE_RE.search(norm)
    if m_imp:
        if m_imp.group(2) and m_imp.group(3):
            whole = float(m_imp.group(1)) if m_imp.group(1) else 0.0
            num, den = float(m_imp.group(2)), float(m_imp.group(3))
            if num > 0 and den > 0:
                inches_per_ft = whole + (num / den)
                if 0.02 <= inches_per_ft <= 12.0:
                    scale_den = 12.0 / inches_per_ft
                    lbl_prefix = f"{int(whole)}-" if m_imp.group(1) else ""
                    return f'{lbl_prefix}{int(num)}/{int(den)}" = 1\'-0"', scale_den, False
        elif m_imp.group(4):
            inches_per_ft = float(m_imp.group(4))
            if 0.05 <= inches_per_ft <= 12.0:
                scale_den = 12.0 / inches_per_ft
                return f'{inches_per_ft:g}" = 1\'-0"', scale_den, False

    m_eng = IMPERIAL_ENG_SCALE_RE.search(norm)
    if m_eng:
        ft_per_in = float(m_eng.group(1))
        if ft_per_in >= 2.0:
            scale_den = 12.0 * ft_per_in
            return f'1" = {ft_per_in:g}\'', scale_den, False

    m_met = METRIC_SCALE_RE.search(norm)
    if m_met:
        den = float(m_met.group(1))
        if 1.0 <= den <= 10000.0:
            return f"1:{int(den)}", den, False

    # Reject slope/mix ratios (e.g. "RAMP SLOPE 1:12", "CONCRETE MIX 1:4") only for bare unlabelled 1:N ratios
    if SLOPE_OR_MIX_RATIO_RE.search(norm):
        return "", None, False

    m_bare = BARE_METRIC_SCALE_RE.search(norm)
    if m_bare:
        den = float(m_bare.group(1))
        return f"1:{int(den)}", den, False

    return "", None, False


def parse_dimension_string_to_m(text: str) -> tuple[float | None, str]:
    """Parses a clean metric or imperial dimension annotation into meters plus unit hint ('imperial', 'metric', 'bare')."""
    s = normalize_arabic_indic_digits((text or "").strip())
    if not s or len(s) > 22:
        return None, ""
    if DIM_PROSE_REJECT_RE.search(s):
        return None, ""
    # Strip optional surrounding parentheses like "(12.00 m)"
    if s.startswith("(") and s.endswith(")"):
        s = s[1:-1].strip()
    if not s or len(s.split()) > 3:
        return None, ""

    m_imp = DIM_IMPERIAL_RE.match(s)
    if m_imp:
        ft = float(m_imp.group(1))
        inch = float(m_imp.group(2))
        if m_imp.group(3) and m_imp.group(4) and float(m_imp.group(4)) > 0:
            inch += float(m_imp.group(3)) / float(m_imp.group(4))
        elif m_imp.group(5):
            inch += float("0." + m_imp.group(5))
        val_m = ft * FT_TO_M + inch * IN_TO_M
        if 0.05 <= val_m <= 500.0:
            return round(val_m, 5), "imperial"

    m_met = DIM_METRIC_UNIT_RE.match(s)
    if m_met:
        raw_num = m_met.group(1)
        unit = m_met.group(2).lower()
        if THOUSANDS_COMMA_RE.match(raw_num) and (unit in ("mm", "cm", "مم", "سم") or "." in raw_num):
            num = float(raw_num.replace(",", ""))
        else:
            num = float(raw_num.replace(",", "."))
        if unit in ("m", "م"):
            val_m = num
        elif unit in ("cm", "سم"):
            val_m = num * 0.01
        else:
            val_m = num * 0.001
        if 0.05 <= val_m <= 500.0:
            return round(val_m, 5), "metric"

    m_bare = DIM_BARE_NUM_RE.match(s)
    if m_bare:
        num = float(m_bare.group(1))
        if "." in m_bare.group(1) and 0.4 <= num <= 250.0:
            return round(num, 5), "bare_m"
        if "." not in m_bare.group(1) and 500.0 <= num <= 200000.0:
            return round(num * 0.001, 5), "bare_mm"

    return None, ""


def _diagnose_reduction(ratio: float) -> str:
    """Classifies common paper-size plot reductions where ratio = stated_scale / verified_scale = plotted_size / nominal_size."""
    if abs(ratio - 0.50) <= 0.04:
        return "A1->A3 or A0->A2 (50% linear paper reduction)"
    if abs(ratio - 0.7071) <= 0.04:
        return "ISO A-series 1-step reduction (e.g. A1->A2 or A2->A3, ~71%)"
    if abs(ratio - 0.3535) <= 0.04:
        return "ISO A-series 3-step reduction (e.g. A0->A3, ~35%)"
    if abs(ratio - 2.0) <= 0.08:
        return "200% sheet enlargement (e.g. A3->A1)"
    if 0.88 <= ratio <= 0.985:
        return f"Fit-to-Page printer shrink ({ratio * 100:.1f}%)"
    return f"Scale ratio discrepancy ({ratio * 100:.1f}% of stated scale)"


def detect_vector_scale_bar(
    items: list[ExtractedGeomItem],
    spans: list[PDFTextSpan],
    *,
    x_offset_mm: float = 0.0,
) -> list[ScaleAnchorEvidence]:
    """Detects horizontal graphic scale bars (alternating small bar rectangles + 0..N m/ft labels)."""
    # Collect small horizontal bar rectangles (height 0.7..6.0 mm, width 3.0..80.0 mm)
    bar_rects: list[tuple[float, float, float, float]] = []
    for it in items:
        if it.geom is None or it.geom_kind not in ("closed_poly", "hatch"):
            continue
        b = it.geom.bounds
        x0, y0, x1, y1 = b[0] - x_offset_mm, b[1], b[2] - x_offset_mm, b[3]
        w, h = x1 - x0, y1 - y0
        if 2.0 <= w <= 80.0 and 0.6 <= h <= 6.5 and w >= h * 1.1:
            bar_rects.append((x0, y0, x1, y1))

    if len(bar_rects) < 2:
        return []

    # Group rectangles sharing the same horizontal band (same y0 and y1 within 0.8 mm)
    bar_rects.sort(key=lambda r: (round(r[1], 1), r[0]))
    groups: list[list[tuple[float, float, float, float]]] = []
    for r in bar_rects:
        placed = False
        for grp in groups:
            if abs(r[1] - grp[0][1]) <= 0.8 and abs(r[3] - grp[0][3]) <= 0.8:
                grp.append(r)
                placed = True
                break
        if not placed:
            groups.append([r])

    anchors: list[ScaleAnchorEvidence] = []
    for grp in groups:
        if len(grp) < 2:
            continue
        grp.sort(key=lambda r: (r[0], -(r[2] - r[0])))
        # Separate outer framing boxes (spanning >= 2 inner cells) from individual bar cells
        inner_cells: list[tuple[float, float, float, float]] = []
        for idx_r, r in enumerate(grp):
            w_r = r[2] - r[0]
            contains_n = sum(
                1
                for idx_o, o in enumerate(grp)
                if idx_o != idx_r and (o[2] - o[0]) < w_r * 0.85 and o[0] >= r[0] - 0.8 and o[2] <= r[2] + 0.8
            )
            if contains_n >= 2:
                continue
            inner_cells.append(r)
        if len(inner_cells) < 2:
            inner_cells = list(grp)
        # Deduplicate near-identical overlapping rects (e.g. stroked + filled duplicate of same cell)
        inner_cells.sort(key=lambda r: r[0])
        dedup_cells: list[tuple[float, float, float, float]] = [inner_cells[0]]
        for r in inner_cells[1:]:
            prev = dedup_cells[-1]
            if abs(r[0] - prev[0]) <= 0.8 and abs(r[2] - prev[2]) <= 0.8:
                continue
            dedup_cells.append(r)
        if len(dedup_cells) < 2:
            continue

        # Build contiguous OR alternating B/W chain (gap ~ 1 cell width for alternating dark-only bars)
        chain = [dedup_cells[0]]
        for r in dedup_cells[1:]:
            prev = chain[-1]
            gap = r[0] - prev[2]
            prev_w = prev[2] - prev[0]
            cur_w = r[2] - r[0]
            is_contiguous = -0.8 <= gap <= 1.2
            is_alternating_bw = (
                gap > 1.2
                and abs(cur_w - prev_w) <= max(1.5, prev_w * 0.35)
                and abs(gap - prev_w) <= max(1.8, prev_w * 0.35)
            )
            if is_contiguous or is_alternating_bw:
                chain.append(r)
        if len(chain) < 2:
            continue
        bx0 = chain[0][0]
        bx1 = chain[-1][2]
        by0 = min(r[1] for r in chain)
        by1 = max(r[3] for r in chain)
        # If an outer framing rect encloses the chain cleanly, extend bx0/bx1 to the outer frame
        for r in grp:
            if (
                r[0] <= bx0 + 0.8
                and r[2] >= bx1 - 0.8
                and (bx1 - bx0) * 0.99 <= (r[2] - r[0]) <= (bx1 - bx0) * 1.6
            ):
                bx0 = min(bx0, r[0])
                bx1 = max(bx1, r[2])
        bar_len_mm = bx1 - bx0
        if bar_len_mm < 8.0:
            continue

        bar_mid_y = (by0 + by1) * 0.5

        def _detect_side_unit(
            side: str,
            _bx0: float = bx0,
            _bx1: float = bx1,
            _by0: float = by0,
            _by1: float = by1,
        ) -> str:
            """Detects explicit unit token ('ft', 'mm', 'cm', 'm', or '') on the given side ('above' or 'below') of bar."""
            for sp_u in spans:
                if not sp_u.is_readable:
                    continue
                if side == "above" and not (_by1 - 1.0 <= sp_u.cy_mm <= _by1 + 16.0):
                    continue
                if side == "below" and not (_by0 - 16.0 <= sp_u.cy_mm <= _by0 + 1.0):
                    continue
                if not ((_bx0 - 14.0) <= sp_u.cx_mm <= (_bx1 + 20.0)):
                    continue
                low_u = normalize_arabic_indic_digits(sp_u.text).strip().lower()
                if re.search(r"\b(?:ft|feet|foot)\b|'", low_u):
                    return "ft"
                if re.search(r"\b(?:millimeters?|millimetres?|mm)\b|مم", low_u):
                    return "mm"
                if re.search(r"\b(?:centimeters?|centimetres?|cm)\b|سم", low_u):
                    return "cm"
                if re.search(r"\b(?:meters?|metres?|m)\b|(?:\d\s*m\b)|م", low_u):
                    return "m"
            return ""

        side_units = {"above": _detect_side_unit("above"), "below": _detect_side_unit("below")}

        # Evaluate labels on the primary side (above preferred when both exist, else whichever side has 0 + right end)
        best_bar_anchor: ScaleAnchorEvidence | None = None
        for side in ("above", "below"):
            zero_x_mm: float | None = None
            best_zero_dist = 1e9
            right_cands: list[tuple[float, float, str]] = []  # (dist_to_bx1, val_m, lbl)
            s_unit = side_units[side]
            for sp in spans:
                if not sp.is_readable:
                    continue
                if side == "above" and not (bar_mid_y <= sp.cy_mm <= by1 + 10.0):
                    continue
                if side == "below" and not (by0 - 10.0 <= sp.cy_mm <= bar_mid_y):
                    continue
                tok_clean = normalize_arabic_indic_digits(sp.text).strip()
                if (bx0 - 6.0) <= sp.cx_mm <= (bx0 + bar_len_mm * 0.45) and tok_clean in (
                    "0", "0.0", "0m", "0 m", "0cm", "0 cm", "0mm", "0 mm", "0'", "0 ft"
                ):
                    d0 = abs(sp.cx_mm - bx0)
                    if d0 < best_zero_dist:
                        best_zero_dist = d0
                        zero_x_mm = max(bx0, sp.cx_mm) if d0 > 2.5 else bx0
                d_right = abs(sp.cx_mm - bx1)
                if d_right <= 10.0:
                    val_m, u_hint = parse_dimension_string_to_m(sp.text)
                    if val_m is None or u_hint.startswith("bare"):
                        m_num = re.match(
                            r"^\s*(\d+(?:,\d{3})*(?:\.\d+)?)\s*(mm|cm|m|م|سم|مم|ft|feet|')?\s*$",
                            tok_clean,
                            re.IGNORECASE,
                        )
                        if m_num:
                            raw_n = float(m_num.group(1).replace(",", ""))
                            tok_u = (m_num.group(2) or "").lower()
                            eff_u = tok_u or s_unit or "m"
                            if eff_u in ("ft", "feet", "'"):
                                val_m = raw_n * FT_TO_M
                            elif eff_u in ("cm", "سم"):
                                val_m = raw_n * 0.01
                            elif eff_u in ("mm", "مم"):
                                val_m = raw_n * 0.001
                            else:
                                val_m = raw_n
                    if val_m is not None and 0.5 <= val_m <= 500.0:
                        right_cands.append((d_right, val_m, sp.text.strip()))
            if zero_x_mm is not None and right_cands:
                right_cands.sort(key=lambda t: t[0])
                _, right_val_m, right_lbl = right_cands[0]
                eff_bar_mm = bx1 - zero_x_mm
                if eff_bar_mm >= 6.0:
                    best_bar_anchor = ScaleAnchorEvidence(
                        source="SCALE_BAR",
                        axis="X",
                        label=f"Scale Bar 0-{right_lbl}",
                        real_length_m=right_val_m,
                        paper_length_mm=eff_bar_mm,
                        implied_scale_to_m=right_val_m / eff_bar_mm,
                        p1_mm=[zero_x_mm + x_offset_mm, bar_mid_y],
                        p2_mm=[bx1 + x_offset_mm, bar_mid_y],
                    )
                    break
        if best_bar_anchor is not None:
            anchors.append(best_bar_anchor)
    return anchors


def match_dimension_anchors(
    items: list[ExtractedGeomItem],
    spans: list[PDFTextSpan],
    *,
    x_offset_mm: float = 0.0,
    exclude_bboxes_local: list[tuple[float, float, float, float]] | None = None,
    stated_scale_to_m: float | None = None,
) -> list[ScaleAnchorEvidence]:
    """Matches horizontal & vertical dimension annotations to their parallel dimension line segments.

    Architectural zero-hardcode safeguards:
    1. Excludes text spans inside reconstructed schedule/table bounding boxes.
    2. Excludes stacked identical-span table-row/column divider grids (>= 3 parallel lines at 1..15 mm pitch).
    3. Rejects bare unitless integers sitting inside multi-line alphabetic room/space label blocks.
    4. Requires bare unitless integers to sit on CAD dimension-line geometry (ticks/extensions/chains or stated scale match).
    5. Snaps symmetrically gapped dimension lines outward to their flanking perpendicular ticks/gridlines.
    6. Enforces 1 segment = at most 1 anchor.
    """
    excl = exclude_bboxes_local or []

    def _in_excluded(cx: float, cy: float) -> bool:
        return any(bx0 - 1.0 <= cx <= bx1 + 1.0 and by0 - 1.0 <= cy <= by1 + 1.0 for bx0, by0, bx1, by1 in excl)

    # Pre-collect alphabetic label spans (2+ letters, excluding short unit tokens) to detect stacked room/space tags
    alpha_unit_tokens = {"m", "mm", "cm", "ft", "in", "sq", "sf", "sqm", "typ", "min", "max", "cl", "eq"}
    alpha_spans: list[tuple[float, float, float, float, float]] = []  # (x0, x1, cx, cy, h)
    for sp in spans:
        if not sp.is_readable:
            continue
        t_clean = sp.text.strip()
        letters = re.findall(r"[A-Za-z\u0400-\u04FF\u0600-\u06FF]+", t_clean)
        if any(len(w) >= 2 and w.lower() not in alpha_unit_tokens for w in letters):
            alpha_spans.append((sp.x0_mm, sp.x1_mm, sp.cx_mm, sp.cy_mm, max(sp.height_mm, 2.0)))

    def _is_stacked_room_label(sp: PDFTextSpan) -> bool:
        h = max(sp.height_mm, 2.5)
        max_dy = max(8.0, h * 3.5)
        for ax0, ax1, _ax, ay, ah in alpha_spans:
            # Horizontal bbox overlap/alignment (catches wide left-aligned room titles like "NAVY USMC P&R RF" above "1580")
            if (ax0 - 6.0) <= sp.x1_mm and (ax1 + 6.0) >= sp.x0_mm and 0.5 <= abs(ay - sp.cy_mm) <= max(max_dy, ah * 3.5):
                return True
        return False

    h_segs: list[tuple[float, float, float]] = []  # (y, x0, x1) >= 10 mm
    v_segs: list[tuple[float, float, float]] = []  # (x, y0, y1) >= 10 mm
    all_h_lines: list[tuple[float, float, float]] = []  # includes short ticks/extensions >= 1.2 mm
    all_v_lines: list[tuple[float, float, float]] = []
    for it in items:
        if it.geom is None or it.geom.geom_type != "LineString":
            continue
        coords = [(float(c[0]) - x_offset_mm, float(c[1])) for c in it.geom.coords]
        if len(coords) != 2:
            continue
        (x1, y1), (x2, y2) = coords[0], coords[1]
        dx, dy = abs(x2 - x1), abs(y2 - y1)
        if dy <= max(0.25, dx * 0.01):
            if dx >= 1.2:
                all_h_lines.append(((y1 + y2) * 0.5, min(x1, x2), max(x1, x2)))
            if dx >= 10.0:
                h_segs.append(((y1 + y2) * 0.5, min(x1, x2), max(x1, x2)))
        elif dx <= max(0.25, dy * 0.01):
            if dy >= 1.2:
                all_v_lines.append(((x1 + x2) * 0.5, min(y1, y2), max(y1, y2)))
            if dy >= 10.0:
                v_segs.append(((x1 + x2) * 0.5, min(y1, y2), max(y1, y2)))

    # Pure-geometric table-grid divider rejection (zero language hardcodes):
    # A table/schedule grid always produces >= 3 identical-span parallel divider lines stacked at row/column pitch (1..15 mm).
    # Real CAD dimension lines never stack 3+ identical-span segments <= 15 mm apart.
    def _filter_table_stacks(segs: list[tuple[float, float, float]]) -> list[tuple[float, float, float]]:
        groups: dict[tuple[int, int], list[int]] = defaultdict(list)
        for idx, (_coord, s0, s1) in enumerate(segs):
            groups[(round(s0 / 1.5), round(s1 / 1.5))].append(idx)
        drop_idx: set[int] = set()
        for idxs in groups.values():
            if len(idxs) < 3:
                continue
            ordered = sorted(idxs, key=lambda i: segs[i][0])
            # Collapse near-duplicate strokes (< 0.8 mm apart) into distinct row/col levels
            levels: list[tuple[float, list[int]]] = []
            for i in ordered:
                c = segs[i][0]
                if levels and abs(c - levels[-1][0]) < 0.8:
                    levels[-1][1].append(i)
                else:
                    levels.append((c, [i]))
            if len(levels) < 3:
                continue
            # Find runs of >= 3 distinct levels spaced by <= 15.0 mm (typical table row height 3-12 mm)
            run: list[int] = [0]
            for k in range(1, len(levels)):
                if levels[k][0] - levels[k - 1][0] <= 15.0:
                    run.append(k)
                else:
                    if len(run) >= 3:
                        for rk in run:
                            drop_idx.update(levels[rk][1])
                    run = [k]
            if len(run) >= 3:
                for rk in run:
                    drop_idx.update(levels[rk][1])
        return [s for i, s in enumerate(segs) if i not in drop_idx]

    h_segs = _filter_table_stacks(h_segs)
    v_segs = _filter_table_stacks(v_segs)

    def _has_collinear_chain(coord: float, s0: float, s1: float, same_axis_segs: list[tuple[float, float, float]]) -> bool:
        for oc, os0, os1 in same_axis_segs:
            if abs(oc - coord) <= 0.6 and not (abs(os0 - s0) < 0.5 and abs(os1 - s1) < 0.5):
                gap_r = os0 - s1
                gap_l = s0 - os1
                if (-1.0 <= gap_r <= 12.0) or (-1.0 <= gap_l <= 12.0):
                    return True
        return False

    def _snap_gapped_and_check_terminators(
        coord: float,
        s0: float,
        s1: float,
        perp_lines: list[tuple[float, float, float]],
    ) -> tuple[float, float, bool]:
        """Checks for perpendicular ticks/extensions at BOTH endpoints and snaps symmetric endpoint gaps outward."""
        near_perp_xs: list[float] = []
        for pc, p0, p1 in perp_lines:
            if (p0 - 12.0) <= coord <= (p1 + 12.0):
                near_perp_xs.append(pc)
        if not near_perp_xs:
            return s0, s1, False

        # True direct contact with perpendicular witness/tick lines THAT ACTUALLY CROSS coord (<= 0.25 mm)
        cross_perp_xs = [pc for pc, p0, p1 in perp_lines if (p0 - 0.5) <= coord <= (p1 + 0.5)]
        has_tight_l = any(abs(pc - s0) <= 0.25 for pc in cross_perp_xs)
        has_tight_r = any(abs(pc - s1) <= 0.25 for pc in cross_perp_xs)
        if has_tight_l and has_tight_r:
            return s0, s1, True

        # Symmetric gapped dimension stroke snap: handles BOTH filled-arrowhead shafts that stop
        # 0.30..1.5 mm short of extension lines AND dashed/gapped shafts stopping 1.5..8.0 mm short
        # of flanking perpendicular witness/grid lines that ACTUALLY CROSS the dimension axis!
        if not has_tight_l and not has_tight_r:
            left_cands = [pc for pc in cross_perp_xs if 0.30 <= (s0 - pc) <= 8.0]
            right_cands = [pc for pc in cross_perp_xs if 0.30 <= (pc - s1) <= 8.0]
            if left_cands and right_cands:
                best_l = max(left_cands)
                best_r = min(right_cands)
                gap_l = s0 - best_l
                gap_r = best_r - s1
                if abs(gap_l - gap_r) <= min(0.8, max(0.25, 0.30 * max(gap_l, gap_r))):
                    return best_l, best_r, True

        has_direct_l = any(abs(pc - s0) <= 0.8 for pc in near_perp_xs)
        has_direct_r = any(abs(pc - s1) <= 0.8 for pc in near_perp_xs)
        return s0, s1, (has_direct_l and has_direct_r)

    # Stitch ANSI broken-around-text collinear dimension-line pairs ([--- 12'-6" ---]) so centered text bridges both halves!
    def _stitch_broken_around_text(
        segs: list[tuple[float, float, float]],
        is_horiz: bool,
    ) -> list[tuple[float, float, float]]:
        out_s = list(segs)
        by_coord: dict[int, list[tuple[float, float, float]]] = defaultdict(list)
        for seg in segs:
            by_coord[round(seg[0] * 2)].append(seg)
        for sp in spans:
            if not sp.is_readable:
                continue
            val_m, _ = parse_dimension_string_to_m(sp.text)
            if val_m is None or val_m <= 0.1:
                continue
            c_target = sp.cy_mm if is_horiz else sp.cx_mm
            t_lo = sp.x0_mm if is_horiz else sp.y0_mm
            t_hi = sp.x1_mm if is_horiz else sp.y1_mm
            c_tol = 2.5 if is_horiz else 5.5
            k_span = int(c_tol * 2) + 1
            c_key = round(c_target * 2)
            cands: list[tuple[float, float, float]] = []
            for ck in range(c_key - k_span, c_key + k_span + 1):
                for seg in by_coord.get(ck, ()):
                    if abs(seg[0] - c_target) <= c_tol:
                        cands.append(seg)
            if len(cands) < 2:
                continue
            gap_lim = 8.0 if is_horiz else 10.0
            left_halves = [s for s in cands if s[2] <= t_lo + 2.5 and (t_lo - s[2]) <= gap_lim]
            right_halves = [s for s in cands if s[1] >= t_hi - 2.5 and (s[1] - t_hi) <= gap_lim]
            if left_halves and right_halves:
                lh = max(left_halves, key=lambda s: s[2])
                rh = min(right_halves, key=lambda s: s[1])
                if rh[2] - lh[1] >= 12.0:
                    out_s.append(((lh[0] + rh[0]) * 0.5, lh[1], rh[2]))
        return out_s

    h_segs = _stitch_broken_around_text(h_segs, is_horiz=True)
    v_segs = _stitch_broken_around_text(v_segs, is_horiz=False)

    # Spatial 1D bucketing on perpendicular axis (4 mm bins) preserves exact match & tie-break order without O(spans * segs)
    h_buckets: dict[int, list[tuple[int, float, float, float]]] = defaultdict(list)
    for h_idx, (hy, hx0, hx1) in enumerate(h_segs):
        h_buckets[int(hy // 4.0)].append((h_idx, hy, hx0, hx1))
    v_buckets: dict[int, list[tuple[int, float, float, float]]] = defaultdict(list)
    for v_idx, (vx, vy0, vy1) in enumerate(v_segs):
        v_buckets[int(vx // 4.0)].append((v_idx, vx, vy0, vy1))

    # Keep only the single best-scoring text match per unique geometric segment (1 segment = at most 1 anchor!)
    best_per_seg: dict[tuple[str, int, int, int], tuple[float, ScaleAnchorEvidence]] = {}
    for sp in spans:
        if not sp.is_readable:
            continue
        if excl and _in_excluded(sp.cx_mm, sp.cy_mm):
            continue
        val_m, unit_hint = parse_dimension_string_to_m(sp.text)
        if val_m is None or val_m <= 0.1:
            continue
        # Reject bare unitless numbers sitting inside multi-line alphabetic room/space label tags (e.g. "NAVY NCIS / 3052 / 1857")
        is_bare = unit_hint.startswith("bare")
        if is_bare and _is_stacked_room_label(sp):
            continue
        # Only trust bare numbers if they sit right on top of a clean isolated dimension line
        max_perp = 8.0 if unit_hint in ("imperial", "metric") else 5.0

        best_h: tuple[float, int, float, float, float] | None = None
        for bk in range(int((sp.cy_mm - max_perp) // 4.0), int((sp.cy_mm + max_perp) // 4.0) + 1):
            for h_idx, y, x0, x1 in h_buckets.get(bk, ()):
                d_y = abs(sp.cy_mm - y)
                if d_y <= max_perp and (x0 + (x1 - x0) * 0.12) <= sp.cx_mm <= (x1 - (x1 - x0) * 0.12):
                    center_err = abs(sp.cx_mm - (x0 + x1) * 0.5) / max(1.0, x1 - x0)
                    if center_err <= 0.35:
                        score = d_y + center_err * 6.0
                        if best_h is None or score < best_h[0] or (score == best_h[0] and h_idx < best_h[1]):
                            best_h = (score, h_idx, y, x0, x1)

        best_v: tuple[float, int, float, float, float] | None = None
        v_perp = max_perp + 4.0
        for bk in range(int((sp.cx_mm - v_perp) // 4.0), int((sp.cx_mm + v_perp) // 4.0) + 1):
            for v_idx, x, y0, y1 in v_buckets.get(bk, ()):
                d_x = abs(sp.cx_mm - x)
                if d_x <= v_perp and (y0 + (y1 - y0) * 0.12) <= sp.cy_mm <= (y1 - (y1 - y0) * 0.12):
                    center_err = abs(sp.cy_mm - (y0 + y1) * 0.5) / max(1.0, y1 - y0)
                    if center_err <= 0.35:
                        score = d_x + center_err * 6.0
                        if best_v is None or score < best_v[0] or (score == best_v[0] and v_idx < best_v[1]):
                            best_v = (score, v_idx, x, y0, y1)

        chosen: tuple[tuple[str, int, int, int], float, ScaleAnchorEvidence] | None = None
        if best_h is not None and (best_v is None or best_h[0] <= best_v[0]):
            sc, _, y, x0, x1 = best_h
            sx0, sx1, has_terms = _snap_gapped_and_check_terminators(y, x0, x1, all_v_lines)
            seg_mm = sx1 - sx0
            implied = val_m / seg_mm
            if 0.005 <= implied <= 5.0:
                if is_bare:
                    has_chain = _has_collinear_chain(y, x0, x1, h_segs)
                    stated_ok = stated_scale_to_m is not None and abs(implied / stated_scale_to_m - 1.0) <= 0.15
                    if not (has_terms or has_chain or stated_ok):
                        continue
                seg_key = ("H", round(y * 2), round(sx0 * 2), round(sx1 * 2))
                chosen = (
                    seg_key,
                    sc,
                    ScaleAnchorEvidence(
                        source="DIM_PAIR_H",
                        axis="X",
                        label=sp.text.strip(),
                        real_length_m=val_m,
                        paper_length_mm=seg_mm,
                        implied_scale_to_m=implied,
                        p1_mm=[sx0 + x_offset_mm, y],
                        p2_mm=[sx1 + x_offset_mm, y],
                    ),
                )
        elif best_v is not None:
            sc, _, x, y0, y1 = best_v
            sy0, sy1, has_terms = _snap_gapped_and_check_terminators(x, y0, y1, all_h_lines)
            seg_mm = sy1 - sy0
            implied = val_m / seg_mm
            if 0.005 <= implied <= 5.0:
                if is_bare:
                    has_chain = _has_collinear_chain(x, y0, y1, v_segs)
                    stated_ok = stated_scale_to_m is not None and abs(implied / stated_scale_to_m - 1.0) <= 0.15
                    if not (has_terms or has_chain or stated_ok):
                        continue
                seg_key = ("V", round(x * 2), round(sy0 * 2), round(sy1 * 2))
                chosen = (
                    seg_key,
                    sc,
                    ScaleAnchorEvidence(
                        source="DIM_PAIR_V",
                        axis="Y",
                        label=sp.text.strip(),
                        real_length_m=val_m,
                        paper_length_mm=seg_mm,
                        implied_scale_to_m=implied,
                        p1_mm=[x + x_offset_mm, sy0],
                        p2_mm=[x + x_offset_mm, sy1],
                    ),
                )
        if chosen is not None:
            seg_key, sc, anc = chosen
            prev = best_per_seg.get(seg_key)
            if prev is None or sc < prev[0]:
                best_per_seg[seg_key] = (sc, anc)

    return [anc for _, anc in best_per_seg.values()]


def resolve_manual_calibration_anchors(raw_anchors: list[dict[str, Any]]) -> tuple[float | None, list[ScaleAnchorEvidence], list[str]]:
    """Computes deterministic unit_scale_to_m from explicit two-point engineer calibration anchors (Upgrade #4)."""
    anchors: list[ScaleAnchorEvidence] = []
    errors: list[str] = []
    for idx, entry in enumerate(raw_anchors, start=1):
        if not isinstance(entry, dict):
            errors.append(f"calibration_anchors[{idx - 1}] must be an object.")
            continue
        p1 = entry.get("p1_mm")
        p2 = entry.get("p2_mm")
        real_m = entry.get("real_length_m")
        def _valid_pt(pt: Any) -> bool:
            return (
                isinstance(pt, list)
                and len(pt) == 2
                and all(not isinstance(c, bool) and isinstance(c, (int, float)) and math.isfinite(float(c)) for c in pt)
            )

        if (
            not _valid_pt(p1)
            or not _valid_pt(p2)
            or isinstance(real_m, bool)
            or not isinstance(real_m, (int, float))
            or not math.isfinite(float(real_m))
            or float(real_m) <= 0
        ):
            errors.append(f"calibration_anchors[{idx - 1}] requires valid p1_mm=[x,y], p2_mm=[x,y], and positive real_length_m.")
            continue
        dist_mm = math.hypot(float(p2[0]) - float(p1[0]), float(p2[1]) - float(p1[1]))
        if dist_mm <= 0.1:
            errors.append(f"calibration_anchors[{idx - 1}] points are too close ({dist_mm:.4f} mm).")
            continue
        dx = abs(float(p2[0]) - float(p1[0]))
        dy = abs(float(p2[1]) - float(p1[1]))
        axis = "X" if dx >= dy * 3 else ("Y" if dy >= dx * 3 else "ANY")
        anchors.append(
            ScaleAnchorEvidence(
                source="MANUAL_ANCHOR",
                axis=axis,
                label=str(entry.get("label") or f"Engineer Anchor #{idx} ({real_m:g} m)"),
                real_length_m=float(real_m),
                paper_length_mm=dist_mm,
                implied_scale_to_m=float(real_m) / dist_mm,
                p1_mm=[float(p1[0]), float(p1[1])],
                p2_mm=[float(p2[0]), float(p2[1])],
            )
        )
    if not anchors:
        return None, [], errors
    scales = sorted(a.implied_scale_to_m for a in anchors)
    median_s = scales[len(scales) // 2]
    if len(scales) >= 2:
        spread = (scales[-1] - scales[0]) / max(median_s, 1e-9)
        if spread > 0.03:
            errors.append(
                f"Manual calibration anchors disagree by {spread * 100:.1f}% (>3.0% tolerance); re-check anchor points."
            )
    return median_s, anchors, errors


def _compensate_dimdle_overhang(anchors: list[ScaleAnchorEvidence]) -> list[ScaleAnchorEvidence]:
    """Detects and removes constant architectural tick-mark dimension-line overhang (AutoCAD DIMDLE, typically 1-5 mm).

    Uses a robust Theil-Sen median-slope / median-intercept estimator over distinct (real_m, paper_mm) spans so a
    single outlier anchor cannot mask a systemic constant overhang (e.g. +1.5mm x 2 = +3.0mm).
    """
    dim_idxs = [
        i
        for i, a in enumerate(anchors)
        if a.source.startswith("DIM_PAIR") and a.real_length_m > 0.1 and a.paper_length_mm > 5.0
    ]
    if len(dim_idxs) < 3:
        return anchors

    uniq_pts = sorted({(round(anchors[i].real_length_m, 4), round(anchors[i].paper_length_mm, 3)) for i in dim_idxs})
    if len(uniq_pts) < 3:
        return anchors

    # Robust Theil-Sen pairwise slopes over pairs separated by >= 0.4 m
    pair_slopes: list[float] = []
    for a_i in range(len(uniq_pts)):
        x1, y1 = uniq_pts[a_i]
        for b_i in range(a_i + 1, len(uniq_pts)):
            x2, y2 = uniq_pts[b_i]
            if (x2 - x1) >= 0.4:
                s = (y2 - y1) / (x2 - x1)
                if 0.2 <= s <= 250.0:
                    pair_slopes.append(s)
    if len(pair_slopes) < 2:
        return anchors
    pair_slopes.sort()
    slope = pair_slopes[len(pair_slopes) // 2]

    intercepts = sorted(y - slope * x for x, y in uniq_pts)
    intercept = intercepts[len(intercepts) // 2]
    if not (0.8 <= intercept <= 6.5):
        return anchors

    # Keep tight linear inliers (within +/- 0.35 mm of paper_mm = slope * real_m + intercept)
    inlier_pts = [(x, y) for x, y in uniq_pts if abs(y - (slope * x + intercept)) <= 0.35]
    xs_in = [p[0] for p in inlier_pts]
    if len(inlier_pts) < 3 or (max(xs_in) / max(min(xs_in), 1e-6)) < 1.25:
        return anchors

    # Refine slope & intercept via OLS strictly on the tight inliers
    n = float(len(inlier_pts))
    mx = sum(xs_in) / n
    my = sum(p[1] for p in inlier_pts) / n
    sxx = sum((x - mx) ** 2 for x in xs_in)
    if sxx <= 1e-9:
        return anchors
    slope = sum((x - mx) * (y - my) for x, y in inlier_pts) / sxx
    intercept = my - slope * mx
    if slope <= 1e-4 or not (0.8 <= intercept <= 6.5):
        return anchors

    ss_tot = sum((y - my) ** 2 for _, y in inlier_pts)
    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in inlier_pts)
    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 1e-9 else 0.0
    if r2 < 0.998:
        return anchors

    inlier_dim_idxs = [
        i for i in dim_idxs if abs(anchors[i].paper_length_mm - (slope * anchors[i].real_length_m + intercept)) <= 0.45
    ]
    if len(inlier_dim_idxs) < 3:
        return anchors

    # Verify subtracting intercept strictly reduces relative implied-scale spread across inlier DIM_PAIR anchors
    raw_scales = [anchors[i].implied_scale_to_m for i in inlier_dim_idxs]
    adj_scales = [
        anchors[i].real_length_m / (anchors[i].paper_length_mm - intercept)
        for i in inlier_dim_idxs
        if anchors[i].paper_length_mm - intercept > 2.0
    ]
    if len(adj_scales) != len(inlier_dim_idxs):
        return anchors
    raw_spread = (max(raw_scales) - min(raw_scales)) / max(sorted(raw_scales)[len(raw_scales) // 2], 1e-9)
    adj_spread = (max(adj_scales) - min(adj_scales)) / max(sorted(adj_scales)[len(adj_scales) // 2], 1e-9)
    if adj_spread >= raw_spread * 0.75:
        return anchors

    out = list(anchors)
    for i in inlier_dim_idxs:
        a = anchors[i]
        adj_mm = a.paper_length_mm - intercept
        if adj_mm > 2.0:
            half = intercept * 0.5
            p1, p2 = list(a.p1_mm), list(a.p2_mm)
            if len(p1) == 2 and len(p2) == 2:
                dx, dy = p2[0] - p1[0], p2[1] - p1[1]
                dlen = math.hypot(dx, dy)
                if dlen > intercept + 1.0:
                    ux, uy = dx / dlen, dy / dlen
                    p1 = [p1[0] + ux * half, p1[1] + uy * half]
                    p2 = [p2[0] - ux * half, p2[1] - uy * half]
            out[i] = ScaleAnchorEvidence(
                source=a.source,
                axis=a.axis,
                label=a.label,
                real_length_m=a.real_length_m,
                paper_length_mm=adj_mm,
                implied_scale_to_m=a.real_length_m / adj_mm,
                p1_mm=p1,
                p2_mm=p2,
            )
    return out


def calibrate_pdf_page_scale(
    page_index_1based: int,
    items: list[ExtractedGeomItem],
    spans: list[PDFTextSpan],
    *,
    x_offset_mm: float = 0.0,
    extra_anchors: list[ScaleAnchorEvidence] | None = None,
    is_raster: bool = False,
    exclude_bboxes_local: list[tuple[float, float, float, float]] | None = None,
) -> PDFScaleCalibrationResult:
    """Fuses title-block scale text with independent dimension-pair and graphic scale-bar verification."""
    res = PDFScaleCalibrationResult(page_index=page_index_1based)

    # 1. Extract stated scale from title block / captions (prioritize explicit SCALE / imperial keyword over bare 1:N)
    stated_cands: list[tuple[int, str, float]] = []  # (priority: 0=explicit/imperial, 1=bare, lbl, den)
    for sp in spans:
        if not sp.is_readable:
            continue
        lbl, den, is_nts = parse_scale_expression(sp.text)
        if is_nts:
            res.is_nts = True
            if not res.stated_scale_text:
                res.stated_scale_text = "NTS"
        elif den is not None:
            norm_sp = normalize_arabic_indic_digits(sp.text).strip()
            is_explicit = bool(
                IMPERIAL_ARCH_SCALE_RE.search(norm_sp)
                or IMPERIAL_ENG_SCALE_RE.search(norm_sp)
                or METRIC_SCALE_RE.search(norm_sp)
            )
            stated_cands.append((0 if is_explicit else 1, lbl, den))
    if stated_cands:
        stated_cands.sort(key=lambda t: t[0])
        _, best_lbl, best_den = stated_cands[0]
        res.stated_scale_text = best_lbl
        res.stated_scale_den = best_den
        res.stated_scale_to_m = best_den / 1000.0
        # An explicit numeric scale (e.g. 1" = 10'-0", 1:300) overrides stray corner inset "NTS" labels!
        if stated_cands[0][0] == 0:
            res.is_nts = False

    # Hard NTS guard: never run dimension-pair scale verification on explicitly NTS sheets/tables
    if res.is_nts and res.stated_scale_den is None:
        res.verification_method = "NTS"
        res.calibration_confidence = "NTS"
        return res

    # 2. Collect independent geometric calibration anchors (excluding schedule/table regions!)
    anchors: list[ScaleAnchorEvidence] = []
    if not is_raster:
        anchors.extend(detect_vector_scale_bar(items, spans, x_offset_mm=x_offset_mm))
        anchors.extend(
            match_dimension_anchors(
                items,
                spans,
                x_offset_mm=x_offset_mm,
                exclude_bboxes_local=exclude_bboxes_local,
                stated_scale_to_m=res.stated_scale_to_m,
            )
        )
    if extra_anchors:
        anchors.extend(extra_anchors)

    if res.is_nts and not anchors:
        res.verification_method = "NTS"
        res.calibration_confidence = "NTS"
        return res

    # Compensate constant architectural tick-mark dimension-line overhang (AutoCAD DIMDLE) when proven across >= 3 spans
    anchors = _compensate_dimdle_overhang(anchors)

    # 3. Robust consensus clustering across anchors (prefer largest cluster within 2.5% relative tolerance)
    if anchors:
        best_cluster: list[ScaleAnchorEvidence] = []
        tol = 0.04 if is_raster else 0.025
        for cand in anchors:
            cluster = [
                a for a in anchors if abs(a.implied_scale_to_m - cand.implied_scale_to_m) / cand.implied_scale_to_m <= tol
            ]
            # Prefer clusters containing a SCALE_BAR or both X and Y axes
            if len(cluster) > len(best_cluster) or (
                len(cluster) == len(best_cluster)
                and any(a.source == "SCALE_BAR" for a in cluster)
                and not any(a.source == "SCALE_BAR" for a in best_cluster)
            ):
                best_cluster = cluster

        has_sb = any(a.source == "SCALE_BAR" for a in best_cluster)
        # Anti-hallucination guard:
        # 1) On scanned raster sheets without scale bar or stated scale, a single uncorroborated DIM_PAIR cannot verify.
        if is_raster and not has_sb and len(best_cluster) < 2 and res.stated_scale_to_m is None:
            res.verification_method = "UNVERIFIED"
            res.calibration_confidence = "UNVERIFIED"
            return res

        scales = sorted(a.implied_scale_to_m for a in best_cluster)
        verified_s = scales[len(scales) // 2]
        # 2) Never allow a single uncorroborated DIM_PAIR anchor (without SCALE_BAR) to override an explicit
        #    title-block scale by >15% (prevents stray text matches from corrupting a stated sheet).
        if (
            not has_sb
            and len(best_cluster) < 2
            and res.stated_scale_to_m is not None
            and abs(res.stated_scale_to_m / max(verified_s, 1e-9) - 1.0) > 0.15
        ):
            res.verified_scale_to_m = res.stated_scale_to_m
            res.verified_scale_den = res.stated_scale_den
            res.verification_method = "STATED_ONLY"
            res.calibration_confidence = "MEDIUM"
            return res

        # Sort anchors by lowest relative residual against verified_s (SCALE_BAR first) so proofs show cleanest CAL REFs!
        best_cluster.sort(
            key=lambda a: (0 if a.source == "SCALE_BAR" else 1, abs(a.implied_scale_to_m - verified_s) / max(verified_s, 1e-9))
        )
        res.anchors = best_cluster
        res.verified_scale_to_m = verified_s
        res.verified_scale_den = verified_s * 1000.0
        if len(scales) >= 2:
            res.residual_pct = ((scales[-1] - scales[0]) / max(verified_s, 1e-9)) * 100.0
        # Check X vs Y anisotropy via independent per-axis RANSAC BEFORE global pruning!
        # (If X is warped +8% vs Y, global 2.5% RANSAC prunes X as outliers, hiding true printer anisotropy!)
        def _axis_consensus(axis_tag: str) -> tuple[float | None, int]:
            ax_vals = sorted(a.implied_scale_to_m for a in anchors if a.axis == axis_tag and a.source != "SCALE_BAR")
            if not ax_vals:
                return None, 0
            best_c: list[float] = []
            for v in ax_vals:
                cl = [u for u in ax_vals if abs(u - v) / max(v, 1e-9) <= tol]
                if len(cl) > len(best_c):
                    best_c = cl
            return (best_c[len(best_c) // 2], len(best_c)) if best_c else (None, 0)

        xs = [a.implied_scale_to_m for a in best_cluster if a.axis == "X"]
        ys = [a.implied_scale_to_m for a in best_cluster if a.axis == "Y"]
        ax_mx, ax_nx = _axis_consensus("X")
        ax_my, ax_ny = _axis_consensus("Y")
        if ax_mx is not None and ax_my is not None and ax_nx >= 1 and ax_ny >= 1 and (ax_nx + ax_ny) >= 2:
            res.anisotropic_drift_pct = (abs(ax_mx - ax_my) / max((ax_mx + ax_my) * 0.5, 1e-9)) * 100.0
        elif xs and ys:
            mx = sorted(xs)[len(xs) // 2]
            my = sorted(ys)[len(ys) // 2]
            res.anisotropic_drift_pct = (abs(mx - my) / max((mx + my) * 0.5, 1e-9)) * 100.0

        # Verified geometric scale anchors disprove stray NTS labels on corner details/notes!
        if has_sb or len(best_cluster) >= 2:
            res.is_nts = False

        # Hard safety guard: severe X-vs-Y distortion or mixed-scale views on one unclipped sheet
        # (> ANISOTROPIC_DRIFT_BLOCK_PCT) cannot be certified as a single uniform page scale.
        if res.anisotropic_drift_pct > ANISOTROPIC_DRIFT_BLOCK_PCT:
            res.verified_scale_to_m = None
            res.verified_scale_den = None
            res.verification_method = "UNVERIFIED"
            res.calibration_confidence = "UNVERIFIED"
            return res

        res.verification_method = "SCALE_BAR_VERIFIED" if has_sb else "DIM_PAIR_VERIFIED"
        all_bare_only = all(parse_dimension_string_to_m(a.label)[1].startswith("bare") for a in best_cluster if a.source != "SCALE_BAR")
        if has_sb:
            res.calibration_confidence = "HIGH"
        elif res.stated_scale_to_m is None and all_bare_only:
            # Without a stated title-block scale or unit suffixes, require both X & Y axes + >= 4 anchors for HIGH confidence
            if xs and ys and len(best_cluster) >= 4 and res.residual_pct <= 2.5:
                res.calibration_confidence = "HIGH"
            elif len(best_cluster) >= 2:
                res.calibration_confidence = "MEDIUM"
            else:
                res.calibration_confidence = "LOW"
        elif len(best_cluster) >= 2 and res.residual_pct <= 2.5:
            res.calibration_confidence = "HIGH"
        elif len(best_cluster) >= 2:
            res.calibration_confidence = "MEDIUM"
        else:
            res.calibration_confidence = "LOW"

        # Cross-check against stated title-block scale -> Catch A1->A3 & Fit-to-Page traps!
        if res.stated_scale_to_m is not None:
            ratio = res.stated_scale_to_m / verified_s
            mismatch_pct = abs(ratio - 1.0) * 100.0
            thresh = 3.5 if is_raster else 1.5
            res.mismatch_ratio = ratio
            res.mismatch_pct = mismatch_pct
            if mismatch_pct > thresh:
                res.has_scale_mismatch = True
                res.mismatch_diagnosis = _diagnose_reduction(ratio)
    elif res.stated_scale_to_m is not None and not res.is_nts:
        res.verified_scale_to_m = res.stated_scale_to_m
        res.verified_scale_den = res.stated_scale_den
        res.verification_method = "STATED_ONLY"
        res.calibration_confidence = "MEDIUM"
    elif res.is_nts:
        res.verification_method = "NTS"
        res.calibration_confidence = "NTS"
    else:
        res.verification_method = "UNVERIFIED"
        res.calibration_confidence = "UNVERIFIED"

    return res
