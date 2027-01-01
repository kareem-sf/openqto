"""Unified PDF Adapter (Single PDF & Multi-PDF Packet) emitting CanonicalInspection and ExtractedGeomItems.

Integrates seamlessly alongside DXFAdapter and IFCAdapter through BaseQTOAdapter, handling:
- True vector CAD PDFs (native OCG layers OR flattened stroke-style clusters)
- Hybrid vector + raster PDFs (outlined/stroked text + embedded raster schedules)
- Scanned / raster blueprints with deterministic CV + OCR + explicit confidence & quarantine gates
- Multi-page and same-page multi-viewport mixed-scale construction sets
"""

from __future__ import annotations

import gc
import logging
import math
import re
import time
import uuid
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pypdf import PdfReader

from .. import __version__
from .._geom_compat import Point, STRtree, box
from ..geometry_ops import (
    ExtractedGeomItem,
    compute_paired_wall_centerlines_from_items,
    detect_hatch_boundary_duplicates,
)
from ..intelligence import (
    INLINE_CALLOUT_RE,
    DecodedTextEntity,
    extract_grid_axes,
    extract_rooms,
    extract_spot_levels,
)
from ..models import (
    CanonicalInspection,
    DefectItem,
    DrawingIntelligence,
    ExtractedSchedule,
    LayerOrClassProfile,
    LayerRoleHint,
    ViewCluster,
)
from ..pdf_raster import (
    PDFRasterAnalysis,
    analyze_pdf_page_raster_and_hybrid,
    probe_pdf_capabilities,
)
from ..pdf_scale import ANISOTROPIC_DRIFT_BLOCK_PCT, PDFScaleCalibrationResult, calibrate_pdf_page_scale
from ..pdf_stream import PDFPageVectorData, parse_pdf_page_vectors
from ..pdf_text import (
    PDFTextSpan,
    classify_pdf_sheet_role,
    extract_pdf_page_texts,
    reconstruct_pdf_schedules,
)
from .base import BaseQTOAdapter, compute_sha256
from .dxf_adapter import _stats_summary, classify_layer_role_hint

logging.getLogger("pypdf").setLevel(logging.ERROR)

PDF_ANNOTATION_LAYER_RE = re.compile(
    r"(?:border|frame|title|ttlb|dim|dims|grid|axis|axes|text|anno|note|sched|scalebar|legend|hatch|"
    r"furn|furniture|entourage|ceco\.net|dwgmodels|viewport|pdf_outlined_text|"
    r"bemaßung|bemassung|plankopf|bildrahmen|schrift|schraffur|schnittlinie|systemlinie|"
    r"محاور|أبعاد|نصوص|جدول)",
    re.IGNORECASE,
)


_NEUTRAL_STYLE_PREFIXES = ("STYLE_GRAY_", "STYLE_DARKGRAY_", "STYLE_BLACK_", "STYLE_WHITE_")

_UNAMBIGUOUS_ELEC_TEXT_RE = re.compile(
    r"(?:\b(?:E?N?L?DB|SMDB|MDB|CBS|EM[-_]?DB)[-_][A-Z0-9]+|\bEM[-_]DB\b|"
    r"\b\d{1,2}\s*[RYB]\s*/\s*(?:(?:N|E|EM|L|P|S|M|C)?(?:DB|CBS|PNL|PP|LP|SMDB|MDB))|"
    r"\b(?:LIGHTING|LUMINAIRE|ELECTRICAL|POWER\s+PLAN|SMALL\s+POWER|SWITCHBOARD|PANELBOARD|"
    r"DISTRIBUTION\s+BOARD|CABLE\s+TRAY|SOCKET|RECEPTACLE|CONDUIT\s+UP|FIRE\s+ALARM)\b|"
    r"إنارة|لوحة\s+توزيع|كهرباء|قوى|مخارج)",
    re.IGNORECASE,
)
_THREE_PHASE_CKT_TAG_RE = re.compile(r"^\d{1,2}\s*[RYB]$", re.IGNORECASE)
_NON_ELEC_PLAN_TITLE_RE = re.compile(
    r"\b(?:STRUCTURAL|FRAMING|FOUNDATION|FOOTING|REBAR|ARCHITECTURAL|PLUMBING|SANITARY|DRAINAGE|HVAC|MECHANICAL|FIRE\s+FIGHTING)\b",
    re.IGNORECASE,
)


def _has_unambiguous_electrical_pdf_evidence(
    texts: Sequence[DecodedTextEntity],
    schedules: Sequence[ExtractedSchedule] | None,
    explicit_ckt_db_re: re.Pattern[str],
) -> bool:
    """Confirms genuine electrical cues so Structural/Architectural plans (C1-C3, B1-B3, F1-F3, D1-D3) never trip Phase 2B."""
    if any(getattr(s, "schedule_type", "") == "ELECTRICAL_DB" for s in (schedules or [])):
        return True
    three_phase_hits = 0
    has_non_elec_title = False
    for t in texts:
        if not t.is_readable:
            continue
        txt = (t.text or "").strip()
        if not txt or len(txt) > 120:
            continue
        if _UNAMBIGUOUS_ELEC_TEXT_RE.search(txt):
            return True
        if len(txt) <= 40 and explicit_ckt_db_re.match(txt):
            return True
        if _THREE_PHASE_CKT_TAG_RE.match(txt):
            three_phase_hits += 1
        elif _NON_ELEC_PLAN_TITLE_RE.search(txt):
            has_non_elec_title = True
    return three_phase_hits >= 2 and not has_non_elec_title


def _classify_pdf_layer_role(
    name: str,
    source_kind: str,
    entity_types: dict[str, int],
    geom_count: int,
    style_sig: str,
) -> LayerRoleHint:
    if source_kind == "PDF_RASTER_CLASS":
        return "CANDIDATE_TAKEOFF"
    if name == "PDF_OUTLINED_TEXT":
        return "CANDIDATE_ANNOTATION"
    if source_kind == "PDF_OCG_LAYER":
        if PDF_ANNOTATION_LAYER_RE.search(name):
            return "CANDIDATE_ANNOTATION"
        return classify_layer_role_hint(name, False, entity_types, geom_count)
    # Flattened PDF style cluster: only neutral (gray/black/white) thin dashed lines are grid/annotation candidates;
    # chromatic dashed/dash-dot lines (cyan/blue/red/green/orange/brown/magenta) remain CANDIDATE_TAKEOFF!
    is_neutral_style = name.startswith(_NEUTRAL_STYLE_PREFIXES)
    if is_neutral_style and ("DASHED" in name or "DASH_DOT" in name) and (
        "GRAY" in name or "LW0.10mm" in name or "LW0.15mm" in name
    ):
        return "CANDIDATE_ANNOTATION"
    if geom_count > 0:
        return "AMBIGUOUS" if name.startswith("STYLE_") and "GRAY" in name and "FILLED" not in name else "CANDIDATE_TAKEOFF"
    return "AMBIGUOUS"


