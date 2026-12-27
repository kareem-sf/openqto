"""Deterministic PDF Scale Parser, Orthogonal Dimension-Pair Cross-Verifier, Scale-Bar Detector & Manual Anchor Calibration.

Catches paper-size reductions (A1->A3 50%, A1->A2 71%, Fit-to-Page 94-97% shrink), anisotropic distortion,
NTS sheets, Metric & Imperial architectural/engineering scales, and supports two-point manual calibration anchors.
"""

from __future__ import annotations

import math
import re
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

# Imperial architectural scale: 1/4" = 1'-0", 3/16"=1', 1" = 1'-0"
IMPERIAL_ARCH_SCALE_RE = re.compile(
    r"(\d+)\s*/\s*(\d+)\s*(?:\"|in\.?)\s*=\s*1\s*(?:'|ft\.?)(?:\s*-\s*0\s*\"?)?|"
    r"(\d+(?:\.\d+)?)\s*(?:\"|in\.?)\s*=\s*1\s*(?:'|ft\.?)(?:\s*-\s*0\s*\"?)?",
    re.IGNORECASE,
)
# Imperial engineering scale: 1" = 20', 1" = 40'-0"
IMPERIAL_ENG_SCALE_RE = re.compile(
    r"1\s*(?:\"|in\.?)\s*=\s*(\d+(?:\.\d+)?)\s*(?:'|ft\.?)",
    re.IGNORECASE,
)

