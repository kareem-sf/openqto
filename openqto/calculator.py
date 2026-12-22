"""Hard Engine Lock Gate & 100% Deterministic QTO Calculation Engine."""

from __future__ import annotations

import hashlib
import json
import math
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
from .geometry_ops import (
    ExtractedGeomItem,
    analyze_and_deduplicate_lines,
    compute_paired_wall_centerlines,
    detect_hatch_boundary_duplicates,
)
from .intelligence import locate_on_grid
from .models import (
    DefectItem,
    EITLGateError,
    GridAxisSystem,
    QTOEntityRow,
    QTOGroupSummary,
    QTOResult,
    VisualProofMode,
)
from .mom_rules import resolve_mom_rules
from .visualizer import render_dxf_quantity_proofs, render_ifc_quantity_proofs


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

    # 6. Multi-View & Elevation/Section Extrusion Protection Gate
    views = inspection_dict.get("views", [])
    view_map = {str(v.get("view_id")): str(v.get("view_type")) for v in views}
    is_cad = inspection_dict.get("source_format") in ("DWG", "DXF")
    active_views = mapping.get("active_view_ids") or []
    region_bbox = mapping.get("region_bbox")
    if is_cad and len(views) > 1 and not active_views and not (isinstance(region_bbox, list) and len(region_bbox) == 4):
        violations.append(
            f"Drawing contains {len(views)} views/frames in Model Space; specify active_view_ids or region_bbox."
        )

    selected_view_types = (
        [view_map.get(str(vid), "UNKNOWN") for vid in active_views]
        if active_views
        else [str(v.get("view_type")) for v in views]
    )

    # 7. 100% Layer / Class Disposition Accounting & Zero-Invented-Dimension Gate
    inspected_layers = {str(layer.get("name")) for layer in inspection_dict.get("layers_or_classes", [])}
    dispositions = mapping.get("dispositions")
    if not isinstance(dispositions, dict):
        violations.append("Missing mandatory 'dispositions' dictionary accounting for every layer/class.")
        dispositions = {}
    else:
        unaccounted = sorted(inspected_layers - set(dispositions.keys()))
        if unaccounted:
            violations.append(
                f"{len(unaccounted)} layers/classes lack explicit disposition (MAPPED / EXCLUDED / DEFERRED): "
                f"{unaccounted[:10]}"
            )
        for lname, dcfg in dispositions.items():
            if not isinstance(dcfg, dict):
                violations.append(f"Disposition entry for '{lname}' must be an object.")
                continue
            disp = str(dcfg.get("status", "")).strip().upper()
            if disp not in ("MAPPED", "EXCLUDED", "DEFERRED"):
                violations.append(
                    f"Layer/class '{lname}' has invalid disposition status '{disp}' (must be MAPPED, EXCLUDED, or DEFERRED)."
                )
            if disp == "MAPPED":
                mode = str(dcfg.get("measurement_mode", "")).strip()
                if not mode:
                    violations.append(f"Mapped layer/class '{lname}' is missing mandatory 'measurement_mode'.")

                # Hard block 2D floor height extrusion on Elevation or Section sheets
                if (
                    mode in ("vertical_wall_area", "volume_extruded")
                    and is_cad
                    and any(vt in ("ELEVATION", "SECTION") for vt in selected_view_types)
                ):
                    violations.append(
                        f"Layer '{lname}' requests '{mode}' on an ELEVATION/SECTION view ({selected_view_types}); "
                        "extruding 2D vertical elevations by floor height is physically invalid."
                    )

                # Verify vertical height / thickness presence and anti-hallucination evidence in DELEGATED mode
                if mode == "vertical_wall_area":
                    h_val = dcfg.get("height_m")
                    if not isinstance(h_val, (int, float)) or h_val <= 0:
                        violations.append(
                            f"Layer '{lname}' uses 'vertical_wall_area' without a valid positive height_m."
                        )
                    elif approval_mode == "DELEGATED_BEST_PRACTICES" and not _verify_dimension_evidence_exists(
                        inspection_dict, dcfg.get("dimension_evidence_ref")
                    ):
                        violations.append(
                            f"E_UNGROUNDED_DIMENSION_HALLUCINATION: Layer '{lname}' specifies height_m={h_val} "
                            "in DELEGATED_BEST_PRACTICES mode without a verified dimension_evidence_ref from the drawing."
                        )

                if mode == "volume_extruded":
                    h_val = dcfg.get("height_m")
                    if not isinstance(h_val, (int, float)) or h_val <= 0:
                        violations.append(
                            f"Layer '{lname}' uses 'volume_extruded' without a valid positive height_m/depth_m."
                        )
                    elif approval_mode == "DELEGATED_BEST_PRACTICES" and not _verify_dimension_evidence_exists(
                        inspection_dict, dcfg.get("dimension_evidence_ref")
                    ):
                        violations.append(
                            f"E_UNGROUNDED_DIMENSION_HALLUCINATION: Layer '{lname}' specifies height_m={h_val} "
                            "in DELEGATED_BEST_PRACTICES mode without verified drawing evidence."
                        )

    if violations:
        err_code = (
            "E_UNGROUNDED_DIMENSION_HALLUCINATION"
            if any("E_UNGROUNDED_DIMENSION_HALLUCINATION" in v for v in violations)
            else "E_EITL_GATE_LOCKED"
        )
        raise EITLGateError(
            code=err_code,
            message=f"Deterministic QTO Gate blocked execution due to {len(violations)} contract violation(s).",
            violations=violations,
        )

    return {
        "status": "VALID",
        "source_sha256": expected_src_sha,
        "mapped_count": sum(1 for v in dispositions.values() if isinstance(v, dict) and v.get("status") == "MAPPED"),
        "excluded_count": sum(1 for v in dispositions.values() if isinstance(v, dict) and v.get("status") == "EXCLUDED"),
        "deferred_count": sum(1 for v in dispositions.values() if isinstance(v, dict) and v.get("status") == "DEFERRED"),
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

    dispositions: dict[str, dict[str, Any]] = mapping["dispositions"]
    excluded_layers = sorted(k for k, v in dispositions.items() if str(v.get("status", "")).upper() == "EXCLUDED")
    deferred_layers = sorted(k for k, v in dispositions.items() if str(v.get("status", "")).upper() == "DEFERRED")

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
        )

    assert adapter.__class__.__name__ == "DXFAdapter"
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
    )