class PDFAdapter(BaseQTOAdapter):
    """Deterministic unified PDF adapter for vector, hybrid, scanned, single-page, and multi-PDF construction sets."""

    def __init__(self, source_paths: Sequence[Path], cache_dir: Path | None = None) -> None:
        self.source_paths = [Path(p).resolve() for p in source_paths]
        self.cache_dir = cache_dir
        self._sha256: str | None = None
        self._items: list[ExtractedGeomItem] = []
        self._block_refs: list[ExtractedGeomItem] = []
        self._texts: list[DecodedTextEntity] = []
        self._page_records: list[dict[str, Any]] = []
        self._page_calibrations: list[PDFScaleCalibrationResult] = []
        self._page_views: list[ViewCluster] = []
        self._page_schedules: list[ExtractedSchedule] = []
        self._page_defects: list[DefectItem] = []
        self._encoding_stats: dict[str, int] = {}
        self._style_signatures: dict[str, str] = {}
        self._layer_source_kind: dict[str, str] = {}
        self._layer_confidence: dict[str, tuple[str, float | None]] = {}
        self._off_ocgs: set[str] = set()
        self._electrical_pdf_discovery: Any = None
        self._parsed = False
        self._elapsed_sec = 0.0

    @property
    def sha256(self) -> str:
        if self._sha256 is None:
            self._sha256 = compute_sha256(self.source_paths)
        return self._sha256

    def _ensure_parsed(self) -> None:
        if self._parsed:
            return
        t0 = time.perf_counter()

        all_items: list[ExtractedGeomItem] = []
        all_texts: list[DecodedTextEntity] = []
        all_views: list[ViewCluster] = []
        all_schedules: list[ExtractedSchedule] = []
        all_defects: list[DefectItem] = []
        page_records: list[dict[str, Any]] = []
        page_cals: list[PDFScaleCalibrationResult] = []
        enc_acc: dict[str, int] = defaultdict(int)

        # Compute deterministic page strip offset across all pages of all input PDFs
        global_page_idx = 0
        x_cursor_mm = 0.0
        gap_mm = 200.0

        for src_path in self.source_paths:
            src_sha = self.sha256 if len(self.source_paths) == 1 else compute_sha256([src_path])
            reader = PdfReader(str(src_path))
            try:
                doc_title_cached = str((reader.metadata or {}).get("/Title") or "").strip()
            except Exception:
                doc_title_cached = ""
            n_pages_doc = len(reader.pages)
            for local_p in range(1, n_pages_doc + 1):
                global_page_idx += 1
                x_off = x_cursor_mm
                # Extract PDF text spans BEFORE allocating 50k-85k vector Shapely objects so PDFium/text
                # temporary buffers and the vector stream peak never overlap in RAM!
                page_obj_pre = reader.pages[local_p - 1]
                pre_cb = tuple(float(x) for x in page_obj_pre.cropbox)
                pre_uu = float(page_obj_pre.get("/UserUnit", 1.0) or 1.0)
                pre_rot = int(page_obj_pre.get("/Rotate", 0) or 0)
                pre_spans, pre_decoded, pre_enc_stats = extract_pdf_page_texts(
                    src_path,
                    reader,
                    local_p,
                    (pre_cb[0], pre_cb[1], pre_cb[2], pre_cb[3]),
                    pre_uu,
                    pre_rot,
                    x_offset_mm=x_off,
                )
                gc.collect()

                vd: PDFPageVectorData = parse_pdf_page_vectors(
                    reader,
                    local_p,
                    x_offset_mm=x_off,
                    cache_key=src_sha,
                    cache_dir=self.cache_dir,
                )
                self._off_ocgs.update(vd.off_ocg_names)
                self._style_signatures.update(vd.style_signatures)

                vec_spans, vec_decoded, enc_stats = pre_spans, pre_decoded, pre_enc_stats
                for k, v in enc_stats.items():
                    enc_acc[k] += v

                if vd.raw_path_op_count >= 100_000:
                    if local_p == n_pages_doc and len(vd.images) == 0:
                        reader.close()
                    gc.collect()

                # Classify page mode & run hybrid/scanned CV + OCR when needed
                rast: PDFRasterAnalysis = analyze_pdf_page_raster_and_hybrid(
                    src_path,
                    reader,
                    vd,
                    vec_spans,
                    x_offset_mm=x_off,
                )

                # Merge OCR text spans cleanly into page spans + DecodedTextEntities
                combined_spans: list[PDFTextSpan] = list(vec_spans) + list(rast.ocr_spans)
                page_decoded = list(vec_decoded)
                for oi, osp in enumerate(rast.ocr_spans, start=1):
                    enc_acc["total"] += 1
                    enc_acc[osp.encoding_method] += 1
                    if osp.is_arabic:
                        enc_acc["arabic_count"] += 1
                    page_decoded.append(
                        DecodedTextEntity(
                            handle=f"PO{global_page_idx}_{oi}",
                            layer="PDF_OCR_TEXT",
                            text=osp.text,
                            x=round(osp.cx_mm + x_off, 3),
                            y=round(osp.cy_mm, 3),
                            height=osp.height_mm,
                            is_readable=osp.is_readable,
                            is_arabic=osp.is_arabic,
                            encoding_method=osp.encoding_method,
                        )
                    )

                # Combine vector items + raster items (tagging each layer's source kind & confidence)
                page_items: list[ExtractedGeomItem] = list(vd.items)
                for it in vd.items:
                    if it.layer not in self._layer_source_kind:
                        self._layer_source_kind[it.layer] = (
                            "PDF_OCG_LAYER" if (vd.has_ocg_layers and not it.layer.startswith("STYLE_")) else "PDF_STYLE_CLUSTER"
                        )
                        self._layer_confidence[it.layer] = (
                            ("EXACT_VECTOR", 0.0)
                            if self._layer_source_kind[it.layer] == "PDF_OCG_LAYER"
                            else ("VECTOR_STYLE_CLUSTERED", 0.25)
                        )
                for rit in rast.raster_items:
                    page_items.append(rit)
                    self._layer_source_kind[rit.layer] = "PDF_RASTER_CLASS"
                    self._layer_confidence[rit.layer] = (rast.confidence_tier, rast.tolerance_pct)

                # Reconstruct bordered + borderless schedules + raster OCR schedules (dedup overlapping boxes)
                vec_scheds = reconstruct_pdf_schedules(
                    page_items,
                    combined_spans,
                    page_index_1based=global_page_idx,
                    x_offset_mm=x_off,
                    start_id=len(all_schedules) + 1,
                    paper_w_mm=vd.paper_width_mm,
                    paper_h_mm=vd.paper_height_mm,
                )
                page_scheds = list(rast.raster_schedules)
                for vs in vec_scheds:
                    vb = box(*vs.bbox) if len(vs.bbox) == 4 else None
                    dup = False
                    if vb is not None:
                        for rs in rast.raster_schedules:
                            rb = box(*rs.bbox) if len(rs.bbox) == 4 else None
                            if rb is not None and vb.intersects(rb):
                                inter = vb.intersection(rb).area
                                if inter / max(1e-6, min(vb.area, rb.area)) >= 0.45:
                                    dup = True
                                    break
                    if not dup:
                        page_scheds.append(vs)
                all_schedules.extend(page_scheds)

                # Calibrate page scale (title-block vs dim pairs & graphic scale bar - strictly excluding schedule/table bboxes!)
                sched_exclude_local: list[tuple[float, float, float, float]] = []
                for ps in page_scheds:
                    if isinstance(ps.bbox, list) and len(ps.bbox) == 4:
                        sched_exclude_local.append(
                            (
                                float(ps.bbox[0]) - x_off,
                                float(ps.bbox[1]),
                                float(ps.bbox[2]) - x_off,
                                float(ps.bbox[3]),
                            )
                        )
                cal = calibrate_pdf_page_scale(
                    global_page_idx,
                    page_items,
                    combined_spans,
                    x_offset_mm=x_off,
                    extra_anchors=rast.scale_anchors,
                    is_raster=(rast.page_mode == "SCANNED_RASTER"),
                    exclude_bboxes_local=sched_exclude_local,
                )
                page_cals.append(cal)

                # Emit PDF-specific defects
                if vd.truncated_count > 0:
                    all_defects.append(
                        DefectItem(
                            code="PDF_VECTOR_TRUNCATED",
                            severity="HIGH",
                            category="GEOMETRY",
                            message=(
                                f"Page {global_page_idx} ({src_path.name}) exceeded the per-page vector budget and "
                                f"truncated {vd.truncated_count} primitive(s); quantities on this page may be incomplete."
                            ),
                            metrics={
                                "page_index": global_page_idx,
                                "truncated_count": vd.truncated_count,
                                "foreground_truncated_count": vd.foreground_truncated_count,
                                "background_truncated_count": vd.background_truncated_count,
                            },
                        )
                    )
                if len(vec_spans) == 0 and vd.micro_glyph_stroke_count >= 12 and rast.page_mode in ("TRUE_VECTOR", "HYBRID_VECTOR_RASTER"):
                    all_defects.append(
                        DefectItem(
                            code="PDF_OUTLINED_TEXT_DETECTED",
                            severity="MEDIUM",
                            category="TEXT_ENCODING",
                            message=(
                                f"Page {global_page_idx} ({src_path.name}) contains vector-outlined/stroked text "
                                f"with zero embedded PDF text objects (OCR engine: {rast.ocr_engine_used or 'skipped_dense_vector'})."
                            ),
                            metrics={
                                "page_index": global_page_idx,
                                "micro_glyph_strokes": vd.micro_glyph_stroke_count,
                                "ocr_spans_recovered": len(rast.ocr_spans),
                            },
                        )
                    )

                if rast.page_mode == "SCANNED_RASTER":
                    all_defects.append(
                        DefectItem(
                            code="PDF_RASTER_PAGE",
                            severity="MEDIUM",
                            category="RASTER_SCAN",
                            message=(
                                f"Page {global_page_idx} ({src_path.name}) is a scanned/raster sheet "
                                f"(effective {rast.effective_dpi:.0f} DPI, skew corrected {rast.skew_deg_corrected:+.2f} deg, "
                                f"tolerance +/-{rast.tolerance_pct:.1f}%)."
                            ),
                            metrics={
                                "page_index": global_page_idx,
                                "effective_dpi": rast.effective_dpi,
                                "skew_deg": rast.skew_deg_corrected,
                                "is_cyanotype": rast.is_cyanotype,
                                "had_colored_stamp": rast.had_colored_stamp,
                                "confidence_tier": rast.confidence_tier,
                                "tolerance_pct": rast.tolerance_pct,
                            },
                        )
                    )

                if rast.low_dpi_unmeasurable:
                    all_defects.append(
                        DefectItem(
                            code="PDF_LOW_DPI_UNMEASURABLE",
                            severity="HIGH",
                            category="RASTER_QUARANTINE",
                            message=(
                                f"Page {global_page_idx} ({src_path.name}) has insufficient scan resolution or heavy blur "
                                f"(effective {rast.effective_dpi:.0f} DPI, sharpness {rast.sharpness_score:.1f}); quarantined from automatic measurement."
                            ),
                            metrics={
                                "page_index": global_page_idx,
                                "effective_dpi": rast.effective_dpi,
                                "sharpness_score": rast.sharpness_score,
                            },
                        )
                    )

                if rast.occluded_region:
                    all_defects.append(
                        DefectItem(
                            code="PDF_OCCLUDED_REGION",
                            severity="HIGH",
                            category="RASTER_QUARANTINE",
                            message=(
                                f"Page {global_page_idx} ({src_path.name}) has a dark occluded scan margin covering "
                                f"{rast.occluded_area_ratio * 100:.1f}% of the sheet; quarantined to prevent missing area hallucinations."
                            ),
                            metrics={
                                "page_index": global_page_idx,
                                "occluded_area_ratio": rast.occluded_area_ratio,
                            },
                        )
                    )

                if cal.has_scale_mismatch and cal.verified_scale_to_m is not None and cal.verified_scale_den is not None:
                    all_defects.append(
                        DefectItem(
                            code="PDF_SCALE_MISMATCH",
                            severity="HIGH",
                            category="SCALE",
                            message=(
                                f"Page {global_page_idx} ({src_path.name}) title block states {cal.stated_scale_text}, "
                                f"but verified geometry measures ~1:{cal.verified_scale_den:.1f} "
                                f"({cal.mismatch_diagnosis}). True unit_scale_to_m = {cal.verified_scale_to_m:.6f}."
                            ),
                            metrics=cal.to_dict(),
                        )
                    )

                if cal.anisotropic_drift_pct > 2.0:
                    aniso_blocked = cal.anisotropic_drift_pct > ANISOTROPIC_DRIFT_BLOCK_PCT
                    all_defects.append(
                        DefectItem(
                            code="PDF_ANISOTROPIC_SCALE_DRIFT",
                            severity="HIGH",
                            category="SCALE",
                            message=(
                                f"Page {global_page_idx} ({src_path.name}) exhibits {cal.anisotropic_drift_pct:.1f}% "
                                "X-vs-Y scale distortion across orthogonal dimensions"
                                + (
                                    f" (exceeds {ANISOTROPIC_DRIFT_BLOCK_PCT:.1f}% safety limit; scale kept UNVERIFIED until "
                                    "cropped to a single-scale region_bbox with calibration_anchors or confirmed under STRICT_EITL)."
                                    if aniso_blocked
                                    else "."
                                )
                            ),
                            metrics={
                                "page_index": global_page_idx,
                                "anisotropic_drift_pct": round(cal.anisotropic_drift_pct, 2),
                                "blocked_auto_calibration": aniso_blocked,
                            },
                        )
                    )

                # Build ViewCluster(s) for this page (including same-page distinct clip viewports / NTS insets!)
                page_bbox = [
                    round(x_off, 3),
                    0.0,
                    round(x_off + vd.paper_width_mm, 3),
                    round(vd.paper_height_mm, 3),
                ]
                page_txt_strings = [sp.text for sp in combined_spans if sp.is_readable]
                # Include meaningful PDF /Title metadata when page has scarce text (e.g. dense outlined-text CAD plot)
                if (
                    len(page_txt_strings) < 5
                    and doc_title_cached
                    and doc_title_cached.lower() not in ("layout1", "layout2", "model", "untitled", "sheet")
                ):
                    page_txt_strings.append(doc_title_cached)
                page_layer_counts: dict[str, int] = defaultdict(int)
                for it in page_items:
                    page_layer_counts[it.layer] += 1
                vtype, sheet_role, ev_texts, is_nts = classify_pdf_sheet_role(
                    page_txt_strings,
                    vector_item_count=len(vd.items),
                    schedules_count=len(page_scheds),
                    has_raster_plan=(rast.page_mode == "SCANNED_RASTER" and len(rast.raster_items) > 0),
                    layer_entity_counts=dict(page_layer_counts),
                )
                if cal.is_nts:
                    is_nts = True
                    if cal.verification_method in ("NTS", "UNVERIFIED") and sheet_role == "PLAN":
                        sheet_role = "DETAIL_OR_NTS"
                        vtype = "DETAIL"
                elif cal.verified_scale_to_m is not None and not cal.is_nts and sheet_role == "PLAN":
                    is_nts = False
                if rast.page_mode == "SCANNED_RASTER" and (rast.low_dpi_unmeasurable or rast.occluded_region):
                    vtype = "UNKNOWN"
                    sheet_role = "QUARANTINED_SCAN"

                # Check for distinct non-overlapping same-page clip viewports (Upgrade #2!)
                distinct_vps: list[tuple[float, float, float, float]] = []
                for cvp in vd.clip_viewports:
                    cand = box(*cvp.bbox_mm)
                    if all(cand.intersection(box(*ex)).area / max(1e-6, min(cand.area, box(*ex).area)) < 0.25 for ex in distinct_vps):
                        distinct_vps.append(cvp.bbox_mm)

                # If < 2 explicit PDF clip viewports, run TRIZ Single-Page Spatial Plan Clustering
                # (auto-detects 2+ distinct floor plans on one A1 sheet like Ground + First Floor without fragmenting single plans!)
                spatial_clusters_local: list[tuple[float, float, float, float]] = []
                if len(distinct_vps) < 2 and rast.page_mode != "SCANNED_RASTER" and len(page_items) >= 80 and sheet_role == "PLAN":
                    pw_mm, ph_mm = vd.paper_width_mm, vd.paper_height_mm
                    p_area = max(1.0, pw_mm * ph_mm)
                    sched_boxes_s = [box(*sb) for sb in sched_exclude_local]
                    # Stage 1: Strip outer sheet borders, schedules, and huge page-spanning lines
                    drawable_boxes: list[tuple[float, float, float, float]] = []
                    for it in page_items:
                        if it.geom is None or it.geom.is_empty or it.layer == "PDF_OUTLINED_TEXT":
                            continue
                        b = it.geom.bounds
                        lx0, ly0, lx1, ly1 = b[0] - x_off, b[1], b[2] - x_off, b[3]
                        bw, bh = lx1 - lx0, ly1 - ly0
                        # Skip outer sheet border / titleblock strip touching outer 14% right/bottom edge
                        if bw >= 0.65 * pw_mm or bh >= 0.65 * ph_mm:
                            continue
                        if lx0 > pw_mm * 0.80 or ly1 < ph_mm * 0.12:
                            continue
                        if sched_boxes_s and any(sb.contains(Point((lx0 + lx1) * 0.5, (ly0 + ly1) * 0.5)) for sb in sched_boxes_s):
                            continue
                        drawable_boxes.append((lx0, ly0, lx1, ly1))
                    if len(drawable_boxes) >= 80:
                        # Stage 2: Fast spatial grid connected components with small dilation radius (2.2% of min sheet dim)
                        g_dil = max(6.0, 0.022 * min(pw_mm, ph_mm))
                        cell_sz = g_dil * 1.5
                        grid_cells: dict[tuple[int, int], list[int]] = defaultdict(list)
                        for idx_b, (bx0, by0, bx1, by1) in enumerate(drawable_boxes):
                            gx0 = int((bx0 - g_dil) // cell_sz)
                            gx1 = int((bx1 + g_dil) // cell_sz)
                            gy0 = int((by0 - g_dil) // cell_sz)
                            gy1 = int((by1 + g_dil) // cell_sz)
                            if (gx1 - gx0 + 1) * (gy1 - gy0 + 1) <= 120:
                                for gx in range(gx0, gx1 + 1):
                                    for gy in range(gy0, gy1 + 1):
                                        grid_cells[(gx, gy)].append(idx_b)
                        par_c = list(range(len(drawable_boxes)))

                        def _cfind(x: int, _p: list[int] = par_c) -> int:
                            while _p[x] != x:
                                _p[x] = _p[_p[x]]
                                x = _p[x]
                            return x

                        for cell_list in grid_cells.values():
                            if len(cell_list) < 2:
                                continue
                            r0 = _cfind(cell_list[0])
                            for nxt_i in cell_list[1:]:
                                rn = _cfind(nxt_i)
                                if rn != r0:
                                    par_c[rn] = r0

                        comp_pts: dict[int, list[tuple[float, float, float, float]]] = defaultdict(list)
                        for idx_b, bb in enumerate(drawable_boxes):
                            comp_pts[_cfind(idx_b)].append(bb)

                        macro_cands: list[tuple[tuple[float, float, float, float], int]] = []
                        for blist in comp_pts.values():
                            if len(blist) < 40:
                                continue
                            cb = (
                                min(x[0] for x in blist),
                                min(x[1] for x in blist),
                                max(x[2] for x in blist),
                                max(x[3] for x in blist),
                            )
                            c_area = (cb[2] - cb[0]) * (cb[3] - cb[1])
                            if c_area >= 0.05 * p_area:
                                macro_cands.append((cb, len(blist)))

                        # Stage 3: Coordinate-Frame Independence Gate (require >= 2 non-overlapping macro plans
                        # separated by a true whitespace gutter >= 3% of sheet AND each carrying independent dims or plan captions!)
                        if 2 <= len(macro_cands) <= 6:
                            macro_cands.sort(key=lambda t: (t[0][0], -t[0][1]))
                            sep_ok = True
                            min_gutter = max(10.0, 0.03 * min(pw_mm, ph_mm))
                            for a_i in range(len(macro_cands)):
                                ax0, ay0, ax1, ay1 = macro_cands[a_i][0]
                                for b_i in range(a_i + 1, len(macro_cands)):
                                    bx0, by0, bx1, by1 = macro_cands[b_i][0]
                                    dx_g = max(0.0, bx0 - ax1, ax0 - bx1)
                                    dy_g = max(0.0, by0 - ay1, ay0 - by1)
                                    if max(dx_g, dy_g) < min_gutter:
                                        sep_ok = False
                                        break
                                if not sep_ok:
                                    break
                            if sep_ok:
                                # Independence proof: at least 2 clusters each have >= 2 matched dim anchors OR a distinct plan/view caption!
                                plan_cap_re = re.compile(
                                    r"\b(FLOOR|LEVEL|PLAN|BASEMENT|ROOF|GROUND|FIRST|SECOND|THIRD|FOUNDATION|SECTION|ELEVATION|SCALE|1\s*:\s*\d+)\b|(?:دور|مسقط|مقياس|أساسات)",
                                    re.IGNORECASE,
                                )
                                indep_cnt = 0
                                seen_captions: set[str] = set()
                                for (cx0, cy0, cx1, cy1), _cnt in macro_cands:
                                    c_ancs = [
                                        a for a in cal.anchors
                                        if len(a.p1_mm) == 2 and len(a.p2_mm) == 2
                                        and (
                                            (cx0 - 25.0) <= ((a.p1_mm[0] + a.p2_mm[0]) * 0.5) <= (cx1 + 25.0)
                                            or (cx0 - 25.0) <= ((a.p1_mm[0] + a.p2_mm[0]) * 0.5 - x_off) <= (cx1 + 25.0)
                                        )
                                        and (cy0 - 25.0) <= ((a.p1_mm[1] + a.p2_mm[1]) * 0.5) <= (cy1 + 25.0)
                                    ]
                                    if len(c_ancs) >= 2:
                                        indep_cnt += 1
                                        continue
                                    # Check for distinct plan/level caption inside or just below the cluster
                                    c_caps = [
                                        sp.text.strip().upper()
                                        for sp in combined_spans
                                        if sp.is_readable
                                        and (cx0 - 15.0) <= ((sp.x0_mm + sp.x1_mm) * 0.5) <= (cx1 + 15.0)
                                        and (cy0 - 35.0) <= ((sp.y0_mm + sp.y1_mm) * 0.5) <= (cy1 + 15.0)
                                        and plan_cap_re.search(sp.text)
                                    ]
                                    new_caps = [c for c in c_caps if c not in seen_captions]
                                    if new_caps:
                                        seen_captions.update(new_caps)
                                        indep_cnt += 1
                                if indep_cnt >= 2:
                                    # Pad each cluster slightly (+12 mm) to capture perimeter dims/tags cleanly
                                    spatial_clusters_local = [
                                        (max(0.0, cb[0] - 12.0), max(0.0, cb[1] - 12.0), min(pw_mm, cb[2] + 12.0), min(ph_mm, cb[3] + 12.0))
                                        for cb, _ in macro_cands
                                    ]

                active_sub_vps = distinct_vps if len(distinct_vps) >= 2 else spatial_clusters_local
                sub_vp_tag = "VP" if len(distinct_vps) >= 2 else "CL"
                sub_vp_src = "pdf_viewport" if len(distinct_vps) >= 2 else "pdf_spatial_plan_cluster"

                if len(active_sub_vps) >= 2:
                    sched_boxes_local = [box(*sb) for sb in sched_exclude_local]
                    sub_views_added = 0
                    for _vi, vbb in enumerate(sorted(active_sub_vps, key=lambda b: (b[0], -b[1])), start=1):
                        vx0, vy0, vx1, vy1 = vbb
                        v_box_local = box(vx0, vy0, vx1, vy1)
                        v_box_shifted = box(vx0 + x_off, vy0, vx1 + x_off, vy1)
                        # Grab texts inside or immediately below/above viewport caption area
                        cap_box = box(vx0 - 10, vy0 - 25, vx1 + 10, vy1 + 15)
                        v_spans = [sp for sp in combined_spans if cap_box.contains(Point(sp.cx_mm, sp.cy_mm))]
                        v_items = [it for it in page_items if it.geom is not None and v_box_shifted.intersects(it.geom)]
                        # Skip tiny text-note-only clip boxes on dense drawings (e.g. 4-entity spec note box on an 80k-entity sheet!)
                        if len(page_items) >= 200 and len(v_items) < max(15, int(len(page_items) * 0.002)):
                            continue
                        # Language-independent table-coverage check: if viewport is >= 45% covered by a reconstructed schedule, it IS a schedule!
                        sched_cov = 0.0
                        if sched_boxes_local and v_box_local.area > 1e-3:
                            for sbl in sched_boxes_local:
                                if v_box_local.intersects(sbl):
                                    sched_cov += v_box_local.intersection(sbl).area
                            sched_cov = min(1.0, sched_cov / v_box_local.area)
                        v_cal = calibrate_pdf_page_scale(
                            global_page_idx,
                            v_items,
                            v_spans,
                            x_offset_mm=x_off,
                            is_raster=(rast.page_mode == "SCANNED_RASTER"),
                            exclude_bboxes_local=sched_exclude_local,
                        )
                        vp_layer_counts: dict[str, int] = defaultdict(int)
                        for vit in v_items:
                            vp_layer_counts[vit.layer] += 1
                        if sched_cov >= 0.45:
                            vt_sub, sr_sub, ev_sub, nts_sub = "SCHEDULE", "SCHEDULE_TABLE_SHEET", [f"Table coverage {sched_cov * 100:.0f}%"], v_cal.is_nts
                        else:
                            vt_sub, sr_sub, ev_sub, nts_sub = classify_pdf_sheet_role(
                                [s.text for s in v_spans if s.is_readable],
                                vector_item_count=len(v_items),
                                schedules_count=0,
                                has_raster_plan=False,
                                layer_entity_counts=dict(vp_layer_counts),
                            )
                        # Inherit parent page's non-PLAN role & NTS status when child viewport lacks decisive local PLAN proof!
                        # (Prevents S11 Connection Detail clip viewports from flipping from DETAIL_OR_NTS -> PLAN!)
                        if sheet_role in ("DETAIL_OR_NTS", "ELEVATION_OR_SECTION", "SCHEDULE_TABLE_SHEET", "COVER_OR_SPEC_TEXT") and not ev_sub:
                            vt_sub = vtype
                            sr_sub = sheet_role
                            nts_sub = is_nts
                        elif v_cal.verified_scale_to_m is not None and v_cal.calibration_confidence == "HIGH":
                            nts_sub = False
                        else:
                            nts_sub = nts_sub or v_cal.is_nts

                        # Strict per-viewport calibration isolation with clean parent inheritance:
                        # If a child viewport crops above its title bar (no local scale text/anchors), inherit parent page's
                        # clean calibration into BOTH verified_scale_to_m AND calibration_evidence so validate stays consistent!
                        vp_cal_dict = v_cal.to_dict()
                        vp_verified_scale = v_cal.verified_scale_to_m
                        if (
                            vp_verified_scale is None
                            and v_cal.anisotropic_drift_pct <= ANISOTROPIC_DRIFT_BLOCK_PCT
                            and not cal.has_scale_mismatch
                            and cal.anisotropic_drift_pct <= ANISOTROPIC_DRIFT_BLOCK_PCT
                            and cal.verified_scale_to_m is not None
                        ):
                            vp_verified_scale = cal.stated_scale_to_m or cal.verified_scale_to_m
                            vp_cal_dict["stated_scale_text"] = vp_cal_dict.get("stated_scale_text") or cal.stated_scale_text
                            vp_cal_dict["stated_scale_den"] = vp_cal_dict.get("stated_scale_den") or (round(cal.stated_scale_den, 3) if cal.stated_scale_den else None)
                            vp_cal_dict["stated_scale_to_m"] = vp_cal_dict.get("stated_scale_to_m") or (round(cal.stated_scale_to_m, 6) if cal.stated_scale_to_m else None)
                            vp_cal_dict["verified_scale_to_m"] = round(vp_verified_scale, 6)
                            vp_cal_dict["verified_scale_den"] = round(vp_verified_scale * 1000.0, 3)
                            vp_cal_dict["verification_method"] = cal.verification_method
                            vp_cal_dict["calibration_confidence"] = cal.calibration_confidence
                            vp_cal_dict["is_nts"] = nts_sub
                        vp_has_ocg = any(not k.startswith(("STYLE_", "PDF_")) for k in vp_layer_counts)
                        vp_cal_dict["role_confidence"] = (
                            "HIGH" if (ev_sub or sr_sub != "PLAN" or (vp_has_ocg and len(vp_layer_counts) >= 3)) else "AMBIGUOUS"
                        )
                        sub_views_added += 1
                        sub_view_id = f"PDF_P{global_page_idx:02d}_{sub_vp_tag}{sub_views_added}"
                        if v_cal.anisotropic_drift_pct > 2.0:
                            vp_aniso_blocked = v_cal.anisotropic_drift_pct > ANISOTROPIC_DRIFT_BLOCK_PCT
                            all_defects.append(
                                DefectItem(
                                    code="PDF_ANISOTROPIC_SCALE_DRIFT",
                                    severity="HIGH",
                                    category="SCALE",
                                    message=(
                                        f"View '{sub_view_id}' on Page {global_page_idx} ({src_path.name}) exhibits "
                                        f"{v_cal.anisotropic_drift_pct:.1f}% X-vs-Y scale distortion across orthogonal dimensions"
                                        + (
                                            f" (exceeds {ANISOTROPIC_DRIFT_BLOCK_PCT:.1f}% safety limit; scale kept UNVERIFIED until "
                                            "cropped to a single-scale region_bbox with calibration_anchors or confirmed under STRICT_EITL)."
                                            if vp_aniso_blocked
                                            else "."
                                        )
                                    ),
                                    metrics={
                                        "page_index": global_page_idx,
                                        "view_id": sub_view_id,
                                        "anisotropic_drift_pct": round(v_cal.anisotropic_drift_pct, 2),
                                        "blocked_auto_calibration": vp_aniso_blocked,
                                    },
                                )
                            )
                        all_views.append(
                            ViewCluster(
                                view_id=sub_view_id,
                                view_type=vt_sub,
                                title=ev_sub[0] if ev_sub else f"{src_path.stem} Page {local_p} {sub_vp_tag}{sub_views_added}",
                                bbox=[round(vx0 + x_off, 3), round(vy0, 3), round(vx1 + x_off, 3), round(vy1, 3)],
                                entity_count=len(v_items),
                                detected_from=sub_vp_src,
                                evidence_texts=ev_sub,
                                page_index=global_page_idx,
                                source_file=src_path.name,
                                sheet_role=sr_sub,
                                stated_scale=v_cal.stated_scale_text or cal.stated_scale_text,
                                verified_scale_to_m=vp_verified_scale,
                                is_nts=nts_sub,
                                calibration_evidence=vp_cal_dict,
                            )
                        )
                    # Sibling-viewport single-anchor sanity guard (P1-3):
                    # Never promote a single uncorroborated anchor (anchor_count == 1, LOW confidence) to DIM_PAIR_VERIFIED
                    # when high-confidence sibling viewports on the SAME page disagree sharply (> 15%)!
                    if sub_views_added >= 2:
                        page_sub_views = all_views[-sub_views_added:]
                        hc_scales = sorted(
                            float(sv.verified_scale_to_m)
                            for sv in page_sub_views
                            if sv.verified_scale_to_m is not None
                            and (
                                str((sv.calibration_evidence or {}).get("calibration_confidence", "")).upper() == "HIGH"
                                or len((sv.calibration_evidence or {}).get("anchors") or []) >= 2
                            )
                        )
                        if hc_scales:
                            sib_med = hc_scales[len(hc_scales) // 2]
                            for sv in page_sub_views:
                                ce = sv.calibration_evidence or {}
                                ancs = ce.get("anchors") or []
                                vm = str(ce.get("verification_method") or "")
                                if (
                                    vm == "DIM_PAIR_VERIFIED"
                                    and len(ancs) == 1
                                    and sv.verified_scale_to_m is not None
                                    and abs(float(sv.verified_scale_to_m) - sib_med) / max(sib_med, 1e-9) > 0.15
                                ):
                                    st_s = ce.get("stated_scale_to_m")
                                    matches_own_stated = (
                                        isinstance(st_s, (int, float))
                                        and st_s > 0
                                        and abs(float(sv.verified_scale_to_m) - float(st_s)) / float(st_s) <= 0.05
                                    )
                                    if not matches_own_stated:
                                        sv.verified_scale_to_m = None
                                        ce["verified_scale_to_m"] = None
                                        ce["verified_scale_den"] = None
                                        ce["verification_method"] = "UNVERIFIED"
                                        ce["calibration_confidence"] = "UNVERIFIED"
                                        ce["anchors"] = []
                                        ce["rejected_single_anchor_vs_siblings"] = round(sib_med, 6)
                                        all_defects.append(
                                            DefectItem(
                                                code="PDF_UNVERIFIED_SCALE",
                                                severity="HIGH",
                                                category="SCALE",
                                                message=(
                                                    f"View '{sv.view_id}' on Page {global_page_idx} had only 1 uncorroborated dimension anchor "
                                                    f"disagreeing >15% with high-confidence sibling viewports (~{sib_med:.6f} m/mm); "
                                                    "kept UNVERIFIED for safety."
                                                ),
                                                metrics={"view_id": sv.view_id, "sibling_consensus_scale_to_m": round(sib_med, 6)},
                                            )
                                        )
                    if sub_views_added == 0:
                        main_cal_dict = cal.to_dict()
                        page_has_ocg = any(not k.startswith(("STYLE_", "PDF_")) for k in page_layer_counts)
                        main_cal_dict["role_confidence"] = (
                            "HIGH"
                            if (ev_texts or sheet_role != "PLAN" or rast.page_mode == "SCANNED_RASTER" or (page_has_ocg and len(page_layer_counts) >= 3))
                            else "AMBIGUOUS"
                        )
                        all_views.append(
                            ViewCluster(
                                view_id=f"PDF_P{global_page_idx:02d}",
                                view_type=vtype,
                                title=ev_texts[0] if ev_texts else f"{src_path.stem} Page {local_p}",
                                bbox=page_bbox,
                                entity_count=len(page_items),
                                detected_from="pdf_page",
                                evidence_texts=ev_texts,
                                page_index=global_page_idx,
                                source_file=src_path.name,
                                sheet_role=sheet_role,
                                stated_scale=cal.stated_scale_text,
                                verified_scale_to_m=cal.verified_scale_to_m,
                                is_nts=is_nts,
                                calibration_evidence=main_cal_dict,
                            )
                        )
                else:
                    # Single main view for this page
                    main_cal_dict = cal.to_dict()
                    page_has_ocg = any(not k.startswith(("STYLE_", "PDF_")) for k in page_layer_counts)
                    main_cal_dict["role_confidence"] = (
                        "HIGH"
                        if (ev_texts or sheet_role != "PLAN" or rast.page_mode == "SCANNED_RASTER" or (page_has_ocg and len(page_layer_counts) >= 3))
                        else "AMBIGUOUS"
                    )
                    main_view = ViewCluster(
                        view_id=f"PDF_P{global_page_idx:02d}",
                        view_type=vtype,
                        title=ev_texts[0] if ev_texts else f"{src_path.stem} Page {local_p}",
                        bbox=page_bbox,
                        entity_count=len(page_items),
                        detected_from="pdf_page",
                        evidence_texts=ev_texts,
                        page_index=global_page_idx,
                        source_file=src_path.name,
                        sheet_role=sheet_role,
                        stated_scale=cal.stated_scale_text,
                        verified_scale_to_m=cal.verified_scale_to_m,
                        is_nts=is_nts,
                        calibration_evidence=main_cal_dict,
                    )
                    all_views.append(main_view)

                # Emit NTS / Non-Plan / Unverified-Scale defects
                if is_nts:
                    all_defects.append(
                        DefectItem(
                            code="PDF_NTS_VIEW_DETECTED",
                            severity="HIGH",
                            category="SCALE",
                            message=(
                                f"Page {global_page_idx} ({src_path.name}) is marked NTS (Not To Scale); "
                                "scaled geometric measurement is blocked on this view."
                            ),
                            metrics={"page_index": global_page_idx, "view_id": f"PDF_P{global_page_idx:02d}"},
                        )
                    )
                if vtype in ("ELEVATION", "SECTION"):
                    all_defects.append(
                        DefectItem(
                            code="NON_PLAN_VIEW_DETECTED",
                            severity="MEDIUM",
                            category="VIEWS",
                            message=(
                                f"Page {global_page_idx} classified as {vtype} ({sheet_role}). "
                                "2D horizontal floor-height extrusion is prohibited on Elevation/Section views."
                            ),
                            metrics={"page_index": global_page_idx, "view_id": f"PDF_P{global_page_idx:02d}", "view_type": vtype},
                        )
                    )
                if rast.page_mode == "SCANNED_RASTER" and (rast.low_dpi_unmeasurable or rast.occluded_region):
                    vtype = "UNKNOWN"
                    sheet_role = "QUARANTINED_SCAN"

                # Flag PDF_UNVERIFIED_SCALE for drawing pages (including elevations/sections) or quarantined scans lacking verified scale
                if sheet_role in ("PLAN", "ELEVATION_OR_SECTION", "DETAIL_OR_NTS", "QUARANTINED_SCAN") and (
                    cal.verification_method in ("UNVERIFIED", "NTS") or rast.low_dpi_unmeasurable or rast.occluded_region
                ):
                    all_defects.append(
                        DefectItem(
                            code="PDF_UNVERIFIED_SCALE",
                            severity="HIGH",
                            category="SCALE",
                            message=(
                                f"Page {global_page_idx} ({src_path.name}) has no verified scale calibration "
                                "(provide two-point calibration_anchors or confirm unit_scale_to_m explicitly)."
                            ),
                            metrics={"page_index": global_page_idx, "verification_method": cal.verification_method},
                        )
                    )

                page_records.append(
                    {
                        "global_page_index": global_page_idx,
                        "local_page_index": local_p,
                        "source_file": str(src_path),
                        "source_name": src_path.name,
                        "x_offset_mm": round(x_off, 3),
                        "paper_width_mm": vd.paper_width_mm,
                        "paper_height_mm": vd.paper_height_mm,
                        "user_unit": vd.user_unit,
                        "rotate_deg": vd.rotate_deg,
                        "page_mode": rast.page_mode,
                        "sheet_role": sheet_role,
                        "view_type": vtype,
                        "has_ocg_layers": vd.has_ocg_layers,
                        "ocg_count": len(vd.ocg_names),
                        "raw_path_op_count": vd.raw_path_op_count,
                        "raw_text_op_count": vd.raw_text_op_count,
                        "clipped_out_count": vd.clipped_out_count,
                        "foreground_item_count": vd.foreground_item_count,
                        "background_item_count": vd.background_item_count,
                        "foreground_truncated_count": vd.foreground_truncated_count,
                        "background_truncated_count": vd.background_truncated_count,
                        "form_xobject_count": vd.form_xobject_count,
                        "effective_dpi": rast.effective_dpi,
                        "skew_deg_corrected": round(rast.skew_deg_corrected, 3),
                        "confidence_tier": rast.confidence_tier,
                        "tolerance_pct": rast.tolerance_pct,
                        "low_dpi_unmeasurable": rast.low_dpi_unmeasurable,
                        "occluded_region": rast.occluded_region,
                        "calibration": cal.to_dict(),
                    }
                )

                all_items.extend(page_items)
                all_texts.extend(page_decoded)
                x_cursor_mm += vd.paper_width_mm + gap_mm

        self._items = all_items
        self._texts = all_texts
        self._page_views = all_views
        self._page_schedules = all_schedules
        self._page_defects = all_defects
        self._page_records = page_records
        self._page_calibrations = page_cals
        self._encoding_stats = dict(enc_acc)
        self._elapsed_sec = round(time.perf_counter() - t0, 3)
        self._parsed = True

    def extract_entities(
        self, max_sagitta_m: float = 0.001
    ) -> tuple[list[ExtractedGeomItem], list[ExtractedGeomItem], list[DecodedTextEntity]]:
        """Returns unified (items, block_refs, texts) matching DXFAdapter's contract seamlessly."""
        self._ensure_parsed()
        return self._items, self._block_refs, self._texts

    def get_page_records(self) -> list[dict[str, Any]]:
        self._ensure_parsed()
        return list(self._page_records)

    def get_electrical_pdf_discovery(self) -> Any:
        self._ensure_parsed()
        return self._electrical_pdf_discovery

    def get_style_signatures(self) -> dict[str, str]:
        self._ensure_parsed()
        return dict(self._style_signatures)

    def inspect(self) -> CanonicalInspection:
        self._ensure_parsed()
        items = self._items
        texts = self._texts
        views = self._page_views
        defects = list(self._page_defects)

        min_x, min_y = float("inf"), float("inf")
        max_x, max_y = float("-inf"), float("-inf")
        for it in items:
            if it.geom is not None and not it.geom.is_empty:
                b = it.geom.bounds
                if all(math.isfinite(v) for v in b):
                    min_x = min(min_x, b[0])
                    min_y = min(min_y, b[1])
                    max_x = max(max_x, b[2])
                    max_y = max(max_y, b[3])
        for v in views:
            if len(v.bbox) == 4:
                min_x = min(min_x, v.bbox[0])
                min_y = min(min_y, v.bbox[1])
                max_x = max(max_x, v.bbox[2])
                max_y = max(max_y, v.bbox[3])
        extents = [round(min_x, 3), round(min_y, 3), round(max_x, 3), round(max_y, 3)] if math.isfinite(min_x) else [0.0, 0.0, 0.0, 0.0]

        if len(views) > 1:
            defects.append(
                DefectItem(
                    code="MULTI_VIEW_MODELSPACE",
                    severity="HIGH",
                    category="VIEWS",
                    message=(
                        f"Detected {len(views)} PDF pages/viewports ({[v.view_type for v in views]}). "
                        "Specify active_view_ids, region_bbox, or multi-plan 'plans' to prevent multi-sheet double-counting."
                    ),
                    metrics={"view_ids": [v.view_id for v in views]},
                )
            )

        # Shared drawing intelligence across unified PDF coordinates (per-page grid extraction avoids cross-page bleed!)
        spot_levels, level_deltas = extract_spot_levels(texts, views)
        if len(self._page_records) >= 2:
            from ..models import GridAxisSystem

            v_axes_all: list[dict[str, Any]] = []
            h_axes_all: list[dict[str, Any]] = []
            for pr in self._page_records:
                px0 = float(pr.get("x_offset_mm", 0.0))
                px1 = px0 + float(pr.get("paper_width_mm", 0.0))
                py1 = float(pr.get("paper_height_mm", 0.0))
                p_items_g = [
                    it for it in items
                    if it.geom is not None and not it.geom.is_empty and px0 - 1.0 <= it.geom.bounds[0] and it.geom.bounds[2] <= px1 + 1.0
                ]
                p_texts_g = [t for t in texts if px0 - 1.0 <= t.x <= px1 + 1.0]
                pg = extract_grid_axes(p_items_g, p_texts_g, [px0, 0.0, px1, py1])
                for a in pg.vertical_axes:
                    v_axes_all.append({**a, "page_x_range": [round(px0, 3), round(px1, 3)]})
                for a in pg.horizontal_axes:
                    h_axes_all.append({**a, "page_x_range": [round(px0, 3), round(px1, 3)]})
            grids = GridAxisSystem(vertical_axes=v_axes_all, horizontal_axes=h_axes_all)
        else:
            grids = extract_grid_axes(items, texts, extents)
        max_page_area_mm2 = max(
            (float(pr.get("paper_width_mm", 0.0)) * float(pr.get("paper_height_mm", 0.0)) for pr in self._page_records),
            default=0.0,
        )
        rooms = extract_rooms(items, texts, extents, max_single_page_area=max_page_area_mm2 or None)
        inline_callouts: list[dict[str, Any]] = []
        for t in texts:
            if t.is_readable and INLINE_CALLOUT_RE.search(t.text):
                inline_callouts.append(
                    {
                        "text": t.text.replace("\n", " ").strip()[:80],
                        "layer": t.layer,
                        "position": [round(t.x, 3), round(t.y, 3)],
                        "handle": t.handle,
                    }
                )

        # Determine representative unit_scale_to_m: prefer independently verified PLAN views over STATED_ONLY views
        verified_plan_scales = [
            v.verified_scale_to_m
            for v in views
            if v.view_type == "PLAN"
            and v.verified_scale_to_m is not None
            and v.verified_scale_to_m > 0
            and str((v.calibration_evidence or {}).get("verification_method", "")) in ("DIM_PAIR_VERIFIED", "SCALE_BAR_VERIFIED")
        ]
        plan_scales = verified_plan_scales or [
            v.verified_scale_to_m
            for v in views
            if v.view_type == "PLAN" and v.verified_scale_to_m is not None and v.verified_scale_to_m > 0
        ]
        rep_scale = plan_scales[0] if plan_scales else (
            next((c.verified_scale_to_m for c in self._page_calibrations if c.verified_scale_to_m), None) or 0.1
        )
        collinear_tol_mm = max(0.05, 0.002 / max(rep_scale, 1e-4))

        items_by_layer: dict[str, list[ExtractedGeomItem]] = defaultdict(list)
        for it in items:
            items_by_layer[it.layer].append(it)

        readable_texts = [t for t in texts if t.is_readable and t.text.strip()]
        text_pts = [Point(t.x, t.y) for t in readable_texts]
        text_tree = STRtree(text_pts) if text_pts else None
        search_r = 25.0  # 25 mm paper radius

        profiles: list[LayerOrClassProfile] = []
        for lname in sorted(items_by_layer.keys()):
            l_items = items_by_layer[lname]
            if not l_items:
                continue
            et_counts: dict[str, int] = defaultdict(int)
            for it in l_items:
                et_counts[it.dxftype] += 1

            closed_polys = [it for it in l_items if it.geom_kind == "closed_poly"]
            open_polys = [it for it in l_items if it.geom_kind == "open_poly"]
            hatches = [it for it in l_items if it.geom_kind == "hatch"]
            lines_and_curves = [it for it in l_items if it.geom_kind in ("curve_or_line", "open_poly")]

            pair_ratio = 0.0
            wall_thks: list[float] = []
            if lines_and_curves and lname != "PDF_OUTLINED_TEXT":
                if len(lines_and_curves) <= 4000:
                    pw_l, ov, _ = compute_paired_wall_centerlines_from_items(
                        lines_and_curves,
                        min_thickness_raw=0.06 / max(rep_scale, 1e-4),
                        max_thickness_raw=0.85 / max(rep_scale, 1e-4),
                        collinear_tol=collinear_tol_mm,
                    )
                    if ov.overlap_excess_length > collinear_tol_mm * 5 and ov.overlapping_handles:
                        defects.append(
                            DefectItem(
                                code="OVERLAPPING_COLLINEAR_SEGMENTS",
                                severity="HIGH",
                                category="DUPLICATE_GEOMETRY",
                                message=(
                                    f"PDF layer '{lname}' contains overlapping collinear strokes inflating raw length by "
                                    f"{ov.overlap_excess_length:.2f} paper mm ({len(ov.overlapping_handles)} entities)."
                                ),
                                layer_or_class=lname,
                                entity_ids=ov.overlapping_handles[:30],
                                metrics={
                                    "raw_length_mm": round(ov.raw_total_length, 3),
                                    "deduplicated_length_mm": round(ov.deduplicated_length, 3),
                                    "excess_length_mm": round(ov.overlap_excess_length, 3),
                                },
                            )
                        )
                    pair_ratio = pw_l.pair_ratio
                    wall_thks = pw_l.detected_thicknesses
                else:
                    # High-entity wall layers (>4000 strokes): take a spatially-coherent 2000-stroke central window
                    with_pos = [
                        (float(it.geom.centroid.x), float(it.geom.centroid.y), it)
                        for it in lines_and_curves
                        if it.geom is not None and not it.geom.is_empty
                    ]
                    with_pos.sort(key=lambda t: (t[0], t[1]))
                    mid_i = len(with_pos) // 2
                    lo_i = max(0, mid_i - 1000)
                    sample_items = [t[2] for t in with_pos[lo_i : lo_i + 2000]]
                    pw_s, _ov_s, _ = compute_paired_wall_centerlines_from_items(
                        sample_items,
                        min_thickness_raw=0.06 / max(rep_scale, 1e-4),
                        max_thickness_raw=0.85 / max(rep_scale, 1e-4),
                        collinear_tol=collinear_tol_mm,
                    )
                    pair_ratio = pw_s.pair_ratio
                    wall_thks = pw_s.detected_thicknesses

            if hatches and closed_polys and len(hatches) <= 500 and len(closed_polys) <= 500:
                dups = detect_hatch_boundary_duplicates(hatches, closed_polys)
                if dups:
                    defects.append(
                        DefectItem(
                            code="HATCH_BOUNDARY_DUPLICATE",
                            severity="MEDIUM",
                            category="DUPLICATE_GEOMETRY",
                            message=f"PDF layer '{lname}' has {len(dups)} filled hatch regions duplicating closed boundary polygons (IoU >= 0.90).",
                            layer_or_class=lname,
                            entity_ids=[d[0] for d in dups[:20]] + [d[1] for d in dups[:20]],
                            metrics={"duplicate_pair_count": len(dups)},
                        )
                    )

            nearby_samples: list[str] = []
            if text_tree is not None:
                seen_txt: set[str] = set()
                for sg in [it.geom for it in l_items[:15] if it.geom is not None]:
                    for ti in text_tree.query(sg.buffer(search_r)):
                        tv = readable_texts[int(ti)].text.replace("\n", " ").strip()
                        if tv and tv not in seen_txt:
                            seen_txt.add(tv)
                            nearby_samples.append(tv[:60])
                        if len(nearby_samples) >= 8:
                            break
                    if len(nearby_samples) >= 8:
                        break

            src_kind = self._layer_source_kind.get(lname, "PDF_STYLE_CLUSTER")
            conf_tier, tol_pct = self._layer_confidence.get(lname, ("EXACT_VECTOR", 0.0))
            style_sig = self._style_signatures.get(lname, "")
            role_hint = _classify_pdf_layer_role(lname, src_kind, dict(et_counts), len(l_items), style_sig)

            lengths_raw = [it.raw_length for it in lines_and_curves if it.raw_length > 0]
            areas_raw = [it.raw_area for it in (closed_polys + hatches) if it.raw_area > 0]

            profiles.append(
                LayerOrClassProfile(
                    name=lname,
                    source_kind=src_kind,  # type: ignore[arg-type]
                    entity_count=len(l_items),
                    entity_types=dict(et_counts),
                    suggested_role=role_hint,
                    is_xref=False,
                    is_frozen_or_off=lname in self._off_ocgs,
                    closed_polyline_count=len(closed_polys),
                    open_polyline_count=len(open_polys),
                    hatch_count=len(hatches),
                    parallel_pair_ratio=pair_ratio,
                    estimated_wall_thicknesses_raw=wall_thks,
                    length_stats_raw=_stats_summary(lengths_raw),
                    area_stats_raw=_stats_summary(areas_raw),
                    sample_nearby_texts=nearby_samples,
                    confidence_tier=conf_tier,
                    tolerance_pct=tol_pct,
                    style_signature=style_sig,
                )
            )

        pdf_cal_summary: dict[str, Any] = {
            "coordinate_units": "upright_paper_mm",
            "page_count": len(self._page_records),
            "pages": self._page_records,
            "recommended_unit_scale_to_m": round(rep_scale, 6) if plan_scales else None,
            "verified_evidence_refs": [
                f"{c.verification_method}:P{c.page_index}:{c.verified_scale_to_m:.6f}"
                for c in self._page_calibrations
                if c.verification_method in ("DIM_PAIR_VERIFIED", "SCALE_BAR_VERIFIED") and c.verified_scale_to_m
            ],
        }

        unit_ev = {
            "insunits_name": "PDF Paper Millimeters (scale 1:S -> unit_scale_to_m = S / 1000)",
            "coordinate_units": "paper_mm",
            "recommended_unit_scale_to_m": pdf_cal_summary["recommended_unit_scale_to_m"],
            "page_count": len(self._page_records),
        }

        from ..electrical import enrich_electrical_schedules
        from ..electrical_pdf import EXPLICIT_CKT_DB_RE, analyze_flattened_electrical_pdf, has_flattened_electrical_cues

        defects.extend(enrich_electrical_schedules(self._page_schedules))

        # Phase 2B Flattened-PDF Electrical Symbol Discovery & Drawn Circuit Graph Tracing
        # Auto-activates strictly on flattened (0-OCG) vector electrical plans carrying unambiguous electrical cues;
        # clean OCG-layered plans keep Phase 2A precision and pure Structural/Architectural PDFs never trigger Phase 2B.
        elec_pdf_summary: dict[str, Any] = {}
        has_flattened_vector_plan = any(
            str(pr.get("page_mode") or "") != "SCANNED_RASTER"
            and not bool(pr.get("has_ocg_layers", False))
            and str(pr.get("sheet_role") or "") in ("PLAN", "DETAIL_OR_NTS", "UNKNOWN")
            for pr in self._page_records
        )
        is_flattened_elec_plan = (
            has_flattened_vector_plan
            and _has_unambiguous_electrical_pdf_evidence(texts, self._page_schedules, EXPLICIT_CKT_DB_RE)
            and has_flattened_electrical_cues(items, texts, self._page_schedules)
        )
        if is_flattened_elec_plan:
            disc = analyze_flattened_electrical_pdf(
                items=items,
                texts=texts,
                style_signatures=self._style_signatures,
                schedules=self._page_schedules,
                unit_scale_to_m=rep_scale,
            )
            if disc.active:
                self._electrical_pdf_discovery = disc
                elec_pdf_summary = disc.to_summary_dict()

        # Report significant non-electrical background-tier truncation transparently (prevents silent 25k+ gray-stroke drop
        # on architectural/multi-discipline sheets while keeping electrical low-contrast architectural xrefs quiet when fg=0 trunc).
        already_flagged_trunc_pages = {
            int(d.metrics.get("page_index", -1)) for d in defects if d.code == "PDF_VECTOR_TRUNCATED" and isinstance(d.metrics, dict)
        }
        if not is_flattened_elec_plan:
            for pr in self._page_records:
                p_idx_t = int(pr.get("global_page_index", 0))
                bg_trunc = int(pr.get("background_truncated_count", 0))
                fg_trunc = int(pr.get("foreground_truncated_count", 0))
                if bg_trunc > 0 and fg_trunc == 0 and p_idx_t not in already_flagged_trunc_pages:
                    defects.append(
                        DefectItem(
                            code="PDF_VECTOR_TRUNCATED",
                            severity="HIGH",
                            category="GEOMETRY",
                            message=(
                                f"Page {p_idx_t} ({pr.get('source_name', '')}) exceeded the per-page vector budget and "
                                f"truncated {bg_trunc} low-contrast/background primitive(s); quantities on this page may be incomplete."
                            ),
                            metrics={
                                "page_index": p_idx_t,
                                "truncated_count": bg_trunc,
                                "foreground_truncated_count": fg_trunc,
                                "background_truncated_count": bg_trunc,
                            },
                        )
                    )

        intel = DrawingIntelligence(
            spot_levels=spot_levels[:60],
            inferred_level_deltas=level_deltas,
            schedules=self._page_schedules,
            grid_system=grids,
            rooms=rooms[:100],
            inline_callouts=inline_callouts[:80],
            dimension_checks=[],
            unit_evidence=unit_ev,
            pdf_calibration=pdf_cal_summary,
            electrical_pdf_discovery=elec_pdf_summary,
        )

        caps = probe_pdf_capabilities()
        conv_info = {
            "converter_used": "openqto_pdf_unified",
            "pdf_capabilities": caps,
            "page_count": len(self._page_records),
            "elapsed_sec": self._elapsed_sec,
            "warnings": [],
        }

        return CanonicalInspection(
            inspection_id=f"INSP-{uuid.uuid4().hex[:12].upper()}",
            engine_version=__version__,
            source_format="PDF_PACKET" if len(self.source_paths) > 1 else "PDF",
            source_files=[str(p) for p in self.source_paths],
            source_sha256=self.sha256,
            conversion_info=conv_info,
            header_units=unit_ev,
            extents_bbox=extents,
            total_entities=len(items),
            views=views,
            xrefs=[],
            layers_or_classes=profiles,
            defects=defects,
            intelligence=intel,
            encoding_stats=self._encoding_stats,
        )
