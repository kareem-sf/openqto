"""Hard Engine Lock Gate & 100% Deterministic QTO Calculation Engine."""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ._geom_compat import LineString, Point, Polygon, box
from .adapters import compute_sha256, create_adapter

if TYPE_CHECKING:
    from .adapters.dxf_adapter import DXFAdapter
    from .adapters.ifc_adapter import IFCAdapter
    from .adapters.pdf_adapter import PDFAdapter
from .geometry_ops import (
    ExtractedGeomItem,
    analyze_and_deduplicate_lines,
    compute_paired_wall_centerlines_from_items,
    decompose_overlapping_polygons,
    detect_hatch_boundary_duplicates,
)
from .intelligence import locate_on_grid
from .licensing import LicenseInfo
from .models import (
    DefectItem,
    EITLGateError,
    GridAxisSystem,
    QTOEntityRow,
    QTOGroupSummary,
    QTOPlanSection,
    QTOResult,
    VisualProofMode,
)
from .mom_rules import resolve_mom_rules
from .pdf_scale import ANISOTROPIC_DRIFT_BLOCK_PCT, resolve_manual_calibration_anchors
from .visualizer import render_dxf_quantity_proofs, render_ifc_quantity_proofs


def _discipline_sort_rank(discipline: str) -> int:
    """Orders items inside each floor tab by engineering sequence: Structural -> Architectural -> MEP -> General."""
    d = (discipline or "").strip().lower()
    if any(k in d for k in ("struct", "civil", "found", "concrete", "إنشائي", "انشائي", "خرسان", "أساس", "اساس", "هيكل")):
        return 0
    if any(k in d for k in ("arch", "finish", "mason", "معماري", "مباني", "تشطيب", "أبواب", "ابواب")):
        return 1
    if any(k in d for k in ("mep", "elec", "mech", "hvac", "plumb", "كهروميكانيك", "كهرب", "صحي", "تكييف", "ميكانيك")):
        return 2
    return 3


def _safe_plan_folder_name(idx: int, plan_id: str, title: str) -> str:
    """Produces a clean, deterministic, filesystem-safe subfolder name under proofs/ matching bottom-up tab order."""
    raw = (plan_id or title or f"Plan_{idx:02d}").strip()
    ascii_slug = re.sub(r"[^A-Za-z0-9_\-]+", "_", raw).strip("_")
    if not ascii_slug:
        ascii_slug = f"Plan_{idx:02d}"
    if re.match(r"^\d{2}[_\-]", ascii_slug):
        return ascii_slug[:48]
    return f"{idx:02d}_{ascii_slug}"[:48]


def _resolve_plan_crop_info(
    scope_cfg: dict[str, Any],
    views: list[dict[str, Any]],
) -> tuple[Polygon | None, list[str], list[float], str]:
    """Resolves a plan/mapping scope's crop polygon, view types, bbox, and view_id from region_bbox or view_id(s)."""
    view_by_id = {str(v.get("view_id")): v for v in views}
    rb = scope_cfg.get("region_bbox")
    if isinstance(rb, list) and len(rb) == 4:
        coords = [float(x) for x in rb]
        crop_poly = box(*coords)
        # If view_id is also supplied, use its view_type; otherwise check intersecting views (never falsely inherit distant sections)
        vid = str(scope_cfg.get("view_id") or "").strip()
        if vid and vid in view_by_id:
            return crop_poly, [str(view_by_id[vid].get("view_type", "UNKNOWN"))], coords, vid
        matched_types: list[str] = []
        for v in views:
            vb = v.get("bbox")
            if isinstance(vb, list) and len(vb) == 4:
                vpoly = box(*[float(c) for c in vb])
                inter = crop_poly.intersection(vpoly)
                if not inter.is_empty and inter.area >= 0.5 * min(crop_poly.area, vpoly.area):
                    matched_types.append(str(v.get("view_type", "UNKNOWN")))
        return crop_poly, matched_types or ["PLAN"], coords, vid

    raw_vids: list[str] = []
    single_vid = str(scope_cfg.get("view_id") or "").strip()
    if single_vid:
        raw_vids.append(single_vid)
    for av in scope_cfg.get("active_view_ids") or []:
        s_av = str(av).strip()
        if s_av and s_av not in raw_vids:
            raw_vids.append(s_av)

    if raw_vids:
        matched_boxes: list[Polygon] = []
        matched_types = []
        for vid in raw_vids:
            v = view_by_id.get(vid)
            if v is not None:
                matched_types.append(str(v.get("view_type", "UNKNOWN")))
                vb = v.get("bbox")
                if isinstance(vb, list) and len(vb) == 4:
                    matched_boxes.append(box(*[float(c) for c in vb]))
            else:
                matched_types.append("UNKNOWN")
        if matched_boxes:
            acc = matched_boxes[0]
            for mb in matched_boxes[1:]:
                acc = acc.union(mb)
            return acc, matched_types, [round(float(c), 4) for c in acc.bounds], raw_vids[0]
        return None, matched_types, [], raw_vids[0]

    return None, [str(v.get("view_type", "UNKNOWN")) for v in views], [], ""


VALID_CAD_MEASUREMENT_MODES: frozenset[str] = frozenset(
    {
        "raw_length",
        "paired_centerline_length",
        "vertical_wall_area",
        "closed_polygon_area",
        "hatch_area",
        "volume_extruded",
        "block_count",
        "entity_count",
    }
)
VALID_IFC_MEASUREMENT_MODES: frozenset[str] = frozenset(
    {
        "ifc_net_volume",
        "ifc_net_area",
        "ifc_length",
        "ifc_count",
    }
)


def _validate_dispositions_block(
    dispositions: dict[str, Any],
    inspection_dict: dict[str, Any],
    approval_mode: str,
    is_cad: bool,
    selected_view_types: list[str],
    violations: list[str],
    scope_label: str = "",
) -> None:
    """Validates each layer disposition entry against mode, view-type extrusion lock, and dimension evidence rules."""
    prefix = f"[{scope_label}] " if scope_label else ""
    allowed_modes = VALID_CAD_MEASUREMENT_MODES if is_cad else VALID_IFC_MEASUREMENT_MODES
    for lname, dcfg in dispositions.items():
        if not isinstance(dcfg, dict):
            violations.append(f"{prefix}Disposition entry for '{lname}' must be an object.")
            continue
        disp = str(dcfg.get("status", "")).strip().upper()
        if disp not in ("MAPPED", "EXCLUDED", "DEFERRED"):
            violations.append(
                f"{prefix}Layer/class '{lname}' has invalid disposition status '{disp}' (must be MAPPED, EXCLUDED, or DEFERRED)."
            )
            continue
        if disp != "MAPPED":
            continue

        mode = str(dcfg.get("measurement_mode", "")).strip()
        if not mode:
            violations.append(f"{prefix}Mapped layer/class '{lname}' is missing mandatory 'measurement_mode'.")
            continue
        if mode not in allowed_modes:
            violations.append(
                f"{prefix}Mapped layer/class '{lname}' has unrecognized measurement_mode '{mode}'. "
                f"Valid modes: {sorted(allowed_modes)}."
            )
            continue

        # Prevent silent 0-row PDF drop when an agent mistakenly uses CAD-only 'block_count' on a PDF
        if mode == "block_count" and str(inspection_dict.get("source_format", "")).upper() in ("PDF", "PDF_PACKET"):
            violations.append(
                f"{prefix}Layer '{lname}' uses 'block_count' on a PDF drawing, which has zero CAD INSERT blocks. "
                "Use 'entity_count' to count symbols/shapes on PDF layers."
            )
            continue

        # Hard block 2D floor height extrusion on Elevation or Section views
        if (
            mode in ("vertical_wall_area", "volume_extruded")
            and is_cad
            and any(vt in ("ELEVATION", "SECTION") for vt in selected_view_types)
        ):
            violations.append(
                f"{prefix}Layer '{lname}' requests '{mode}' on an ELEVATION/SECTION view ({selected_view_types}); "
                "extruding 2D vertical elevations by floor height is physically invalid. "
                "Use 2D modes ('raw_length' / 'closed_polygon_area') or omit elevation view_ids."
            )

        if mode == "vertical_wall_area":
            h_val = dcfg.get("height_m")
            if not isinstance(h_val, (int, float)) or h_val <= 0:
                violations.append(
                    f"{prefix}Layer '{lname}' uses 'vertical_wall_area' without a valid positive 'height_m'."
                )
            elif approval_mode == "DELEGATED_BEST_PRACTICES" and not _verify_dimension_evidence_exists(
                inspection_dict, dcfg.get("dimension_evidence_ref")
            ):
                violations.append(
                    f"{prefix}E_UNGROUNDED_DIMENSION_HALLUCINATION: Layer '{lname}' specifies height_m={h_val} "
                    "in DELEGATED_BEST_PRACTICES mode without a verified dimension_evidence_ref "
                    "(valid formats: 'LEVEL_DELTA:...', 'SCHEDULE:<id>', 'CALLOUT:<text>', or 'USER_EXPLICIT_PROMPT')."
                )

        if mode == "volume_extruded":
            h_val = dcfg.get("height_m")
            if not isinstance(h_val, (int, float)) or h_val <= 0:
                violations.append(
                    f"{prefix}Layer '{lname}' uses 'volume_extruded' without a valid positive 'height_m'."
                )
            elif approval_mode == "DELEGATED_BEST_PRACTICES" and not _verify_dimension_evidence_exists(
                inspection_dict, dcfg.get("dimension_evidence_ref")
            ):
                violations.append(
                    f"{prefix}E_UNGROUNDED_DIMENSION_HALLUCINATION: Layer '{lname}' specifies height_m={h_val} "
                    "in DELEGATED_BEST_PRACTICES mode without verified dimension_evidence_ref "
                    "(valid formats: 'LEVEL_DELTA:...', 'SCHEDULE:<id>', 'CALLOUT:<text>', or 'USER_EXPLICIT_PROMPT')."
                )