# Dimension strings
DIM_IMPERIAL_RE = re.compile(
    r"(?<![A-Za-z0-9])(\d{1,4})\s*'\s*-?\s*(\d{1,2})(?:\s+(\d{1,2})\s*/\s*(\d{1,2})|(?:\.(\d+)))?\s*\"",
)
DIM_METRIC_UNIT_RE = re.compile(
    r"(?<![A-Za-z0-9])(\d+(?:[.,]\d+)?)\s*(mm|cm|m|مم|سم|م)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
DIM_BARE_NUM_RE = re.compile(r"^\s*(\d+(?:\.\d{1,3})?)\s*$")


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


def parse_scale_expression(text: str) -> tuple[str, float | None, bool]:
    """Parses metric/imperial architectural/engineering scales or NTS from text.

    Returns (clean_label, scale_denominator, is_nts). Note: unit_scale_to_m (m/paper_mm) = scale_denominator / 1000.0.
    """
    norm = normalize_arabic_indic_digits(text or "")
    if NTS_RE.search(norm):
        return "NTS", None, True

    m_imp = IMPERIAL_ARCH_SCALE_RE.search(norm)
    if m_imp:
        if m_imp.group(1) and m_imp.group(2):
            num, den = float(m_imp.group(1)), float(m_imp.group(2))
            if num > 0 and den > 0:
                inches_per_ft = num / den
                scale_den = 12.0 / inches_per_ft
                return f'{int(num)}/{int(den)}" = 1\'-0"', scale_den, False
        elif m_imp.group(3):
            inches_per_ft = float(m_imp.group(3))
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

    m_bare = BARE_METRIC_SCALE_RE.search(norm)
    if m_bare:
        den = float(m_bare.group(1))
        return f"1:{int(den)}", den, False

    return "", None, False


def parse_dimension_string_to_m(text: str) -> tuple[float | None, str]:
    """Parses a metric or imperial dimension annotation into meters plus unit hint ('imperial', 'metric', 'bare')."""
    s = normalize_arabic_indic_digits((text or "").strip())
    if not s or len(s) > 32:
        return None, ""
    if any(tok in s.lower() for tok in ("scale", "ffl", "tos", "ssl", "bos", "level", "page", "sheet")):
        return None, ""

    m_imp = DIM_IMPERIAL_RE.search(s)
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

    m_met = DIM_METRIC_UNIT_RE.search(s)
    if m_met:
        num = float(m_met.group(1).replace(",", "."))
        unit = m_met.group(2).lower()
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
        grp.sort(key=lambda r: r[0])
        # Check contiguous adjacent chain
        chain = [grp[0]]
        for r in grp[1:]:
            if abs(r[0] - chain[-1][2]) <= 1.2:
                chain.append(r)
        if len(chain) < 2:
            continue
        bx0 = chain[0][0]
        bx1 = chain[-1][2]
        by0 = min(r[1] for r in chain)
        by1 = max(r[3] for r in chain)
        bar_len_mm = bx1 - bx0
        if bar_len_mm < 8.0:
            continue

        # Look for '0' label near left end and positive numeric label near right end
        has_zero = False
        right_val_m: float | None = None
        right_lbl = ""
        for sp in spans:
            if not sp.is_readable:
                continue
            if abs(sp.cy_mm - by1) <= 8.0 or abs(sp.cy_mm - by0) <= 8.0:
                if abs(sp.cx_mm - bx0) <= 6.0 and normalize_arabic_indic_digits(sp.text).strip() in ("0", "0.0", "0m", "0 m"):
                    has_zero = True
                if abs(sp.cx_mm - bx1) <= 10.0:
                    val_m, _ = parse_dimension_string_to_m(sp.text)
                    if val_m is None:
                        m_num = re.match(r"^\s*(\d+(?:\.\d+)?)\s*(?:m|م)?\s*$", normalize_arabic_indic_digits(sp.text), re.IGNORECASE)
                        if m_num:
                            val_m = float(m_num.group(1))
                    if val_m is not None and 0.5 <= val_m <= 500.0:
                        right_val_m = val_m
                        right_lbl = sp.text.strip()
        if has_zero and right_val_m is not None:
            anchors.append(
                ScaleAnchorEvidence(
                    source="SCALE_BAR",
                    axis="X",
                    label=f"Scale Bar 0-{right_lbl}",
                    real_length_m=right_val_m,
                    paper_length_mm=bar_len_mm,
                    implied_scale_to_m=right_val_m / bar_len_mm,
                    p1_mm=[bx0 + x_offset_mm, (by0 + by1) * 0.5],
                    p2_mm=[bx1 + x_offset_mm, (by0 + by1) * 0.5],
                )
            )
    return anchors


def match_dimension_anchors(
    items: list[ExtractedGeomItem],
    spans: list[PDFTextSpan],
    *,
    x_offset_mm: float = 0.0,
) -> list[ScaleAnchorEvidence]:
    """Matches horizontal & vertical dimension annotations to their parallel dimension line segments."""
    h_segs: list[tuple[float, float, float]] = []  # (y, x0, x1)
    v_segs: list[tuple[float, float, float]] = []  # (x, y0, y1)
    for it in items:
        if it.geom is None or it.geom.geom_type != "LineString":
            continue
        coords = [(float(c[0]) - x_offset_mm, float(c[1])) for c in it.geom.coords]
        if len(coords) != 2:
            continue
        (x1, y1), (x2, y2) = coords[0], coords[1]
        dx, dy = abs(x2 - x1), abs(y2 - y1)
        if dy <= max(0.25, dx * 0.01) and dx >= 10.0:
            h_segs.append(((y1 + y2) * 0.5, min(x1, x2), max(x1, x2)))
        elif dx <= max(0.25, dy * 0.01) and dy >= 10.0:
            v_segs.append(((x1 + x2) * 0.5, min(y1, y2), max(y1, y2)))

    anchors: list[ScaleAnchorEvidence] = []
    for sp in spans:
        if not sp.is_readable:
            continue
        val_m, unit_hint = parse_dimension_string_to_m(sp.text)
        if val_m is None or val_m <= 0.1:
            continue
        # Only trust bare numbers if they sit right on top of a clean isolated dimension line
        max_perp = 8.0 if unit_hint in ("imperial", "metric") else 5.0

        best_h: tuple[float, float, float, float] | None = None
        for y, x0, x1 in h_segs:
            d_y = abs(sp.cy_mm - y)
            if d_y <= max_perp and (x0 + (x1 - x0) * 0.12) <= sp.cx_mm <= (x1 - (x1 - x0) * 0.12):
                center_err = abs(sp.cx_mm - (x0 + x1) * 0.5) / max(1.0, x1 - x0)
                if center_err <= 0.35:
                    score = d_y + center_err * 6.0
                    if best_h is None or score < best_h[0]:
                        best_h = (score, y, x0, x1)

        best_v: tuple[float, float, float, float] | None = None
        for x, y0, y1 in v_segs:
            d_x = abs(sp.cx_mm - x)
            if d_x <= max_perp + 4.0 and (y0 + (y1 - y0) * 0.12) <= sp.cy_mm <= (y1 - (y1 - y0) * 0.12):
                center_err = abs(sp.cy_mm - (y0 + y1) * 0.5) / max(1.0, y1 - y0)
                if center_err <= 0.35:
                    score = d_x + center_err * 6.0
                    if best_v is None or score < best_v[0]:
                        best_v = (score, x, y0, y1)

        chosen = None
        if best_h is not None and (best_v is None or best_h[0] <= best_v[0]):
            _, y, x0, x1 = best_h
            seg_mm = x1 - x0
            implied = val_m / seg_mm
            if 0.005 <= implied <= 5.0:
                chosen = ScaleAnchorEvidence(
                    source="DIM_PAIR_H",
                    axis="X",
                    label=sp.text.strip(),
                    real_length_m=val_m,
                    paper_length_mm=seg_mm,
                    implied_scale_to_m=implied,
                    p1_mm=[x0 + x_offset_mm, y],
                    p2_mm=[x1 + x_offset_mm, y],
                )
        elif best_v is not None:
            _, x, y0, y1 = best_v
            seg_mm = y1 - y0
            implied = val_m / seg_mm
            if 0.005 <= implied <= 5.0:
                chosen = ScaleAnchorEvidence(
                    source="DIM_PAIR_V",
                    axis="Y",
                    label=sp.text.strip(),
                    real_length_m=val_m,
                    paper_length_mm=seg_mm,
                    implied_scale_to_m=implied,
                    p1_mm=[x + x_offset_mm, y0],
                    p2_mm=[x + x_offset_mm, y1],
                )
        if chosen is not None:
            anchors.append(chosen)

    return anchors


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
        if (
            not isinstance(p1, list)
            or len(p1) != 2
            or not isinstance(p2, list)
            or len(p2) != 2
            or isinstance(real_m, bool)
            or not isinstance(real_m, (int, float))
            or real_m <= 0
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


def calibrate_pdf_page_scale(
    page_index_1based: int,
    items: list[ExtractedGeomItem],
    spans: list[PDFTextSpan],
    *,
    x_offset_mm: float = 0.0,
    extra_anchors: list[ScaleAnchorEvidence] | None = None,
    is_raster: bool = False,
) -> PDFScaleCalibrationResult:
    """Fuses title-block scale text with independent dimension-pair and graphic scale-bar verification."""
    res = PDFScaleCalibrationResult(page_index=page_index_1based)

    # 1. Extract stated scale from title block / captions
    for sp in spans:
        if not sp.is_readable:
            continue
        lbl, den, is_nts = parse_scale_expression(sp.text)
        if is_nts:
            res.is_nts = True
            if not res.stated_scale_text:
                res.stated_scale_text = "NTS"
        elif den is not None and res.stated_scale_den is None:
            res.stated_scale_text = lbl
            res.stated_scale_den = den
            res.stated_scale_to_m = den / 1000.0

    # 2. Collect independent geometric calibration anchors
    anchors: list[ScaleAnchorEvidence] = []
    if not is_raster:
        anchors.extend(detect_vector_scale_bar(items, spans, x_offset_mm=x_offset_mm))
        anchors.extend(match_dimension_anchors(items, spans, x_offset_mm=x_offset_mm))
    if extra_anchors:
        anchors.extend(extra_anchors)

    if res.is_nts and not anchors:
        res.verification_method = "NTS"
        return res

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

        res.anchors = best_cluster
        scales = sorted(a.implied_scale_to_m for a in best_cluster)
        verified_s = scales[len(scales) // 2]
        res.verified_scale_to_m = verified_s
        res.verified_scale_den = verified_s * 1000.0
        if len(scales) >= 2:
            res.residual_pct = ((scales[-1] - scales[0]) / max(verified_s, 1e-9)) * 100.0
        has_sb = any(a.source == "SCALE_BAR" for a in best_cluster)
        res.verification_method = "SCALE_BAR_VERIFIED" if has_sb else "DIM_PAIR_VERIFIED"

        # Check X vs Y anisotropy if both axes present
        xs = [a.implied_scale_to_m for a in best_cluster if a.axis == "X"]
        ys = [a.implied_scale_to_m for a in best_cluster if a.axis == "Y"]
        if xs and ys:
            mx = sorted(xs)[len(xs) // 2]
            my = sorted(ys)[len(ys) // 2]
            res.anisotropic_drift_pct = (abs(mx - my) / max((mx + my) * 0.5, 1e-9)) * 100.0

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
    elif res.is_nts:
        res.verification_method = "NTS"
    else:
        res.verification_method = "UNVERIFIED"

    return res
