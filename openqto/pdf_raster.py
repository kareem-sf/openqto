"""Deterministic Scanned/Hybrid PDF Computer-Vision, Deskew, Scale-Bar, Wall/Room Extraction & Optional OCR Pipeline.

Uses 100% permissive libraries: pypdfium2 (BSD/Apache-2.0), opencv-python-headless (Apache-2.0),
optional rapidocr (Apache-2.0) + onnxruntime (MIT), or system tesseract CLI (Apache-2.0) fallback.
Degrades gracefully in pure-Python Tier 0 offline sandboxes while strictly enforcing quarantine gates.
"""

from __future__ import annotations

import logging
import math
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
from pypdf import PdfReader

from ._geom_compat import LineString, Polygon
from .arabic_text import normalize_arabic_indic_digits, normalize_pdf_text
from .geometry_ops import ExtractedGeomItem
from .models import ExtractedSchedule
from .pdf_scale import ScaleAnchorEvidence, parse_dimension_string_to_m
from .pdf_stream import PDFImagePlacement, PDFPageVectorData
from .pdf_text import PDFTextSpan

try:
    import pypdfium2 as _pdfium  # type: ignore[import-not-found]

    HAS_PYPDFIUM2 = True
except Exception:
    _pdfium = None
    HAS_PYPDFIUM2 = False

try:
    import cv2 as _cv2  # type: ignore[import-not-found]

    HAS_OPENCV = True
except Exception:
    _cv2 = None
    HAS_OPENCV = False

_RAPIDOCR_ENGINE: Any = None
_RAPIDOCR_PROBED = False
_TESSERACT_LANGS_CACHE: set[str] | None = None