def compute_inspection_hash(inspection_dict: dict[str, Any]) -> str:
    """Computes a canonical SHA-256 digest of an inspection JSON payload."""
    canonical = json.dumps(
        {
            "inspection_id": inspection_dict.get("inspection_id"),
            "source_sha256": inspection_dict.get("source_sha256"),
            "layers": [layer.get("name") for layer in inspection_dict.get("layers_or_classes", [])],
        },
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_mapping_contract(
    inspection_dict: dict[str, Any],
    mapping: dict[str, Any],
    actual_source_paths: Sequence[Path] | None = None,
) -> dict[str, Any]:
    """Enforces the Hard Engine Lock Gate. Raises EITLGateError on ANY unapproved or guessed input."""
    violations: list[str] = []

    # 1. File & Inspection Cryptographic Binding
    expected_src_sha = str(inspection_dict.get("source_sha256", ""))
    if actual_source_paths:
        live_sha = compute_sha256(actual_source_paths)
        if live_sha != expected_src_sha:
            violations.append(
                f"Source file SHA-256 changed since inspection (expected {expected_src_sha[:12]}, got {live_sha[:12]})."
            )

    if str(mapping.get("source_sha256", "")) != expected_src_sha:
        violations.append("mapping.source_sha256 is missing or does not match inspection.source_sha256.")

    if str(mapping.get("inspection_id", "")) != str(inspection_dict.get("inspection_id", "")):
        violations.append("mapping.inspection_id does not match inspection.inspection_id.")

    # 2. Explicit Engineer Approval / Delegation Gate
    approval = mapping.get("approval")
    if not isinstance(approval, dict):
        violations.append("Missing mandatory 'approval' block in mapping.json.")
        approval_mode = ""
    else:
        status = str(approval.get("status", "")).strip().upper()
        approval_mode = str(approval.get("mode", "")).strip().upper()
        auth_by = str(approval.get("authorized_by", "")).strip()
        confirm_token = str(approval.get("confirmation_statement", "")).strip()
        if status != "APPROVED":
            violations.append(f"approval.status must be 'APPROVED' (got '{status}'). Calculation is strictly locked.")
        if approval_mode not in ("STRICT_EITL", "DELEGATED_BEST_PRACTICES"):
            violations.append(
                f"approval.mode must be 'STRICT_EITL' or 'DELEGATED_BEST_PRACTICES' (got '{approval_mode}')."
            )
        if not auth_by or not confirm_token:
            violations.append("approval.authorized_by and approval.confirmation_statement must be non-empty.")

    # 3. Mandatory Unit Scale Gate (Never null, 0, "AUTO", or "GUESS")
    raw_scale = mapping.get("unit_scale_to_m")
    if isinstance(raw_scale, bool) or not isinstance(raw_scale, (int, float)) or raw_scale <= 0 or not math.isfinite(raw_scale):
        violations.append(
            f"unit_scale_to_m must be an explicitly confirmed positive float (got {raw_scale!r}). Guessing units is forbidden."
        )

    # 4. Mandatory Method of Measurement (MOM) Gate
    mom_std = str(mapping.get("mom_standard", "")).strip().upper()
    if not mom_std:
        violations.append("Missing mandatory 'mom_standard' (e.g., POMI, NRM2, CESMM4, CSI, LOCAL_EXACT, CUSTOM).")
    else:
        try:
            resolve_mom_rules(mom_std, mapping.get("mom_overrides"))
        except ValueError as e:
            violations.append(str(e))

    # 5. Missing Xref Acknowledgment Gate
    defects = inspection_dict.get("defects", [])
    has_missing_xref = any(d.get("code") == "MISSING_XREF" for d in defects)
    if has_missing_xref and not bool(mapping.get("acknowledge_missing_xrefs", False)):
        violations.append(
            "Drawing has unresolved MISSING_XREF defects; mapping.acknowledge_missing_xrefs=true is required."
        )

    # 6. Multi-View & Elevation/Section Extrusion Protection Gate + 7. 100% Layer Disposition Accounting + 8. PDF Calibration/Quarantine Lock
    views = inspection_dict.get("views", [])
    view_by_id = {str(v.get("view_id")): v for v in views}
    view_ids_known = set(view_by_id.keys())
    src_fmt = str(inspection_dict.get("source_format", ""))
    is_pdf = src_fmt in ("PDF", "PDF_PACKET")
    is_cad = src_fmt in ("DWG", "DXF", "PDF", "PDF_PACKET")
    inspected_layers = {str(layer.get("name")) for layer in inspection_dict.get("layers_or_classes", [])}
    pdf_cal_pages = {
        int(p.get("global_page_index", 0)): p
        for p in (inspection_dict.get("intelligence", {}).get("pdf_calibration", {}).get("pages") or [])
        if isinstance(p, dict)
    }
    verified_scale_refs = set(
        inspection_dict.get("intelligence", {}).get("pdf_calibration", {}).get("verified_evidence_refs") or []
    )

    # Map layer profiles for unpaired-wall contamination check
    layer_profile_by_name = {
        str(lp.get("name")): lp
        for lp in (inspection_dict.get("layers_or_classes") or [])
        if isinstance(lp, dict)
    }

    def _validate_pdf_scope_gate(
        scope_cfg: dict[str, Any],
        eff_disps: dict[str, Any],
        eff_scale: float | None,
        scope_label: str,
    ) -> None:
        if not is_pdf:
            return
        prefix = f"[{scope_label}] " if scope_label else ""
        mapped_geom_modes = {
            str(d.get("measurement_mode", "")).strip()
            for d in eff_disps.values()
            if isinstance(d, dict) and str(d.get("status", "")).upper() == "MAPPED"
        }
        has_scaled_geom = bool(
            mapped_geom_modes
            & {
                "raw_length",
                "paired_centerline_length",
                "closed_polygon_area",
                "hatch_area",
                "vertical_wall_area",
                "volume_extruded",
            }
        )

        # Smart-Balance Guard 1: >35% unpaired wall-segment contamination check (prevents 2x-3x over-counts on mixed layers)
        for lname, dcfg in eff_disps.items():
            if not isinstance(dcfg, dict) or str(dcfg.get("status", "")).upper() != "MAPPED":
                continue
            lmode = str(dcfg.get("measurement_mode", "")).strip()
            if lmode in ("paired_centerline_length", "vertical_wall_area") and bool(dcfg.get("double_line_wall", True)):
                if bool(dcfg.get("paired_only", False)) or bool(dcfg.get("allow_unpaired_wall_segments", False)):
                    continue
                lprof = layer_profile_by_name.get(lname) or {}
                ecnt = int(lprof.get("entity_count", 0) or 0)
                pratio = float(lprof.get("parallel_pair_ratio", 1.0) or 0.0)
                if ecnt >= 12 and pratio < 0.65:
                    unpaired_pct = round((1.0 - pratio) * 100.0, 1)
                    violations.append(
                        f"{prefix}E_PDF_UNPAIRED_WALL_CONTAMINATION: Layer '{lname}' has {unpaired_pct}% unpaired segments "
                        f"(parallel_pair_ratio={pratio:.2f} < 0.65 across {ecnt} entities; likely mixed hatch/doors/dimensions/thick walls). "
                        f"Inspect via 'disambiguate', then inside dispositions['{lname}'] set paired_only=true (recommended for double-line walls), "
                        "double_line_wall=false (for single-line elements), or allow_unpaired_wall_segments=true."
                    )

        # Resolve active PDF views for this scope (including region_bbox intersection when view_id is omitted!)
        selected_views: list[dict[str, Any]] = []
        svid = str(scope_cfg.get("view_id") or "").strip()
        if svid and svid in view_by_id:
            selected_views.append(view_by_id[svid])
        for av in scope_cfg.get("active_view_ids") or []:
            if str(av) in view_by_id and view_by_id[str(av)] not in selected_views:
                selected_views.append(view_by_id[str(av)])
        if not selected_views:
            s_rb = scope_cfg.get("region_bbox")
            if isinstance(s_rb, list) and len(s_rb) == 4:
                try:
                    rb_box = box(float(s_rb[0]), float(s_rb[1]), float(s_rb[2]), float(s_rb[3]))
                    for v in views:
                        vb = v.get("bbox")
                        if isinstance(vb, list) and len(vb) == 4:
                            v_box = box(float(vb[0]), float(vb[1]), float(vb[2]), float(vb[3]))
                            if rb_box.intersects(v_box) and rb_box.intersection(v_box).area > 1e-3:
                                selected_views.append(v)
                except Exception:
                    pass
        if not selected_views:
            drawing_views = [
                v for v in views if str(v.get("sheet_role") or "") in ("PLAN", "DETAIL_OR_NTS", "QUARANTINED_SCAN")
            ]
            selected_views = drawing_views if drawing_views else list(views)

        # Smart-Balance Guard 2: Ambiguous sheet role vertical-extrusion lock (requires visual confirmation confirmed_view_type='PLAN')
        has_vertical_extrusion = bool(mapped_geom_modes & {"vertical_wall_area", "volume_extruded"})
        confirmed_vtype = str(
            scope_cfg.get("confirmed_view_type") or mapping.get("confirmed_view_type") or ""
        ).strip().upper()
        if has_vertical_extrusion and confirmed_vtype != "PLAN":
            for v in selected_views:
                rc = str((v.get("calibration_evidence") or {}).get("role_confidence") or "HIGH").upper()
                if rc == "AMBIGUOUS":
                    violations.append(
                        f"{prefix}E_PDF_AMBIGUOUS_SHEET_ROLE: View '{v.get('view_id')}' has AMBIGUOUS sheet role "
                        "(no explicit plan title or layer proof). Visually verify the sheet is a horizontal floor plan "
                        "and set confirmed_view_type='PLAN' (at top-level or inside plans[]) before applying vertical extrusion."
                    )

        # Always block quarantined low-DPI / occluded scans when selected with empty dispositions (0-entity quarantined sheet)
        if not has_scaled_geom:
            if not eff_disps:
                for v in selected_views:
                    p_idx = v.get("page_index")
                    prec = pdf_cal_pages.get(int(p_idx)) if p_idx is not None else None
                    if prec and (prec.get("low_dpi_unmeasurable") or prec.get("occluded_region")):
                        violations.append(
                            f"{prefix}E_PDF_RASTER_QUARANTINED: Page {p_idx} is quarantined "
                            "(low-DPI/blurry or occluded scan) with zero measurable geometry; supply a clean high-resolution scan."
                        )
            return

        # Manual two-point engineer calibration anchors (top-level or per-plan)
        raw_anchors = scope_cfg.get("calibration_anchors")
        if raw_anchors is None:
            raw_anchors = mapping.get("calibration_anchors")
        manual_scale: float | None = None
        if raw_anchors is not None:
            if not isinstance(raw_anchors, list):
                violations.append(f"{prefix}E_PDF_UNVERIFIED_SCALE: calibration_anchors must be a list of anchor objects.")
            else:
                manual_scale, _, anc_errs = resolve_manual_calibration_anchors(raw_anchors)
                for ae in anc_errs:
                    violations.append(f"{prefix}E_PDF_UNVERIFIED_SCALE: {ae}")

        ack_mismatch = bool(scope_cfg.get("acknowledge_scale_mismatch", mapping.get("acknowledge_scale_mismatch", False)))
        ack_unverified = bool(scope_cfg.get("acknowledge_unverified_scale", mapping.get("acknowledge_unverified_scale", False)))
        scale_ev_ref = str(scope_cfg.get("scale_evidence_ref") or mapping.get("scale_evidence_ref") or "").strip()

        for v in selected_views:
            if bool(v.get("is_nts", False)):
                violations.append(
                    f"{prefix}E_PDF_NTS_BLOCKED: View '{v.get('view_id')}' is marked NTS (Not To Scale); "
                    f"scaled geometric measurement is strictly prohibited. Omit '{v.get('view_id')}' from active_view_ids / plans[] to proceed with valid scaled plans."
                )
            p_idx = v.get("page_index")
            prec = pdf_cal_pages.get(int(p_idx)) if p_idx is not None else None
            if prec is None:
                continue
            if prec.get("low_dpi_unmeasurable") or prec.get("occluded_region"):
                violations.append(
                    f"{prefix}E_PDF_RASTER_QUARANTINED: Page {p_idx} is quarantined "
                    f"(low-DPI/blurry or occluded scan); omit view '{v.get('view_id')}' from active_view_ids / plans[] or supply a clean high-resolution scan."
                )
            # Prefer viewport-level calibration_evidence on multi-viewport pages, falling back to page-level calibration
            v_cal = v.get("calibration_evidence") or {}
            parent_cal = prec.get("calibration") or {}
            pcal = v_cal if (len(views) > 1 and v_cal.get("verification_method")) else parent_cal
            v_method = str(pcal.get("verification_method") or "UNVERIFIED")
            ver_s = pcal.get("verified_scale_to_m")
            aniso_drift = float(pcal.get("anisotropic_drift_pct") or 0.0)
            parent_aniso = float(parent_cal.get("anisotropic_drift_pct") or 0.0)
            # If an unverified child viewport sits on a severely drifted parent page, propagate the parent's
            # anisotropic drift diagnosis so Check 8 blocks with consistent remediation (clean verified siblings stay isolated!).
            if v_method == "UNVERIFIED" and aniso_drift <= ANISOTROPIC_DRIFT_BLOCK_PCT and parent_aniso > ANISOTROPIC_DRIFT_BLOCK_PCT:
                aniso_drift = parent_aniso

            if aniso_drift > ANISOTROPIC_DRIFT_BLOCK_PCT:
                if manual_scale is None and (
                    approval_mode == "DELEGATED_BEST_PRACTICES" or (not ack_mismatch and not ack_unverified)
                ):
                    if approval_mode == "DELEGATED_BEST_PRACTICES":
                        violations.append(
                            f"{prefix}E_PDF_UNVERIFIED_SCALE: Page {p_idx} has PDF_ANISOTROPIC_SCALE_DRIFT "
                            f"({aniso_drift:.1f}% X-vs-Y scale divergence > {ANISOTROPIC_DRIFT_BLOCK_PCT:.1f}%, "
                            "indicating scan distortion or mixed-scale views on one sheet); "
                            "DELEGATED_BEST_PRACTICES requires cropping to a single-scale region_bbox with "
                            "two-point calibration_anchors (plus matching unit_scale_to_m) or switching to "
                            "approval.mode='STRICT_EITL' with explicit engineer confirmation."
                        )
                    else:
                        violations.append(
                            f"{prefix}E_PDF_UNVERIFIED_SCALE: Page {p_idx} has PDF_ANISOTROPIC_SCALE_DRIFT "
                            f"({aniso_drift:.1f}% X-vs-Y scale divergence > {ANISOTROPIC_DRIFT_BLOCK_PCT:.1f}%, "
                            "indicating scan distortion or mixed-scale views on one sheet); "
                            "crop with region_bbox + two-point calibration_anchors, or provide explicit engineer "
                            "acknowledge_scale_mismatch=true / acknowledge_unverified_scale=true."
                        )
            elif bool(pcal.get("has_scale_mismatch", False)):
                if manual_scale is None and not ack_mismatch and (not scale_ev_ref or scale_ev_ref not in verified_scale_refs):
                    ver_s_str = f"{float(ver_s):.6f}" if isinstance(ver_s, (int, float)) else "unknown"
                    violations.append(
                        f"{prefix}E_PDF_UNVERIFIED_SCALE: Page {p_idx} has PDF_SCALE_MISMATCH "
                        f"(stated {pcal.get('stated_scale_text')}, measured ~1:{pcal.get('verified_scale_den')}, verified unit_scale_to_m={ver_s_str}). "
                        "Confirm true unit_scale_to_m with acknowledge_scale_mismatch=true, scale_evidence_ref, or calibration_anchors."
                    )
            elif (
                v_method == "UNVERIFIED"
                and manual_scale is None
                and (approval_mode == "DELEGATED_BEST_PRACTICES" or not ack_unverified)
            ):
                if approval_mode == "DELEGATED_BEST_PRACTICES":
                    violations.append(
                        f"{prefix}E_PDF_UNVERIFIED_SCALE: Page {p_idx} has no verified scale calibration; "
                        "DELEGATED_BEST_PRACTICES requires two-point calibration_anchors (plus matching unit_scale_to_m) "
                        "or switching to approval.mode='STRICT_EITL' with acknowledge_unverified_scale=true."
                    )
                else:
                    violations.append(
                        f"{prefix}E_PDF_UNVERIFIED_SCALE: Page {p_idx} has no verified scale calibration; "
                        "provide two-point calibration_anchors or explicit engineer acknowledge_unverified_scale=true."
                    )

            # Enforce <= 3% scale deviation in DELEGATED_BEST_PRACTICES whenever ANY verified scale exists (even if stated_scale is blank!)
            if approval_mode == "DELEGATED_BEST_PRACTICES" and eff_scale:
                view_ver_s = v.get("verified_scale_to_m")
                ref_ver_s = (
                    float(view_ver_s)
                    if isinstance(view_ver_s, (int, float)) and not isinstance(view_ver_s, bool) and float(view_ver_s) > 0
                    else (float(ver_s) if isinstance(ver_s, (int, float)) and not isinstance(ver_s, bool) and float(ver_s) > 0 else None)
                )
                target_s = manual_scale or ref_ver_s
                target_src = "calibration_anchors" if manual_scale is not None else "inspection verified_scale_to_m"
                if target_s is not None and abs(eff_scale - target_s) / target_s > 0.03:
                    violations.append(
                        f"{prefix}E_PDF_UNVERIFIED_SCALE: Delegated PDF scale {eff_scale} deviates >3% from {target_src} ({target_s:.6f}). "
                        f"Update unit_scale_to_m to {target_s:.6f}, provide revised calibration_anchors, or use approval.mode='STRICT_EITL'."
                    )

    raw_plans = mapping.get("plans")
    top_dispositions = mapping.get("dispositions")
    if top_dispositions is None:
        top_dispositions = {} if isinstance(raw_plans, list) and raw_plans else None

    if isinstance(raw_plans, list) and len(raw_plans) > 0:
        if top_dispositions is not None and not isinstance(top_dispositions, dict):
            violations.append("Top-level 'dispositions' must be an object when provided alongside 'plans'.")
            top_dispositions = {}
        base_disps: dict[str, Any] = top_dispositions or {}
        if base_disps:
            _validate_dispositions_block(
                base_disps,
                inspection_dict=inspection_dict,
                approval_mode=approval_mode,
                is_cad=is_cad,
                selected_view_types=["PLAN"],
                violations=violations,
                scope_label="default",
            )

        accounted_layers: set[str] = set(base_disps.keys())
        total_mapped = 0
        total_excluded = 0
        total_deferred = 0

        for idx, p_cfg in enumerate(raw_plans, start=1):
            if not isinstance(p_cfg, dict):
                violations.append(f"plans[{idx - 1}] must be an object.")
                continue
            p_label = str(p_cfg.get("plan_id") or p_cfg.get("title") or f"plan_{idx}")

            mult = p_cfg.get("floor_multiplier", 1)
            if isinstance(mult, bool) or not isinstance(mult, (int, float)) or mult <= 0 or not math.isfinite(float(mult)):
                violations.append(f"[{p_label}] floor_multiplier must be a positive number (got {mult!r}).")

            p_rb = p_cfg.get("region_bbox")
            p_vid = str(p_cfg.get("view_id") or "").strip()
            p_vids = p_cfg.get("active_view_ids") or []
            has_valid_rb = (
                isinstance(p_rb, list)
                and len(p_rb) == 4
                and all(not isinstance(c, bool) and isinstance(c, (int, float)) and math.isfinite(float(c)) for c in p_rb)
                and float(p_rb[2]) > float(p_rb[0])
                and float(p_rb[3]) > float(p_rb[1])
            )
            if p_rb is not None and not has_valid_rb:
                violations.append(f"[{p_label}] region_bbox must be 4 finite numbers [min_x, min_y, max_x, max_y] with max > min.")
            if p_vid and view_ids_known and p_vid not in view_ids_known:
                violations.append(f"[{p_label}] view_id '{p_vid}' does not exist in inspection.views ({sorted(view_ids_known)}).")
            for av in p_vids:
                if str(av) not in view_ids_known:
                    violations.append(f"[{p_label}] active_view_id '{av}' does not exist in inspection.views.")
            if is_cad and len(views) > 1 and not has_valid_rb and not p_vid and not p_vids:
                violations.append(f"[{p_label}] Drawing contains {len(views)} views; each plan must specify view_id or region_bbox.")

            p_scale = p_cfg.get("unit_scale_to_m")
            if p_scale is not None and (
                isinstance(p_scale, bool)
                or not isinstance(p_scale, (int, float))
                or p_scale <= 0
                or not math.isfinite(float(p_scale))
            ):
                violations.append(f"[{p_label}] plan unit_scale_to_m must be a positive finite float (got {p_scale!r}).")

            p_disps = p_cfg.get("dispositions")
            if not isinstance(p_disps, dict):
                violations.append(f"[{p_label}] Missing 'dispositions' object for plan.")
                continue

            _, p_view_types, _, _ = _resolve_plan_crop_info(p_cfg, views)
            effective_disps = {**base_disps, **p_disps}
            accounted_layers.update(p_disps.keys())
            _validate_dispositions_block(
                p_disps,
                inspection_dict=inspection_dict,
                approval_mode=approval_mode,
                is_cad=is_cad,
                selected_view_types=p_view_types,
                violations=violations,
                scope_label=p_label,
            )
            eff_p_scale = float(p_scale) if isinstance(p_scale, (int, float)) and not isinstance(p_scale, bool) else (
                float(raw_scale) if isinstance(raw_scale, (int, float)) and not isinstance(raw_scale, bool) else None
            )
            _validate_pdf_scope_gate(p_cfg, effective_disps, eff_p_scale, p_label)
            total_mapped += sum(1 for v in effective_disps.values() if isinstance(v, dict) and str(v.get("status", "")).upper() == "MAPPED")
            total_excluded += sum(1 for v in effective_disps.values() if isinstance(v, dict) and str(v.get("status", "")).upper() == "EXCLUDED")
            total_deferred += sum(1 for v in effective_disps.values() if isinstance(v, dict) and str(v.get("status", "")).upper() == "DEFERRED")

        unaccounted = sorted(inspected_layers - accounted_layers)
        if unaccounted:
            tail = f" ... (+{len(unaccounted) - 50} more)" if len(unaccounted) > 50 else ""
            violations.append(
                f"{len(unaccounted)} layers/classes lack explicit disposition (MAPPED / EXCLUDED / DEFERRED): "
                f"{unaccounted[:50]}{tail}"
            )
        plans_count = len(raw_plans)
    else:
        active_views = mapping.get("active_view_ids") or []
        region_bbox = mapping.get("region_bbox")
        has_any_mapped_top = isinstance(top_dispositions, dict) and any(
            isinstance(v, dict) and str(v.get("status", "")).upper() == "MAPPED"
            for v in top_dispositions.values()
        )
        audit_only_zero_mapped = bool(mapping.get("audit_only", False)) and not has_any_mapped_top
        if not audit_only_zero_mapped and is_cad and len(views) > 1 and not active_views and not (isinstance(region_bbox, list) and len(region_bbox) == 4):
            violations.append(
                f"Drawing contains {len(views)} views/frames in Model Space; specify active_view_ids, region_bbox, or multi-plan 'plans'."
            )

        _, selected_view_types, _, _ = _resolve_plan_crop_info(mapping, views)

        if not isinstance(top_dispositions, dict):
            violations.append("Missing mandatory 'dispositions' dictionary accounting for every layer/class.")
            dispositions: dict[str, Any] = {}
        else:
            dispositions = top_dispositions
            unaccounted = sorted(inspected_layers - set(dispositions.keys()))
            if unaccounted:
                tail = f" ... (+{len(unaccounted) - 50} more)" if len(unaccounted) > 50 else ""
                violations.append(
                    f"{len(unaccounted)} layers/classes lack explicit disposition (MAPPED / EXCLUDED / DEFERRED): "
                    f"{unaccounted[:50]}{tail}"
                )
            _validate_dispositions_block(
                dispositions,
                inspection_dict=inspection_dict,
                approval_mode=approval_mode,
                is_cad=is_cad,
                selected_view_types=selected_view_types,
                violations=violations,
            )
            eff_top_scale = float(raw_scale) if isinstance(raw_scale, (int, float)) and not isinstance(raw_scale, bool) else None
            _validate_pdf_scope_gate(mapping, dispositions, eff_top_scale, "")
        plans_count = 1
        total_mapped = sum(1 for v in dispositions.values() if isinstance(v, dict) and str(v.get("status", "")).upper() == "MAPPED")
        total_excluded = sum(1 for v in dispositions.values() if isinstance(v, dict) and str(v.get("status", "")).upper() == "EXCLUDED")
        total_deferred = sum(1 for v in dispositions.values() if isinstance(v, dict) and str(v.get("status", "")).upper() == "DEFERRED")

    if violations:
        if any("E_UNGROUNDED_DIMENSION_HALLUCINATION" in v for v in violations):
            err_code = "E_UNGROUNDED_DIMENSION_HALLUCINATION"
        elif any("E_PDF_NTS_BLOCKED" in v for v in violations):
            err_code = "E_PDF_NTS_BLOCKED"
        elif any("E_PDF_RASTER_QUARANTINED" in v for v in violations):
            err_code = "E_PDF_RASTER_QUARANTINED"
        elif any("E_PDF_UNVERIFIED_SCALE" in v for v in violations):
            err_code = "E_PDF_UNVERIFIED_SCALE"
        elif any("E_PDF_UNPAIRED_WALL_CONTAMINATION" in v for v in violations):
            err_code = "E_PDF_UNPAIRED_WALL_CONTAMINATION"
        elif any("E_PDF_AMBIGUOUS_SHEET_ROLE" in v for v in violations):
            err_code = "E_PDF_AMBIGUOUS_SHEET_ROLE"
        else:
            err_code = "E_EITL_GATE_LOCKED"
        raise EITLGateError(
            code=err_code,
            message=f"Deterministic QTO Gate blocked execution due to {len(violations)} contract violation(s).",
            violations=violations,
        )

    return {
        "status": "VALID",
        "source_sha256": expected_src_sha,
        "plans_count": plans_count,
        "mapped_count": total_mapped,
        "excluded_count": total_excluded,
        "deferred_count": total_deferred,
    }


def _verify_dimension_evidence_exists(inspection_dict: dict[str, Any], evidence_ref: Any) -> bool:
    """Confirms a dimension_evidence_ref in DELEGATED_BEST_PRACTICES mode actually exists in DrawingIntelligence."""
    if not evidence_ref or not isinstance(evidence_ref, str):
        return False
    intel = inspection_dict.get("intelligence", {})
    ref = evidence_ref.strip()
    if ref.startswith("LEVEL_DELTA:"):
        return len(intel.get("inferred_level_deltas", [])) > 0 or len(intel.get("spot_levels", [])) >= 2
    if ref.startswith("SCHEDULE:"):
        sid = ref.split(":", 1)[1].strip()
        return any(s.get("schedule_id") == sid for s in intel.get("schedules", []))
    if ref.startswith("CALLOUT:"):
        needle = ref.split(":", 1)[1].strip().lower()
        return any(needle in str(c.get("text", "")).lower() or needle == str(c.get("handle", "")).lower() for c in intel.get("inline_callouts", []))
    return ref == "USER_EXPLICIT_PROMPT"


def run_calculation(
    source_paths: Sequence[str | Path],
    inspection_dict: dict[str, Any],
    mapping: dict[str, Any],
    proofs_dir: Path | None = None,
    cache_dir: Path | None = None,
    license_info: LicenseInfo | None = None,
) -> QTOResult:
    """Executes 100% deterministic QTO calculation after verifying the Hard Engine Lock Gate."""
    resolved_paths = [Path(p).resolve() for p in source_paths]
    validate_mapping_contract(inspection_dict, mapping, actual_source_paths=resolved_paths)

    adapter = create_adapter(resolved_paths, cache_dir=cache_dir)
    unit_scale = float(mapping["unit_scale_to_m"])
    mom_rules = resolve_mom_rules(str(mapping["mom_standard"]), mapping.get("mom_overrides"))
    coding_system = str(mapping.get("coding_system", "NATIVE_DRAWING"))
    approval_mode = str(mapping["approval"]["mode"]).upper()
    proof_mode: VisualProofMode = mapping.get("visual_proof_mode", "embedded_summary")

    top_disps: dict[str, dict[str, Any]] = mapping.get("dispositions") or {}
    excluded_layers = sorted(k for k, v in top_disps.items() if isinstance(v, dict) and str(v.get("status", "")).upper() == "EXCLUDED")
    deferred_layers = sorted(k for k, v in top_disps.items() if isinstance(v, dict) and str(v.get("status", "")).upper() == "DEFERRED")

    if adapter.__class__.__name__ == "IFCAdapter":
        return _calculate_ifc(
            adapter=adapter,
            inspection_dict=inspection_dict,
            mapping=mapping,
            mom_rules=mom_rules,
            coding_system=coding_system,
            approval_mode=approval_mode,
            excluded_layers=excluded_layers,
            deferred_layers=deferred_layers,
            proofs_dir=proofs_dir,
            proof_mode=proof_mode,
            license_info=license_info,
        )

    assert adapter.__class__.__name__ in ("DXFAdapter", "PDFAdapter")
    return _calculate_dxf(
        adapter=adapter,
        inspection_dict=inspection_dict,
        mapping=mapping,
        unit_scale=unit_scale,
        mom_rules=mom_rules,
        coding_system=coding_system,
        approval_mode=approval_mode,
        excluded_layers=excluded_layers,
        deferred_layers=deferred_layers,
        proofs_dir=proofs_dir,
        proof_mode=proof_mode,
        license_info=license_info,
    )


def _calculate_dxf(
    adapter: DXFAdapter | PDFAdapter,
    inspection_dict: dict[str, Any],
    mapping: dict[str, Any],
    unit_scale: float,
    mom_rules: dict[str, Any],
    coding_system: str,
    approval_mode: str,
    excluded_layers: list[str],
    deferred_layers: list[str],
    proofs_dir: Path | None,
    proof_mode: VisualProofMode,
    license_info: LicenseInfo | None = None,
) -> QTOResult:
    items, block_refs, texts = adapter.extract_entities()
    is_pdf = adapter.__class__.__name__ == "PDFAdapter"
    base_disps: dict[str, dict[str, Any]] = mapping.get("dispositions") or {}
    snap_gap_tol_m = float(mapping.get("snap_gap_tolerance_m", 0.0) or 0.0)
    dedup_overlaps = bool(mapping.get("deduplicate_collinear_overlaps", True))
    opening_schedule: dict[str, dict[str, float]] = mapping.get("opening_schedule", {}) or {}
    views = inspection_dict.get("views", [])
    pdf_pages_meta = (
        inspection_dict.get("intelligence", {}).get("pdf_calibration", {}).get("pages") or []
        if is_pdf
        else []
    )
    layer_conf_meta = {
        str(lp.get("name")): (str(lp.get("confidence_tier") or ""), lp.get("tolerance_pct"))
        for lp in inspection_dict.get("layers_or_classes", [])
        if isinstance(lp, dict)
    }

    # Build optional PDF raster page backdrop map for crisp visual proofs
    pdf_backdrop_pages: list[dict[str, Any]] = []
    if is_pdf and proofs_dir is not None and pdf_pages_meta:
        from pypdf import PdfReader

        from .pdf_raster import deskew_rgb_image, render_pdf_page_rgb

        readers_by_src: dict[str, PdfReader] = {}
        for prec in pdf_pages_meta:
            sf = str(prec.get("source_file") or "")
            if not sf or not Path(sf).exists():
                continue
            if sf not in readers_by_src:
                try:
                    readers_by_src[sf] = PdfReader(sf)
                except Exception:
                    continue
            if int(prec.get("raw_path_op_count", 0)) > 120_000 and str(prec.get("page_mode", "")) == "TRUE_VECTOR":
                continue
            rgb = render_pdf_page_rgb(Path(sf), readers_by_src[sf], int(prec.get("local_page_index", 1)), dpi=140)
            if rgb is not None:
                skew_deg = float(prec.get("skew_deg_corrected", 0.0) or 0.0)
                if abs(skew_deg) >= 0.25:
                    rgb = deskew_rgb_image(rgb, skew_deg)
                x0 = float(prec.get("x_offset_mm", 0.0))
                pw = float(prec.get("paper_width_mm", 297.0))
                ph = float(prec.get("paper_height_mm", 210.0))
                pdf_backdrop_pages.append({"rgb": rgb, "extent_raw": [x0, x0 + pw, 0.0, ph], "page_index": int(prec.get("global_page_index", 1))})

    intel = inspection_dict.get("intelligence", {})
    grid_raw = intel.get("grid_system", {})
    grid_sys = GridAxisSystem(
        vertical_axes=grid_raw.get("vertical_axes", []),
        horizontal_axes=grid_raw.get("horizontal_axes", []),
    )
    room_polys: list[tuple[Polygon, str]] = []
    for rm in intel.get("rooms", []):
        rb = rm.get("bbox", [])
        if len(rb) == 4:
            room_polys.append((box(*[float(x) for x in rb]), str(rm.get("name", ""))))
    room_polys.sort(key=lambda x: x[0].area)

    def _find_room(geom_raw: Any) -> str:
        if geom_raw is None or not room_polys:
            return ""
        pt = geom_raw.representative_point()
        for rpoly, rname in room_polys:
            if rpoly.contains(pt):
                return rname
        return ""

    def _bbox_m(geom_raw: Any, scale_val: float) -> list[float]:
        if geom_raw is None or geom_raw.is_empty:
            return [0.0, 0.0, 0.0, 0.0]
        b = geom_raw.bounds
        return [
            round(b[0] * scale_val, 4),
            round(b[1] * scale_val, 4),
            round(b[2] * scale_val, 4),
            round(b[3] * scale_val, 4),
        ]

    conv_defects: list[DefectItem] = []
    for raw_def in inspection_dict.get("defects", []):
        if isinstance(raw_def, dict) and raw_def.get("code") in (
            "DWG_CONVERSION_ENTITY_LOSS",
            "PDF_SCALE_MISMATCH",
            "PDF_ANISOTROPIC_SCALE_DRIFT",
            "PDF_RASTER_PAGE",
            "PDF_OUTLINED_TEXT_DETECTED",
        ):
            conv_defects.append(
                DefectItem(
                    code=str(raw_def.get("code") or ""),
                    severity=str(raw_def.get("severity") or "HIGH"),  # type: ignore[arg-type]
                    category=str(raw_def.get("category") or "CONVERSION"),
                    message=str(raw_def.get("message") or ""),
                    layer_or_class=str(raw_def.get("layer_or_class") or ""),
                    entity_ids=list(raw_def.get("entity_ids") or []),
                    metrics=dict(raw_def.get("metrics") or {}),
                )
            )

    def _fmt_cal_label(raw_lbl: str, real_m: float) -> str:
        clean = str(raw_lbl or "").strip()
        if not clean:
            return f"CAL REF: {real_m:.2f} m"
        if f"{real_m:.2f}" in clean or f"{real_m:g} m" in clean.lower():
            return f"CAL REF: {clean}"
        return f"CAL REF: {clean} ({real_m:.2f} m)"

    def _collect_scope_anchors(scope_cfg: dict[str, Any], crop_poly: Polygon | None) -> list[dict[str, Any]]:
        if not is_pdf:
            return []
        raw_manual = scope_cfg.get("calibration_anchors") or mapping.get("calibration_anchors")
        if isinstance(raw_manual, list) and raw_manual:
            _, manual_ancs, _ = resolve_manual_calibration_anchors(raw_manual)
            return [
                {"p1_mm": a.p1_mm, "p2_mm": a.p2_mm, "label": _fmt_cal_label(a.label, a.real_length_m)}
                for a in manual_ancs
            ]
        # Buffer crop slightly (35 mm paper) so perimeter dimension chains just outside a plan crop still render as CAL REF!
        anchor_crop = crop_poly.buffer(35.0) if crop_poly is not None else None
        out_ancs: list[dict[str, Any]] = []
        for prec in pdf_pages_meta:
            cal = prec.get("calibration") or {}
            for a in cal.get("anchors") or []:
                p1 = a.get("p1_mm")
                p2 = a.get("p2_mm")
                if not (isinstance(p1, list) and len(p1) == 2 and isinstance(p2, list) and len(p2) == 2):
                    continue
                if anchor_crop is not None and not anchor_crop.intersects(Point((p1[0] + p2[0]) * 0.5, (p1[1] + p2[1]) * 0.5)):
                    continue
                out_ancs.append(
                    {
                        "p1_mm": p1,
                        "p2_mm": p2,
                        "label": _fmt_cal_label(str(a.get("label", "")), float(a.get("real_length_m", 0))),
                    }
                )
        return out_ancs[:4]

    def _run_dxf_scope(
        dispositions: dict[str, dict[str, Any]],
        crop_poly: Polygon | None,
        location_default: str,
        group_prefix: str,
        scope_proofs_dir: Path | None,
        row_seq_start: int,
        scope_unit_scale: float,
        scope_anchors: list[dict[str, Any]] | None = None,
    ) -> tuple[list[QTOGroupSummary], list[QTOEntityRow], list[DefectItem], int]:
        collinear_tol_raw = max(1e-4, 0.001 / scope_unit_scale)
        # True geometric clipping on region_bbox / view_id crop_poly (prevents boundary-straddling elements from leaking!)
        filtered_items: list[ExtractedGeomItem] = []
        for it in items:
            if crop_poly is None:
                filtered_items.append(it)
            elif it.geom is not None and crop_poly.intersects(it.geom):
                if crop_poly.contains(it.geom):
                    filtered_items.append(it)
                else:
                    try:
                        g_clip = it.geom.intersection(crop_poly)
                        if g_clip is not None and not g_clip.is_empty:
                            c_area = float(getattr(g_clip, "area", 0.0) or 0.0)
                            c_len = float(getattr(g_clip, "length", 0.0) or 0.0)
                            if (it.geom_kind in ("closed_poly", "hatch") and c_area > 1e-6) or (
                                it.geom_kind not in ("closed_poly", "hatch") and c_len > 1e-6
                            ):
                                filtered_items.append(
                                    ExtractedGeomItem(
                                        handle=it.handle,
                                        root_handle=it.root_handle,
                                        layer=it.layer,
                                        dxftype=it.dxftype,
                                        geom_kind=it.geom_kind,
                                        geom=g_clip,
                                        raw_length=c_len,
                                        raw_area=c_area,
                                        is_closed=it.is_closed,
                                        open_gap_raw=it.open_gap_raw,
                                    )
                                )
                    except Exception:
                        filtered_items.append(it)
        filtered_brefs = [
            br for br in block_refs
            if crop_poly is None or (br.geom is not None and crop_poly.intersects(br.geom))
        ]

        items_by_layer: dict[str, list[ExtractedGeomItem]] = defaultdict(list)
        for it in filtered_items:
            items_by_layer[it.layer].append(it)

        brefs_by_layer: dict[str, list[ExtractedGeomItem]] = defaultdict(list)
        for br in filtered_brefs:
            brefs_by_layer[br.layer].append(br)

        scheduled_openings: list[tuple[Point, str, float, float, str]] = []
        for br in filtered_brefs:
            bname = br.effective_block_name or br.block_name
            if bname in opening_schedule and isinstance(br.geom, Point):
                ocfg = opening_schedule[bname]
                w_m = float(ocfg.get("width_m", 0.0))
                h_m = float(ocfg.get("height_m", 0.0))
                if w_m > 0 and h_m > 0:
                    scheduled_openings.append((br.geom, bname, w_m, h_m, br.handle))

        # On PDF drawings, openings are marked via PDF_TEXT/PDF_OCR_TEXT tags near walls (not CAD INSERT blocks).
        # Exclude texts sitting inside schedule table bboxes to prevent double-counting the schedule legend itself!
        if is_pdf and opening_schedule:
            sched_boxes = [
                box(*[float(c) for c in s["bbox"]])
                for s in (inspection_dict.get("intelligence", {}).get("schedules") or [])
                if isinstance(s, dict) and isinstance(s.get("bbox"), list) and len(s["bbox"]) == 4
            ]
            open_lookup_ci = {str(k).strip().upper(): (str(k), v) for k, v in opening_schedule.items()}
            for t in texts:
                if not t.is_readable:
                    continue
                tok = t.text.strip().upper()
                if tok not in open_lookup_ci:
                    continue
                t_pt = Point(float(t.x), float(t.y))
                if crop_poly is not None and not crop_poly.intersects(t_pt):
                    continue
                if any(sb.contains(t_pt) for sb in sched_boxes):
                    continue
                orig_k, ocfg = open_lookup_ci[tok]
                w_m = float(ocfg.get("width_m", 0.0))
                h_m = float(ocfg.get("height_m", 0.0))
                if w_m > 0 and h_m > 0:
                    scheduled_openings.append((t_pt, orig_k, w_m, h_m, t.handle))

        quarantined: list[DefectItem] = []
        ledger_rows: list[QTOEntityRow] = []
        groups: list[QTOGroupSummary] = []
        deducted_geoms_by_group: dict[str, list[Any]] = defaultdict(list)
        measured_geoms_by_group: dict[str, list[Any]] = defaultdict(list)
        consumed_opening_handles: set[str] = set()
        row_seq = row_seq_start

        for lname, cfg in sorted(dispositions.items()):
            if not isinstance(cfg, dict) or str(cfg.get("status", "")).upper() != "MAPPED":
                continue

            mode = str(cfg["measurement_mode"]).strip()
            group_title = str(cfg.get("title") or lname)
            code = str(cfg.get("code") or "")
            discipline = str(cfg.get("discipline") or "General")
            location = str(cfg.get("location") or location_default)
            conf_tier, tol_pct = layer_conf_meta.get(lname, ("", None))
            default_dim_src = "Direct CAD Geometry"
            if is_pdf:
                if conf_tier == "RASTER_CALIBRATED" and tol_pct is not None:
                    default_dim_src = f"Calibrated PDF Scan (+/-{tol_pct:.1f}%)"
                elif conf_tier == "VECTOR_STYLE_CLUSTERED":
                    default_dim_src = "Direct PDF Vector Geometry (Style Cluster)"
                else:
                    default_dim_src = "Direct PDF Vector Geometry"
            dim_source = str(cfg.get("dimension_source") or default_dim_src)
            dec_source = str(
                cfg.get("decision_source")
                or ("AI Best-Practice (Delegated)" if approval_mode == "DELEGATED_BEST_PRACTICES" else "Engineer Confirmed (EITL)")
            )
            base_gkey = f"{code}_{lname}_{mode}".strip("_")
            group_key = f"{group_prefix}_{base_gkey}".strip("_") if group_prefix else base_gkey

            l_items = items_by_layer.get(lname, [])
            l_brefs = brefs_by_layer.get(lname, [])
            border_skipped = 0
            # On flattened PDF STYLE_* layers, automatically filter outer sheet-border/titleblock frame strokes
            # unless explicitly opted-in via include_sheet_border=true (prevents +200% border inflation!)
            if is_pdf and lname.startswith("STYLE_") and not bool(cfg.get("include_sheet_border", False)) and pdf_pages_meta:
                kept_items: list[ExtractedGeomItem] = []
                for it in l_items:
                    if it.geom is None or it.geom.is_empty:
                        continue
                    ib = it.geom.bounds
                    icx = (ib[0] + ib[2]) * 0.5
                    is_border = False
                    for pm in pdf_pages_meta:
                        px0 = float(pm.get("x_offset_mm", 0.0))
                        pw = float(pm.get("paper_width_mm", 0.0))
                        ph = float(pm.get("paper_height_mm", 0.0))
                        if pw <= 0 or ph <= 0 or not (px0 - 2.0 <= icx <= px0 + pw + 2.0):
                            continue
                        bw_i, bh_i = ib[2] - ib[0], ib[3] - ib[1]
                        if it.geom_kind == "closed_poly" and it.raw_area >= 0.60 * pw * ph:
                            is_border = True
                        elif it.geom.geom_type == "LineString" and len(it.geom.coords) == 2:
                            near_tb = (ib[1] <= ph * 0.14 or ib[3] >= ph * 0.88)
                            near_lr = ((ib[0] - px0) <= pw * 0.12 or (ib[2] - px0) >= pw * 0.88)
                            if (bw_i >= 0.78 * pw and bh_i <= 1.0 and near_tb) or (bh_i >= 0.78 * ph and bw_i <= 1.0 and near_lr):
                                is_border = True
                        break
                    if is_border:
                        border_skipped += 1
                    else:
                        kept_items.append(it)
                l_items = kept_items
            group_rows: list[QTOEntityRow] = []
            unit_str = "m"

            for acis in [x for x in l_items if x.geom_kind == "acis_solid"]:
                quarantined.append(
                    DefectItem(
                        code="QUARANTINED_ACIS_3DSOLID",
                        severity="HIGH",
                        category="3D_SOLID",
                        message=f"ACIS 3DSOLID #{acis.root_handle} on '{lname}' quarantined (requires IFC export or CAD explode).",
                        layer_or_class=lname,
                        entity_ids=[acis.root_handle],
                    )
                )

            if mode == "block_count":
                unit_str = "No."
                target_blocks = cfg.get("block_filter")
                for br in l_brefs:
                    bname = br.effective_block_name or br.block_name
                    if target_blocks and bname not in target_blocks:
                        continue
                    raw_b = list(br.geom.bounds) if br.geom else [0.0, 0.0, 0.0, 0.0]
                    if br.geom is not None:
                        measured_geoms_by_group[group_key].append(br.geom)
                    group_rows.append(
                        QTOEntityRow(
                            row_id=f"R{row_seq:04d}",
                            group_key=group_key,
                            group_title=group_title,
                            code=code,
                            discipline=discipline,
                            location_storey=location,
                            grid_ref=locate_on_grid(grid_sys, raw_b),
                            room_ref=_find_room(br.geom),
                            layer_or_class=lname,
                            entity_handle_or_id=br.handle,
                            entity_type=f"BLOCK:{bname}",
                            measurement_mode=mode,
                            count=1.0,
                            length_m=0.0,
                            width_or_thk_m=0.0,
                            height_m=0.0,
                            gross_qty=1.0,
                            deduction_qty=0.0,
                            net_qty=1.0,
                            unit=unit_str,
                            dimension_source=dim_source,
                            decision_source=dec_source,
                            bbox_m=_bbox_m(br.geom, scope_unit_scale),
                            notes=f"Dynamic/Block: {bname}",
                        )
                    )
                    row_seq += 1

            elif mode == "entity_count":
                unit_str = "No."
                count_targets = list(l_items) + list(l_brefs)
                for it in count_targets:
                    if it.geom is None or it.geom.is_empty:
                        continue
                    raw_b = list(it.geom.bounds)
                    measured_geoms_by_group[group_key].append(it.geom)
                    group_rows.append(
                        QTOEntityRow(
                            row_id=f"R{row_seq:04d}",
                            group_key=group_key,
                            group_title=group_title,
                            code=code,
                            discipline=discipline,
                            location_storey=location,
                            grid_ref=locate_on_grid(grid_sys, raw_b),
                            room_ref=_find_room(it.geom),
                            layer_or_class=lname,
                            entity_handle_or_id=it.root_handle,
                            entity_type=it.dxftype,
                            measurement_mode=mode,
                            count=1.0,
                            length_m=0.0,
                            width_or_thk_m=0.0,
                            height_m=0.0,
                            gross_qty=1.0,
                            deduction_qty=0.0,
                            net_qty=1.0,
                            unit=unit_str,
                            dimension_source=dim_source,
                            decision_source=dec_source,
                            bbox_m=_bbox_m(it.geom, scope_unit_scale),
                            notes=f"Entity count ({it.dxftype})",
                        )
                    )
                    row_seq += 1

            elif mode in ("raw_length", "paired_centerline_length", "vertical_wall_area"):
                line_candidates = [x for x in l_items if x.geom_kind in ("curve_or_line", "open_poly", "closed_poly")]
                ov = analyze_and_deduplicate_lines(line_candidates, collinear_tol=collinear_tol_raw)
                if ov.overlap_excess_length > collinear_tol_raw * 5 and dedup_overlaps:
                    quarantined.append(
                        DefectItem(
                            code="DEDUPLICATED_OVERLAPPING_SEGMENTS",
                            severity="MEDIUM",
                            category="DUPLICATE_GEOMETRY",
                            message=f"Removed {ov.overlap_excess_length * scope_unit_scale:.3f} m of duplicate collinear overlap on '{lname}'.",
                            layer_or_class=lname,
                            entity_ids=ov.overlapping_handles[:30],
                        )
                    )

                if mode == "raw_length":
                    unit_str = "m"
                    if dedup_overlaps and ov.overlap_excess_length > collinear_tol_raw * 5:
                        for seg_idx, seg in enumerate(ov.merged_segments, start=1):
                            len_m = round(seg.length * scope_unit_scale, 4)
                            if len_m <= 1e-5:
                                continue
                            measured_geoms_by_group[group_key].append(seg)
                            raw_b = list(seg.bounds)
                            group_rows.append(
                                QTOEntityRow(
                                    row_id=f"R{row_seq:04d}",
                                    group_key=group_key,
                                    group_title=group_title,
                                    code=code,
                                    discipline=discipline,
                                    location_storey=location,
                                    grid_ref=locate_on_grid(grid_sys, raw_b),
                                    room_ref=_find_room(seg),
                                    layer_or_class=lname,
                                    entity_handle_or_id=f"MERGED_{seg_idx}",
                                    entity_type="DEDUP_SEGMENT",
                                    measurement_mode=mode,
                                    count=1.0,
                                    length_m=len_m,
                                    width_or_thk_m=0.0,
                                    height_m=0.0,
                                    gross_qty=len_m,
                                    deduction_qty=0.0,
                                    net_qty=len_m,
                                    unit=unit_str,
                                    dimension_source=dim_source,
                                    decision_source=dec_source,
                                    bbox_m=_bbox_m(seg, scope_unit_scale),
                                )
                            )
                            row_seq += 1
                    else:
                        for it in line_candidates:
                            len_m = round(it.raw_length * scope_unit_scale, 4)
                            if len_m <= 1e-5:
                                continue
                            if it.geom is not None:
                                measured_geoms_by_group[group_key].append(it.geom)
                            raw_b = list(it.geom.bounds) if it.geom else [0.0] * 4
                            group_rows.append(
                                QTOEntityRow(
                                    row_id=f"R{row_seq:04d}",
                                    group_key=group_key,
                                    group_title=group_title,
                                    code=code,
                                    discipline=discipline,
                                    location_storey=location,
                                    grid_ref=locate_on_grid(grid_sys, raw_b),
                                    room_ref=_find_room(it.geom),
                                    layer_or_class=lname,
                                    entity_handle_or_id=it.root_handle,
                                    entity_type=it.dxftype,
                                    measurement_mode=mode,
                                    count=1.0,
                                    length_m=len_m,
                                    width_or_thk_m=0.0,
                                    height_m=0.0,
                                    gross_qty=len_m,
                                    deduction_qty=0.0,
                                    net_qty=len_m,
                                    unit=unit_str,
                                    dimension_source=dim_source,
                                    decision_source=dec_source,
                                    bbox_m=_bbox_m(it.geom, scope_unit_scale),
                                )
                            )
                            row_seq += 1

                elif mode in ("paired_centerline_length", "vertical_wall_area"):
                    min_thk_m = float(cfg.get("min_wall_thickness_m", 0.06))
                    max_thk_m = float(cfg.get("max_wall_thickness_m", 0.85))
                    use_pairing = bool(cfg.get("double_line_wall", True))
                    paired_only = bool(cfg.get("paired_only", False))

                    paired_cl_m = 0.0
                    unpaired_cl_m = 0.0
                    if use_pairing:
                        pw, _ov_topo, base_segs = compute_paired_wall_centerlines_from_items(
                            line_candidates,
                            min_thickness_raw=min_thk_m / scope_unit_scale,
                            max_thickness_raw=max_thk_m / scope_unit_scale,
                            collinear_tol=collinear_tol_raw,
                            dedup_overlaps=dedup_overlaps,
                        )
                        wall_geoms = list(base_segs) if base_segs else [it.geom for it in line_candidates if it.geom is not None]
                        paired_cl_m = round(pw.paired_segments_length * scope_unit_scale, 4)
                        unpaired_cl_m = round(pw.unpaired_segments_length * scope_unit_scale, 4)
                        eff_len_m = paired_cl_m if paired_only else round(pw.centerline_length * scope_unit_scale, 4)
                        if paired_only and pw.paired_geoms:
                            wall_geoms = list(pw.paired_geoms)
                        thk_m = (
                            round(pw.detected_thicknesses[0] * scope_unit_scale, 3)
                            if pw.detected_thicknesses
                            else round(float(cfg.get("thickness_m", 0.0) or 0.0), 3)
                        )
                    else:
                        base_segs = ov.merged_segments if dedup_overlaps else [
                            LineString(it.geom.coords) for it in line_candidates if isinstance(it.geom, LineString)
                        ]
                        wall_geoms = list(base_segs) if base_segs else [it.geom for it in line_candidates if it.geom is not None]
                        eff_len_m = round(sum(s.length for s in base_segs) * scope_unit_scale, 4)
                        thk_m = round(float(cfg.get("thickness_m", 0.0) or 0.0), 3)

                    measured_geoms_by_group[group_key].extend(wall_geoms)
                    bridged_dashes_n = pw.bridged_dash_segments if use_pairing else 0
                    bridged_gap_m = round(pw.bridged_gap_length * scope_unit_scale, 3) if use_pairing else 0.0

                    # Geometric gapped-wall opening check (prevents double-deducting doors/windows on walls already
                    # physically broken at jambs in CAD/PDF floor plans!). An opening is only deducted when continuous
                    # measured wall geometry spans across BOTH sides of the opening tag, unless force_opening_deduction=True.
                    force_op_ded = bool(cfg.get("force_opening_deduction", False))
                    active_op_segs = [g for g in wall_geoms if isinstance(g, LineString) and not g.is_empty] or base_segs
                    wall_band_raw = max((thk_m * 1.6) / scope_unit_scale, 0.38 / scope_unit_scale) if thk_m > 0 else (0.50 / scope_unit_scale)

                    def _opening_bridged_by_wall(
                        op_pt: Point,
                        w_m: float,
                        snap_r: float,
                        *,
                        _segs: list[LineString] = active_op_segs,
                        _force: bool = force_op_ded,
                        _band_raw: float = wall_band_raw,
                        _unit_scale: float = scope_unit_scale,
                    ) -> bool:
                        if _force:
                            return True
                        w_raw = w_m / _unit_scale
                        best_d = float("inf")
                        cand_edges: list[tuple[float, float, float, float]] = []  # (dist, d_perp, t_proj, elen)
                        for s in _segs:
                            sd = s.distance(op_pt)
                            if sd > snap_r:
                                continue
                            best_d = min(best_d, sd)
                            coords = list(s.coords)
                            for k in range(len(coords) - 1):
                                a, b = coords[k], coords[k + 1]
                                dx, dy = b[0] - a[0], b[1] - a[1]
                                elen = math.hypot(dx, dy)
                                if elen < 1e-6:
                                    continue
                                t_proj = ((op_pt.x - a[0]) * dx + (op_pt.y - a[1]) * dy) / elen
                                d_perp = abs((op_pt.x - a[0]) * (-dy) + (op_pt.y - a[1]) * dx) / elen
                                # Exact point-to-segment distance
                                t_cl = max(0.0, min(elen, t_proj))
                                ed = math.hypot(op_pt.x - (a[0] + (t_cl / elen) * dx), op_pt.y - (a[1] + (t_cl / elen) * dy))
                                cand_edges.append((ed, d_perp, t_proj, elen))
                        if not cand_edges or best_d > snap_r:
                            return False
                        # Check ONLY edges near the closest wall face (prevents a nearby perpendicular return wall
                        # from falsely matching a tag sitting inside an open doorway gap!)
                        near_tol = best_d * 1.30 + (0.08 / _unit_scale)
                        for ed, d_perp, t_proj, elen in cand_edges:
                            if ed > near_tol or d_perp > min(snap_r, _band_raw):
                                continue
                            margin = min(0.22 * w_raw, 0.25 * elen)
                            if elen >= max(0.35 * w_raw, 1e-4) and margin <= t_proj <= (elen - margin):
                                return True
                        return False

                    if mode == "paired_centerline_length":
                        unit_str = "m"
                        ded_len_m = 0.0
                        skipped_gapped_openings = 0
                        snap_r_raw = float(cfg.get("opening_snap_radius_m", 0.60)) / scope_unit_scale
                        for op_pt, _, w_m, _, op_h in scheduled_openings:
                            if op_h in consumed_opening_handles:
                                continue
                            if any(s.distance(op_pt) <= snap_r_raw for s in active_op_segs):
                                consumed_opening_handles.add(op_h)
                                if _opening_bridged_by_wall(op_pt, w_m, snap_r_raw):
                                    ded_len_m += w_m
                                    deducted_geoms_by_group[group_key].append(op_pt)
                                else:
                                    skipped_gapped_openings += 1
                        net_l = max(0.0, round(eff_len_m - ded_len_m, 4))
                        all_b = [it.geom.bounds for it in line_candidates if it.geom]
                        agg_raw_b = [
                            min(b[0] for b in all_b), min(b[1] for b in all_b),
                            max(b[2] for b in all_b), max(b[3] for b in all_b),
                        ] if all_b else [0.0] * 4
                        sample_handles = ",".join(it.root_handle for it in line_candidates[:5])
                        group_rows.append(
                            QTOEntityRow(
                                row_id=f"R{row_seq:04d}",
                                group_key=group_key,
                                group_title=group_title,
                                code=code,
                                discipline=discipline,
                                location_storey=location,
                                grid_ref=locate_on_grid(grid_sys, agg_raw_b),
                                room_ref="",
                                layer_or_class=lname,
                                entity_handle_or_id=sample_handles or lname,
                                entity_type="PAIRED_WALL_CENTERLINE" if use_pairing else "SINGLE_LINE_LENGTH",
                                measurement_mode=mode,
                                count=1.0,
                                length_m=eff_len_m,
                                width_or_thk_m=thk_m,
                                height_m=0.0,
                                gross_qty=eff_len_m,
                                deduction_qty=round(ded_len_m, 4),
                                net_qty=net_l,
                                unit=unit_str,
                                dimension_source=dim_source,
                                decision_source=dec_source,
                                bbox_m=[round(v * scope_unit_scale, 4) for v in agg_raw_b],
                                notes=(
                                    f"Paired CL={paired_cl_m:.2f} m"
                                    + (
                                        f" (unpaired {unpaired_cl_m:.2f} m excluded)"
                                        if paired_only and unpaired_cl_m > 0.01
                                        else (f", Unpaired={unpaired_cl_m:.2f} m" if unpaired_cl_m > 0.01 else "")
                                    )
                                    + (f"; bridged {bridged_dashes_n} dashed segments (+{bridged_gap_m:.2f} m)" if bridged_dashes_n else "")
                                    + (f"; {skipped_gapped_openings} openings skipped (wall already gapped)" if skipped_gapped_openings else "")
                                    + (f"; {border_skipped} sheet-border strokes filtered" if border_skipped else "")
                                    if use_pairing
                                    else (
                                        f"Single-line elements ({len(line_candidates)} segments)"
                                        + (f"; {skipped_gapped_openings} openings skipped (wall already gapped)" if skipped_gapped_openings else "")
                                        + (f"; {border_skipped} sheet-border strokes filtered" if border_skipped else "")
                                    )
                                ),
                            )
                        )
                        row_seq += 1
                    else:
                        unit_str = "m2"
                        h_m = float(cfg["height_m"])
                        gross_area = round(eff_len_m * h_m, 4)
                        min_ded_area = float(mom_rules.get("min_wall_opening_deduction_m2", 0.0))
                        snap_r_raw = float(cfg.get("opening_snap_radius_m", 0.60)) / scope_unit_scale
                        ded_area = 0.0
                        skipped_small_openings = 0
                        skipped_gapped_openings = 0

                        for op_pt, _, w_m, oh_m, op_h in scheduled_openings:
                            if op_h in consumed_opening_handles:
                                continue
                            if any(s.distance(op_pt) <= snap_r_raw for s in active_op_segs):
                                consumed_opening_handles.add(op_h)
                                if not _opening_bridged_by_wall(op_pt, w_m, snap_r_raw):
                                    skipped_gapped_openings += 1
                                    continue
                                op_area = round(w_m * min(oh_m, h_m), 4)
                                if op_area >= min_ded_area:
                                    ded_area += op_area
                                    deducted_geoms_by_group[group_key].append(op_pt)
                                else:
                                    skipped_small_openings += 1

                        net_area = max(0.0, round(gross_area - ded_area, 4))
                        all_b = [it.geom.bounds for it in line_candidates if it.geom]
                        agg_raw_b = [
                            min(b[0] for b in all_b), min(b[1] for b in all_b),
                            max(b[2] for b in all_b), max(b[3] for b in all_b),
                        ] if all_b else [0.0] * 4
                        sample_handles = ",".join(it.root_handle for it in line_candidates[:5])
                        note_parts = [f"MOM={mom_rules['code']} (min opening>={min_ded_area}m2)"]
                        if skipped_small_openings:
                            note_parts.append(f"{skipped_small_openings} openings < threshold not deducted")
                        if skipped_gapped_openings:
                            note_parts.append(f"{skipped_gapped_openings} openings skipped (wall already gapped)")
                        if bridged_dashes_n:
                            note_parts.append(f"bridged {bridged_dashes_n} dashed segments (+{bridged_gap_m:.2f} m)")
                        group_rows.append(
                            QTOEntityRow(
                                row_id=f"R{row_seq:04d}",
                                group_key=group_key,
                                group_title=group_title,
                                code=code,
                                discipline=discipline,
                                location_storey=location,
                                grid_ref=locate_on_grid(grid_sys, agg_raw_b),
                                room_ref="",
                                layer_or_class=lname,
                                entity_handle_or_id=sample_handles or lname,
                                entity_type="WALL_ELEVATION_EXTRUSION",
                                measurement_mode=mode,
                                count=1.0,
                                length_m=eff_len_m,
                                width_or_thk_m=thk_m,
                                height_m=h_m,
                                gross_qty=gross_area,
                                deduction_qty=round(ded_area, 4),
                                net_qty=net_area,
                                unit=unit_str,
                                dimension_source=dim_source,
                                decision_source=dec_source,
                                bbox_m=[round(v * scope_unit_scale, 4) for v in agg_raw_b],
                                notes="; ".join(note_parts),
                            )
                        )
                        row_seq += 1

            elif mode in ("closed_polygon_area", "hatch_area", "volume_extruded"):
                is_vol = mode == "volume_extruded"
                unit_str = "m3" if is_vol else "m2"
                h_m = float(cfg.get("height_m", 0.0) or 0.0) if is_vol else 0.0

                closed_polys = [x for x in l_items if x.geom_kind == "closed_poly"]
                open_polys = [x for x in l_items if x.geom_kind == "open_poly"]
                hatches = [x for x in l_items if x.geom_kind == "hatch"]

                healed_polys: list[ExtractedGeomItem] = []
                for op in open_polys:
                    gap_m = op.open_gap_raw * scope_unit_scale
                    if 0 < gap_m <= snap_gap_tol_m and isinstance(op.geom, LineString) and len(op.geom.coords) >= 3:
                        ring = list(op.geom.coords) + [op.geom.coords[0]]
                        poly = Polygon(ring)
                        if not poly.is_valid:
                            poly = poly.buffer(0)
                        if not poly.is_empty and poly.area > 1e-9:
                            healed_polys.append(
                                ExtractedGeomItem(
                                    handle=op.handle,
                                    root_handle=op.root_handle,
                                    layer=op.layer,
                                    dxftype=f"{op.dxftype}_HEALED",
                                    geom_kind="closed_poly",
                                    geom=poly,
                                    raw_length=poly.length,
                                    raw_area=poly.area,
                                    is_closed=True,
                                )
                            )
                            continue
                    if op.open_gap_raw > 0:
                        quarantined.append(
                            DefectItem(
                                code="QUARANTINED_OPEN_POLYLINE",
                                severity="HIGH",
                                category="GEOMETRY_CLOSURE",
                                message=(
                                    f"Open polyline #{op.root_handle} on '{lname}' quarantined "
                                    f"(gap {gap_m*1000:.1f} mm > authorized tolerance {snap_gap_tol_m*1000:.1f} mm)."
                                ),
                                layer_or_class=lname,
                                entity_ids=[op.root_handle],
                                metrics={"gap_m": round(gap_m, 5)},
                            )
                        )

                if mode == "hatch_area":
                    target_area_items = hatches
                else:
                    target_area_items = closed_polys + healed_polys
                    if not target_area_items and hatches:
                        target_area_items = hatches
                    elif target_area_items and hatches:
                        dups = detect_hatch_boundary_duplicates(hatches, target_area_items)
                        dup_hatch_handles = {d[0] for d in dups}
                        non_dup_hatches = [h for h in hatches if h.root_handle not in dup_hatch_handles]
                        target_area_items.extend(non_dup_hatches)

                # Conservation-of-Area Overlapping Polygon Decomposition (default ON; opt-out via deduplicate_polygon_overlaps=false)
                dedup_poly_ov = bool(cfg.get("deduplicate_polygon_overlaps", mapping.get("deduplicate_polygon_overlaps", True)))
                if dedup_poly_ov and len(target_area_items) >= 2:
                    decomposed = decompose_overlapping_polygons(target_area_items, precedence=str(cfg.get("overlap_precedence", "compact_first")))
                else:
                    decomposed = [(it, it.geom, None, 0.0, []) for it in target_area_items]

                total_poly_overlap_m2 = 0.0
                overlap_peer_handles: list[str] = []
                for it, net_geom, ded_geom, ded_area_raw, peers in decomposed:
                    area_m2 = round(it.raw_area * (scope_unit_scale ** 2), 4)
                    ded_area_m2 = round(ded_area_raw * (scope_unit_scale ** 2), 4)
                    perim_m = round(it.raw_length * scope_unit_scale, 4)
                    if area_m2 <= 1e-6:
                        continue
                    if net_geom is not None and not net_geom.is_empty:
                        measured_geoms_by_group[group_key].append(net_geom)
                    elif it.geom is not None:
                        measured_geoms_by_group[group_key].append(it.geom)
                    if ded_geom is not None and ded_area_m2 > 1e-6:
                        deducted_geoms_by_group[group_key].append(ded_geom)
                        total_poly_overlap_m2 += ded_area_m2
                        overlap_peer_handles.append(it.root_handle)
                    gross_q = round(area_m2 * h_m, 4) if is_vol else area_m2
                    ded_q = round(ded_area_m2 * h_m, 4) if is_vol else ded_area_m2
                    net_q = max(0.0, round(gross_q - ded_q, 4))
                    raw_b = list(it.geom.bounds) if it.geom else [0.0] * 4
                    base_note = f"Area={area_m2:.3f} m2, Perim={perim_m:.2f} m" if is_vol else f"Perim={perim_m:.2f} m"
                    if ded_area_m2 > 1e-5:
                        peer_str = ",".join(f"#{p}" for p in peers[:3])
                        base_note += f"; Overlap deducted={ded_area_m2:.3f} m2" + (f" vs {peer_str}" if peer_str else "")
                    group_rows.append(
                        QTOEntityRow(
                            row_id=f"R{row_seq:04d}",
                            group_key=group_key,
                            group_title=group_title,
                            code=code,
                            discipline=discipline,
                            location_storey=location,
                            grid_ref=locate_on_grid(grid_sys, raw_b),
                            room_ref=_find_room(it.geom),
                            layer_or_class=lname,
                            entity_handle_or_id=it.root_handle,
                            entity_type=it.dxftype,
                            measurement_mode=mode,
                            count=1.0,
                            length_m=perim_m if not is_vol else round(math.sqrt(area_m2), 4),
                            width_or_thk_m=round(area_m2, 4) if is_vol else 0.0,
                            height_m=h_m,
                            gross_qty=gross_q,
                            deduction_qty=ded_q,
                            net_qty=net_q,
                            unit=unit_str,
                            dimension_source=dim_source,
                            decision_source=dec_source,
                            bbox_m=_bbox_m(it.geom, scope_unit_scale),
                            notes=base_note,
                        )
                    )
                    row_seq += 1
                if total_poly_overlap_m2 > 1e-4:
                    quarantined.append(
                        DefectItem(
                            code="OVERLAPPING_POLYGONS_DEDUCTED",
                            severity="MEDIUM",
                            category="DUPLICATE_GEOMETRY",
                            message=(
                                f"Layer '{lname}' had {total_poly_overlap_m2:.3f} m2 of overlapping closed polygon joints "
                                f"across {len(overlap_peer_handles)} entities; automatically deducted so net sum equals exact geometric union."
                            ),
                            layer_or_class=lname,
                            entity_ids=overlap_peer_handles[:20],
                            metrics={"overlap_deducted_m2": round(total_poly_overlap_m2, 4)},
                        )
                    )
            else:
                raise EITLGateError(
                    "E_EITL_GATE_LOCKED",
                    f"Unsupported measurement_mode '{mode}' on layer '{lname}'. Valid CAD/PDF modes: {sorted(VALID_CAD_MEASUREMENT_MODES)}.",
                    [f"Unsupported measurement_mode '{mode}' on layer '{lname}'."],
                )

            if group_rows:
                ledger_rows.extend(group_rows)
                groups.append(
                    QTOGroupSummary(
                        group_key=group_key,
                        code=code,
                        title=group_title,
                        discipline=discipline,
                        location_storey=location,
                        layer_or_class=lname,
                        measurement_mode=mode,
                        unit=unit_str,
                        item_count=len(group_rows),
                        gross_total=round(sum(r.gross_qty for r in group_rows), 4),
                        deduction_total=round(sum(r.deduction_qty for r in group_rows), 4),
                        net_total=round(sum(r.net_qty for r in group_rows), 4),
                        dimension_source=dim_source,
                        decision_source=dec_source,
                    )
                )

        groups.sort(key=lambda g: (_discipline_sort_rank(g.discipline), g.code, g.title))
        if scope_proofs_dir is not None and groups:
            render_dxf_quantity_proofs(
                all_items=filtered_items + filtered_brefs,
                groups=groups,
                ledger_rows=ledger_rows,
                unit_scale_to_m=scope_unit_scale,
                out_dir=scope_proofs_dir,
                proof_mode=proof_mode,
                deducted_geoms_by_group=deducted_geoms_by_group,
                measured_geoms_by_group=measured_geoms_by_group,
                license_info=license_info,
                pdf_backdrop_pages=pdf_backdrop_pages if is_pdf else None,
                calibration_anchors=scope_anchors,
            )
        return groups, ledger_rows, quarantined, row_seq

    raw_plans = mapping.get("plans")
    if isinstance(raw_plans, list) and len(raw_plans) > 0:
        all_groups: list[QTOGroupSummary] = []
        all_rows: list[QTOEntityRow] = []
        all_quarantined: list[DefectItem] = list(conv_defects)
        plan_sections: list[QTOPlanSection] = []
        all_excluded: set[str] = set(excluded_layers)
        all_deferred: set[str] = set(deferred_layers)
        all_mapped_any: set[str] = set()
        use_subdirs = len(raw_plans) >= 2
        row_seq = 1

        for idx, p_cfg in enumerate(raw_plans, start=1):
            plan_id = str(p_cfg.get("plan_id") or f"PLAN_{idx:02d}").strip()
            plan_title = str(p_cfg.get("title") or plan_id).strip()
            tab_name = str(p_cfg.get("tab_name") or plan_title).strip()
            floor_mult = float(p_cfg.get("floor_multiplier", 1.0) or 1.0)
            p_scale = float(p_cfg.get("unit_scale_to_m") or unit_scale)
            p_crop, _, p_bbox, p_vid = _resolve_plan_crop_info(p_cfg, views)
            p_disps_raw = p_cfg.get("dispositions") or {}
            eff_disps = {**base_disps, **p_disps_raw}

            p_mapped = {k for k, v in eff_disps.items() if isinstance(v, dict) and str(v.get("status", "")).upper() == "MAPPED"}
            p_excl = sorted(k for k, v in eff_disps.items() if isinstance(v, dict) and str(v.get("status", "")).upper() == "EXCLUDED")
            p_def = sorted(k for k, v in eff_disps.items() if isinstance(v, dict) and str(v.get("status", "")).upper() == "DEFERRED")
            all_mapped_any.update(p_mapped)
            all_excluded.update(p_excl)
            all_deferred.update(p_def)

            proof_subdir = _safe_plan_folder_name(idx, plan_id, plan_title) if use_subdirs else ""
            scope_proofs_dir = (proofs_dir / proof_subdir) if (proofs_dir is not None and proof_subdir) else proofs_dir
            g_prefix = _safe_plan_folder_name(idx, plan_id, plan_title) if use_subdirs else ""
            p_anchors = _collect_scope_anchors(p_cfg, p_crop)

            p_groups, p_rows, p_quar, row_seq = _run_dxf_scope(
                dispositions=eff_disps,
                crop_poly=p_crop,
                location_default=plan_title,
                group_prefix=g_prefix,
                scope_proofs_dir=scope_proofs_dir,
                row_seq_start=row_seq,
                scope_unit_scale=p_scale,
                scope_anchors=p_anchors,
            )
            all_groups.extend(p_groups)
            all_rows.extend(p_rows)
            all_quarantined.extend(p_quar)
            plan_sections.append(
                QTOPlanSection(
                    plan_id=plan_id,
                    title=plan_title,
                    tab_name=tab_name,
                    proof_subdir=proof_subdir,
                    floor_multiplier=floor_mult,
                    view_id=p_vid,
                    region_bbox=p_bbox,
                    unit_scale_to_m=p_scale,
                    groups=p_groups,
                    ledger_rows=p_rows,
                    quarantined_defects=p_quar,
                    excluded_layers=p_excl,
                    deferred_layers=p_def,
                )
            )

        return QTOResult(
            calculation_id=f"CALC-{uuid.uuid4().hex[:12].upper()}",
            source_files=inspection_dict.get("source_files", []),
            source_sha256=str(inspection_dict["source_sha256"]),
            inspection_sha256=compute_inspection_hash(inspection_dict),
            mom_standard=mom_rules["code"],
            mom_rules_applied=mom_rules,
            coding_system=coding_system,
            approval_mode=approval_mode,  # type: ignore[arg-type]
            unit_scale_to_m=unit_scale,
            groups=all_groups,
            ledger_rows=all_rows,
            quarantined_defects=all_quarantined,
            excluded_layers=sorted(all_excluded - all_mapped_any),
            deferred_layers=sorted(all_deferred - all_mapped_any),
            audit_metadata={
                "snap_gap_tolerance_m": snap_gap_tol_m,
                "deduplicate_collinear_overlaps": dedup_overlaps,
                "visual_proof_mode": proof_mode,
                "multi_plan_count": len(plan_sections),
                "source_format": inspection_dict.get("source_format", ""),
            },
            plan_sections=plan_sections if len(plan_sections) >= 2 else [],
        )

    crop_poly, _, _, _ = _resolve_plan_crop_info(mapping, views)
    top_anchors = _collect_scope_anchors(mapping, crop_poly)
    groups, ledger_rows, scope_quar, _ = _run_dxf_scope(
        dispositions=base_disps,
        crop_poly=crop_poly,
        location_default="Main Level",
        group_prefix="",
        scope_proofs_dir=proofs_dir,
        row_seq_start=1,
        scope_unit_scale=unit_scale,
        scope_anchors=top_anchors,
    )
    quarantined = list(conv_defects) + scope_quar

    return QTOResult(
        calculation_id=f"CALC-{uuid.uuid4().hex[:12].upper()}",
        source_files=inspection_dict.get("source_files", []),
        source_sha256=str(inspection_dict["source_sha256"]),
        inspection_sha256=compute_inspection_hash(inspection_dict),
        mom_standard=mom_rules["code"],
        mom_rules_applied=mom_rules,
        coding_system=coding_system,
        approval_mode=approval_mode,  # type: ignore[arg-type]
        unit_scale_to_m=unit_scale,
        groups=groups,
        ledger_rows=ledger_rows,
        quarantined_defects=quarantined,
        excluded_layers=excluded_layers,
        deferred_layers=deferred_layers,
        audit_metadata={
            "snap_gap_tolerance_m": snap_gap_tol_m,
            "deduplicate_collinear_overlaps": dedup_overlaps,
            "visual_proof_mode": proof_mode,
        },
    )


def _calculate_ifc(
    adapter: IFCAdapter,
    inspection_dict: dict[str, Any],
    mapping: dict[str, Any],
    mom_rules: dict[str, Any],
    coding_system: str,
    approval_mode: str,
    excluded_layers: list[str],
    deferred_layers: list[str],
    proofs_dir: Path | None,
    proof_mode: VisualProofMode,
    license_info: LicenseInfo | None = None,
) -> QTOResult:
    elements = adapter.extract_elements()
    dispositions: dict[str, dict[str, Any]] = mapping["dispositions"]

    seen_gids: set[str] = set()
    unique_elements = []
    quarantined: list[DefectItem] = []
    for el in elements:
        if el.global_id in seen_gids:
            quarantined.append(
                DefectItem(
                    code="QUARANTINED_DUPLICATE_GLOBALID",
                    severity="HIGH",
                    category="FEDERATION_DUPLICATE",
                    message=f"Duplicate IFC GlobalId '{el.global_id}' in '{el.source_file}' quarantined to prevent double-counting.",
                    layer_or_class=el.class_type_key,
                    entity_ids=[el.global_id],
                )
            )
            continue
        seen_gids.add(el.global_id)
        unique_elements.append(el)

    by_class_key: dict[str, list[Any]] = defaultdict(list)
    for el in unique_elements:
        by_class_key[el.class_type_key].append(el)

    ledger_rows: list[QTOEntityRow] = []
    groups: list[QTOGroupSummary] = []
    row_seq = 1

    for ckey, cfg in sorted(dispositions.items()):
        if str(cfg.get("status", "")).upper() != "MAPPED":
            continue
        mode = str(cfg["measurement_mode"]).strip()
        base_title = str(cfg.get("title") or ckey)
        code = str(cfg.get("code") or "")
        discipline = str(cfg.get("discipline") or "BIM")
        dec_source = str(
            cfg.get("decision_source")
            or ("AI Best-Practice (Delegated)" if approval_mode == "DELEGATED_BEST_PRACTICES" else "Engineer Confirmed (EITL)")
        )

        cls_els = by_class_key.get(ckey, [])
        if not cls_els:
            continue

        by_storey: dict[str, list[Any]] = defaultdict(list)
        for el in cls_els:
            by_storey[el.storey].append(el)

        for st_name, st_els in sorted(by_storey.items()):
            group_key = f"{code}_{ckey}_{st_name}_{mode}".strip("_")
            group_title = f"{base_title} - {st_name}"
            group_rows: list[QTOEntityRow] = []
            unit_str = "No."

            for el in st_els:
                if mode == "ifc_net_volume":
                    unit_str = "m3"
                    if not el.has_geometry or el.net_volume_m3 <= 1e-6:
                        quarantined.append(
                            DefectItem(
                                code="QUARANTINED_ZERO_VOLUME_IFC",
                                severity="MEDIUM",
                                category="GEOMETRY",
                                message=f"IFC element {el.global_id} ({ckey}) has zero 3D mesh volume.",
                                layer_or_class=ckey,
                                entity_ids=[el.global_id],
                            )
                        )
                        continue
                    net_q = round(el.net_volume_m3, 4)
                    gross_pset = float(el.qto_pset_values.get("GrossVolume", 0.0) or 0.0)
                    gross_q = round(gross_pset, 4) if (gross_pset >= net_q and gross_pset < net_q * 5.0) else net_q
                    ded_q = round(max(0.0, gross_q - net_q), 4)
                elif mode == "ifc_net_area":
                    unit_str = "m2"
                    if not el.has_geometry or el.net_area_m2 <= 1e-6:
                        continue
                    net_q = round(el.net_area_m2, 4)
                    gross_pset = float(
                        el.qto_pset_values.get("GrossSideArea")
                        or el.qto_pset_values.get("GrossArea")
                        or el.qto_pset_values.get("GrossFloorArea")
                        or 0.0
                    )
                    gross_q = round(gross_pset, 4) if (gross_pset >= net_q and gross_pset < net_q * 5.0) else net_q
                    ded_q = round(max(0.0, gross_q - net_q), 4)
                elif mode == "ifc_length":
                    unit_str = "m"
                    net_q = round(el.length_m, 4)
                    if net_q <= 1e-5:
                        continue
                    gross_q = net_q
                    ded_q = 0.0
                else:
                    unit_str = "No."
                    net_q = 1.0
                    gross_q = 1.0
                    ded_q = 0.0

                dim_src = "3D BRep Mesh (ifcopenshell.geom)" + (" + Qto_ Audited" if el.has_qto_pset else " [No Qto_ Pset]")
                b2d = [el.bbox_3d_m[0], el.bbox_3d_m[1], el.bbox_3d_m[3], el.bbox_3d_m[4]]

                group_rows.append(
                    QTOEntityRow(
                        row_id=f"R{row_seq:04d}",
                        group_key=group_key,
                        group_title=group_title,
                        code=code,
                        discipline=discipline,
                        location_storey=st_name,
                        grid_ref="",
                        room_ref="",
                        layer_or_class=ckey,
                        entity_handle_or_id=el.global_id,
                        entity_type=el.ifc_class,
                        measurement_mode=mode,
                        count=1.0,
                        length_m=round(el.length_m, 4),
                        width_or_thk_m=round(el.width_or_thk_m, 4),
                        height_m=round(el.height_m, 4),
                        gross_qty=gross_q,
                        deduction_qty=ded_q,
                        net_qty=net_q,
                        unit=unit_str,
                        dimension_source=dim_src,
                        decision_source=dec_source,
                        bbox_m=b2d,
                        notes=el.name[:60],
                    )
                )
                row_seq += 1

            if group_rows:
                ledger_rows.extend(group_rows)
                groups.append(
                    QTOGroupSummary(
                        group_key=group_key,
                        code=code,
                        title=group_title,
                        discipline=discipline,
                        location_storey=st_name,
                        layer_or_class=ckey,
                        measurement_mode=mode,
                        unit=unit_str,
                        item_count=len(group_rows),
                        gross_total=round(sum(r.gross_qty for r in group_rows), 4),
                        deduction_total=round(sum(r.deduction_qty for r in group_rows), 4),
                        net_total=round(sum(r.net_qty for r in group_rows), 4),
                        dimension_source="3D BRep Mesh (Openings Subtracted)",
                        decision_source=dec_source,
                    )
                )

    groups.sort(key=lambda g: (g.location_storey, _discipline_sort_rank(g.discipline), g.code, g.title))
    distinct_storeys: list[str] = []
    view_order = [str(v.get("title") or "") for v in inspection_dict.get("views", []) if v.get("detected_from") == "ifc_storey"]
    seen_st: set[str] = set()
    for st in view_order:
        if any(g.location_storey == st for g in groups) and st not in seen_st:
            distinct_storeys.append(st)
            seen_st.add(st)
    for g in groups:
        if g.location_storey not in seen_st:
            distinct_storeys.append(g.location_storey)
            seen_st.add(g.location_storey)

    plan_sections: list[QTOPlanSection] = []
    if len(distinct_storeys) >= 2 and not bool(mapping.get("single_sheet", False)):
        storey_multipliers: dict[str, Any] = mapping.get("storey_multipliers") or {}
        for idx, st_name in enumerate(distinct_storeys, start=1):
            st_groups = sorted(
                [g for g in groups if g.location_storey == st_name],
                key=lambda g: (_discipline_sort_rank(g.discipline), g.code, g.title),
            )
            st_gkeys = {g.group_key for g in st_groups}
            st_rows = [r for r in ledger_rows if r.group_key in st_gkeys]
            proof_subdir = _safe_plan_folder_name(idx, st_name, st_name)
            if proofs_dir is not None and st_groups:
                render_ifc_quantity_proofs(
                    all_elements=unique_elements,
                    groups=st_groups,
                    ledger_rows=st_rows,
                    out_dir=proofs_dir / proof_subdir,
                    license_info=license_info,
                )
            mult_val = float(storey_multipliers.get(st_name, 1.0) or 1.0)
            plan_sections.append(
                QTOPlanSection(
                    plan_id=proof_subdir,
                    title=st_name,
                    tab_name=f"{idx:02d}_{st_name}"[:31],
                    proof_subdir=proof_subdir,
                    floor_multiplier=mult_val,
                    groups=st_groups,
                    ledger_rows=st_rows,
                    excluded_layers=excluded_layers,
                    deferred_layers=deferred_layers,
                )
            )
    elif proofs_dir is not None and groups:
        render_ifc_quantity_proofs(
            all_elements=unique_elements,
            groups=groups,
            ledger_rows=ledger_rows,
            out_dir=proofs_dir,
            license_info=license_info,
        )

    return QTOResult(
        calculation_id=f"CALC-{uuid.uuid4().hex[:12].upper()}",
        source_files=inspection_dict.get("source_files", []),
        source_sha256=str(inspection_dict["source_sha256"]),
        inspection_sha256=compute_inspection_hash(inspection_dict),
        mom_standard=mom_rules["code"],
        mom_rules_applied=mom_rules,
        coding_system=coding_system,
        approval_mode=approval_mode,  # type: ignore[arg-type]
        unit_scale_to_m=1.0,
        groups=groups,
        ledger_rows=ledger_rows,
        quarantined_defects=quarantined,
        excluded_layers=excluded_layers,
        deferred_layers=deferred_layers,
        audit_metadata={
            "visual_proof_mode": proof_mode,
            "multi_plan_count": len(plan_sections),
        },
        plan_sections=plan_sections,
    )