def _calculate_dxf(
    adapter: DXFAdapter,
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
) -> QTOResult:
    items, block_refs, _ = adapter.extract_entities()
    dispositions: dict[str, dict[str, Any]] = mapping["dispositions"]
    snap_gap_tol_m = float(mapping.get("snap_gap_tolerance_m", 0.0) or 0.0)
    dedup_overlaps = bool(mapping.get("deduplicate_collinear_overlaps", True))
    opening_schedule: dict[str, dict[str, float]] = mapping.get("opening_schedule", {}) or {}

    crop_poly: Polygon | None = None
    if isinstance(mapping.get("region_bbox"), list) and len(mapping["region_bbox"]) == 4:
        crop_poly = box(*[float(x) for x in mapping["region_bbox"]])
    elif mapping.get("active_view_ids"):
        active_ids = {str(x) for x in mapping["active_view_ids"]}
        matched_boxes = [
            box(*[float(c) for c in v["bbox"]])
            for v in inspection_dict.get("views", [])
            if str(v.get("view_id")) in active_ids and len(v.get("bbox", [])) == 4
        ]
        if matched_boxes:
            acc_b = matched_boxes[0]
            for mb in matched_boxes[1:]:
                acc_b = acc_b.union(mb)
            crop_poly = acc_b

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

    def _bbox_m(geom_raw: Any) -> list[float]:
        if geom_raw is None or geom_raw.is_empty:
            return [0.0, 0.0, 0.0, 0.0]
        b = geom_raw.bounds
        return [
            round(b[0] * unit_scale, 4),
            round(b[1] * unit_scale, 4),
            round(b[2] * unit_scale, 4),
            round(b[3] * unit_scale, 4),
        ]

    filtered_items = [
        it for it in items
        if crop_poly is None or (it.geom is not None and crop_poly.intersects(it.geom))
    ]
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

    quarantined: list[DefectItem] = []
    for raw_def in inspection_dict.get("defects", []):
        if isinstance(raw_def, dict) and raw_def.get("code") == "DWG_CONVERSION_ENTITY_LOSS":
            quarantined.append(
                DefectItem(
                    code="DWG_CONVERSION_ENTITY_LOSS",
                    severity="HIGH",
                    category=str(raw_def.get("category") or "CONVERSION"),
                    message=str(raw_def.get("message") or ""),
                    layer_or_class=str(raw_def.get("layer_or_class") or ""),
                    entity_ids=list(raw_def.get("entity_ids") or []),
                    metrics=dict(raw_def.get("metrics") or {}),
                )
            )
    ledger_rows: list[QTOEntityRow] = []
    groups: list[QTOGroupSummary] = []
    deducted_geoms_by_group: dict[str, list[Any]] = defaultdict(list)
    measured_geoms_by_group: dict[str, list[Any]] = defaultdict(list)
    consumed_opening_handles: set[str] = set()

    collinear_tol_raw = max(1e-4, 0.001 / unit_scale)
    row_seq = 1

    for lname, cfg in sorted(dispositions.items()):
        if str(cfg.get("status", "")).upper() != "MAPPED":
            continue

        mode = str(cfg["measurement_mode"]).strip()
        group_title = str(cfg.get("title") or lname)
        code = str(cfg.get("code") or "")
        discipline = str(cfg.get("discipline") or "General")
        location = str(cfg.get("location") or "Main Level")
        dim_source = str(cfg.get("dimension_source") or "Direct CAD Geometry")
        dec_source = str(
            cfg.get("decision_source")
            or ("AI Best-Practice (Delegated)" if approval_mode == "DELEGATED_BEST_PRACTICES" else "Engineer Confirmed (EITL)")
        )
        group_key = f"{code}_{lname}_{mode}".strip("_")

        l_items = items_by_layer.get(lname, [])
        l_brefs = brefs_by_layer.get(lname, [])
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
                        bbox_m=_bbox_m(br.geom),
                        notes=f"Dynamic/Block: {bname}",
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
                        message=f"Removed {ov.overlap_excess_length * unit_scale:.3f} m of duplicate collinear overlap on '{lname}'.",
                        layer_or_class=lname,
                        entity_ids=ov.overlapping_handles[:30],
                    )
                )

            if mode == "raw_length":
                unit_str = "m"
                if dedup_overlaps and ov.overlap_excess_length > collinear_tol_raw * 5:
                    for seg_idx, seg in enumerate(ov.merged_segments, start=1):
                        len_m = round(seg.length * unit_scale, 4)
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
                                bbox_m=_bbox_m(seg),
                            )
                        )
                        row_seq += 1
                else:
                    for it in line_candidates:
                        len_m = round(it.raw_length * unit_scale, 4)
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
                                bbox_m=_bbox_m(it.geom),
                            )
                        )
                        row_seq += 1

            elif mode in ("paired_centerline_length", "vertical_wall_area"):
                min_thk_m = float(cfg.get("min_wall_thickness_m", 0.07))
                max_thk_m = float(cfg.get("max_wall_thickness_m", 0.50))
                use_pairing = bool(cfg.get("double_line_wall", True))
                base_segs = ov.merged_segments if dedup_overlaps else [
                    LineString(it.geom.coords) for it in line_candidates if isinstance(it.geom, LineString)
                ]
                wall_geoms = list(base_segs) if base_segs else [it.geom for it in line_candidates if it.geom is not None]
                measured_geoms_by_group[group_key].extend(wall_geoms)

                if use_pairing:
                    pw = compute_paired_wall_centerlines(
                        base_segs,
                        min_thickness_raw=min_thk_m / unit_scale,
                        max_thickness_raw=max_thk_m / unit_scale,
                    )
                    eff_len_m = round(pw.centerline_length * unit_scale, 4)
                    thk_m = (
                        round(pw.detected_thicknesses[0] * unit_scale, 3)
                        if pw.detected_thicknesses
                        else round(float(cfg.get("thickness_m", 0.0) or 0.0), 3)
                    )
                else:
                    eff_len_m = round(sum(s.length for s in base_segs) * unit_scale, 4)
                    thk_m = round(float(cfg.get("thickness_m", 0.0) or 0.0), 3)

                if mode == "paired_centerline_length":
                    unit_str = "m"
                    ded_len_m = 0.0
                    snap_r_raw = float(cfg.get("opening_snap_radius_m", 0.60)) / unit_scale
                    for op_pt, _, w_m, _, op_h in scheduled_openings:
                        if op_h in consumed_opening_handles:
                            continue
                        if any(s.distance(op_pt) <= snap_r_raw for s in base_segs):
                            consumed_opening_handles.add(op_h)
                            ded_len_m += w_m
                            deducted_geoms_by_group[group_key].append(op_pt)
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
                            entity_type="PAIRED_WALL_CENTERLINE",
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
                            bbox_m=[round(v * unit_scale, 4) for v in agg_raw_b],
                            notes=f"Paired wall faces ({len(line_candidates)} segments)",
                        )
                    )
                    row_seq += 1
                else:
                    unit_str = "m2"
                    h_m = float(cfg["height_m"])
                    gross_area = round(eff_len_m * h_m, 4)
                    min_ded_area = float(mom_rules.get("min_wall_opening_deduction_m2", 0.0))
                    snap_r_raw = float(cfg.get("opening_snap_radius_m", 0.60)) / unit_scale
                    ded_area = 0.0
                    skipped_small_openings = 0

                    for op_pt, _, w_m, oh_m, op_h in scheduled_openings:
                        if op_h in consumed_opening_handles:
                            continue
                        if any(s.distance(op_pt) <= snap_r_raw for s in base_segs):
                            consumed_opening_handles.add(op_h)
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
                            bbox_m=[round(v * unit_scale, 4) for v in agg_raw_b],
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
                gap_m = op.open_gap_raw * unit_scale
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

            for it in target_area_items:
                area_m2 = round(it.raw_area * (unit_scale ** 2), 4)
                perim_m = round(it.raw_length * unit_scale, 4)
                if area_m2 <= 1e-6:
                    continue
                if it.geom is not None:
                    measured_geoms_by_group[group_key].append(it.geom)
                gross_q = round(area_m2 * h_m, 4) if is_vol else area_m2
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
                        length_m=perim_m if not is_vol else round(math.sqrt(area_m2), 4),
                        width_or_thk_m=round(area_m2, 4) if is_vol else 0.0,
                        height_m=h_m,
                        gross_qty=gross_q,
                        deduction_qty=0.0,
                        net_qty=gross_q,
                        unit=unit_str,
                        dimension_source=dim_source,
                        decision_source=dec_source,
                        bbox_m=_bbox_m(it.geom),
                        notes=f"Area={area_m2:.3f} m2, Perim={perim_m:.2f} m" if is_vol else f"Perim={perim_m:.2f} m",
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

    if proofs_dir is not None and groups:
        render_dxf_quantity_proofs(
            all_items=filtered_items + filtered_brefs,
            groups=groups,
            ledger_rows=ledger_rows,
            unit_scale_to_m=unit_scale,
            out_dir=proofs_dir,
            proof_mode=proof_mode,
            deducted_geoms_by_group=deducted_geoms_by_group,
            measured_geoms_by_group=measured_geoms_by_group,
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

    if proofs_dir is not None and groups:
        render_ifc_quantity_proofs(
            all_elements=unique_elements,
            groups=groups,
            ledger_rows=ledger_rows,
            out_dir=proofs_dir,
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
        audit_metadata={"visual_proof_mode": proof_mode},
    )