def _get_tesseract_langs() -> set[str]:
    global _TESSERACT_LANGS_CACHE
    if _TESSERACT_LANGS_CACHE is not None:
        return _TESSERACT_LANGS_CACHE
    langs: set[str] = set()
    try:
        proc = subprocess.run(
            ["tesseract", "--list-langs"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            for ln in proc.stdout.splitlines()[1:]:
                tok = ln.strip()
                if tok:
                    langs.add(tok)
    except Exception:
        pass
    _TESSERACT_LANGS_CACHE = langs
    return langs


def _get_rapidocr() -> Any:
    global _RAPIDOCR_ENGINE, _RAPIDOCR_PROBED
    if _RAPIDOCR_PROBED:
        return _RAPIDOCR_ENGINE
    _RAPIDOCR_PROBED = True
    # Support both `rapidocr` (v3.x) AND `rapidocr_onnxruntime` (v1.x) seamlessly!
    for mod_name in ("rapidocr", "rapidocr_onnxruntime"):
        try:
            mod = __import__(mod_name, fromlist=["RapidOCR"])
            cls = getattr(mod, "RapidOCR", None)
            if cls is None:
                continue
            logging.getLogger("RapidOCR").setLevel(logging.ERROR)
            try:
                _RAPIDOCR_ENGINE = cls(params={"Global.log_level": "error"})
            except TypeError:
                _RAPIDOCR_ENGINE = cls()
            return _RAPIDOCR_ENGINE
        except Exception:
            continue
    _RAPIDOCR_ENGINE = None
    return _RAPIDOCR_ENGINE


def probe_pdf_capabilities() -> dict[str, Any]:
    """Reports available permissive PDF/CV/OCR runtime tiers cleanly."""
    has_tesseract = shutil.which("tesseract") is not None
    has_rapidocr = False
    try:
        import importlib.util

        has_rapidocr = (
            (importlib.util.find_spec("rapidocr") is not None or importlib.util.find_spec("rapidocr_onnxruntime") is not None)
            and importlib.util.find_spec("onnxruntime") is not None
        )
    except Exception:
        has_rapidocr = False
    return {
        "pypdf": True,
        "pypdfium2": HAS_PYPDFIUM2,
        "opencv": HAS_OPENCV,
        "rapidocr": has_rapidocr,
        "tesseract_cli": has_tesseract,
        "tier": (
            "TIER_2_FULL_OCR"
            if (HAS_PYPDFIUM2 and HAS_OPENCV and (has_rapidocr or has_tesseract))
            else ("TIER_1_RENDER_CV" if (HAS_PYPDFIUM2 and HAS_OPENCV) else "TIER_0_PURE_VECTOR")
        ),
    }


@dataclass
class PDFRasterAnalysis:
    page_index: int
    page_mode: str  # "TRUE_VECTOR", "HYBRID_VECTOR_RASTER", "SCANNED_RASTER", "TEXT_OR_SPEC_NON_DRAWING"
    effective_dpi: float
    sharpness_score: float = 0.0
    skew_deg_corrected: float = 0.0
    is_cyanotype: bool = False
    had_colored_stamp: bool = False
    low_dpi_unmeasurable: bool = False
    occluded_region: bool = False
    occluded_area_ratio: float = 0.0
    confidence_tier: str = "EXACT_VECTOR"
    tolerance_pct: float = 0.0
    ocr_engine_used: str = ""
    raster_items: list[ExtractedGeomItem] = field(default_factory=list)
    ocr_spans: list[PDFTextSpan] = field(default_factory=list)
    raster_schedules: list[ExtractedSchedule] = field(default_factory=list)
    scale_anchors: list[ScaleAnchorEvidence] = field(default_factory=list)


def classify_pdf_page_mode(vec_data: PDFPageVectorData, text_span_count: int) -> str:
    """Deterministically classifies a PDF page into TRUE_VECTOR, HYBRID_VECTOR_RASTER, SCANNED_RASTER, or TEXT_OR_SPEC."""
    n_items = len(vec_data.items)
    max_img_cov = max((im.area_ratio for im in vec_data.images), default=0.0)
    total_img_cov = min(1.0, sum(im.area_ratio for im in vec_data.images))

    if max_img_cov >= 0.45 and n_items < 20:
        return "SCANNED_RASTER"
    if n_items >= 4 and (
        total_img_cov >= 0.04
        or (text_span_count == 0 and vec_data.micro_glyph_stroke_count >= 12 and vec_data.raw_path_op_count <= 120_000)
    ):
        return "HYBRID_VECTOR_RASTER"
    if n_items >= 4 or vec_data.raw_path_op_count >= 10:
        return "TRUE_VECTOR"
    if max_img_cov >= 0.30:
        return "SCANNED_RASTER"
    return "TEXT_OR_SPEC_NON_DRAWING"


def render_pdf_page_rgb(
    pdf_path: Path,
    reader: PdfReader,
    page_index_1based: int,
    *,
    dpi: int = 200,
) -> np.ndarray | None:
    """Renders upright PDF page as RGB numpy array via pypdfium2, falling back to embedded pypdf image extraction."""
    if HAS_PYPDFIUM2 and _pdfium is not None:
        doc = _pdfium.PdfDocument(str(pdf_path))
        try:
            page = doc[page_index_1based - 1]
            bm = page.render(scale=dpi / 72.0)
            try:
                pil_img = bm.to_pil().convert("RGB")
            finally:
                bm.close()
            return np.asarray(pil_img, dtype=np.uint8)
        except Exception:
            pass
        finally:
            doc.close()

    # Pure-Python Tier 0 fallback: extract largest embedded raster image directly from pypdf page
    try:
        page = reader.pages[page_index_1based - 1]
        best_img: Image.Image | None = None
        best_area = 0
        for im in page.images:
            pil = im.image
            if pil is not None and pil.width * pil.height > best_area:
                best_img = pil.convert("RGB")
                best_area = pil.width * pil.height
        if best_img is not None:
            rot = int(page.get("/Rotate", 0) or 0) % 360
            if rot:
                best_img = best_img.rotate(-rot, expand=True)
            return np.asarray(best_img, dtype=np.uint8)
    except Exception:
        pass
    return None


def _run_ocr_raw(rgb: np.ndarray) -> tuple[list[tuple[list[list[float]], str, float]], str]:
    """Runs permissive OCR (RapidOCR ONNX primary, system tesseract CLI fallback) returning (quad_px, text, conf)."""
    engine = _get_rapidocr()
    if engine is not None:
        try:
            res = engine(rgb)
            out: list[tuple[list[list[float]], str, float]] = []
            boxes = getattr(res, "boxes", None)
            txts = getattr(res, "txts", None)
            scores = getattr(res, "scores", None)
            if boxes is not None and txts is not None:
                for idx, (bx, tx) in enumerate(zip(boxes, txts, strict=False)):
                    sc = float(scores[idx]) if scores is not None and idx < len(scores) else 0.8
                    if tx and str(tx).strip() and sc >= 0.35:
                        quad = [[float(p[0]), float(p[1])] for p in bx]
                        out.append((quad, str(tx).strip(), sc))
            elif isinstance(res, tuple) and res and isinstance(res[0], list):
                # rapidocr_onnxruntime v1.x returns ([[quad, txt, score], ...], elapse)
                for entry in res[0]:
                    if isinstance(entry, (list, tuple)) and len(entry) >= 3:
                        bx, tx, sc_raw = entry[0], entry[1], entry[2]
                        try:
                            sc = float(sc_raw)
                        except (TypeError, ValueError):
                            sc = 0.8
                        if tx and str(tx).strip() and sc >= 0.35:
                            quad = [[float(p[0]), float(p[1])] for p in bx]
                            out.append((quad, str(tx).strip(), sc))
            return out, "rapidocr"
        except Exception:
            pass

    if shutil.which("tesseract") is not None:
        try:
            tess_langs = _get_tesseract_langs()
            lang_args = ["-l", "eng+ara"] if ("ara" in tess_langs and "eng" in tess_langs) else (["-l", "ara"] if "ara" in tess_langs else [])
            with tempfile.NamedTemporaryFile(suffix=".png", delete=True) as tmp:
                Image.fromarray(rgb).save(tmp.name, format="PNG")
                proc = subprocess.run(
                    ["tesseract", tmp.name, "stdout", *lang_args, "--psm", "6", "tsv"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
            if proc.returncode == 0 and proc.stdout:
                out_t: list[tuple[list[list[float]], str, float]] = []
                lines_by_grp: dict[tuple[str, str, str], list[tuple[int, int, int, int, str, float]]] = {}
                for ln in proc.stdout.splitlines()[1:]:
                    parts = ln.split("\t")
                    if len(parts) < 12:
                        continue
                    txt = parts[11].strip()
                    try:
                        conf = float(parts[10])
                    except ValueError:
                        conf = -1.0
                    if not txt or conf < 35.0:
                        continue
                    key = (parts[2], parts[3], parts[4])
                    lines_by_grp.setdefault(key, []).append(
                        (int(parts[6]), int(parts[7]), int(parts[8]), int(parts[9]), txt, conf / 100.0)
                    )
                for words in lines_by_grp.values():
                    words.sort(key=lambda w: w[0])
                    x0 = min(w[0] for w in words)
                    y0 = min(w[1] for w in words)
                    x1 = max(w[0] + w[2] for w in words)
                    y1 = max(w[1] + w[3] for w in words)
                    text_s = " ".join(w[4] for w in words)
                    conf_m = sum(w[5] for w in words) / len(words)
                    quad = [[float(x0), float(y0)], [float(x1), float(y0)], [float(x1), float(y1)], [float(x0), float(y1)]]
                    out_t.append((quad, text_s, conf_m))
                return out_t, "tesseract_cli"
        except Exception:
            pass
    return [], ""


def _ocr_to_spans(
    raw_ocr: list[tuple[list[list[float]], str, float]],
    *,
    img_w: int,
    img_h: int,
    region_bbox_mm: tuple[float, float, float, float],
    page_index_1based: int,
    source_tag: str,
) -> list[PDFTextSpan]:
    """Maps pixel OCR boxes (top-left origin) inside region_bbox_mm into upright paper-mm PDFTextSpans."""
    rx0, ry0, rx1, ry1 = region_bbox_mm
    rw = max(1e-3, rx1 - rx0)
    rh = max(1e-3, ry1 - ry0)
    sx = rw / max(1, img_w)
    sy = rh / max(1, img_h)
    spans: list[PDFTextSpan] = []
    for quad, txt, _conf in raw_ocr:
        pxs = [p[0] for p in quad]
        pys = [p[1] for p in quad]
        x0_mm = rx0 + min(pxs) * sx
        x1_mm = rx0 + max(pxs) * sx
        # Flip Y from image top-down to PDF bottom-up
        y1_mm = ry1 - min(pys) * sy
        y0_mm = ry1 - max(pys) * sy
        dec = normalize_pdf_text(txt)
        spans.append(
            PDFTextSpan(
                text=dec.text,
                raw_text=txt,
                x0_mm=round(x0_mm, 3),
                y0_mm=round(y0_mm, 3),
                x1_mm=round(x1_mm, 3),
                y1_mm=round(y1_mm, 3),
                height_mm=round(max(1.0, y1_mm - y0_mm), 3),
                page_index=page_index_1based,
                is_readable=dec.is_readable,
                is_arabic=dec.is_arabic,
                encoding_method=f"ocr:{dec.encoding_method}",
                source=source_tag,
            )
        )
    return spans


def _detect_occluded_border_band(rgb: np.ndarray) -> tuple[bool, float]:
    """Detects dark scanner-lid occlusion covering >= 18% along any sheet edge."""
    gray = rgb.mean(axis=2)
    h, w = gray.shape
    dark = gray < 32.0
    # Check columns from right/left and rows from top/bottom that are >= 85% solid black
    col_dark = dark.mean(axis=0) > 0.85
    row_dark = dark.mean(axis=1) > 0.85
    max_ratio = 0.0
    for arr, total in ((col_dark, w), (col_dark[::-1], w), (row_dark, h), (row_dark[::-1], h)):
        run = 0
        for flag in arr:
            if flag:
                run += 1
            else:
                break
        max_ratio = max(max_ratio, run / max(1, total))
    return max_ratio >= 0.18, round(max_ratio, 4)


def deskew_rgb_image(rgb: np.ndarray, skew_deg: float) -> np.ndarray:
    """Applies the exact same centered affine deskew rotation used during raster blueprint extraction."""
    if abs(skew_deg) < 0.25:
        return rgb
    h, w = rgb.shape[:2]
    bg_val = tuple(int(v) for v in np.median(rgb[::8, ::8].reshape(-1, 3), axis=0))
    if HAS_OPENCV and _cv2 is not None:
        mat = _cv2.getRotationMatrix2D((w * 0.5, h * 0.5), skew_deg, 1.0)
        return _cv2.warpAffine(
            rgb, mat, (w, h), flags=_cv2.INTER_LINEAR, borderMode=_cv2.BORDER_CONSTANT, borderValue=bg_val
        )
    pil_im = Image.fromarray(rgb)
    return np.asarray(pil_im.rotate(skew_deg, resample=Image.BILINEAR, fillcolor=bg_val))


def _preprocess_blueprint_image(rgb: np.ndarray) -> tuple[np.ndarray, np.ndarray, float, bool, bool, float]:
    """Handles cyanotype inversion, colored stamp suppression, skew correction, and binarization.

    Returns (deskewed_rgb, binary_ink_255, skew_deg_applied, is_cyanotype, had_stamp, sharpness_laplacian).
    """
    h, w = rgb.shape[:2]
    med_rgb = np.median(rgb[::8, ::8].reshape(-1, 3), axis=0)
    is_cyanotype = bool(med_rgb[2] > med_rgb[0] + 25.0 and med_rgb.mean() < 165.0)
    had_stamp = False
    stamp_exclude_deskew: np.ndarray | None = None

    work_rgb = rgb.copy()
    if is_cyanotype:
        # Invert blue-background white-line cyanotype to dark-line white-paper grayscale
        gray = 255.0 - work_rgb.mean(axis=2)
        gray = np.clip((gray - np.percentile(gray, 2)) * (255.0 / max(1.0, np.percentile(gray, 98) - np.percentile(gray, 2))), 0, 255).astype(np.uint8)
        work_rgb = np.stack([gray, gray, gray], axis=2)
    elif HAS_OPENCV and _cv2 is not None:
        # Suppress translucent & bold colored review stamps (red/crimson/magenta/green) over paper while preserving
        # dark neutral CAD ink underneath the stamp AND wiping anti-aliased stamp border halos before Hough deskew.
        # Alpha-compositing physics: over paper P, a translucent stamp S lowers min(R,G,B) much faster than max(R,G,B);
        # over dark CAD ink K, BOTH max(R,G,B) and min(R,G,B) drop sharply below the stamp-over-paper reference.
        hsv = _cv2.cvtColor(work_rgb, _cv2.COLOR_RGB2HSV)
        sat = hsv[:, :, 1]
        max_ch = work_rgb.max(axis=2)
        min_ch = work_rgb.min(axis=2)
        chroma = max_ch.astype(np.int16) - min_ch.astype(np.int16)
        strong_stamp = (chroma >= 35) & (sat > 50)
        stamp_frac = float(strong_stamp.mean())
        if 0.001 <= stamp_frac <= 0.30:
            had_stamp = True
            paper_val = float(np.median(med_rgb))
            bg_fill = np.clip(med_rgb, 200, 255).astype(np.uint8)
            # Sample core high-chroma stamp interior (ignoring pale anti-aliased fringes) to recover true stamp-on-paper color
            chroma_core_thr = float(np.percentile(chroma[strong_stamp], 55))
            core_stamp = strong_stamp & (chroma >= chroma_core_thr)
            ref_mask = core_stamp if int(core_stamp.sum()) >= 50 else strong_stamp
            max_ref = float(np.median(max_ch[ref_mask]))
            min_ref = float(np.median(min_ch[ref_mask]))
            slope_ref = max(0.0, (paper_val - max_ref) / max(1.0, paper_val - min_ref))

            # Candidate colored stamp pixels (including softer anti-aliased edges)
            colored_cand = (chroma >= 16) & (sat > 22)
            expected_paper_max = paper_val - slope_ref * (paper_val - min_ch.astype(np.float32))
            ink_min_cap = min(60.0, min_ref * 0.60, max(18.0, min_ref - 16.0))
            # Dark CAD ink underneath a translucent stamp drives min_ch <= ink_min_cap AND max_ch well below stamp-on-paper
            ink_under_stamp = colored_cand & (
                ((max_ch.astype(np.float32) < (max_ref - 18.0)) & (min_ch.astype(np.float32) <= ink_min_cap))
                | ((max_ch.astype(np.float32) < (expected_paper_max - 26.0)) & (min_ch.astype(np.float32) <= ink_min_cap))
            )
            stamp_on_paper = colored_cand & (~ink_under_stamp)

            # Expand paper-stamp mask by 2px to strip anti-aliased border halos without touching dark neutral CAD ink
            neutral_dark_ink = (max_ch < min(145, max(95, int(max_ref) - 16))) & (chroma < 20)
            halo_dil = _cv2.dilate(stamp_on_paper.astype(np.uint8), np.ones((5, 5), np.uint8), iterations=1) > 0
            halo_erase = halo_dil & (~ink_under_stamp) & (~neutral_dark_ink) & ((chroma >= 6) | (max_ch >= 160))

            work_rgb[stamp_on_paper | halo_erase] = bg_fill
            # Neutralize tinted dark CAD ink underneath translucent stamps back to clean dark grayscale ink
            if np.any(ink_under_stamp):
                ink_gray = np.minimum(min_ch[ink_under_stamp], np.uint8(60))
                work_rgb[ink_under_stamp, 0] = ink_gray
                work_rgb[ink_under_stamp, 1] = ink_gray
                work_rgb[ink_under_stamp, 2] = ink_gray
            # Mask colored stamp footprint out of Hough deskew edge map so rotated stamp borders can never hijack skew
            stamp_exclude_deskew = _cv2.dilate(colored_cand.astype(np.uint8), np.ones((7, 7), np.uint8), iterations=1) > 0

    if not HAS_OPENCV or _cv2 is None:
        gray = work_rgb.mean(axis=2).astype(np.uint8)
        thr = int(np.percentile(gray, 15))
        binary = ((gray < min(180, thr + 30)).astype(np.uint8)) * 255
        return work_rgb, binary, 0.0, is_cyanotype, had_stamp, 100.0

    gray = _cv2.cvtColor(work_rgb, _cv2.COLOR_RGB2GRAY)
    lap_var = float(_cv2.Laplacian(gray, _cv2.CV_64F).var())

    # Estimate fine skew angle using Hough lines weighted by segment length
    edges = _cv2.Canny(gray, 50, 150)
    if stamp_exclude_deskew is not None:
        edges[stamp_exclude_deskew] = 0
    lines = _cv2.HoughLinesP(edges, 1.0, math.pi / 720.0, threshold=80, minLineLength=max(40, w // 14), maxLineGap=10)
    skew_deg = 0.0
    if lines is not None and len(lines) >= 2:
        weighted_angles: list[tuple[float, float]] = []
        for ln in np.asarray(lines).reshape(-1, 4):
            dx = float(ln[2] - ln[0])
            dy = float(ln[3] - ln[1])
            slen = math.hypot(dx, dy)
            if slen < 30.0:
                continue
            ang = math.degrees(math.atan2(dy, dx))
            # Fold to [-45, +45] relative to nearest cardinal axis (0, 90, -90, 180)
            fold = ((ang + 45.0) % 90.0) - 45.0
            if abs(fold) <= 12.0:
                weighted_angles.append((fold, slen))
        if weighted_angles:
            weighted_angles.sort(key=lambda x: x[0])
            total_w = sum(x[1] for x in weighted_angles)
            acc = 0.0
            for ang, wt in weighted_angles:
                acc += wt
                if acc >= total_w * 0.5:
                    skew_deg = ang
                    break

    if abs(skew_deg) >= 0.25:
        mat = _cv2.getRotationMatrix2D((w * 0.5, h * 0.5), skew_deg, 1.0)
        bg_val = tuple(int(v) for v in np.median(work_rgb.reshape(-1, 3), axis=0))
        work_rgb = _cv2.warpAffine(work_rgb, mat, (w, h), flags=_cv2.INTER_LINEAR, borderMode=_cv2.BORDER_CONSTANT, borderValue=bg_val)
        gray = _cv2.cvtColor(work_rgb, _cv2.COLOR_RGB2GRAY)

    # Preserve solid filled wall interiors via Otsu AND catch faint thin lines via gated adaptive threshold
    blur = _cv2.GaussianBlur(gray, (3, 3), 0)
    otsu_thr, otsu_inv = _cv2.threshold(blur, 0, 255, _cv2.THRESH_BINARY_INV + _cv2.THRESH_OTSU)
    adapt_inv = _cv2.adaptiveThreshold(blur, 255, _cv2.ADAPTIVE_THRESH_GAUSSIAN_C, _cv2.THRESH_BINARY_INV, 31, 14)
    dark_gate = (blur < min(215, float(otsu_thr) + 25.0)).astype(np.uint8) * 255
    binary = _cv2.bitwise_or(otsu_inv, _cv2.bitwise_and(adapt_inv, dark_gate))
    # Remove single-pixel speckle noise without eroding solid walls
    binary = _cv2.morphologyEx(binary, _cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    return work_rgb, binary, round(skew_deg, 3), is_cyanotype, had_stamp, round(lap_var, 2)


def _extract_raster_scale_bar_anchor(
    binary: np.ndarray,
    ocr_spans: list[PDFTextSpan],
    paper_w_mm: float,
    paper_h_mm: float,
    x_offset_mm: float,
) -> list[ScaleAnchorEvidence]:
    """Detects horizontal graphic scale bars in bottom 35% of scanned blueprints and binds OCR endpoint labels."""
    if not HAS_OPENCV or _cv2 is None:
        return []
    h_px, w_px = binary.shape
    mm_per_px_x = paper_w_mm / max(1, w_px)
    mm_per_px_y = paper_h_mm / max(1, h_px)

    # Search bottom 35% of page where scale bars reside
    y_start = int(h_px * 0.65)
    roi = binary[y_start:, :]
    # Close tiny internal gaps along horizontal bar segments
    closed = _cv2.morphologyEx(roi, _cv2.MORPH_CLOSE, np.ones((3, 5), np.uint8))
    num_lbl, _labels, stats, _centroids = _cv2.connectedComponentsWithStats(closed, connectivity=8)

    bar_boxes_mm: list[tuple[float, float, float, float]] = []
    for lbl in range(1, num_lbl):
        bx = int(stats[lbl, _cv2.CC_STAT_LEFT])
        by = int(stats[lbl, _cv2.CC_STAT_TOP]) + y_start
        bw = int(stats[lbl, _cv2.CC_STAT_WIDTH])
        bh = int(stats[lbl, _cv2.CC_STAT_HEIGHT])
        area = int(stats[lbl, _cv2.CC_STAT_AREA])
        w_mm = bw * mm_per_px_x
        h_mm = bh * mm_per_px_y
        fill_ratio = area / max(1, bw * bh)
        # Either an individual filled bar segment (w 4..30mm, h 1.2..5mm, high fill) OR whole bar frame (w 20..140mm)
        if 1.0 <= h_mm <= 6.0 and 3.5 <= w_mm <= 160.0 and w_mm >= h_mm * 1.4 and fill_ratio >= 0.25:
            x0_mm = bx * mm_per_px_x
            x1_mm = (bx + bw) * mm_per_px_x
            y1_mm = paper_h_mm - by * mm_per_px_y
            y0_mm = paper_h_mm - (by + bh) * mm_per_px_y
            bar_boxes_mm.append((x0_mm, y0_mm, x1_mm, y1_mm))

    if not bar_boxes_mm:
        return []

    # Group horizontally aligned bar segments into candidate scale bars
    bar_boxes_mm.sort(key=lambda r: (round(r[1], 0), r[0]))
    chains: list[tuple[float, float, float, float]] = []
    used = [False] * len(bar_boxes_mm)
    for i, r in enumerate(bar_boxes_mm):
        if used[i]:
            continue
        used[i] = True
        cx0, cy0, cx1, cy1 = r
        for j in range(i + 1, len(bar_boxes_mm)):
            if used[j]:
                continue
            r2 = bar_boxes_mm[j]
            if abs(r2[1] - cy0) <= 2.0 and abs(r2[3] - cy1) <= 2.0 and r2[0] <= cx1 + (cx1 - cx0) * 1.5 + 15.0:
                cx0 = min(cx0, r2[0])
                cx1 = max(cx1, r2[2])
                cy0 = min(cy0, r2[1])
                cy1 = max(cy1, r2[3])
                used[j] = True
        if (cx1 - cx0) >= 15.0:
            chains.append((cx0, cy0, cx1, cy1))

    anchors: list[ScaleAnchorEvidence] = []
    for bx0, by0, bx1, by1 in chains:
        bar_len_mm = bx1 - bx0
        # Verify alternating dark/light pattern inside scale bar band so random boxes never false-trigger
        px0 = max(0, round(bx0 / mm_per_px_x))
        px1 = min(w_px, round(bx1 / mm_per_px_x))
        py0 = max(0, round((paper_h_mm - by1) / mm_per_px_y))
        py1 = min(h_px, round((paper_h_mm - by0) / mm_per_px_y))
        strip = binary[py0:py1, px0:px1]
        if strip.size == 0:
            continue
        col_fill = (strip > 0).mean(axis=0)
        # Count transitions between dark (>= 0.65) and light (<= 0.40) blocks along bar length
        transitions = 0
        state = 1 if col_fill[0] >= 0.5 else 0
        for cf in col_fill[1:]:
            if state == 1 and cf <= 0.40:
                transitions += 1
                state = 0
            elif state == 0 and cf >= 0.65:
                transitions += 1
                state = 1
        is_alternating_bar = transitions >= 2

        # Match '0' near left end (optional if alternating bar clearly verified) and positive value near right end
        has_zero = False
        right_val: float | None = None
        right_lbl = ""
        for sp in ocr_spans:
            if not sp.is_readable:
                continue
            if abs(sp.cy_mm - by1) <= 10.0 or abs(sp.cy_mm - by0) <= 10.0:
                norm = normalize_arabic_indic_digits(sp.text).strip()
                if abs(sp.cx_mm - bx0) <= 8.0 and norm in ("0", "O", "o", "0m", "0 m"):
                    has_zero = True
                if abs(sp.cx_mm - bx1) <= 14.0:
                    val_m, _ = parse_dimension_string_to_m(norm)
                    if val_m is None:
                        m_num = re.match(r"^\s*(\d+(?:\.\d+)?)\s*(?:m|م)?\s*$", norm, re.IGNORECASE)
                        if m_num:
                            val_m = float(m_num.group(1))
                    if val_m is not None and 1.0 <= val_m <= 500.0:
                        right_val = val_m
                        right_lbl = sp.text.strip()
        if right_val is not None and (has_zero or is_alternating_bar):
            anchors.append(
                ScaleAnchorEvidence(
                    source="SCALE_BAR",
                    axis="X",
                    label=f"Scanned Scale Bar 0-{right_lbl}",
                    real_length_m=right_val,
                    paper_length_mm=bar_len_mm,
                    implied_scale_to_m=right_val / bar_len_mm,
                    p1_mm=[bx0 + x_offset_mm, (by0 + by1) * 0.5],
                    p2_mm=[bx1 + x_offset_mm, (by0 + by1) * 0.5],
                )
            )
    return anchors


def _extract_raster_dim_anchors(
    binary: np.ndarray,
    wall_mask: np.ndarray,
    ocr_spans: list[PDFTextSpan],
    paper_w_mm: float,
    paper_h_mm: float,
    x_offset_mm: float,
) -> list[ScaleAnchorEvidence]:
    """Extracts thin-line horizontal/vertical dimension segments outside walls and matches them to OCR dim spans."""
    if not HAS_OPENCV or _cv2 is None or not ocr_spans:
        return []
    h_px, w_px = binary.shape
    mm_per_px_x = paper_w_mm / max(1, w_px)
    mm_per_px_y = paper_h_mm / max(1, h_px)
    px_per_mm = 1.0 / max(1e-6, (mm_per_px_x + mm_per_px_y) * 0.5)

    # Dilate walls slightly and subtract to keep only thin dimension/leader lines
    dil_k = max(3, round(px_per_mm * 1.5) | 1)
    thin_mask = _cv2.bitwise_and(binary, _cv2.bitwise_not(_cv2.dilate(wall_mask, np.ones((dil_k, dil_k), np.uint8))))
    hlines = _cv2.HoughLinesP(
        thin_mask,
        1.0,
        math.pi / 180.0,
        threshold=max(25, round(px_per_mm * 12.0)),
        minLineLength=max(30, round(px_per_mm * 15.0)),
        maxLineGap=max(4, round(px_per_mm * 2.5)),
    )
    if hlines is None:
        return []

    # Merge collinear thin horizontal & vertical dimension segments
    raw_h: list[tuple[float, float, float]] = []
    raw_v: list[tuple[float, float, float]] = []
    for ln in np.asarray(hlines).reshape(-1, 4):
        x1, y1 = float(ln[0]) * mm_per_px_x, paper_h_mm - float(ln[1]) * mm_per_px_y
        x2, y2 = float(ln[2]) * mm_per_px_x, paper_h_mm - float(ln[3]) * mm_per_px_y
        dx, dy = abs(x2 - x1), abs(y2 - y1)
        if dy <= max(0.5, dx * 0.02) and dx >= 15.0:
            raw_h.append(((y1 + y2) * 0.5, min(x1, x2), max(x1, x2)))
        elif dx <= max(0.5, dy * 0.02) and dy >= 15.0:
            raw_v.append(((x1 + x2) * 0.5, min(y1, y2), max(y1, y2)))

    def _merge_1d(segs: list[tuple[float, float, float]], tol_rho: float = 1.2) -> list[tuple[float, float, float]]:
        if not segs:
            return []
        segs.sort(key=lambda s: (s[0], s[1]))
        groups: list[list[tuple[float, float, float]]] = []
        for s in segs:
            if groups and abs(s[0] - groups[-1][0][0]) <= tol_rho:
                groups[-1].append(s)
            else:
                groups.append([s])
        merged: list[tuple[float, float, float]] = []
        for g in groups:
            g.sort(key=lambda s: s[1])
            rho_m = sum(s[0] for s in g) / len(g)
            cs, ce = g[0][1], g[0][2]
            for _, ns, ne in g[1:]:
                if ns <= ce + 3.0:
                    ce = max(ce, ne)
                else:
                    merged.append((rho_m, cs, ce))
                    cs, ce = ns, ne
            merged.append((rho_m, cs, ce))
        return merged

    h_segs = _merge_1d(raw_h)
    v_segs = _merge_1d(raw_v)

    anchors: list[ScaleAnchorEvidence] = []
    for sp in ocr_spans:
        if not sp.is_readable:
            continue
        val_m, unit_hint = parse_dimension_string_to_m(sp.text)
        if val_m is None or unit_hint not in ("metric", "imperial"):
            continue
        best_h = None
        for y, x0, x1 in h_segs:
            dy = abs(sp.cy_mm - y)
            if dy <= 9.0 and x0 + (x1 - x0) * 0.1 <= sp.cx_mm <= x1 - (x1 - x0) * 0.1:
                cerr = abs(sp.cx_mm - (x0 + x1) * 0.5) / max(1.0, x1 - x0)
                if cerr <= 0.30 and (best_h is None or dy < best_h[0]):
                    best_h = (dy, y, x0, x1)
        best_v = None
        for x, y0, y1 in v_segs:
            dx = abs(sp.cx_mm - x)
            if dx <= 12.0 and y0 + (y1 - y0) * 0.1 <= sp.cy_mm <= y1 - (y1 - y0) * 0.1:
                cerr = abs(sp.cy_mm - (y0 + y1) * 0.5) / max(1.0, y1 - y0)
                if cerr <= 0.30 and (best_v is None or dx < best_v[0]):
                    best_v = (dx, x, y0, y1)
        if best_h is not None and (best_v is None or best_h[0] <= best_v[0]):
            _, y, x0, x1 = best_h
            seg_mm = x1 - x0
            if seg_mm >= 15.0:
                anchors.append(
                    ScaleAnchorEvidence(
                        source="DIM_PAIR_H",
                        axis="X",
                        label=sp.text.strip(),
                        real_length_m=val_m,
                        paper_length_mm=seg_mm,
                        implied_scale_to_m=val_m / seg_mm,
                        p1_mm=[x0 + x_offset_mm, y],
                        p2_mm=[x1 + x_offset_mm, y],
                    )
                )
        elif best_v is not None:
            _, x, y0, y1 = best_v
            seg_mm = y1 - y0
            if seg_mm >= 15.0:
                anchors.append(
                    ScaleAnchorEvidence(
                        source="DIM_PAIR_V",
                        axis="Y",
                        label=sp.text.strip(),
                        real_length_m=val_m,
                        paper_length_mm=seg_mm,
                        implied_scale_to_m=val_m / seg_mm,
                        p1_mm=[x + x_offset_mm, y0],
                        p2_mm=[x + x_offset_mm, y1],
                    )
                )
    return anchors


def _reconstruct_double_line_wall_mask(
    binary: np.ndarray,
    paper_w_mm: float,
    paper_h_mm: float,
) -> np.ndarray:
    """Reconstructs a solid wall mask from unfilled double-line architectural walls without erasing thin 0.25-0.60mm strokes."""
    h_px, w_px = binary.shape
    out_mask = np.zeros_like(binary)
    if not HAS_OPENCV or _cv2 is None:
        return out_mask
    mm_per_px_x = paper_w_mm / max(1, w_px)
    mm_per_px_y = paper_h_mm / max(1, h_px)
    px_per_mm = 1.0 / max(1e-6, (mm_per_px_x + mm_per_px_y) * 0.5)

    # Thin-stroke-safe speckle & text denoising via connected components (preserves 2-4px hollow wall outlines)
    n_cc, cc_labels, cc_stats, _ = _cv2.connectedComponentsWithStats(binary, connectivity=8)
    thin_ink = np.zeros_like(binary)
    min_speckle_px = max(4, round(px_per_mm * 0.6))
    min_line_span_px = max(12, round(px_per_mm * 10.0))
    scale_bar_y_cut = int(h_px * 0.65)
    max_scale_bar_h_px = round(px_per_mm * 6.5)
    for lbl in range(1, n_cc):
        area = int(cc_stats[lbl, _cv2.CC_STAT_AREA])
        bw = int(cc_stats[lbl, _cv2.CC_STAT_WIDTH])
        bh = int(cc_stats[lbl, _cv2.CC_STAT_HEIGHT])
        by = int(cc_stats[lbl, _cv2.CC_STAT_TOP])
        if area < min_speckle_px or max(bw, bh) < min_line_span_px:
            continue
        # Exclude bottom-margin graphic scale bars (narrow horizontal alternating strips)
        if by >= scale_bar_y_cut and min(bw, bh) <= max_scale_bar_h_px:
            continue
        thin_ink[cc_labels == lbl] = 255

    if int(thin_ink.sum()) == 0:
        return out_mask

    hlines = _cv2.HoughLinesP(
        thin_ink,
        1.0,
        math.pi / 360.0,
        threshold=max(16, round(px_per_mm * 6.0)),
        minLineLength=max(16, round(px_per_mm * 7.0)),
        maxLineGap=max(4, round(px_per_mm * 2.2)),
    )
    if hlines is None:
        return out_mask

    raw_by_ang: dict[int, list[tuple[float, float, float, float, float]]] = {}
    for ln in np.asarray(hlines).reshape(-1, 4):
        x1 = float(ln[0]) * mm_per_px_x
        y1 = paper_h_mm - float(ln[1]) * mm_per_px_y
        x2 = float(ln[2]) * mm_per_px_x
        y2 = paper_h_mm - float(ln[3]) * mm_per_px_y
        dx, dy = x2 - x1, y2 - y1
        slen = math.hypot(dx, dy)
        if slen < 5.0:
            continue
        if abs(dy) <= slen * 0.04:
            theta = 0.0
            ym = 0.5 * (y1 + y2)
            y1 = y2 = ym
        elif abs(dx) <= slen * 0.04:
            theta = math.pi * 0.5
            xm = 0.5 * (x1 + x2)
            x1 = x2 = xm
        else:
            theta = math.atan2(dy, dx) % math.pi
            if abs(theta - math.pi) < 0.04:
                theta = 0.0
        ux, uy = math.cos(theta), math.sin(theta)
        rho = -x1 * uy + y1 * ux
        t1 = x1 * ux + y1 * uy
        t2 = x2 * ux + y2 * uy
        tmin, tmax = (t1, t2) if t1 <= t2 else (t2, t1)
        raw_by_ang.setdefault(round(theta / 0.04), []).append((rho, tmin, tmax, ux, uy))

    if not raw_by_ang:
        return out_mask

    # Merge collinear Hough fragments along each wall face (collapses 0.3-0.6mm pen-thickness double edges into 1 face)
    by_ang: dict[int, list[tuple[float, float, float, float, float]]] = {}
    for a_key, segs_a in raw_by_ang.items():
        segs_a.sort(key=lambda s: s[0])
        rho_clusters: list[list[tuple[float, float, float, float, float]]] = []
        for s in segs_a:
            if rho_clusters:
                mean_r = sum(x[0] for x in rho_clusters[-1]) / len(rho_clusters[-1])
                if abs(s[0] - mean_r) <= 0.70:
                    rho_clusters[-1].append(s)
                    continue
            rho_clusters.append([s])
        merged_a: list[tuple[float, float, float, float, float]] = []
        for cl in rho_clusters:
            tot_w = sum(max(1e-3, x[2] - x[1]) for x in cl)
            rho_avg = sum(x[0] * max(1e-3, x[2] - x[1]) for x in cl) / tot_w
            ux, uy = cl[0][3], cl[0][4]
            ivs = sorted((x[1], x[2]) for x in cl)
            cs, ce = ivs[0]
            for ns, ne in ivs[1:]:
                if ns <= ce + 2.5:
                    ce = max(ce, ne)
                else:
                    if ce - cs >= 5.0:
                        merged_a.append((rho_avg, cs, ce, ux, uy))
                    cs, ce = ns, ne
            if ce - cs >= 5.0:
                merged_a.append((rho_avg, cs, ce, ux, uy))
        if len(merged_a) >= 2:
            by_ang[a_key] = merged_a

    min_thk_mm, max_thk_mm = 0.9, 6.5
    filled_any = False
    for group in by_ang.values():
        n_g = len(group)
        if n_g < 2:
            continue
        cand_pairs: list[tuple[float, float, int, int]] = []
        for i in range(n_g):
            rho_i, s_i, e_i, _uxi, _uyi = group[i]
            for j in range(i + 1, n_g):
                rho_j, s_j, e_j, _uxj, _uyj = group[j]
                dist = abs(rho_j - rho_i)
                if not (min_thk_mm <= dist <= max_thk_mm):
                    continue
                ov_len = min(e_i, e_j) - max(s_i, s_j)
                if ov_len >= max(4.0, dist * 1.2):
                    cand_pairs.append((dist, -ov_len, i, j))
        cand_pairs.sort()
        # Track covered along-wall intervals per face so one outer face can pair with multiple room inner faces
        used_intervals: dict[int, list[tuple[float, float]]] = {}

        def _cov_frac(idx_f: int, a: float, b: float, _used: dict[int, list[tuple[float, float]]] = used_intervals) -> float:
            ivs = _used.get(idx_f)
            if not ivs:
                return 0.0
            ov_acc = sum(max(0.0, min(b, iv_b) - max(a, iv_a)) for iv_a, iv_b in ivs)
            return ov_acc / max(1e-6, b - a)

        for dist, _neg_ov, i, j in cand_pairs:
            rho_i, s_i, e_i, ux, uy = group[i]
            rho_j, s_j, e_j, _uxj, _uyj = group[j]
            s_ov = max(s_i, s_j)
            e_ov = min(e_i, e_j)
            if e_ov - s_ov < 4.0:
                continue
            # Skip if this exact interval on BOTH faces is already covered by a closer pair
            if _cov_frac(i, s_ov, e_ov) > 0.75 and _cov_frac(j, s_ov, e_ov) > 0.75:
                continue
            used_intervals.setdefault(i, []).append((s_ov, e_ov))
            used_intervals.setdefault(j, []).append((s_ov, e_ov))

            # Extend up to one wall thickness along any overhanging corner face so L/T corners seal cleanly
            s_min = min(s_i, s_j)
            e_max = max(e_i, e_j)
            s_fill = max(s_min, s_ov - dist * 1.05) if (s_ov - s_min) > 0.25 * dist else (s_ov - dist * 0.25)
            e_fill = min(e_max, e_ov + dist * 1.05) if (e_max - e_ov) > 0.25 * dist else (e_ov + dist * 0.25)
            quad_mm = [
                (-rho_i * uy + s_fill * ux, rho_i * ux + s_fill * uy),
                (-rho_i * uy + e_fill * ux, rho_i * ux + e_fill * uy),
                (-rho_j * uy + e_fill * ux, rho_j * ux + e_fill * uy),
                (-rho_j * uy + s_fill * ux, rho_j * ux + s_fill * uy),
            ]
            pts_px = np.array(
                [
                    [
                        max(0, min(w_px - 1, round(qx / mm_per_px_x))),
                        max(0, min(h_px - 1, round((paper_h_mm - qy) / mm_per_px_y))),
                    ]
                    for qx, qy in quad_mm
                ],
                dtype=np.int32,
            )
            _cv2.fillConvexPoly(out_mask, pts_px, 255)
            filled_any = True

    if not filled_any:
        return out_mask
    # Keep only significant connected wall structures (suppress any tiny stray false-paired fragments)
    n_cc2, cc_lbl2, cc_st2, _ = _cv2.connectedComponentsWithStats(out_mask, connectivity=8)
    filtered = np.zeros_like(out_mask)
    min_span = round(px_per_mm * 18.0)
    min_minor = round(px_per_mm * 6.0)
    for lbl in range(1, n_cc2):
        bw = int(cc_st2[lbl, _cv2.CC_STAT_WIDTH])
        bh = int(cc_st2[lbl, _cv2.CC_STAT_HEIGHT])
        if max(bw, bh) >= min_span and min(bw, bh) >= min_minor:
            filtered[cc_lbl2 == lbl] = 255
    return filtered


def _extract_raster_walls_and_rooms(
    binary: np.ndarray,
    paper_w_mm: float,
    paper_h_mm: float,
    page_index_1based: int,
    x_offset_mm: float,
) -> tuple[list[ExtractedGeomItem], np.ndarray]:
    """Deterministically extracts solid/thick wall centerlines, gross footprint, and clear room polygons from binary ink."""
    if not HAS_OPENCV or _cv2 is None:
        return [], np.zeros_like(binary)
    h_px, w_px = binary.shape
    mm_per_px_x = paper_w_mm / max(1, w_px)
    mm_per_px_y = paper_h_mm / max(1, h_px)
    px_per_mm = 1.0 / max(1e-6, (mm_per_px_x + mm_per_px_y) * 0.5)

    # First isolate solid filled walls (>= ~1.1mm paper thickness) using morphological opening so thin dim/text lines vanish
    k_sz = max(3, round(px_per_mm * 1.05) | 1)
    kernel = np.ones((k_sz, k_sz), np.uint8)
    wall_mask = _cv2.morphologyEx(binary, _cv2.MORPH_OPEN, kernel)

    # Keep only significant connected wall structures (suppress tiny text blobs or small scale-bar ticks)
    n_cc, cc_labels, cc_stats, _ = _cv2.connectedComponentsWithStats(wall_mask, connectivity=8)
    clean_walls = np.zeros_like(wall_mask)
    min_wall_span_px = round(px_per_mm * 18.0)
    for lbl in range(1, n_cc):
        bw = int(cc_stats[lbl, _cv2.CC_STAT_WIDTH])
        bh = int(cc_stats[lbl, _cv2.CC_STAT_HEIGHT])
        # Exclude narrow horizontal scale bars (height < 6mm)
        if max(bw, bh) >= min_wall_span_px and min(bw, bh) >= round(px_per_mm * 6.0):
            clean_walls[cc_labels == lbl] = 255

    # Fallback for unfilled double-line architectural walls (0.25-0.60mm pen strokes erased by solid-poche opening)
    if int(clean_walls.sum()) == 0:
        clean_walls = _reconstruct_double_line_wall_mask(binary, paper_w_mm, paper_h_mm)

    if int(clean_walls.sum()) == 0:
        return [], clean_walls

    items: list[ExtractedGeomItem] = []
    seq = 0

    def _px_to_mm(px: float, py: float) -> tuple[float, float]:
        return (px * mm_per_px_x + x_offset_mm, paper_h_mm - py * mm_per_px_y)

    # 1. Extract clear interior room polygons (holes inside clean_walls mask!)
    # Apply directional collinear morphological closing (<= 25px) to bridge minor stamp/fold/speckle breaks along straight walls
    bridge_px = min(25, max(5, round(px_per_mm * 2.4))) | 1
    close_h = _cv2.morphologyEx(clean_walls, _cv2.MORPH_CLOSE, np.ones((1, bridge_px), np.uint8))
    close_v = _cv2.morphologyEx(clean_walls, _cv2.MORPH_CLOSE, np.ones((bridge_px, 1), np.uint8))
    clean_walls = _cv2.bitwise_or(clean_walls, _cv2.bitwise_or(close_h, close_v))
    close_k = max(3, round(px_per_mm * 2.2) | 1)
    sealed_walls = _cv2.morphologyEx(clean_walls, _cv2.MORPH_CLOSE, np.ones((close_k, close_k), np.uint8))
    contours, hierarchy = _cv2.findContours(sealed_walls, _cv2.RETR_CCOMP, _cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is not None:
        hier = hierarchy[0]
        for idx, cnt in enumerate(contours):
            area_px = float(_cv2.contourArea(cnt))
            area_mm2 = area_px * mm_per_px_x * mm_per_px_y
            if area_mm2 < 60.0:
                continue
            eps = max(1.0, 0.004 * float(_cv2.arcLength(cnt, True)))
            approx = _cv2.approxPolyDP(cnt, eps, True)
            pts = [_px_to_mm(float(p[0][0]), float(p[0][1])) for p in approx]
            if len(pts) < 3:
                continue
            poly = Polygon(pts)
            if not poly.is_valid:
                poly = poly.buffer(0)
            if poly.is_empty or poly.area < 40.0:
                continue
            seq += 1
            parent_idx = int(hier[idx][3])
            if parent_idx == -1:
                # Outer contour -> Gross Building Footprint (inset by half median wall thickness for centerline footprint)
                # Compute median wall thickness on clean_walls via distance transform!
                dist = _cv2.distanceTransform(clean_walls, _cv2.DIST_L2, 5)
                ridge_vals = dist[dist > 1.0]
                half_thk_mm = float(np.percentile(ridge_vals, 85)) * ((mm_per_px_x + mm_per_px_y) * 0.5) if len(ridge_vals) > 10 else 0.0
                cl_poly = poly.buffer(-half_thk_mm) if half_thk_mm > 0.2 else poly
                if cl_poly.is_empty or cl_poly.area <= 10.0:
                    cl_poly = poly
                items.append(
                    ExtractedGeomItem(
                        handle=f"RF{page_index_1based}_{seq}",
                        root_handle=f"RF{page_index_1based}_{seq}",
                        layer="PDF_RASTER_FOOTPRINT",
                        dxftype="RASTER_FOOTPRINT",
                        geom_kind="closed_poly",
                        geom=cl_poly,
                        raw_length=float(cl_poly.length),
                        raw_area=float(cl_poly.area),
                        is_closed=True,
                    )
                )
            else:
                # Hole contour -> Exact Clear Interior Room Polygon!
                items.append(
                    ExtractedGeomItem(
                        handle=f"RR{page_index_1based}_{seq}",
                        root_handle=f"RR{page_index_1based}_{seq}",
                        layer="PDF_RASTER_ROOMS",
                        dxftype="RASTER_ROOM",
                        geom_kind="closed_poly",
                        geom=poly,
                        raw_length=float(poly.length),
                        raw_area=float(poly.area),
                        is_closed=True,
                    )
                )

    # 2. Extract Wall Centerlines via Distance-Transform Ridge Thinning -> Normal-Clustered Merged Runs (Zero Jitter!)
    dist = _cv2.distanceTransform(clean_walls, _cv2.DIST_L2, 5)
    ridge_vals = dist[dist > 1.0]
    half_thk_mm = float(np.percentile(ridge_vals, 85)) * ((mm_per_px_x + mm_per_px_y) * 0.5) if len(ridge_vals) > 10 else 1.5
    d_pad = np.pad(dist, 1, mode="constant")
    max_y = (dist > 1.2) & (dist >= d_pad[:-2, 1:-1]) & (dist >= d_pad[2:, 1:-1])
    max_x = (dist > 1.2) & (dist >= d_pad[1:-1, :-2]) & (dist >= d_pad[1:-1, 2:])
    ridge = ((max_x | max_y).astype(np.uint8)) * 255
    min_seg_px = max(12, round(px_per_mm * 8.0))
    hlines = _cv2.HoughLinesP(
        ridge,
        1.0,
        math.pi / 180.0,
        threshold=max(10, min_seg_px // 2),
        minLineLength=min_seg_px,
        maxLineGap=max(6, round(px_per_mm * 3.5)),
    )
    if hlines is not None:
        # Bucket segments by angle (snapping near-cardinal to 0 / 90 deg) and cluster parallel ridge jitter within wall thickness
        ang_buckets: dict[int, list[tuple[float, float, float, float, float]]] = {}
        for ln in np.asarray(hlines).reshape(-1, 4):
            p1 = _px_to_mm(float(ln[0]), float(ln[1]))
            p2 = _px_to_mm(float(ln[2]), float(ln[3]))
            dx, dy = p2[0] - p1[0], p2[1] - p1[1]
            slen = math.hypot(dx, dy)
            if slen < 4.0:
                continue
            if abs(dy) <= slen * 0.08:
                theta = 0.0
            elif abs(dx) <= slen * 0.08:
                theta = math.pi * 0.5
            else:
                theta = math.atan2(dy, dx) % math.pi
            ux, uy = math.cos(theta), math.sin(theta)
            rho = -p1[0] * uy + p1[1] * ux
            t1 = p1[0] * ux + p1[1] * uy
            t2 = p2[0] * ux + p2[1] * uy
            tmin, tmax = (t1, t2) if t1 <= t2 else (t2, t1)
            a_key = round(math.degrees(theta) / 4.0)
            ang_buckets.setdefault(a_key, []).append((rho, tmin, tmax, ux, uy))

        wall_thk_mm = max(1.5, half_thk_mm * 2.0)
        rho_tol = max(1.6, wall_thk_mm * 1.1)
        raw_cl_segs: list[tuple[tuple[float, float], tuple[float, float], float]] = []
        for segs in ang_buckets.values():
            segs.sort(key=lambda s: s[0])
            rho_clusters: list[list[tuple[float, float, float, float, float]]] = []
            for s in segs:
                if rho_clusters and abs(s[0] - (sum(x[0] for x in rho_clusters[-1]) / len(rho_clusters[-1]))) <= rho_tol:
                    rho_clusters[-1].append(s)
                else:
                    rho_clusters.append([s])
            for cl in rho_clusters:
                tot_w = sum(max(1e-3, x[2] - x[1]) for x in cl)
                rho_avg = sum(x[0] * max(1e-3, x[2] - x[1]) for x in cl) / tot_w
                ux, uy = cl[0][3], cl[0][4]
                bx, by = -rho_avg * uy, rho_avg * ux
                intervals = sorted((x[1], x[2]) for x in cl)
                cs, ce = intervals[0]
                merged_iv: list[tuple[float, float]] = []
                for ns, ne in intervals[1:]:
                    if ns <= ce + max(2.0, wall_thk_mm * 1.4):
                        ce = max(ce, ne)
                    else:
                        merged_iv.append((cs, ce))
                        cs, ce = ns, ne
                merged_iv.append((cs, ce))
                for ms, me in merged_iv:
                    if me - ms < 5.0:
                        continue
                    pa = (bx + ms * ux, by + ms * uy)
                    pb = (bx + me * ux, by + me * uy)
                    raw_cl_segs.append((pa, pb, me - ms))

        # Suppress any shorter duplicate chord lying completely inside the thickness band of a longer wall centerline
        raw_cl_segs.sort(key=lambda x: x[2], reverse=True)
        kept_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
        kept_lines: list[LineString] = []
        dup_band = wall_thk_mm * 1.5
        for pa, pb, _slen in raw_cl_segs:
            cand = LineString([pa, pb])
            mid = ((pa[0] + pb[0]) * 0.5, (pa[1] + pb[1]) * 0.5)
            is_dup = False
            for kl in kept_lines:
                if (
                    kl.distance(LineString([pa, pa])) <= dup_band
                    and kl.distance(LineString([pb, pb])) <= dup_band
                    and kl.distance(LineString([mid, mid])) <= dup_band
                ):
                    is_dup = True
                    break
            if not is_dup:
                kept_segs.append((pa, pb))
                kept_lines.append(cand)

        # Snap wall endpoints cleanly onto intersecting perpendicular wall centerlines (eliminates T/2 L-corner overshoot!)
        snap_tol = max(2.5, wall_thk_mm * 1.6)
        snapped_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
        for idx_a, (pa, pb) in enumerate(kept_segs):
            ax1, ay1 = pa
            ax2, ay2 = pb
            is_h = abs(ay2 - ay1) <= 0.1
            is_v = abs(ax2 - ax1) <= 0.1
            if is_h:
                for idx_b, (qa, qb) in enumerate(kept_segs):
                    if idx_b == idx_a or abs(qb[0] - qa[0]) > 0.1:
                        continue
                    vx = (qa[0] + qb[0]) * 0.5
                    vy0, vy1 = min(qa[1], qb[1]), max(qa[1], qb[1])
                    if vy0 - snap_tol <= ay1 <= vy1 + snap_tol:
                        if abs(ax1 - vx) <= snap_tol:
                            ax1 = vx
                        if abs(ax2 - vx) <= snap_tol:
                            ax2 = vx
            elif is_v:
                for idx_b, (qa, qb) in enumerate(kept_segs):
                    if idx_b == idx_a or abs(qb[1] - qa[1]) > 0.1:
                        continue
                    hy = (qa[1] + qb[1]) * 0.5
                    hx0, hx1 = min(qa[0], qb[0]), max(qa[0], qb[0])
                    if hx0 - snap_tol <= ax1 <= hx1 + snap_tol:
                        if abs(ay1 - hy) <= snap_tol:
                            ay1 = hy
                        if abs(ay2 - hy) <= snap_tol:
                            ay2 = hy
            snapped_segs.append(((ax1, ay1), (ax2, ay2)))

        for pa, pb in snapped_segs:
            if math.hypot(pb[0] - pa[0], pb[1] - pa[1]) < 4.0:
                continue
            ls = LineString([pa, pb])
            seq += 1
            items.append(
                ExtractedGeomItem(
                    handle=f"RW{page_index_1based}_{seq}",
                    root_handle=f"RW{page_index_1based}_{seq}",
                    layer="PDF_RASTER_WALLS",
                    dxftype="RASTER_WALL_CL",
                    geom_kind="curve_or_line",
                    geom=ls,
                    raw_length=float(ls.length),
                )
            )

    return items, clean_walls


def _reconstruct_ocr_schedule_from_crop(
    crop_rgb: np.ndarray,
    bbox_mm: tuple[float, float, float, float],
    page_index_1based: int,
    x_offset_mm: float,
    sched_id: int,
) -> tuple[list[PDFTextSpan], ExtractedSchedule | None, str]:
    """Runs OCR on an embedded raster schedule image and reconstructs its rows into ExtractedSchedule."""
    raw_ocr, eng = _run_ocr_raw(crop_rgb)
    if not raw_ocr:
        return [], None, eng
    ch, cw = crop_rgb.shape[:2]
    spans = _ocr_to_spans(
        raw_ocr,
        img_w=cw,
        img_h=ch,
        region_bbox_mm=bbox_mm,
        page_index_1based=page_index_1based,
        source_tag=f"ocr_schedule_{eng}",
    )
    if len(spans) < 4:
        return spans, None, eng

    # Group OCR spans into rows by Y-coordinate proximity
    sorted_sp = sorted(spans, key=lambda s: (-s.cy_mm, s.x0_mm))
    rows_sp: list[list[PDFTextSpan]] = []
    for sp in sorted_sp:
        if rows_sp and abs(sp.cy_mm - rows_sp[-1][0].cy_mm) <= max(2.8, sp.height_mm * 0.85):
            rows_sp[-1].append(sp)
        else:
            rows_sp.append([sp])

    if len(rows_sp) < 2:
        return spans, None, eng

    # First row with >= 2 tokens is header; single-token top row is title
    title = ""
    start_r = 0
    if len(rows_sp[0]) == 1 and len(rows_sp) >= 3:
        title = rows_sp[0][0].text.strip()
        start_r = 1

    hdr_spans = sorted(rows_sp[start_r], key=lambda s: s.x0_mm)
    if len(hdr_spans) < 2:
        return spans, None, eng
    col_xs = [s.cx_mm for s in hdr_spans]
    headers = [s.text.strip() or f"Col_{i + 1}" for i, s in enumerate(hdr_spans)]

    data_rows: list[dict[str, str]] = []
    for r_sp in rows_sp[start_r + 1 :]:
        r_sorted = sorted(r_sp, key=lambda s: s.x0_mm)
        rdict = dict.fromkeys(headers, "")
        for cell in r_sorted:
            ci = min(range(len(col_xs)), key=lambda idx: abs(cell.cx_mm - col_xs[idx]))
            rdict[headers[ci]] = (rdict[headers[ci]] + " " + cell.text.strip()).strip()
        if any(rdict.values()):
            data_rows.append(rdict)

    if len(data_rows) < 2 or len(headers) > 12:
        return spans, None, eng

    # Tabular quality & photo-noise guard: reject satellite maps / site photos / redline scans OCR'd into sparse garbage!
    total_cells = len(data_rows) * len(headers)
    non_empty = [str(v).strip() for rd in data_rows for v in rd.values() if str(v).strip()]
    occ = len(non_empty) / max(1, total_cells)
    if occ < 0.45:
        return spans, None, eng
    has_num = any(any(ch.isdigit() for ch in c) for c in non_empty)
    if not has_num:
        return spans, None, eng
    garbage_cells = sum(
        1 for c in non_empty if (len(c) == 1 and not c.isalnum()) or (sum(ch.isalnum() for ch in c) / max(1, len(c)) < 0.45)
    )
    if garbage_cells / max(1, len(non_empty)) > 0.35:
        return spans, None, eng
    low_all = f"{title} {' '.join(headers)}".lower()
    # If >= 6 columns, require at least one engineering schedule keyword in title or headers (blocks dense map labels)
    if len(headers) >= 6 and not any(
        k in low_all
        for k in ("mark", "type", "size", "qty", "width", "height", "door", "window", "schedule", "model", "cfm", "unit", "beam", "column", "finish", "note", "desc")
    ):
        return spans, None, eng
    stype = "DOOR_WINDOW" if any(k in low_all for k in ("door", "window", "opening", "mark", "أبواب", "شبابيك")) else "GENERIC"
    sched = ExtractedSchedule(
        schedule_id=f"PDF_RASTER_SCHED_{page_index_1based}_{sched_id}",
        title=title or f"Raster Schedule P{page_index_1based}-{sched_id}",
        schedule_type=stype,
        headers=headers,
        rows=data_rows,
        bbox=[
            round(bbox_mm[0] + x_offset_mm, 3),
            round(bbox_mm[1], 3),
            round(bbox_mm[2] + x_offset_mm, 3),
            round(bbox_mm[3], 3),
        ],
        source_kind="PDF_RASTER_OCR_TABLE",
    )
    return spans, sched, eng


def analyze_pdf_page_raster_and_hybrid(
    pdf_path: Path,
    reader: PdfReader,
    vec_data: PDFPageVectorData,
    vector_text_spans: list[PDFTextSpan],
    *,
    x_offset_mm: float = 0.0,
) -> PDFRasterAnalysis:
    """Runs per-page mode classification, quarantine checks, hybrid OCR crops, and scanned blueprint CV extraction."""
    page_mode = classify_pdf_page_mode(vec_data, len(vector_text_spans))
    dom_img: PDFImagePlacement | None = max(vec_data.images, key=lambda im: im.area_ratio) if vec_data.images else None
    eff_dpi = min(dom_img.dpi_x, dom_img.dpi_y) if (dom_img is not None and dom_img.dpi_x > 0 and dom_img.dpi_y > 0) else 300.0

    analysis = PDFRasterAnalysis(
        page_index=vec_data.page_index,
        page_mode=page_mode,
        effective_dpi=round(eff_dpi, 1),
        confidence_tier="EXACT_VECTOR" if vec_data.has_ocg_layers else "VECTOR_STYLE_CLUSTERED",
        tolerance_pct=0.0 if vec_data.has_ocg_layers else 0.25,
    )

    if page_mode == "TRUE_VECTOR":
        # 1) Pure-vector AutoCAD SHX outlined-text sheets with 0 native PDF text objects:
        #    - For normal sheets (<= 75k ops), run full-page 180 DPI OCR to recover central grid/dimension anchors!
        #    - For ultra-dense sheets (> 75k ops), fall back to fast 95 DPI title-block strip OCR to stay responsive.
        if (
            len(vector_text_spans) == 0
            and vec_data.micro_glyph_stroke_count >= 12
            and HAS_PYPDFIUM2
            and _pdfium is not None
        ):
            if vec_data.raw_path_op_count <= 75_000:
                try:
                    rgb_shx = render_pdf_page_rgb(pdf_path, reader, vec_data.page_index, dpi=180)
                    if rgb_shx is not None:
                        raw_shx, eng_shx = _run_ocr_raw(rgb_shx)
                        if eng_shx:
                            analysis.ocr_engine_used = eng_shx
                        if raw_shx:
                            sh, sw = rgb_shx.shape[:2]
                            analysis.ocr_spans.extend(
                                _ocr_to_spans(
                                    raw_shx,
                                    img_w=sw,
                                    img_h=sh,
                                    region_bbox_mm=(0.0, 0.0, vec_data.paper_width_mm, vec_data.paper_height_mm),
                                    page_index_1based=vec_data.page_index,
                                    source_tag=f"ocr_outlined_shx_{eng_shx}",
                                )
                            )
                except Exception:
                    pass
            else:
                try:
                    doc = _pdfium.PdfDocument(str(pdf_path))
                    try:
                        pg = doc[vec_data.page_index - 1]
                        pw_pt, ph_pt = pg.get_size()
                        scale_tb = 95.0 / 72.0
                        strips = [
                            (
                                (0.0, 0.0, 0.0, ph_pt * 0.80),
                                (0.0, 0.0, vec_data.paper_width_mm, vec_data.paper_height_mm * 0.20),
                            ),
                            (
                                (pw_pt * 0.80, 0.0, 0.0, 0.0),
                                (vec_data.paper_width_mm * 0.80, 0.0, vec_data.paper_width_mm, vec_data.paper_height_mm),
                            ),
                        ]
                        for crop_rect, reg_mm in strips:
                            bm = pg.render(scale=scale_tb, crop=crop_rect)
                            try:
                                strip_rgb = np.asarray(bm.to_pil().convert("RGB"), dtype=np.uint8)
                            finally:
                                bm.close()
                            raw_tb, eng_tb = _run_ocr_raw(strip_rgb)
                            if eng_tb:
                                analysis.ocr_engine_used = eng_tb
                            if raw_tb:
                                sh, sw = strip_rgb.shape[:2]
                                analysis.ocr_spans.extend(
                                    _ocr_to_spans(
                                        raw_tb,
                                        img_w=sw,
                                        img_h=sh,
                                        region_bbox_mm=reg_mm,
                                        page_index_1based=vec_data.page_index,
                                        source_tag=f"ocr_titleblock_{eng_tb}",
                                    )
                                )
                    finally:
                        doc.close()
                except Exception:
                    pass
        # 2) Mixed TrueType titleblock + SHX outlined CAD dimensions (e.g. AutoCAD plots where titleblock
        #    has PDF text ops but dimension strings are stroked vectors): run OCR when micro-glyph strokes exist
        #    and existing PDF text spans contain < 4 dimension numbers!
        elif (
            vec_data.micro_glyph_stroke_count >= 12
            and vec_data.raw_path_op_count <= 75_000
            and HAS_PYPDFIUM2
            and _pdfium is not None
        ):
            from .pdf_scale import parse_dimension_string_to_m

            existing_dims = sum(
                1 for sp in vector_text_spans if sp.is_readable and parse_dimension_string_to_m(sp.text)[0] is not None
            )
            if existing_dims < 4:
                try:
                    rgb_ov = render_pdf_page_rgb(pdf_path, reader, vec_data.page_index, dpi=180)
                    if rgb_ov is not None:
                        raw_ov, eng_ov = _run_ocr_raw(rgb_ov)
                        if eng_ov:
                            analysis.ocr_engine_used = eng_ov
                        if raw_ov:
                            sh, sw = rgb_ov.shape[:2]
                            cand_spans = _ocr_to_spans(
                                raw_ov,
                                img_w=sw,
                                img_h=sh,
                                region_bbox_mm=(0.0, 0.0, vec_data.paper_width_mm, vec_data.paper_height_mm),
                                page_index_1based=vec_data.page_index,
                                source_tag=f"ocr_outlined_shx_{eng_ov}",
                            )
                            # Keep ONLY OCR spans that do not duplicate an existing vector text span
                            for csp in cand_spans:
                                if not any(
                                    abs(csp.cx_mm - vsp.cx_mm) <= 6.0 and abs(csp.cy_mm - vsp.cy_mm) <= 5.0
                                    for vsp in vector_text_spans
                                ):
                                    analysis.ocr_spans.append(csp)
                except Exception:
                    pass
        return analysis

    if page_mode == "TEXT_OR_SPEC_NON_DRAWING":
        return analysis

    # Hybrid Vector + Raster: keep exact vector geometry, run targeted OCR on outlined text and embedded raster schedules!
    if page_mode == "HYBRID_VECTOR_RASTER":
        analysis.confidence_tier = "HYBRID_VERIFIED"
        analysis.tolerance_pct = 0.5
        pw_mm = max(1e-3, vec_data.paper_width_mm)
        ph_mm = max(1e-3, vec_data.paper_height_mm)
        visible_sched_imgs = []
        for im in vec_data.images:
            if im.area_ratio < 0.015 or im.area_ratio > 0.70:
                continue
            ix0 = max(0.0, float(im.bbox_mm[0]))
            iy0 = max(0.0, float(im.bbox_mm[1]))
            ix1 = min(pw_mm, float(im.bbox_mm[2]))
            iy1 = min(ph_mm, float(im.bbox_mm[3]))
            if (ix1 - ix0) >= 12.0 and (iy1 - iy0) >= 8.0:
                visible_sched_imgs.append((im, (ix0, iy0, ix1, iy1)))

        # Avoid allocating a 140+ MB full-A0+ 200 DPI RGB bitmap when native vector text is already present
        # and no in-bounds embedded raster schedule image exists (e.g. off-crop titleblock banner image).
        if len(vector_text_spans) > 0 and not visible_sched_imgs:
            analysis.confidence_tier = "EXACT_VECTOR" if vec_data.has_ocg_layers else "VECTOR_STYLE_CLUSTERED"
            analysis.tolerance_pct = 0.0 if vec_data.has_ocg_layers else 0.25
            return analysis

        # When vector text already exists and only bounded embedded image(s) need OCR, crop-render only those regions!
        if len(vector_text_spans) > 0 and visible_sched_imgs and HAS_PYPDFIUM2 and _pdfium is not None:
            sched_seq = 1
            doc = _pdfium.PdfDocument(str(pdf_path))
            try:
                pg = doc[vec_data.page_index - 1]
                pg_w_pt, pg_h_pt = pg.get_size()
                scale_c = 200.0 / 72.0
                for _im, (ix0, iy0, ix1, iy1) in visible_sched_imgs:
                    # PDFium crop=(left, bottom, right, top) are margins removed from each upright page edge in points
                    left_m = max(0.0, (ix0 / pw_mm) * pg_w_pt)
                    right_m = max(0.0, ((pw_mm - ix1) / pw_mm) * pg_w_pt)
                    bottom_m = max(0.0, (iy0 / ph_mm) * pg_h_pt)
                    top_m = max(0.0, ((ph_mm - iy1) / ph_mm) * pg_h_pt)
                    if left_m + right_m >= pg_w_pt - 4.0 or bottom_m + top_m >= pg_h_pt - 4.0:
                        continue
                    bm = pg.render(scale=scale_c, crop=(left_m, bottom_m, right_m, top_m))
                    try:
                        crop = np.asarray(bm.to_pil().convert("RGB"), dtype=np.uint8)
                    finally:
                        bm.close()
                    if crop.shape[1] < 40 or crop.shape[0] < 25:
                        continue
                    c_spans, sched, eng = _reconstruct_ocr_schedule_from_crop(
                        crop, (ix0, iy0, ix1, iy1), vec_data.page_index, x_offset_mm, sched_seq
                    )
                    if eng:
                        analysis.ocr_engine_used = eng
                    analysis.ocr_spans.extend(c_spans)
                    if sched is not None:
                        analysis.raster_schedules.append(sched)
                        sched_seq += 1
            except Exception:
                pass
            finally:
                doc.close()
            return analysis

        rgb = render_pdf_page_rgb(pdf_path, reader, vec_data.page_index, dpi=200)
        if rgb is None:
            return analysis
        h_px, w_px = rgb.shape[:2]

        # 1. OCR embedded raster image regions (e.g., raster schedules/legends)
        sched_seq = 1
        for _im, (bx0, by0, bx1, by1) in visible_sched_imgs:
            px0 = max(0, round((bx0 / pw_mm) * w_px))
            px1 = min(w_px, round((bx1 / pw_mm) * w_px))
            py0 = max(0, round(((ph_mm - by1) / ph_mm) * h_px))
            py1 = min(h_px, round(((ph_mm - by0) / ph_mm) * h_px))
            if px1 - px0 < 40 or py1 - py0 < 25:
                continue
            crop = rgb[py0:py1, px0:px1]
            c_spans, sched, eng = _reconstruct_ocr_schedule_from_crop(
                crop, (bx0, by0, bx1, by1), vec_data.page_index, x_offset_mm, sched_seq
            )
            if eng:
                analysis.ocr_engine_used = eng
            analysis.ocr_spans.extend(c_spans)
            if sched is not None:
                analysis.raster_schedules.append(sched)
                sched_seq += 1

        # 2. If page has outlined/stroked text (0 vector text spans), OCR the full sheet to read dimensions, titles, and scale!
        if len(vector_text_spans) == 0:
            raw_ocr, eng = _run_ocr_raw(rgb)
            if eng:
                analysis.ocr_engine_used = eng
            full_spans = _ocr_to_spans(
                raw_ocr,
                img_w=w_px,
                img_h=h_px,
                region_bbox_mm=(0.0, 0.0, vec_data.paper_width_mm, vec_data.paper_height_mm),
                page_index_1based=vec_data.page_index,
                source_tag=f"ocr_outlined_{eng}",
            )
            # Filter out duplicates already extracted inside schedule crop
            sched_boxes = [im.bbox_mm for im in vec_data.images if 0.015 <= im.area_ratio <= 0.70]
            for sp in full_spans:
                in_sched = any(b[0] <= sp.cx_mm <= b[2] and b[1] <= sp.cy_mm <= b[3] for b in sched_boxes)
                if not in_sched:
                    analysis.ocr_spans.append(sp)
        return analysis

    # SCANNED_RASTER: Full deterministic CV + Quarantine Pre-Checks + Deskew + Scale Bar + Wall/Room Extraction
    render_dpi = int(max(150, min(240, round(eff_dpi)))) if eff_dpi >= 100 else 150
    rgb = render_pdf_page_rgb(pdf_path, reader, vec_data.page_index, dpi=render_dpi)
    if rgb is None:
        analysis.low_dpi_unmeasurable = True
        analysis.confidence_tier = "QUARANTINED_LOW_CONFIDENCE"
        analysis.tolerance_pct = 100.0
        return analysis

    # Preprocess FIRST (cyanotype invert, colored stamp suppression, deskew, binarization) so dark-navy cyanotypes
    # are NEVER falsely quarantined as occluded dark scanner bands!
    deskewed_rgb, binary, skew_deg, is_cyan, had_stamp, sharp_var = _preprocess_blueprint_image(rgb)
    analysis.skew_deg_corrected = skew_deg
    analysis.is_cyanotype = is_cyan
    analysis.had_colored_stamp = had_stamp
    analysis.sharpness_score = sharp_var

    # Quarantine Pre-Check 1: Occluded dark scanner lid / blackout region (skip on inverted cyanotypes)
    if is_cyan:
        is_occ, occ_ratio = False, 0.0
    else:
        is_occ, occ_ratio = _detect_occluded_border_band(rgb)
    analysis.occluded_region = is_occ
    analysis.occluded_area_ratio = occ_ratio

    # Quarantine Pre-Check 2: Low DPI (< 100 DPI) or heavily blurred scan
    # Compute sharpness on ink-transition regions (edges) so clean white backgrounds don't dilute Laplacian variance
    if eff_dpi < 100.0 or (sharp_var < 12.0 and eff_dpi < 150.0):
        analysis.low_dpi_unmeasurable = True
        analysis.confidence_tier = "QUARANTINED_LOW_CONFIDENCE"
        analysis.tolerance_pct = 100.0
        return analysis

    if is_occ:
        analysis.confidence_tier = "QUARANTINED_LOW_CONFIDENCE"
        analysis.tolerance_pct = 100.0
        return analysis

    # OCR on clean deskewed grayscale/RGB scan to read scale bar, dimensions, title block, and room names
    raw_ocr, eng = _run_ocr_raw(deskewed_rgb)
    if eng:
        analysis.ocr_engine_used = eng
    dh, dw = deskewed_rgb.shape[:2]
    analysis.ocr_spans = _ocr_to_spans(
        raw_ocr,
        img_w=dw,
        img_h=dh,
        region_bbox_mm=(0.0, 0.0, vec_data.paper_width_mm, vec_data.paper_height_mm),
        page_index_1based=vec_data.page_index,
        source_tag=f"ocr_scan_{eng}",
    )

    # Detect graphic scale bar + extract raster walls, footprint, rooms + thin-line OCR dimension anchors
    analysis.raster_items, wall_mask = _extract_raster_walls_and_rooms(
        binary,
        vec_data.paper_width_mm,
        vec_data.paper_height_mm,
        vec_data.page_index,
        x_offset_mm,
    )
    sb_anchors = _extract_raster_scale_bar_anchor(
        binary,
        analysis.ocr_spans,
        vec_data.paper_width_mm,
        vec_data.paper_height_mm,
        x_offset_mm,
    )
    dim_anchors = _extract_raster_dim_anchors(
        binary,
        wall_mask,
        analysis.ocr_spans,
        vec_data.paper_width_mm,
        vec_data.paper_height_mm,
        x_offset_mm,
    )
    analysis.scale_anchors = sb_anchors + dim_anchors

    analysis.confidence_tier = "RASTER_CALIBRATED"
    analysis.tolerance_pct = 2.5 if eff_dpi >= 200.0 else 4.0
    return analysis
