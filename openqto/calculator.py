"""Hard Engine Lock Gate & 100% Deterministic QTO Calculation Engine."""

from __future__ import annotations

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
from .electrical import (
    canonicalize_circuit_id,
    classify_electrical_system,
    normalize_electrical_system_override,
    reconcile_plan_vs_db_schedules,
)
from .electrical_pdf import analyze_flattened_electrical_pdf
from .geometry_ops import (
    ExtractedGeomItem,
    _iter_boundary_linestrings,
    analyze_and_deduplicate_lines,
    compute_paired_wall_centerlines_from_items,
    decompose_overlapping_polygons,
    detect_hatch_boundary_duplicates,
    subtract_nested_island_polygons,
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
    build_quantity_provenance_summary,
    classify_quantity_provenance,
    compute_inspection_hash,
)
from .mom_rules import resolve_mom_rules, should_deduct_void
from .pdf_scale import ANISOTROPIC_DRIFT_BLOCK_PCT, resolve_manual_calibration_anchors
from .visualizer import (
    SYMBOL_GALLERY_TILES_PER_PAGE,
    render_dxf_quantity_proofs,
    render_electrical_qa_proofs,
    render_flattened_electrical_proofs,
    render_ifc_quantity_proofs,
)


def _symbol_gallery_page_name(cluster_no: int) -> str:
    page_idx = max(1, ((max(1, int(cluster_no)) - 1) // SYMBOL_GALLERY_TILES_PER_PAGE) + 1)
    return "proof_symbol_gallery.png" if page_idx == 1 else f"proof_symbol_gallery_p{page_idx}.png"


def _tag_scope_provenance(
    groups: list[QTOGroupSummary],
    ledger_rows: list[QTOEntityRow],
) -> None:
    """Deterministically tags quantity_provenance on every row and group (hard-locking Estimated to 0)."""
    rows_by_group: dict[str, list[QTOEntityRow]] = defaultdict(list)
    for row in ledger_rows:
        rmeta = row.metadata or {}
        row.quantity_provenance = classify_quantity_provenance(
            row.measurement_mode,
            is_unresolved=bool(rmeta.get("unresolved", False)),
            metadata=rmeta,
        )
        rows_by_group[row.group_key].append(row)

    for grp in groups:
        gmeta = dict(grp.metadata or {})
        g_rows = rows_by_group.get(grp.group_key, [])
        has_linked_v = any(
            str((r.metadata or {}).get("formula_kind") or "")
            in ("linked_group_subtotal", "tail_param_ref", "wire_core_expansion", "device_drop", "section_riser")
            for r in g_rows
        )
        gmeta["has_linked_verticals"] = has_linked_v
        grp.quantity_provenance = classify_quantity_provenance(
            grp.measurement_mode,
            is_unresolved=bool(gmeta.get("unresolved", False)),
            metadata=gmeta,
        )


def _localized_unresolved_flag_label(eff_code: str, *, is_rtl: bool) -> str:
    """Returns a clean plain-language QA flag title in Arabic (RTL) or English (LTR)."""
    key = (eff_code or "").upper()
    if is_rtl:
        return {
            "UNMATCHED_PLAN_CIRCUIT": "دائرة بالمخطط غير موجودة بجدول الأحمال",
            "UNLINKED_CIRCUIT_TO_DB": "دائرة غير مربوطة بلوحة توزيع",
            "AMBIGUOUS_CIRCUIT_ASSIGNMENT": "تعارض ربط دائرة بمفترق مشترك (0.00 م)",
            "MISSING_PLAN_CIRCUIT": "دائرة بجدول الأحمال مفقودة من المخطط",
            "CIRCUIT_POINT_COUNT_MISMATCH": "اختلاف عدد النقاط بين المخطط وجدول الأحمال",
            "UNASSIGNED_SYMBOL": "رمز كهربائي غير مربوط بدائرة",
            "HOMERUN_NOT_DRAWN": "هوم ران غير مرسوم (0.00 م مضافة)",
            "CONDUIT_UP_STUB": "ماسورة صاعدة للدور العلوي (0.00 م مضافة)",
            "BROKEN_DRAWN_ROUTE": "انقطاع في المسار المرسوم",
            "INCOMPLETE_OR_ESTIMATED_ROUTE": "مسار غير مكتمل (0.00 م مضافة)",
            "SYSTEM_TYPE_MIXING": "خلط بين أنظمة العادي والطوارئ والبطارية المركزية",
            "DB_SCHEDULE_UNEXTRACTED": "تعذر استخراج دوائر جدول الأحمال",
            "UNPARSED_CONDUCTOR_SPEC": "توصيف موصل كهربائي غير مقروء",
        }.get(key, key)
    return {
        "UNMATCHED_PLAN_CIRCUIT": "Unmatched Plan Circuit",
        "UNLINKED_CIRCUIT_TO_DB": "Unlinked Circuit (No Parent DB)",
        "AMBIGUOUS_CIRCUIT_ASSIGNMENT": "Ambiguous Circuit Assignment (0.00 m)",
        "MISSING_PLAN_CIRCUIT": "Missing Plan Circuit (In DB)",
        "CIRCUIT_POINT_COUNT_MISMATCH": "Circuit Point Count Mismatch",
        "UNASSIGNED_SYMBOL": "Unassigned Symbol",
        "HOMERUN_NOT_DRAWN": "Homerun Not Drawn (0.00 m added)",
        "CONDUIT_UP_STUB": "Conduit Up Stub (0.00 m added)",
        "BROKEN_DRAWN_ROUTE": "Broken Drawn Route",
        "INCOMPLETE_OR_ESTIMATED_ROUTE": "Incomplete Route (0.00 m added)",
        "SYSTEM_TYPE_MIXING": "System Type Mixing (N/E/CBS)",
        "DB_SCHEDULE_UNEXTRACTED": "DB Load Schedule Unextracted",
        "UNPARSED_CONDUCTOR_SPEC": "Unparsed Conductor Spec",
    }.get(key, key)


def _append_unresolved_qa_rows(
    *,
    qa_report: dict[str, Any],
    groups: list[QTOGroupSummary],
    ledger_rows: list[QTOEntityRow],
    row_seq: int,
    group_prefix: str,
    location_default: str,
    mapping: dict[str, Any] | None = None,
) -> int:
    """Surfaces quarantined electrical QA defects explicitly as Unresolved rows with strictly 0.00 guessed quantity."""
    if not qa_report.get("active"):
        return row_seq
    qa_flags = [f for f in (qa_report.get("flags") or []) if isinstance(f, dict)]
    if not qa_flags:
        return row_seq

    has_ar_group = any(
        bool(re.search(r"[\u0600-\u06FF]", f"{g.discipline} {g.location_storey} {g.title}"))
        for g in groups
    )
    is_rtl_hint = bool(((mapping or {}).get("sheet_spec") or {}).get("rtl", False)) or has_ar_group

    # Inherit primary electrical discipline and location from mapped electrical groups (prevents EN/AR Summary splits)
    elec_modes = {"electrical_device_drop", "electrical_section_riser", "electrical_circuit_wire"}
    elec_disc_counts: dict[str, int] = defaultdict(int)
    for g in groups:
        d_txt = str(g.discipline or "").strip()
        if not d_txt:
            continue
        dl = d_txt.lower()
        if (
            g.measurement_mode in elec_modes
            or any(k in dl for k in ("elec", "كهرب", "mep"))
            or bool((g.metadata or {}).get("electrical_system"))
        ):
            elec_disc_counts[d_txt] += 1
    if elec_disc_counts:
        elec_discipline = max(elec_disc_counts.items(), key=lambda kv: kv[1])[0]
    else:
        elec_discipline = "أعمال كهربائية" if is_rtl_hint else "Electrical"

    elec_location = location_default
    if elec_location == "Main Level":
        loc_counts: dict[str, int] = defaultdict(int)
        for g in groups:
            l_txt = str(g.location_storey or "").strip()
            if l_txt and l_txt != "Main Level":
                loc_counts[l_txt] += 1
        if loc_counts:
            elec_location = max(loc_counts.items(), key=lambda kv: kv[1])[0]
        elif is_rtl_hint:
            elec_location = "المستوى الرئيسي"

    dim_src_txt = (
        "محجور بفحص ما قبل التسليم (كمية مخمنة 0.00)"
        if is_rtl_hint
        else "Quarantined Pre-Delivery Audit (0.00 guessed)"
    )
    dec_src_txt = "بوابة التحقق قبل التسليم" if is_rtl_hint else "Pre-Delivery Validation Soft Gate"

    overview_png = str(qa_report.get("overview_proof_image") or "").strip()
    route_codes = {"INCOMPLETE_OR_ESTIMATED_ROUTE", "UNPARSED_CONDUCTOR_SPEC", "AMBIGUOUS_CIRCUIT_ASSIGNMENT"}
    for fl in qa_flags:
        fid = str(fl.get("flag_id") or f"QA_{row_seq:03d}")
        fcode = str(fl.get("code") or "UNRESOLVED_DEFECT")
        fsub = str(fl.get("sub_code") or "")
        eff_code = fsub or fcode
        pid = str(fl.get("panel_id") or "")
        cno = str(fl.get("circuit_no") or "")
        lyr = str(fl.get("layer_or_class") or fl.get("schedule_id") or "")
        ref_lbl = f"{pid}/{cno}" if (pid and cno) else (cno or pid or lyr or fid)
        unit_str = "m" if fcode in route_codes else "No."
        flag_lbl = _localized_unresolved_flag_label(eff_code, is_rtl=is_rtl_hint)
        title_str = f"غير محلول - {flag_lbl} ({ref_lbl})" if is_rtl_hint else f"Unresolved - {flag_lbl} ({ref_lbl})"
        gkey = f"{group_prefix}_UNRES_{fid}".strip("_")
        proof_img = str(fl.get("proof_image") or overview_png or "").strip()
        proof_rel = Path(proof_img).name if proof_img else ""
        msg = str(fl.get("message") or f"Quarantined {eff_code} item (0.00 guessed quantity).")
        u_meta = {
            "unresolved": True,
            "qa_flag_id": fid,
            "qa_flag_code": fcode,
            "qa_sub_code": fsub,
            "qa_ref_label": ref_lbl,
            "sort_order": 950,
        }
        row_obj = QTOEntityRow(
            row_id=f"R{row_seq:04d}",
            group_key=gkey,
            group_title=title_str,
            code=fid,
            discipline=elec_discipline,
            location_storey=elec_location,
            grid_ref="",
            room_ref="",
            layer_or_class=lyr or fid,
            entity_handle_or_id=fid,
            entity_type=eff_code,
            measurement_mode="unresolved_quarantine",
            count=0.0,
            length_m=0.0,
            width_or_thk_m=0.0,
            height_m=0.0,
            gross_qty=0.0,
            deduction_qty=0.0,
            net_qty=0.0,
            unit=unit_str,
            dimension_source=dim_src_txt,
            decision_source=dec_src_txt,
            proof_image_rel=proof_rel,
            notes=msg[:160],
            metadata=dict(u_meta),
            quantity_provenance="Unresolved",
        )
        ledger_rows.append(row_obj)
        groups.append(
            QTOGroupSummary(
                group_key=gkey,
                code=fid,
                title=title_str,
                discipline=elec_discipline,
                location_storey=elec_location,
                layer_or_class=lyr or fid,
                measurement_mode="unresolved_quarantine",
                unit=unit_str,
                item_count=1,
                gross_total=0.0,
                deduction_total=0.0,
                net_total=0.0,
                dimension_source=dim_src_txt,
                decision_source=dec_src_txt,
                proof_images=[proof_img] if proof_img else [],
                metadata=dict(u_meta),
                quantity_provenance="Unresolved",
            )
        )
        row_seq += 1
    return row_seq


def _aggregate_pre_delivery_validation(
    qa_audits: Sequence[dict[str, Any]],
    provenance_summary: dict[str, Any],
) -> dict[str, Any]:
    """Aggregates 6-check Pre-Delivery Electrical Validation reports across 1 or more plan scopes."""
    active_pdvs = [
        qa["pre_delivery_validation"]
        for qa in qa_audits
        if isinstance(qa, dict)
        and isinstance(qa.get("pre_delivery_validation"), dict)
        and qa["pre_delivery_validation"].get("active")
    ]
    if not active_pdvs:
        return {"active": False}
    if len(active_pdvs) == 1:
        out_single = dict(active_pdvs[0])
        out_single["provenance_summary"] = provenance_summary
        return out_single

    base = active_pdvs[0]
    merged_checks: list[dict[str, Any]] = []
    for idx, chk_base in enumerate(base.get("checks") or []):
        d_sum = sum(int(p["checks"][idx].get("defect_count", 0) or 0) for p in active_pdvs if idx < len(p.get("checks") or []))
        proof_img = next(
            (str(p["checks"][idx].get("proof_image") or "") for p in active_pdvs if idx < len(p.get("checks") or []) and p["checks"][idx].get("proof_image")),
            "",
        )
        merged_checks.append(
            {
                **chk_base,
                "defect_count": d_sum,
                "status": "PASS" if d_sum == 0 else "ACTION REQUIRED",
                "proof_image": proof_img,
            }
        )
    passed = sum(1 for c in merged_checks if c["status"] == "PASS")
    failed = len(merged_checks) - passed
    sc_perm = sum(int(p.get("self_contained_emergency_permitted_count", 0) or 0) for p in active_pdvs)
    health_keys = (
        "schedules_found",
        "electrical_db_schedules",
        "active_circuits_extracted",
        "spare_circuits_extracted",
        "unextracted_db_schedules",
    )
    agg_health = {
        hk: sum(int((p.get("db_schedule_health") or {}).get(hk, 0) or 0) for p in active_pdvs)
        for hk in health_keys
    }
    return {
        "active": True,
        "gate_mode": "SOFT_GATE",
        "overall_status": "PASS" if failed == 0 else "ACTION REQUIRED",
        "passed_checks": passed,
        "failed_checks": failed,
        "total_checks": len(merged_checks),
        "granularity_scope": base.get("granularity_scope", "PHASE_2A_MAPPED_AND_SCHEDULE_REFS"),
        "granularity_disclosure": base.get("granularity_disclosure", ""),
        "db_schedule_health": agg_health,
        "self_contained_emergency_permitted_count": sc_perm,
        "checks": merged_checks,
        "provenance_summary": provenance_summary,
    }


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
        if (
            all(_is_finite_num(x) for x in rb)
            and float(rb[2]) > float(rb[0])
            and float(rb[3]) > float(rb[1])
        ):
            coords = [float(x) for x in rb]
            crop_poly = box(*coords)
            # If view_id is also supplied, use its view_type; otherwise check intersecting views (never falsely inherit distant sections)
            vid = str(scope_cfg.get("view_id") or "").strip()
            if vid and vid in view_by_id:
                return crop_poly, [str(view_by_id[vid].get("view_type", "UNKNOWN"))], coords, vid
            matched_types: list[str] = []
            for v in views:
                vb = v.get("bbox")
                if isinstance(vb, list) and len(vb) == 4 and all(_is_finite_num(c) for c in vb):
                    vpoly = box(*[float(c) for c in vb])
                    inter = crop_poly.intersection(vpoly)
                    if not inter.is_empty and inter.area >= 0.5 * min(crop_poly.area, vpoly.area):
                        matched_types.append(str(v.get("view_type", "UNKNOWN")))
            return crop_poly, matched_types or ["PLAN"], coords, vid
        return None, ["UNKNOWN"], [], ""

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
        "electrical_device_drop",
        "electrical_section_riser",
        "electrical_circuit_wire",
    }
)
ELECTRICAL_MODES: frozenset[str] = frozenset(
    {
        "electrical_device_drop",
        "electrical_section_riser",
        "electrical_circuit_wire",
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


def _is_finite_num(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val))


def _resolve_schedule_circuit(
    inspection_dict: dict[str, Any],
    schedule_ref: str,
    circuit_no: str = "",
    panel_id: str = "",
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Looks up a verified schedule (primary or --ref) and optional electrical circuit row."""
    schedules = inspection_dict.get("intelligence", {}).get("schedules") or []
    matched_sched = next((s for s in schedules if isinstance(s, dict) and str(s.get("schedule_id", "")) == schedule_ref), None)
    if matched_sched is None:
        return None, None
    if not circuit_no:
        return matched_sched, None
    target_ckt = str(circuit_no).strip().upper()
    target_panel = str(panel_id).strip().upper()
    for c in matched_sched.get("electrical_circuits") or []:
        if not isinstance(c, dict):
            continue
        if str(c.get("circuit_no", "")).strip().upper() == target_ckt:
            if target_panel and str(c.get("panel_id", "")).strip().upper() != target_panel:
                continue
            return matched_sched, c
    return matched_sched, None


def _resolve_verified_section_deltas(
    inspection_dict: dict[str, Any],
    dcfg: dict[str, Any],
    approval_mode: str,
) -> tuple[list[float], float, str | None]:
    """Resolves and verifies floor-to-floor section deltas for electrical_section_riser against DrawingIntelligence."""
    intel = inspection_dict.get("intelligence", {})
    raw_deltas = [d for d in (intel.get("inferred_level_deltas") or []) if isinstance(d, dict)]
    raw_levels = [lv for lv in (intel.get("spot_levels") or []) if isinstance(lv, dict)]
    known_delta_vals = [float(d["delta"]) for d in raw_deltas if _is_finite_num(d.get("delta")) and float(d["delta"]) > 0]
    known_level_vals = [float(lv["elevation_value"]) for lv in raw_levels if _is_finite_num(lv.get("elevation_value"))]

    ev_ref = str(dcfg.get("section_evidence_ref") or dcfg.get("dimension_evidence_ref") or "").strip()
    allow_explicit_user = approval_mode == "STRICT_EITL" and ev_ref == "USER_EXPLICIT_PROMPT"

    floor_deltas_cfg = dcfg.get("floor_deltas_m")
    from_lvl = dcfg.get("from_level_m")
    to_lvl = dcfg.get("to_level_m")

    if isinstance(floor_deltas_cfg, list) and len(floor_deltas_cfg) > 0:
        parsed_deltas: list[float] = []
        for dv in floor_deltas_cfg:
            if not _is_finite_num(dv) or float(dv) <= 0:
                return [], 0.0, f"floor_deltas_m must contain positive finite numbers (got {dv!r})."
            fval = round(float(dv), 4)
            if not allow_explicit_user and not any(abs(kd - fval) <= 0.02 for kd in known_delta_vals):
                return (
                    [],
                    0.0,
                    f"E_UNGROUNDED_DIMENSION_HALLUCINATION: floor delta {fval} m does not match any verified section inferred_level_deltas ({known_delta_vals}).",
                )
            parsed_deltas.append(fval)
        return parsed_deltas, round(sum(parsed_deltas), 4), None

    if _is_finite_num(from_lvl) and _is_finite_num(to_lvl):
        lo = min(float(from_lvl), float(to_lvl))
        hi = max(float(from_lvl), float(to_lvl))
        span = round(hi - lo, 4)
        if span <= 0:
            return [], 0.0, f"from_level_m ({from_lvl}) and to_level_m ({to_lvl}) must define a positive vertical riser span."
        if not allow_explicit_user:
            has_lo = any(abs(lv - lo) <= 0.02 for lv in known_level_vals)
            has_hi = any(abs(lv - hi) <= 0.02 for lv in known_level_vals)
            if not (has_lo and has_hi):
                return (
                    [],
                    0.0,
                    f"E_UNGROUNDED_DIMENSION_HALLUCINATION: riser levels {lo} -> {hi} do not match verified spot_levels ({sorted(set(known_level_vals))}).",
                )
            # Collect matching inter-floor deltas between lo and hi from inferred_level_deltas
            chain = [
                round(float(d["delta"]), 4)
                for d in sorted(raw_deltas, key=lambda x: float(x.get("from_level", 0.0)))
                if _is_finite_num(d.get("from_level"))
                and _is_finite_num(d.get("to_level"))
                and _is_finite_num(d.get("delta"))
                and float(d["from_level"]) >= lo - 0.02
                and float(d["to_level"]) <= hi + 0.02
            ]
            # Deduplicate identical (from, to) entries across views while summing distinct floor steps
            seen_steps: set[tuple[float, float]] = set()
            uniq_chain: list[float] = []
            for d in sorted(raw_deltas, key=lambda x: float(x.get("from_level", 0.0))):
                if (
                    _is_finite_num(d.get("from_level"))
                    and _is_finite_num(d.get("to_level"))
                    and _is_finite_num(d.get("delta"))
                    and float(d["from_level"]) >= lo - 0.02
                    and float(d["to_level"]) <= hi + 0.02
                ):
                    key = (round(float(d["from_level"]), 3), round(float(d["to_level"]), 3))
                    if key not in seen_steps:
                        seen_steps.add(key)
                        uniq_chain.append(round(float(d["delta"]), 4))
            if uniq_chain and abs(sum(uniq_chain) - span) <= 0.02:
                return uniq_chain, round(sum(uniq_chain), 4), None
            if chain and abs(sum(chain) - span) <= 0.02:
                return chain, round(sum(chain), 4), None
        return [span], span, None

    return (
        [],
        0.0,
        "E_UNGROUNDED_DIMENSION_HALLUCINATION: electrical_section_riser requires verified floor_deltas_m or from_level_m/to_level_m from section levels.",
    )


def _validate_electrical_conductor_cfg(
    lname: str,
    dcfg: dict[str, Any],
    inspection_dict: dict[str, Any],
    prefix: str,
    violations: list[str],
    *,
    required: bool,
) -> None:
    """Enforces schedule binding, UNPARSED_CONDUCTOR_SPEC quarantine, and multicore 1x multiplier lock."""
    sched_ref = str(dcfg.get("schedule_ref") or "").strip()
    circuit_no = str(dcfg.get("circuit_no") or "").strip()
    panel_id = str(dcfg.get("panel_id") or "").strip()
    basis = str(dcfg.get("conductor_basis") or "").strip()

    if not required and not sched_ref and not basis:
        return

    if not sched_ref:
        violations.append(
            f"{prefix}Layer '{lname}' requires verified 'schedule_ref' linking to a DB schedule in inspection.intelligence.schedules."
        )
        return

    sched_obj, ckt_obj = _resolve_schedule_circuit(inspection_dict, sched_ref, circuit_no, panel_id)
    if sched_obj is None:
        known_sids = [s.get("schedule_id") for s in (inspection_dict.get("intelligence", {}).get("schedules") or []) if isinstance(s, dict)]
        violations.append(
            f"{prefix}Layer '{lname}' references unknown schedule_ref '{sched_ref}' (available: {known_sids})."
        )
        return

    sched_type = str(sched_obj.get("schedule_type") or "").strip().upper()
    if sched_type != "ELECTRICAL_DB":
        violations.append(
            f"{prefix}E_UNPARSED_CONDUCTOR_SPEC: Layer '{lname}' schedule_ref '{sched_ref}' is not an ELECTRICAL_DB schedule "
            f"(got '{sched_type or 'UNKNOWN'}')."
        )
        return

    if not circuit_no and (required or sched_obj.get("electrical_circuits") or sched_obj.get("unparsed_rows")):
        violations.append(
            f"{prefix}E_UNPARSED_CONDUCTOR_SPEC: Layer '{lname}' must specify an explicit 'circuit_no' in DB schedule '{sched_ref}' "
            "so conductor classification and UNPARSED_CONDUCTOR_SPEC quarantine checks cannot be bypassed."
        )
        return

    if circuit_no and ckt_obj is None:
        violations.append(
            f"{prefix}Layer '{lname}' references circuit_no '{circuit_no}' not found in schedule '{sched_ref}'."
        )
        return

    if ckt_obj is not None:
        if str(ckt_obj.get("parse_status", "")) == "UNPARSED_CONDUCTOR_SPEC" or str(ckt_obj.get("conductor_basis", "")) == "UNPARSED_CONDUCTOR_SPEC":
            violations.append(
                f"{prefix}E_UNPARSED_CONDUCTOR_SPEC: Layer '{lname}' references quarantined circuit '{circuit_no}' "
                f"in '{sched_ref}' with ambiguous/unparsed spec '{ckt_obj.get('conductor_spec_raw', '')}' "
                f"({ckt_obj.get('parse_reason', '')}). Confirm exact conductor specification before calculating."
            )
            return
        if str(ckt_obj.get("parse_status", "")) == "SPARE":
            violations.append(
                f"{prefix}Layer '{lname}' references SPARE circuit '{circuit_no}' in '{sched_ref}'; cannot compute active takeoff for a spare way."
            )
            return

    if basis not in ("single_core_wire", "multicore_cable"):
        violations.append(
            f"{prefix}E_UNPARSED_CONDUCTOR_SPEC: Layer '{lname}' must explicitly confirm conductor_basis as "
            f"'single_core_wire' or 'multicore_cable' (got {basis!r})."
        )
        return

    if ckt_obj is not None and str(ckt_obj.get("conductor_basis", "")) in ("single_core_wire", "multicore_cable"):
        sched_basis = str(ckt_obj["conductor_basis"])
        if sched_basis != basis:
            violations.append(
                f"{prefix}E_UNPARSED_CONDUCTOR_SPEC: Layer '{lname}' declares conductor_basis='{basis}' which conflicts "
                f"with verified DB schedule '{sched_ref}' circuit '{circuit_no}' ('{sched_basis}': '{ckt_obj.get('conductor_spec_raw', '')}')."
            )
            return

    if basis == "multicore_cable":
        cm = dcfg.get("core_multiplier", 1)
        if not _is_finite_num(cm) or abs(float(cm) - 1.0) > 1e-6:
            violations.append(
                f"{prefix}E_MULTICORE_MULTIPLIER_VIOLATION: Layer '{lname}' uses multicore_cable with core_multiplier={cm!r}; "
                "multicore cables strictly enforce core_multiplier=1 (linear cable length, never multiplied by core count)."
            )
    else:
        eff_cores = dcfg.get("core_count", ckt_obj.get("core_count") if ckt_obj else None)
        if isinstance(eff_cores, bool) or not isinstance(eff_cores, int) or eff_cores < 1:
            violations.append(
                f"{prefix}E_UNPARSED_CONDUCTOR_SPEC: Layer '{lname}' uses single_core_wire without a valid positive integer 'core_count' (got {eff_cores!r})."
            )
        elif ckt_obj is not None and isinstance(ckt_obj.get("core_count"), int) and int(ckt_obj["core_count"]) != eff_cores:
            violations.append(
                f"{prefix}E_UNPARSED_CONDUCTOR_SPEC: Layer '{lname}' core_count={eff_cores} conflicts with verified DB schedule "
                f"'{sched_ref}' circuit '{circuit_no}' core_count={ckt_obj['core_count']}."
            )

    tail_m = dcfg.get("termination_tail_m", 0.0)
    if not _is_finite_num(tail_m) or float(tail_m) < 0:
        violations.append(f"{prefix}Layer '{lname}' termination_tail_m must be a non-negative finite number (got {tail_m!r}).")
    elif float(tail_m) > 0 and not bool(dcfg.get("include_termination_tail", False)):
        violations.append(
            f"{prefix}E_UNGROUNDED_DIMENSION_HALLUCINATION: Layer '{lname}' sets termination_tail_m={tail_m} "
            "without explicit engineer request include_termination_tail=true (tails default to 0.00 m)."
        )


_NON_ELECTRICAL_DISCIPLINES = frozenset(
    {
        "architectural",
        "architecture",
        "structural",
        "civil",
        "mechanical",
        "hvac",
        "plumbing",
        "fire",
        "fire fighting",
        "firefighting",
        "finishes",
        "facade",
        "infrastructure",
        "landscape",
        "site works",
        "معماري",
        "إنشائي",
        "انشائي",
        "مدني",
        "ميكانيكا",
        "تكييف",
        "صحي",
        "حريق",
        "تشطيبات",
    }
)


def _is_electrical_disposition(
    lname: str,
    dcfg: dict[str, Any],
    inspection_dict: dict[str, Any] | None = None,
) -> bool:
    mode = str(dcfg.get("measurement_mode", "")).strip()
    if mode in ("electrical_device_drop", "electrical_section_riser", "electrical_circuit_wire"):
        return True
    disc = str(dcfg.get("discipline", "")).strip().lower()
    if disc in ("electrical", "كهرباء", "أعمال كهربائية", "اعمال كهربائية"):
        return True
    if dcfg.get("electrical_system") or dcfg.get("circuit_no"):
        return True
    sched_ref = str(dcfg.get("schedule_ref") or "").strip()
    if sched_ref:
        if disc in _NON_ELECTRICAL_DISCIPLINES:
            return False
        if isinstance(inspection_dict, dict):
            scheds = (inspection_dict.get("intelligence") or {}).get("schedules") or []
            matched = next(
                (s for s in scheds if isinstance(s, dict) and str(s.get("schedule_id") or "").strip() == sched_ref),
                None,
            )
            if matched is not None:
                return str(matched.get("schedule_type") or "").upper() == "ELECTRICAL_DB"
        return True
    return False


def _resolve_layer_electrical_system(
    lname: str,
    dcfg: dict[str, Any],
    inspection_dict: dict[str, Any],
    scope_disps_view: dict[str, Any],
) -> dict[str, str]:
    """Deterministically resolves Normal / Emergency / CBS / Uncategorized for a mapped electrical layer."""
    sched_ref = str(dcfg.get("schedule_ref") or "").strip()
    circuit_no = str(dcfg.get("circuit_no") or "").strip()
    panel_id = str(dcfg.get("panel_id") or "").strip()
    sched_obj, ckt_obj = _resolve_schedule_circuit(inspection_dict, sched_ref, circuit_no, panel_id) if sched_ref else (None, None)

    cls = classify_electrical_system(
        explicit_system=dcfg.get("electrical_system"),
        panel_id=panel_id or (str(ckt_obj.get("panel_id") or "") if ckt_obj else ""),
        circuit_no=circuit_no or (str(ckt_obj.get("circuit_no") or "") if ckt_obj else ""),
        description=str(ckt_obj.get("description") or "") if ckt_obj else "",
        layer_name=lname,
        title=str(dcfg.get("title") or ""),
        schedule_title=str(sched_obj.get("title") or "") if sched_obj else "",
        self_contained_emergency=bool(dcfg.get("self_contained_emergency", False)),
    )
    if cls["system"] != "Uncategorized" or cls["source"] == "CONFLICT":
        return cls

    # Inherit verified system from parent electrical_circuit_wire linking this drop/fixture/riser layer (only if unambiguous!)
    parent_systems: set[str] = set()
    for p_lname, p_cfg in scope_disps_view.items():
        if p_lname == lname or not isinstance(p_cfg, dict) or str(p_cfg.get("status", "")).upper() != "MAPPED":
            continue
        linked = (
            [str(x) for x in (p_cfg.get("linked_drop_layers") or [])]
            + [str(x) for x in (p_cfg.get("linked_fixture_layers") or [])]
            + [str(x) for x in (p_cfg.get("linked_riser_layers") or [])]
        )
        if lname in linked:
            p_sched_ref = str(p_cfg.get("schedule_ref") or "").strip()
            p_ckt_no = str(p_cfg.get("circuit_no") or "").strip()
            p_pid = str(p_cfg.get("panel_id") or "").strip()
            p_sobj, p_cobj = _resolve_schedule_circuit(inspection_dict, p_sched_ref, p_ckt_no, p_pid) if p_sched_ref else (None, None)
            p_cls = classify_electrical_system(
                explicit_system=p_cfg.get("electrical_system"),
                panel_id=p_pid or (str(p_cobj.get("panel_id") or "") if p_cobj else ""),
                circuit_no=p_ckt_no or (str(p_cobj.get("circuit_no") or "") if p_cobj else ""),
                description=str(p_cobj.get("description") or "") if p_cobj else "",
                layer_name=p_lname,
                title=str(p_cfg.get("title") or ""),
                schedule_title=str(p_sobj.get("title") or "") if p_sobj else "",
            )
            if p_cls["system"] != "Uncategorized":
                parent_systems.add(p_cls["system"])
    if len(parent_systems) == 1:
        sys_val = next(iter(parent_systems))
        return {"system": sys_val, "source": "LINKED_PARENT_CIRCUIT", "evidence": f"Inherited from linked circuit ({sys_val})"}
    if len(parent_systems) > 1:
        return {
            "system": "Uncategorized",
            "source": "CONFLICT",
            "evidence": f"Linked to circuits across multiple systems: {sorted(parent_systems)}",
        }
    return cls


def _validate_dispositions_block(
    dispositions: dict[str, Any],
    inspection_dict: dict[str, Any],
    approval_mode: str,
    is_cad: bool,
    selected_view_types: list[str],
    violations: list[str],
    scope_label: str = "",
    all_scope_dispositions: dict[str, Any] | None = None,
    mapping_cfg: dict[str, Any] | None = None,
    validate_system_split: bool = True,
) -> None:
    """Validates each layer disposition entry against mode, view-type extrusion lock, and dimension evidence rules."""
    prefix = f"[{scope_label}] " if scope_label else ""
    allowed_modes = VALID_CAD_MEASUREMENT_MODES if is_cad else VALID_IFC_MEASUREMENT_MODES
    scope_disps_view = all_scope_dispositions if all_scope_dispositions is not None else dispositions
    seen_explicit_rule_ids: dict[str, str] = {}
    is_pdf_src = str(inspection_dict.get("source_format", "")).upper() in ("PDF", "PDF_PACKET")
    layer_profiles = {
        str(lp.get("name")): lp
        for lp in (inspection_dict.get("layers_or_classes") or [])
        if isinstance(lp, dict)
    }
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

        # Validate explicit electrical_system override if provided
        if dcfg.get("electrical_system") is not None and str(dcfg.get("electrical_system")).strip():
            try:
                normalize_electrical_system_override(dcfg.get("electrical_system"))
            except ValueError as exc:
                violations.append(f"{prefix}E_UNCATEGORIZED_ELECTRICAL_SYSTEM: Layer '{lname}': {exc}")

        # Prevent silent 0-row PDF drop when an agent mistakenly uses CAD-only block_count on a PDF
        if mode == "block_count" and is_pdf_src:
            violations.append(
                f"{prefix}Layer '{lname}' uses 'block_count' on a PDF drawing, which has zero CAD INSERT blocks. "
                "Use 'entity_count' for PDF symbols or supply a 2D DWG/DXF electrical plan."
            )
            continue

        # Phase 2A / 2B Verified PDF Vertical Device Drops hard gate:
        # - Scanned rasters remain permanently blocked.
        # - Clean OCG discrete vector point symbols remain allowed.
        # - Flattened PDF style clusters unlock ONLY via Phase 2B discovered symbol_cluster_id (with either
        #   Legend-Anchored matching or visual proof gallery confirmation under STRICT_EITL), or closed/filled
        #   discrete clusters confirmed under STRICT_EITL. Unconfirmed shattered open-stroke layers stay blocked.
        p2b_insp_disc = (inspection_dict.get("intelligence") or {}).get("electrical_pdf_discovery") or {}
        p2b_clusters_by_id = {
            str(c.get("cluster_id") or ""): c
            for c in (p2b_insp_disc.get("symbol_clusters") or [])
            if isinstance(c, dict) and c.get("cluster_id")
        }
        if mode == "entity_count" and is_pdf_src and dcfg.get("symbol_cluster_id"):
            req_cid = str(dcfg.get("symbol_cluster_id") or "").strip()
            cl_rec = p2b_clusters_by_id.get(req_cid)
            if cl_rec is None:
                violations.append(
                    f"{prefix}E_PDF_SHATTERED_SYMBOL_BLOCKED: Layer '{lname}' references unknown flattened "
                    f"symbol_cluster_id '{req_cid}'. Available clusters: {sorted(p2b_clusters_by_id.keys())}."
                )
                continue
            sym_confirmed = bool(dcfg.get("pdf_symbol_count_confirmed", False))
            is_legend_anchored = (
                str(p2b_insp_disc.get("discovery_mode") or "") == "LEGEND_ANCHORED"
                and bool(cl_rec.get("legend_description"))
            )
            if not is_legend_anchored and not (sym_confirmed and approval_mode == "STRICT_EITL"):
                violations.append(
                    f"{prefix}E_PDF_SHATTERED_SYMBOL_BLOCKED: Flattened PDF symbol cluster '{req_cid}' "
                    f"({int(cl_rec.get('count', 0))} instances) requires either a --ref Legend "
                    "matching this type code OR visual proof gallery confirmation (pdf_symbol_count_confirmed=true under approval.mode='STRICT_EITL')."
                )
                continue
            if dcfg.get("confirmed_symbol_count") is not None:
                csc = dcfg.get("confirmed_symbol_count")
                if isinstance(csc, bool) or not isinstance(csc, int) or csc <= 0:
                    violations.append(
                        f"{prefix}E_PDF_SHATTERED_SYMBOL_BLOCKED: Layer '{lname}' confirmed_symbol_count must be a positive integer (got {csc!r})."
                    )

        if mode == "electrical_device_drop" and is_pdf_src:
            lprof = layer_profiles.get(lname) or {}
            src_kind = str(lprof.get("source_kind") or "")
            conf_tier = str(lprof.get("confidence_tier") or "")
            etypes = lprof.get("entity_types") or {}
            open_stroke_cnt = int(etypes.get("PDF_LINE", 0)) + int(etypes.get("PDF_PATH", 0))
            discrete_closed_cnt = int(etypes.get("PDF_POLY", 0)) + int(etypes.get("PDF_FILL", 0))
            sym_confirmed = bool(dcfg.get("pdf_symbol_count_confirmed", False))
            req_cid = str(dcfg.get("symbol_cluster_id") or "").strip()

            if src_kind == "PDF_RASTER_CLASS" or conf_tier == "RASTER_CALIBRATED":
                violations.append(
                    f"{prefix}E_PDF_SHATTERED_SYMBOL_BLOCKED: Layer '{lname}' is a scanned raster layer; "
                    "PDF 'electrical_device_drop' requires verified discrete vector point symbols."
                )
                continue
            if req_cid:
                cl_rec = p2b_clusters_by_id.get(req_cid)
                if cl_rec is None:
                    violations.append(
                        f"{prefix}E_PDF_SHATTERED_SYMBOL_BLOCKED: Layer '{lname}' references unknown flattened "
                        f"symbol_cluster_id '{req_cid}'."
                    )
                    continue
                is_legend_anchored = (
                    str(p2b_insp_disc.get("discovery_mode") or "") == "LEGEND_ANCHORED"
                    and bool(cl_rec.get("legend_description"))
                )
                if not is_legend_anchored and not (sym_confirmed and approval_mode == "STRICT_EITL"):
                    violations.append(
                        f"{prefix}E_PDF_SHATTERED_SYMBOL_BLOCKED: Flattened PDF symbol cluster '{req_cid}' "
                        f"({int(cl_rec.get('count', 0))} instances) requires either a --ref Legend "
                        "matching this type code OR visual proof gallery confirmation (pdf_symbol_count_confirmed=true under approval.mode='STRICT_EITL')."
                    )
                    continue
            elif src_kind == "PDF_STYLE_CLUSTER":
                if open_stroke_cnt > 0 or discrete_closed_cnt == 0:
                    violations.append(
                        f"{prefix}E_PDF_SHATTERED_SYMBOL_BLOCKED: Flattened PDF style cluster '{lname}' contains "
                        f"{open_stroke_cnt} open vector stroke(s) and cannot be safely counted as discrete point symbols "
                        "without flattened symbol matching (specify symbol_cluster_id with Legend or visual gallery confirmation). "
                        "Use a clean vector OCG symbol layer, Phase 2B symbol_cluster_id, or CAD DWG/DXF plan."
                    )
                    continue
                if not (sym_confirmed and approval_mode == "STRICT_EITL"):
                    violations.append(
                        f"{prefix}E_PDF_SHATTERED_SYMBOL_BLOCKED: Flattened PDF style cluster '{lname}' ({discrete_closed_cnt} closed/filled shapes) "
                        "requires visual verification via 'disambiguate' and explicit pdf_symbol_count_confirmed=true under approval.mode='STRICT_EITL'."
                    )
                    continue
            else:
                # Clean vector PDF_OCG_LAYER: discrete closed/filled point symbols are allowed directly;
                # open strokes on an OCG layer require explicit STRICT_EITL engineer confirmation so shattered glyphs never guess.
                if open_stroke_cnt > 0 and not (sym_confirmed and approval_mode == "STRICT_EITL"):
                    violations.append(
                        f"{prefix}E_PDF_SHATTERED_SYMBOL_BLOCKED: PDF OCG layer '{lname}' contains {open_stroke_cnt} open vector stroke(s) "
                        "which may represent shattered multi-stroke symbols. Visually verify discrete point count via 'disambiguate' "
                        "and confirm pdf_symbol_count_confirmed=true under approval.mode='STRICT_EITL'."
                    )
                    continue
                if discrete_closed_cnt == 0 and open_stroke_cnt == 0:
                    violations.append(
                        f"{prefix}E_PDF_SHATTERED_SYMBOL_BLOCKED: PDF layer '{lname}' has zero discrete vector symbols to anchor 'electrical_device_drop'."
                    )
                    continue
            if dcfg.get("confirmed_symbol_count") is not None:
                csc = dcfg.get("confirmed_symbol_count")
                if isinstance(csc, bool) or not isinstance(csc, int) or csc <= 0:
                    violations.append(
                        f"{prefix}E_PDF_SHATTERED_SYMBOL_BLOCKED: Layer '{lname}' confirmed_symbol_count must be a positive integer (got {csc!r})."
                    )

        # Hard block 2D floor height extrusion & parametric plan drops on Elevation or Section views
        if (
            mode in ("vertical_wall_area", "volume_extruded", "electrical_device_drop", "electrical_circuit_wire")
            and is_cad
            and any(vt in ("ELEVATION", "SECTION") for vt in selected_view_types)
        ):
            violations.append(
                f"{prefix}Layer '{lname}' requests '{mode}' on an ELEVATION/SECTION view ({selected_view_types}); "
                "2D floor-plan extrusions/drops are prohibited on Elevation/Section views. "
                "Pass sections via --ref for verified spot_levels/inferred_level_deltas instead."
            )

        for dim_fld in ("thickness_m", "min_wall_thickness_m", "max_wall_thickness_m"):
            if dcfg.get(dim_fld) is not None:
                dv = dcfg.get(dim_fld)
                if not _is_finite_num(dv) or float(dv) <= 0:
                    violations.append(
                        f"{prefix}Layer '{lname}' specifies invalid {dim_fld}={dv!r}; must be a positive finite number."
                    )

        if mode == "vertical_wall_area":
            h_val = dcfg.get("height_m")
            if not _is_finite_num(h_val) or float(h_val) <= 0:
                violations.append(
                    f"{prefix}Layer '{lname}' uses 'vertical_wall_area' without a valid positive finite 'height_m' (got {h_val!r})."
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
            if not _is_finite_num(h_val) or float(h_val) <= 0:
                violations.append(
                    f"{prefix}Layer '{lname}' uses 'volume_extruded' without a valid positive finite 'height_m' (got {h_val!r})."
                )
            elif approval_mode == "DELEGATED_BEST_PRACTICES" and not _verify_dimension_evidence_exists(
                inspection_dict, dcfg.get("dimension_evidence_ref")
            ):
                violations.append(
                    f"{prefix}E_UNGROUNDED_DIMENSION_HALLUCINATION: Layer '{lname}' specifies height_m={h_val} "
                    "in DELEGATED_BEST_PRACTICES mode without verified dimension_evidence_ref "
                    "(valid formats: 'LEVEL_DELTA:...', 'SCHEDULE:<id>', 'CALLOUT:<text>', or 'USER_EXPLICIT_PROMPT')."
                )

        if mode == "electrical_device_drop":
            r_elev = dcfg.get("routing_elevation_m")
            m_elev = dcfg.get("mounting_elevation_m")
            if not _is_finite_num(r_elev) or not _is_finite_num(m_elev):
                violations.append(
                    f"{prefix}E_UNGROUNDED_DIMENSION_HALLUCINATION: Layer '{lname}' uses 'electrical_device_drop' "
                    "without explicit finite 'routing_elevation_m' and 'mounting_elevation_m' (default heights are prohibited)."
                )
            else:
                r_ref = dcfg.get("routing_elevation_evidence_ref") or dcfg.get("dimension_evidence_ref")
                m_ref = dcfg.get("mounting_elevation_evidence_ref") or dcfg.get("dimension_evidence_ref")
                for fld_lbl, ev_ref in (("routing_elevation_m", r_ref), ("mounting_elevation_m", m_ref)):
                    if approval_mode == "DELEGATED_BEST_PRACTICES":
                        if not _verify_dimension_evidence_exists(inspection_dict, ev_ref):
                            violations.append(
                                f"{prefix}E_UNGROUNDED_DIMENSION_HALLUCINATION: Layer '{lname}' specifies {fld_lbl} "
                                "without verified evidence (valid: 'LEVEL_DELTA:...', 'SCHEDULE:<id>', 'CALLOUT:<text>', or 'USER_EXPLICIT_PROMPT')."
                            )
                    else:
                        if ev_ref is not None and str(ev_ref).strip():
                            if not _verify_dimension_evidence_exists(inspection_dict, ev_ref):
                                violations.append(
                                    f"{prefix}E_UNGROUNDED_DIMENSION_HALLUCINATION: Layer '{lname}' {fld_lbl} cites unverified evidence '{ev_ref}'."
                                )
                        elif not (str(dcfg.get("dimension_source") or "").strip() or bool(dcfg.get("elevation_confirmed", False))):
                            violations.append(
                                f"{prefix}E_UNGROUNDED_DIMENSION_HALLUCINATION: Layer '{lname}' specifies {fld_lbl} "
                                "without drawing evidence or explicit engineer confirmation (set dimension_evidence_ref='USER_EXPLICIT_PROMPT' or dimension_source)."
                            )
            tail_m = dcfg.get("termination_tail_m", 0.0)
            if not _is_finite_num(tail_m) or float(tail_m) < 0:
                violations.append(f"{prefix}Layer '{lname}' termination_tail_m must be a non-negative finite number.")
            elif float(tail_m) > 0 and not bool(dcfg.get("include_termination_tail", False)):
                violations.append(
                    f"{prefix}E_UNGROUNDED_DIMENSION_HALLUCINATION: Layer '{lname}' sets termination_tail_m={tail_m} "
                    "without explicit engineer request include_termination_tail=true (tails default to 0.00 m)."
                )
            _validate_electrical_conductor_cfg(lname, dcfg, inspection_dict, prefix, violations, required=False)

        if mode in ("electrical_device_drop", "electrical_section_riser", "electrical_circuit_wire"):
            for rkey in ("elevation_rule_id", "circuit_rule_id"):
                explicit_rid = str(dcfg.get(rkey) or "").strip()
                if explicit_rid:
                    if explicit_rid in seen_explicit_rule_ids and seen_explicit_rule_ids[explicit_rid] != lname:
                        violations.append(
                            f"{prefix}Duplicate electrical {rkey} '{explicit_rid}' across layers "
                            f"'{seen_explicit_rule_ids[explicit_rid]}' and '{lname}'; rule IDs must be unique."
                        )
                    else:
                        seen_explicit_rule_ids[explicit_rid] = lname

        if mode == "electrical_section_riser":
            _, _, delta_err = _resolve_verified_section_deltas(inspection_dict, dcfg, approval_mode)
            if delta_err:
                violations.append(f"{prefix}Layer '{lname}': {delta_err}")
            sec_ref = dcfg.get("section_evidence_ref")
            if sec_ref is not None and str(sec_ref).strip() and not _verify_dimension_evidence_exists(inspection_dict, sec_ref):
                violations.append(
                    f"{prefix}E_UNGROUNDED_DIMENSION_HALLUCINATION: Layer '{lname}' section_evidence_ref cites unverified evidence '{sec_ref}'."
                )
            term_h = dcfg.get("termination_height_m")
            if not _is_finite_num(term_h) or float(term_h) < 0:
                violations.append(
                    f"{prefix}E_UNGROUNDED_DIMENSION_HALLUCINATION: Layer '{lname}' uses 'electrical_section_riser' "
                    "without explicit non-negative 'termination_height_m' (default termination heights are prohibited)."
                )
            else:
                t_ref = dcfg.get("termination_evidence_ref") or dcfg.get("dimension_evidence_ref")
                if approval_mode == "DELEGATED_BEST_PRACTICES":
                    if not _verify_dimension_evidence_exists(inspection_dict, t_ref):
                        violations.append(
                            f"{prefix}E_UNGROUNDED_DIMENSION_HALLUCINATION: Layer '{lname}' specifies termination_height_m={term_h} "
                            "without verified evidence ('LEVEL_DELTA:...', 'SCHEDULE:<id>', 'CALLOUT:<text>', or 'USER_EXPLICIT_PROMPT')."
                        )
                elif t_ref is not None and str(t_ref).strip():
                    if not _verify_dimension_evidence_exists(inspection_dict, t_ref):
                        violations.append(
                            f"{prefix}E_UNGROUNDED_DIMENSION_HALLUCINATION: Layer '{lname}' termination_height_m cites unverified evidence '{t_ref}'."
                        )
                elif not (str(dcfg.get("dimension_source") or "").strip() or bool(dcfg.get("elevation_confirmed", False))):
                    violations.append(
                        f"{prefix}E_UNGROUNDED_DIMENSION_HALLUCINATION: Layer '{lname}' specifies termination_height_m={term_h} "
                        "without drawing evidence or explicit engineer confirmation."
                    )
            tail_m = dcfg.get("termination_tail_m", 0.0)
            if not _is_finite_num(tail_m) or float(tail_m) < 0:
                violations.append(f"{prefix}Layer '{lname}' termination_tail_m must be a non-negative finite number.")
            elif float(tail_m) > 0 and not bool(dcfg.get("include_termination_tail", False)):
                violations.append(
                    f"{prefix}E_UNGROUNDED_DIMENSION_HALLUCINATION: Layer '{lname}' sets termination_tail_m={tail_m} "
                    "without explicit engineer request include_termination_tail=true (tails default to 0.00 m)."
                )
            _validate_electrical_conductor_cfg(lname, dcfg, inspection_dict, prefix, violations, required=False)

        if mode == "electrical_circuit_wire":
            _validate_electrical_conductor_cfg(lname, dcfg, inspection_dict, prefix, violations, required=True)
            for ldrop in dcfg.get("linked_drop_layers") or []:
                ld_cfg = scope_disps_view.get(str(ldrop))
                if not isinstance(ld_cfg, dict) or str(ld_cfg.get("status", "")).upper() != "MAPPED" or str(ld_cfg.get("measurement_mode", "")).strip() != "electrical_device_drop":
                    violations.append(
                        f"{prefix}Layer '{lname}' linked_drop_layers references '{ldrop}', which must be MAPPED as 'electrical_device_drop' in the same scope."
                    )
            for lriser in dcfg.get("linked_riser_layers") or []:
                lr_cfg = scope_disps_view.get(str(lriser))
                if not isinstance(lr_cfg, dict) or str(lr_cfg.get("status", "")).upper() != "MAPPED" or str(lr_cfg.get("measurement_mode", "")).strip() != "electrical_section_riser":
                    violations.append(
                        f"{prefix}Layer '{lname}' linked_riser_layers references '{lriser}', which must be MAPPED as 'electrical_section_riser' in the same scope."
                    )
            for lfix in dcfg.get("linked_fixture_layers") or []:
                lf_cfg = scope_disps_view.get(str(lfix))
                if (
                    not isinstance(lf_cfg, dict)
                    or str(lf_cfg.get("status", "")).upper() != "MAPPED"
                    or str(lf_cfg.get("measurement_mode", "")).strip() not in ("entity_count", "block_count", "electrical_device_drop")
                ):
                    violations.append(
                        f"{prefix}Layer '{lname}' linked_fixture_layers references '{lfix}', which must be MAPPED as 'entity_count', 'block_count', or 'electrical_device_drop' in the same scope."
                    )

    # Normal / Emergency / CBS System Split Zero-Guess Gate:
    # Active whenever mapping requests electrical_system_split=true OR any mapped electrical layer/circuit resolves to Normal/Emergency/CBS.
    elec_mapped = (
        [
            (ln, dc)
            for ln, dc in scope_disps_view.items()
            if isinstance(dc, dict)
            and str(dc.get("status", "")).upper() == "MAPPED"
            and _is_electrical_disposition(ln, dc, inspection_dict)
        ]
        if validate_system_split
        else []
    )
    if elec_mapped:
        resolved_systems: list[tuple[str, dict[str, Any], dict[str, str]]] = []
        any_classified = False
        for ln, dc in elec_mapped:
            try:
                sys_info = _resolve_layer_electrical_system(ln, dc, inspection_dict, scope_disps_view)
            except ValueError:
                continue
            resolved_systems.append((ln, dc, sys_info))
            if sys_info["system"] in ("Normal", "Emergency", "CBS"):
                any_classified = True
        split_requested = bool((mapping_cfg or {}).get("electrical_system_split", False))
        if split_requested or any_classified:
            allow_uncat_top = bool((mapping_cfg or {}).get("allow_uncategorized_electrical_system", False)) and approval_mode == "STRICT_EITL"
            for ln, dc, sys_info in resolved_systems:
                if sys_info["system"] == "Uncategorized":
                    allow_uncat_layer = bool(dc.get("allow_uncategorized_electrical_system", False)) and approval_mode == "STRICT_EITL"
                    if not (allow_uncat_top or allow_uncat_layer):
                        reason = f" ({sys_info['evidence']})" if sys_info.get("evidence") else ""
                        violations.append(
                            f"{prefix}E_UNCATEGORIZED_ELECTRICAL_SYSTEM: Electrical layer '{ln}' could not be deterministically classified "
                            f"into Normal, Emergency, or CBS{reason}. Never default unknown systems to Normal; confirm explicitly with the engineer "
                            f"and set electrical_system='Normal'|'Emergency'|'CBS' inside dispositions['{ln}']."
                        )


def validate_mapping_contract(
    inspection_dict: dict[str, Any],
    mapping: dict[str, Any],
    actual_source_paths: Sequence[Path] | None = None,
    actual_ref_paths: Sequence[Path] | None = None,
) -> dict[str, Any]:
    """Enforces the Hard Engine Lock Gate. Raises EITLGateError on ANY unapproved or guessed input."""
    violations: list[str] = []

    # 1. File & Inspection Cryptographic Binding (Primary + Optional --ref Reference Files)
    expected_src_sha = str(inspection_dict.get("source_sha256", ""))
    if actual_source_paths:
        live_sha = compute_sha256(actual_source_paths)
        if live_sha != expected_src_sha:
            violations.append(
                f"Source file SHA-256 changed since inspection (expected {expected_src_sha[:12]}, got {live_sha[:12]})."
            )

    expected_refs = [rf for rf in (inspection_dict.get("reference_files") or []) if isinstance(rf, dict)]
    expected_ref_shas = sorted(str(rf.get("sha256", "")) for rf in expected_refs if rf.get("sha256"))
    if actual_ref_paths:
        missing_refs = [str(p) for p in actual_ref_paths if not Path(p).is_file()]
        if missing_refs:
            violations.append(f"Reference file (--ref) not found on disk: {missing_refs}.")
        else:
            live_ref_shas = sorted(compute_sha256([Path(p).resolve()]) for p in actual_ref_paths)
            if live_ref_shas != expected_ref_shas:
                violations.append(
                    "Reference file (--ref) SHA-256 changed or mismatched since inspection; re-run inspect with current reference files."
                )
    elif expected_ref_shas and actual_source_paths:
        violations.append(
            f"Inspection includes {len(expected_ref_shas)} reference file(s) (--ref); pass matching --ref file(s) during validate/calculate so SHA-256 provenance is re-verified."
        )
    if mapping.get("reference_sha256s") is not None:
        map_shas = sorted(str(x) for x in (mapping.get("reference_sha256s") or []))
        if map_shas != expected_ref_shas:
            violations.append("mapping.reference_sha256s does not match inspection.reference_files SHA-256 provenance.")

    if str(mapping.get("source_sha256", "")) != expected_src_sha:
        violations.append("mapping.source_sha256 is missing or does not match inspection.source_sha256.")

    if str(mapping.get("inspection_id", "")) != str(inspection_dict.get("inspection_id", "")):
        violations.append("mapping.inspection_id does not match inspection.inspection_id.")

    # Verify cryptographic inspection_sha256 integrity whenever stamped on inspection.json or mapping.json
    recomputed_insp_sha = compute_inspection_hash(inspection_dict)
    stamped_insp_sha = str(inspection_dict.get("inspection_sha256") or "").strip()
    if stamped_insp_sha and stamped_insp_sha != recomputed_insp_sha:
        violations.append(
            f"inspection.json failed integrity check (inspection_sha256 mismatch: stored {stamped_insp_sha[:12]}, "
            f"computed {recomputed_insp_sha[:12]}). Re-run inspect without tampering with inspection.json."
        )
    map_insp_sha = str(mapping.get("inspection_sha256") or "").strip()
    if map_insp_sha and map_insp_sha != recomputed_insp_sha:
        violations.append(
            f"mapping.inspection_sha256 ({map_insp_sha[:12]}) does not match canonical inspection_sha256 ({recomputed_insp_sha[:12]})."
        )

    raw_storey_mults = mapping.get("storey_multipliers")
    if raw_storey_mults is not None:
        if not isinstance(raw_storey_mults, dict):
            violations.append("storey_multipliers must be an object mapping storey names to positive finite numbers.")
        else:
            for st_k, st_m in raw_storey_mults.items():
                if not _is_finite_num(st_m) or float(st_m) <= 0:
                    violations.append(
                        f"storey_multipliers['{st_k}'] must be a positive finite number (got {st_m!r})."
                    )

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

    def _validate_cad_nts_scope_gate(
        scope_cfg: dict[str, Any],
        eff_disps: dict[str, Any],
        scope_label: str,
    ) -> None:
        if is_pdf or not is_cad:
            return
        prefix = f"[{scope_label}] " if scope_label else ""
        mapped_geom_modes = {
            str(d.get("measurement_mode", "")).strip()
            for d in eff_disps.values()
            if isinstance(d, dict) and str(d.get("status", "")).upper() == "MAPPED"
        }
        if not (
            mapped_geom_modes
            & {
                "raw_length",
                "paired_centerline_length",
                "closed_polygon_area",
                "hatch_area",
                "vertical_wall_area",
                "volume_extruded",
                "electrical_device_drop",
                "electrical_section_riser",
                "electrical_circuit_wire",
            }
        ):
            return
        sel_views: list[dict[str, Any]] = []
        svid = str(scope_cfg.get("view_id") or "").strip()
        if svid and svid in view_by_id:
            sel_views.append(view_by_id[svid])
        for av in scope_cfg.get("active_view_ids") or []:
            if str(av) in view_by_id and view_by_id[str(av)] not in sel_views:
                sel_views.append(view_by_id[str(av)])
        if not sel_views:
            s_rb = scope_cfg.get("region_bbox")
            if isinstance(s_rb, list) and len(s_rb) == 4:
                try:
                    rb_box = box(float(s_rb[0]), float(s_rb[1]), float(s_rb[2]), float(s_rb[3]))
                    for v in views:
                        vb = v.get("bbox")
                        if isinstance(vb, list) and len(vb) == 4:
                            v_box = box(float(vb[0]), float(vb[1]), float(vb[2]), float(vb[3]))
                            if rb_box.intersects(v_box) and rb_box.intersection(v_box).area > 1e-3:
                                sel_views.append(v)
                except Exception:
                    pass
        if not sel_views:
            sel_views = list(views)
        for v in sel_views:
            if bool(v.get("is_nts", False)):
                violations.append(
                    f"{prefix}E_NTS_SLD_BLOCKED: View '{v.get('view_id')}' ('{v.get('title')}') is marked NTS or Single Line / Schematic Diagram; "
                    "geometric measurement is strictly prohibited. Supply SLDs via --ref for structured schedule metadata only, or omit the NTS view."
                )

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
        p2b_cfg = scope_cfg.get("flattened_pdf_electrical")
        if p2b_cfg is None:
            p2b_cfg = mapping.get("flattened_pdf_electrical")
        p2b_enabled = isinstance(p2b_cfg, dict) and bool(p2b_cfg.get("enabled", False))
        has_scaled_geom = bool(
            mapped_geom_modes
            & {
                "raw_length",
                "paired_centerline_length",
                "closed_polygon_area",
                "hatch_area",
                "vertical_wall_area",
                "volume_extruded",
                "electrical_device_drop",
                "electrical_section_riser",
                "electrical_circuit_wire",
            }
        ) or (p2b_enabled and bool(p2b_cfg.get("auto_emit_traced_circuits", True)))

        if p2b_enabled and isinstance(p2b_cfg, dict):
            p2b_disc_meta = (inspection_dict.get("intelligence") or {}).get("electrical_pdf_discovery") or {}
            p2b_mode = str(p2b_disc_meta.get("discovery_mode") or "VISUAL_GALLERY")
            if bool(p2b_cfg.get("auto_emit_symbol_counts", True)) and p2b_mode != "LEGEND_ANCHORED":
                has_gallery_ok = bool(p2b_cfg.get("gallery_confirmed", False)) or bool(p2b_cfg.get("confirmed_clusters"))
                if not (has_gallery_ok and approval_mode == "STRICT_EITL"):
                    violations.append(
                        f"{prefix}E_PDF_SHATTERED_SYMBOL_BLOCKED: flattened_pdf_electrical symbol discovery in "
                        "Legend-Less VISUAL_GALLERY mode requires either attaching a --ref Legend OR confirming the "
                        "numbered visual proof gallery (gallery_confirmed=true / confirmed_clusters under approval.mode='STRICT_EITL')."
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

        if p2b_enabled:
            raster_pages = [
                int(v["page_index"])
                for v in selected_views
                if v.get("page_index") is not None
                and str((pdf_cal_pages.get(int(v["page_index"])) or {}).get("page_mode") or "") == "SCANNED_RASTER"
            ]
            if raster_pages and len(raster_pages) == len(selected_views):
                violations.append(
                    f"{prefix}E_PDF_SHATTERED_SYMBOL_BLOCKED: flattened_pdf_electrical requires vector PDF geometry "
                    f"and is blocked on scanned raster page(s) {raster_pages}."
                )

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
                mapping_cfg=mapping,
                validate_system_split=False,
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
                effective_disps,
                inspection_dict=inspection_dict,
                approval_mode=approval_mode,
                is_cad=is_cad,
                selected_view_types=p_view_types,
                violations=violations,
                scope_label=p_label,
                all_scope_dispositions=effective_disps,
                mapping_cfg=mapping,
            )
            eff_p_scale = float(p_scale) if isinstance(p_scale, (int, float)) and not isinstance(p_scale, bool) else (
                float(raw_scale) if isinstance(raw_scale, (int, float)) and not isinstance(raw_scale, bool) else None
            )
            _validate_cad_nts_scope_gate(p_cfg, effective_disps, p_label)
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
        top_vid = str(mapping.get("view_id") or "").strip()
        region_bbox = mapping.get("region_bbox")
        has_valid_top_rb = (
            isinstance(region_bbox, list)
            and len(region_bbox) == 4
            and all(_is_finite_num(c) for c in region_bbox)
            and float(region_bbox[2]) > float(region_bbox[0])
            and float(region_bbox[3]) > float(region_bbox[1])
        )
        if region_bbox is not None and not has_valid_top_rb:
            violations.append(
                "region_bbox must be 4 finite numbers [min_x, min_y, max_x, max_y] with max_x > min_x and max_y > min_y."
            )
        if top_vid and view_ids_known and top_vid not in view_ids_known:
            violations.append(f"view_id '{top_vid}' does not exist in inspection.views ({sorted(view_ids_known)}).")
        for av in active_views:
            if view_ids_known and str(av) not in view_ids_known:
                violations.append(
                    f"active_view_id '{av}' does not exist in inspection.views ({sorted(view_ids_known)})."
                )
        has_any_mapped_top = isinstance(top_dispositions, dict) and any(
            isinstance(v, dict) and str(v.get("status", "")).upper() == "MAPPED"
            for v in top_dispositions.values()
        )
        audit_only_zero_mapped = bool(mapping.get("audit_only", False)) and not has_any_mapped_top
        if not audit_only_zero_mapped and is_cad and len(views) > 1 and not active_views and not top_vid and not has_valid_top_rb:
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
                all_scope_dispositions=dispositions,
                mapping_cfg=mapping,
            )
            eff_top_scale = float(raw_scale) if isinstance(raw_scale, (int, float)) and not isinstance(raw_scale, bool) else None
            _validate_cad_nts_scope_gate(mapping, dispositions, "")
            _validate_pdf_scope_gate(mapping, dispositions, eff_top_scale, "")
        plans_count = 1
        total_mapped = sum(1 for v in dispositions.values() if isinstance(v, dict) and str(v.get("status", "")).upper() == "MAPPED")
        total_excluded = sum(1 for v in dispositions.values() if isinstance(v, dict) and str(v.get("status", "")).upper() == "EXCLUDED")
        total_deferred = sum(1 for v in dispositions.values() if isinstance(v, dict) and str(v.get("status", "")).upper() == "DEFERRED")

    if violations:
        if any("E_UNGROUNDED_DIMENSION_HALLUCINATION" in v for v in violations):
            err_code = "E_UNGROUNDED_DIMENSION_HALLUCINATION"
        elif any("E_UNPARSED_CONDUCTOR_SPEC" in v for v in violations):
            err_code = "E_UNPARSED_CONDUCTOR_SPEC"
        elif any("E_MULTICORE_MULTIPLIER_VIOLATION" in v for v in violations):
            err_code = "E_MULTICORE_MULTIPLIER_VIOLATION"
        elif any("E_PDF_SHATTERED_SYMBOL_BLOCKED" in v for v in violations):
            err_code = "E_PDF_SHATTERED_SYMBOL_BLOCKED"
        elif any("E_UNCATEGORIZED_ELECTRICAL_SYSTEM" in v for v in violations):
            err_code = "E_UNCATEGORIZED_ELECTRICAL_SYSTEM"
        elif any("E_NTS_SLD_BLOCKED" in v for v in violations):
            err_code = "E_NTS_SLD_BLOCKED"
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
    """Confirms a dimension_evidence_ref actually exists in DrawingIntelligence (primary or --ref files)."""
    if not evidence_ref or not isinstance(evidence_ref, str):
        return False
    intel = inspection_dict.get("intelligence", {})
    ref = evidence_ref.strip()
    if ref.startswith("LEVEL_DELTA:"):
        deltas = [d for d in (intel.get("inferred_level_deltas") or []) if isinstance(d, dict)]
        levels = [lv for lv in (intel.get("spot_levels") or []) if isinstance(lv, dict)]
        if not deltas and len(levels) < 2:
            return False
        body = ref.split(":", 1)[1].strip()
        if not body:
            return False
        low_b = body.lower()
        # 1. Exact ref_id or view_id match first (so LEVEL_DELTA:REF_1 and LEVEL_DELTA:VIEW_1 resolve cleanly)
        if any(
            low_b == str(d.get("ref_id", "")).lower()
            or low_b == str(d.get("view_id", "")).lower()
            or str(d.get("view_id", "")).lower().endswith(f":{low_b}")
            for d in deltas
        ):
            return True
        known_levels = [float(lv["elevation_value"]) for lv in levels if _is_finite_num(lv.get("elevation_value"))]
        known_deltas = [float(d["delta"]) for d in deltas if _is_finite_num(d.get("delta"))]
        # 2. Strict arrow elevation pair (e.g., LEVEL_DELTA:0.0->7.0 or LEVEL_DELTA:REF_1:0.0->3.6)
        m_arrow = re.fullmatch(
            r"(?:([A-Za-z0-9_\-]+):)?\s*([+\-]?\d+(?:\.\d+)?)\s*->\s*([+\-]?\d+(?:\.\d+)?)\s*m?",
            body,
            re.IGNORECASE,
        )
        if m_arrow:
            tag_prefix = (m_arrow.group(1) or "").strip().lower()
            if tag_prefix and not any(
                tag_prefix == str(d.get("ref_id", "")).lower()
                or tag_prefix == str(d.get("view_id", "")).lower()
                for d in deltas
            ):
                return False
            v1, v2 = float(m_arrow.group(2)), float(m_arrow.group(3))
            lo, hi = min(v1, v2), max(v1, v2)
            has_pair = any(abs(lv - lo) <= 0.02 for lv in known_levels) and any(abs(lv - hi) <= 0.02 for lv in known_levels)
            has_delta = any(abs(kd - (hi - lo)) <= 0.02 for kd in known_deltas)
            return has_pair or has_delta
        # 3. Strict pure numeric delta/elevation body only (blocks LEVEL_DELTA:FAKE_3.6!)
        m_single = re.fullmatch(r"([+\-]?\d+(?:\.\d+)?)\s*m?", body, re.IGNORECASE)
        if m_single:
            val = float(m_single.group(1))
            return any(abs(kd - abs(val)) <= 0.02 for kd in known_deltas) or any(abs(lv - val) <= 0.02 for lv in known_levels)
        return False
    if ref.startswith("SCHEDULE:"):
        sid = ref.split(":", 1)[1].strip()
        return bool(sid) and any(s.get("schedule_id") == sid for s in intel.get("schedules", []))
    if ref.startswith("CALLOUT:"):
        needle = ref.split(":", 1)[1].strip().lower()
        return bool(needle) and any(
            needle in str(c.get("text", "")).lower() or needle == str(c.get("handle", "")).lower()
            for c in intel.get("inline_callouts", [])
        )
    return ref == "USER_EXPLICIT_PROMPT"


def run_calculation(
    source_paths: Sequence[str | Path],
    inspection_dict: dict[str, Any],
    mapping: dict[str, Any],
    proofs_dir: Path | None = None,
    cache_dir: Path | None = None,
    license_info: LicenseInfo | None = None,
    ref_paths: Sequence[str | Path] | None = None,
    sheet_spec: dict[str, Any] | None = None,
) -> QTOResult:
    """Executes 100% deterministic QTO calculation after verifying the Hard Engine Lock Gate."""
    resolved_paths = [Path(p).resolve() for p in source_paths]
    resolved_refs = [Path(p).resolve() for p in ref_paths] if ref_paths else None
    validate_mapping_contract(
        inspection_dict,
        mapping,
        actual_source_paths=resolved_paths,
        actual_ref_paths=resolved_refs,
    )

    eff_mapping = mapping
    if isinstance(sheet_spec, dict):
        merged_spec = dict(mapping.get("sheet_spec") or {}) if isinstance(mapping.get("sheet_spec"), dict) else {}
        merged_spec.update(sheet_spec)
        eff_mapping = {**mapping, "sheet_spec": merged_spec}

    adapter = create_adapter(resolved_paths, cache_dir=cache_dir)
    unit_scale = float(eff_mapping["unit_scale_to_m"])
    mom_rules = resolve_mom_rules(str(eff_mapping["mom_standard"]), eff_mapping.get("mom_overrides"))
    coding_system = str(eff_mapping.get("coding_system", "NATIVE_DRAWING"))
    approval_mode = str(eff_mapping["approval"]["mode"]).upper()
    proof_mode: VisualProofMode = eff_mapping.get("visual_proof_mode", "embedded_summary")

    top_disps: dict[str, dict[str, Any]] = eff_mapping.get("dispositions") or {}
    excluded_layers = sorted(k for k, v in top_disps.items() if isinstance(v, dict) and str(v.get("status", "")).upper() == "EXCLUDED")
    deferred_layers = sorted(k for k, v in top_disps.items() if isinstance(v, dict) and str(v.get("status", "")).upper() == "DEFERRED")

    if adapter.__class__.__name__ == "IFCAdapter":
        return _calculate_ifc(
            adapter=adapter,
            inspection_dict=inspection_dict,
            mapping=eff_mapping,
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
        mapping=eff_mapping,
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
            if int(prec.get("raw_path_op_count", 0)) > 120_000 and str(prec.get("page_mode", "")) != "SCANNED_RASTER":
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
    room_polys: list[tuple[Any, str]] = []
    closed_poly_items = [
        it for it in items if it.geom_kind == "closed_poly" and it.geom is not None and not it.geom.is_empty
    ]
    for rm in intel.get("rooms", []):
        rb = rm.get("bbox", [])
        if len(rb) == 4:
            rb_f = [float(x) for x in rb]
            rm_layer = str(rm.get("layer") or "")
            rm_area = float(rm.get("area_raw") or 0.0)
            rm_c = rm.get("centroid") or []
            matched_poly: Any = None
            best_score = float("inf")
            for cp in closed_poly_items:
                if rm_layer and cp.layer != rm_layer:
                    continue
                cb = cp.geom.bounds
                span = max(rb_f[2] - rb_f[0], rb_f[3] - rb_f[1], 1.0)
                tol_b = max(1e-3, span * 1e-3)
                if (
                    abs(cb[0] - rb_f[0]) <= tol_b
                    and abs(cb[1] - rb_f[1]) <= tol_b
                    and abs(cb[2] - rb_f[2]) <= tol_b
                    and abs(cb[3] - rb_f[3]) <= tol_b
                ):
                    score = abs(float(cp.geom.area) - rm_area) if rm_area > 0 else 0.0
                    if len(rm_c) == 2 and not cp.geom.contains(Point(float(rm_c[0]), float(rm_c[1]))):
                        score += span
                    if score < best_score:
                        best_score = score
                        matched_poly = cp.geom
            room_polys.append((matched_poly if matched_poly is not None else box(*rb_f), str(rm.get("name", ""))))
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
        used_rule_ids: set[str] | None = None,
        scope_p2b_cfg: dict[str, Any] | None = None,
    ) -> tuple[
        list[QTOGroupSummary],
        list[QTOEntityRow],
        list[DefectItem],
        int,
        list[dict[str, Any]],
        dict[str, Any],
        dict[str, Any],
        list[str],
    ]:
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
        electrical_params: list[dict[str, Any]] = []
        scope_drop_registry: dict[str, dict[str, Any]] = {}
        scope_riser_registry: dict[str, dict[str, Any]] = {}
        scope_used_rule_ids: set[str] = used_rule_ids if used_rule_ids is not None else set()

        def _alloc_rule_id(raw_base: str) -> str:
            cleaned = re.sub(r"[^A-Za-z0-9_\-]", "_", raw_base.strip()) or "RULE"
            if group_prefix:
                p_tag = re.sub(r"[^A-Za-z0-9_\-]", "_", group_prefix.split("_", 1)[0])
                if p_tag and not cleaned.startswith(f"{p_tag}_"):
                    cleaned = f"{p_tag}_{cleaned}"
            cand = cleaned
            sfx = 2
            while cand in scope_used_rule_ids:
                cand = f"{cleaned}_{sfx}"
                sfx += 1
            scope_used_rule_ids.add(cand)
            return cand

        row_seq = row_seq_start

        # Phase 2B Flattened-PDF Electrical Symbol Discovery & Drawn Circuit Graph Tracing
        eff_p2b_cfg: dict[str, Any] = {}
        if isinstance(mapping.get("flattened_pdf_electrical"), dict):
            eff_p2b_cfg.update(mapping["flattened_pdf_electrical"])
        if isinstance(scope_p2b_cfg, dict):
            eff_p2b_cfg.update(scope_p2b_cfg)
        p2b_enabled = bool(eff_p2b_cfg.get("enabled", False))
        p2b_zone_bindings: dict[str, Any] | None = None
        raw_zb = eff_p2b_cfg.get("zone_db_bindings") or mapping.get("electrical_pdf_zone_bindings")
        if isinstance(raw_zb, dict) and raw_zb:
            p2b_zone_bindings = {
                str(k): (
                    {str(sk): str(sv) for sk, sv in v.items() if sk and sv}
                    if isinstance(v, dict)
                    else str(v)
                )
                for k, v in raw_zb.items()
                if k and v
            }
        insp_p2b_raw = intel.get("electrical_pdf_discovery") if isinstance(intel.get("electrical_pdf_discovery"), dict) else {}
        has_sym_cid_disp = any(
            isinstance(d, dict) and str(d.get("status", "")).upper() == "MAPPED" and bool(d.get("symbol_cluster_id"))
            for d in dispositions.values()
        )
        has_any_elec_disp = any(
            isinstance(d, dict)
            and str(d.get("status", "")).upper() == "MAPPED"
            and _is_electrical_disposition(ln, d, inspection_dict)
            for ln, d in dispositions.items()
        )
        has_mapped_any = any(
            isinstance(d, dict) and str(d.get("status", "")).upper() == "MAPPED"
            for d in dispositions.values()
        )
        phase2b_disc: Any = None
        if is_pdf and (
            p2b_enabled
            or has_sym_cid_disp
            or (bool(insp_p2b_raw.get("active", False)) and (has_any_elec_disp or not has_mapped_any))
        ):
            scope_texts = (
                [t for t in texts if crop_poly.intersects(Point(float(t.x), float(t.y)))]
                if crop_poly is not None
                else list(texts)
            )
            style_sigs = adapter.get_style_signatures() if hasattr(adapter, "get_style_signatures") else {}
            insp_scheds = intel.get("schedules") or []
            insp_leg_tpls = insp_p2b_raw.get("legend_templates") if isinstance(insp_p2b_raw.get("legend_templates"), dict) else None
            cached_disc = adapter.get_electrical_pdf_discovery() if hasattr(adapter, "get_electrical_pdf_discovery") else None
            if (
                cached_disc is not None
                and getattr(cached_disc, "active", False)
                and crop_poly is None
                and not p2b_zone_bindings
                and not insp_leg_tpls
                and not insp_scheds
                and abs(float(getattr(cached_disc, "unit_scale_to_m", 0.0)) - scope_unit_scale) < 1e-9
            ):
                phase2b_disc = cached_disc
            else:
                phase2b_disc = analyze_flattened_electrical_pdf(
                    items=filtered_items,
                    texts=scope_texts,
                    style_signatures=style_sigs,
                    schedules=insp_scheds,
                    legend_schedules=insp_scheds,
                    legend_templates_override=insp_leg_tpls,
                    unit_scale_to_m=scope_unit_scale,
                    confirmed_zone_bindings=p2b_zone_bindings,
                    force_active=p2b_enabled or has_sym_cid_disp,
                )
        explicitly_mapped_sym_clusters: set[str] = set()

        # Precompute Normal / Emergency / CBS electrical system assignments across this scope
        scope_layer_systems: dict[str, dict[str, str]] = {}
        scope_has_classified_sys = False
        for d_ln, d_cfg in dispositions.items():
            if isinstance(d_cfg, dict) and str(d_cfg.get("status", "")).upper() == "MAPPED" and _is_electrical_disposition(d_ln, d_cfg, inspection_dict):
                s_info = _resolve_layer_electrical_system(d_ln, d_cfg, inspection_dict, dispositions)
                scope_layer_systems[d_ln] = s_info
                if s_info["system"] in ("Normal", "Emergency", "CBS"):
                    scope_has_classified_sys = True
        scope_sys_split_active = bool(mapping.get("electrical_system_split", False)) or scope_has_classified_sys

        def _elec_group_meta(
            layer_name_k: str,
            category_name: str,
            base_meta: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            m_out = dict(base_meta or {})
            if scope_sys_split_active and layer_name_k in scope_layer_systems:
                m_out["electrical_system"] = scope_layer_systems[layer_name_k]["system"]
                m_out["electrical_system_source"] = scope_layer_systems[layer_name_k]["source"]
                m_out["electrical_category"] = category_name
            return m_out

        # Process electrical_circuit_wire AFTER device drops & section risers so linked drop/riser totals resolve cleanly
        ordered_disps = sorted(
            dispositions.items(),
            key=lambda kv: (
                1 if isinstance(kv[1], dict) and str(kv[1].get("measurement_mode", "")).strip() == "electrical_circuit_wire" else 0,
                kv[0],
            ),
        )

        for lname, cfg in ordered_disps:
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
                attr_filter = cfg.get("block_attr_filter") if isinstance(cfg.get("block_attr_filter"), dict) else None
                for br in l_brefs:
                    bname = br.effective_block_name or br.block_name
                    if target_blocks and bname not in target_blocks:
                        continue
                    br_attrs = dict(br.attributes) if br.attributes else {}
                    if attr_filter and any(
                        str(br_attrs.get(str(fk), "")).strip().lower() != str(fv).strip().lower()
                        for fk, fv in attr_filter.items()
                    ):
                        continue
                    raw_b = list(br.geom.bounds) if br.geom else [0.0, 0.0, 0.0, 0.0]
                    if br.geom is not None:
                        measured_geoms_by_group[group_key].append(br.geom)
                    note_txt = f"Dynamic/Block: {bname}"
                    row_meta: dict[str, Any] = {}
                    if br_attrs:
                        row_meta["attributes"] = br_attrs
                        attr_pairs = ", ".join(
                            f"{k}={v}" for k, v in list(br_attrs.items())[:8] if str(v).strip()
                        )
                        if attr_pairs:
                            note_txt = f"{note_txt}; {attr_pairs}"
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
                            notes=note_txt,
                            metadata=row_meta,
                        )
                    )
                    row_seq += 1

            elif mode == "entity_count":
                unit_str = "No."
                req_cid = str(cfg.get("symbol_cluster_id") or "").strip() if is_pdf else ""
                if req_cid and phase2b_disc is not None and getattr(phase2b_disc, "active", False):
                    explicitly_mapped_sym_clusters.add(req_cid)
                    sym_insts = [s for s in phase2b_disc.symbol_instances if s.cluster_id == req_cid]
                    if cfg.get("confirmed_symbol_count") is not None:
                        exp_cnt = int(cfg["confirmed_symbol_count"])
                        if len(sym_insts) != exp_cnt:
                            raise EITLGateError(
                                "E_PDF_SHATTERED_SYMBOL_BLOCKED",
                                f"Flattened PDF symbol cluster '{req_cid}' counted {len(sym_insts)} instance(s), "
                                f"which disagrees with confirmed_symbol_count={exp_cnt}.",
                                [
                                    f"E_PDF_SHATTERED_SYMBOL_BLOCKED: Cluster '{req_cid}' counted {len(sym_insts)} vs confirmed_symbol_count={exp_cnt}."
                                ],
                            )
                    for inst in sym_insts:
                        ib = list(inst.bbox_mm)
                        ig = box(ib[0], ib[1], ib[2], ib[3]) if (ib[2] > ib[0] and ib[3] > ib[1]) else Point(inst.centroid_mm[0], inst.centroid_mm[1])
                        measured_geoms_by_group[group_key].append(ig)
                        group_rows.append(
                            QTOEntityRow(
                                row_id=f"R{row_seq:04d}",
                                group_key=group_key,
                                group_title=group_title,
                                code=code,
                                discipline=discipline,
                                location_storey=location,
                                grid_ref=locate_on_grid(grid_sys, ib),
                                room_ref=_find_room(ig),
                                layer_or_class=lname,
                                entity_handle_or_id=inst.instance_id,
                                entity_type=f"PDF_SYMBOL:{req_cid}",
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
                                bbox_m=[round(v * scope_unit_scale, 4) for v in ib],
                                notes=f"Flattened PDF Symbol {inst.label} (rot {inst.rotation_deg:.0f} deg)",
                            )
                        )
                        row_seq += 1
                else:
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
                    # Separate vertical 3D risers (Point anchor with 3D raw_length) & non-overlapping curves/ARCs
                    vert_3d_items = [
                        it for it in line_candidates if bool((it.metadata or {}).get("is_vertical_3d", False))
                    ]
                    horiz_candidates = [
                        it for it in line_candidates if not bool((it.metadata or {}).get("is_vertical_3d", False))
                    ]
                    ov_handles_set = set(ov.overlapping_handles)
                    if dedup_overlaps and ov.overlap_excess_length > collinear_tol_raw * 5:
                        # Preserve exact analytical ARC/SPLINE/3D-sloped items that did not participate in collinear overlap
                        non_ov_curved = [
                            it
                            for it in horiz_candidates
                            if it.root_handle not in ov_handles_set
                            and (
                                it.dxftype in ("ARC", "CIRCLE", "ELLIPSE", "SPLINE")
                                or abs(it.raw_length - (it.geom.length if it.geom is not None else 0.0)) > collinear_tol_raw
                            )
                        ]
                        non_ov_curved_ids = {id(it) for it in non_ov_curved}
                        if non_ov_curved:
                            rem_items = [it for it in horiz_candidates if id(it) not in non_ov_curved_ids]
                            ov_use = analyze_and_deduplicate_lines(rem_items, collinear_tol=collinear_tol_raw)
                        else:
                            ov_use = ov
                        for it in non_ov_curved:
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
                        raw_segs_for_pipe = list(ov_use.merged_segments)
                        for seg_idx, seg in enumerate(raw_segs_for_pipe, start=1):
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
                        raw_segs_for_pipe = [
                            s for it in horiz_candidates if it.geom is not None for s in _iter_boundary_linestrings(it.geom)
                        ]
                        for it in horiz_candidates:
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
                    # Emit pure 3D vertical risers (e.g. DXF LINE with dx=dy=0, dz!=0)
                    for vit in vert_3d_items:
                        len_m = round(vit.raw_length * scope_unit_scale, 4)
                        if len_m <= 1e-5:
                            continue
                        if vit.geom is not None:
                            measured_geoms_by_group[group_key].append(vit.geom)
                        raw_b = list(vit.geom.bounds) if vit.geom else [0.0] * 4
                        group_rows.append(
                            QTOEntityRow(
                                row_id=f"R{row_seq:04d}",
                                group_key=group_key,
                                group_title=group_title,
                                code=code,
                                discipline=discipline,
                                location_storey=location,
                                grid_ref=locate_on_grid(grid_sys, raw_b),
                                room_ref=_find_room(vit.geom),
                                layer_or_class=lname,
                                entity_handle_or_id=vit.root_handle,
                                entity_type=f"{vit.dxftype}_3D_VERTICAL",
                                measurement_mode=mode,
                                count=1.0,
                                length_m=len_m,
                                width_or_thk_m=0.0,
                                height_m=len_m,
                                gross_qty=len_m,
                                deduction_qty=0.0,
                                net_qty=len_m,
                                unit=unit_str,
                                dimension_source=dim_source,
                                decision_source=dec_source,
                                bbox_m=_bbox_m(vit.geom, scope_unit_scale),
                                notes="3D vertical run (Z-axis length preserved)",
                            )
                        )
                        row_seq += 1

                    # MOM measure_pipes_over_fittings: bridge short collinear pipe gaps spanned by a fitting block/symbol
                    is_pipe_like = bool(
                        re.search(r"pipe|water|drain|sewer|fire|sprink|plumb|chw|gas|hydr", f"{lname} {group_title} {discipline}", re.I)
                    )
                    if (
                        bool(mom_rules.get("measure_pipes_over_fittings", True))
                        and is_pipe_like
                        and len(raw_segs_for_pipe) >= 2
                    ):
                        fit_max_gap_raw = float(cfg.get("pipe_fitting_max_gap_m", 0.50)) / scope_unit_scale
                        fit_min_gap_raw = max(collinear_tol_raw * 2.0, 0.01 / scope_unit_scale)
                        fit_snap_raw = max(fit_max_gap_raw * 0.75, 0.25 / scope_unit_scale)
                        # Collect fitting/valve block centroids on this or sibling MEP layers
                        fit_pts: list[tuple[float, float]] = []
                        for br_f in filtered_brefs:
                            if br_f.geom is None or br_f.geom.is_empty:
                                continue
                            bn = (br_f.effective_block_name or br_f.block_name or "").lower()
                            ly = (br_f.layer or "").lower()
                            if (
                                br_f.layer == lname
                                or re.search(r"fit|valve|tee|elbow|coup|union|reducer|flange|check|gate|ball|strainer", f"{bn} {ly}")
                            ):
                                cp_f = br_f.geom.centroid
                                fit_pts.append((float(cp_f.x), float(cp_f.y)))
                        # Extract endpoint vectors of straight pipe segments
                        pipe_ends: list[tuple[int, int, tuple[float, float], tuple[float, float]]] = []
                        for si, seg in enumerate(raw_segs_for_pipe):
                            sc = list(seg.coords)
                            if len(sc) < 2:
                                continue
                            p0, p1 = (float(sc[0][0]), float(sc[0][1])), (float(sc[-1][0]), float(sc[-1][1]))
                            sl = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
                            if sl <= 1e-6:
                                continue
                            ux, uy = (p1[0] - p0[0]) / sl, (p1[1] - p0[1]) / sl
                            pipe_ends.append((si, 0, p0, (-ux, -uy)))
                            pipe_ends.append((si, 1, p1, (ux, uy)))
                        used_ends: set[tuple[int, int]] = set()
                        fit_bridge_raw = 0.0
                        fit_bridge_cnt = 0
                        for ia in range(len(pipe_ends)):
                            sa, ea, pa, da = pipe_ends[ia]
                            if (sa, ea) in used_ends:
                                continue
                            best_ib = -1
                            best_gap = fit_max_gap_raw + 1.0
                            for ib in range(ia + 1, len(pipe_ends)):
                                sb, eb, pb, db = pipe_ends[ib]
                                if sb == sa or (sb, eb) in used_ends:
                                    continue
                                # Must point approximately toward each other (collinear opposite)
                                if (da[0] * db[0] + da[1] * db[1]) > -0.96:
                                    continue
                                gx, gy = pb[0] - pa[0], pb[1] - pa[1]
                                gap_d = math.hypot(gx, gy)
                                if not (fit_min_gap_raw <= gap_d <= fit_max_gap_raw):
                                    continue
                                # Gap vector aligned with da
                                dot_g = (gx * da[0] + gy * da[1]) / gap_d
                                perp_g = abs(gx * (-da[1]) + gy * da[0])
                                if dot_g < 0.96 or perp_g > max(collinear_tol_raw * 5.0, 0.05 / scope_unit_scale):
                                    continue
                                # Require a fitting block near gap midpoint (or explicit pipe_fitting_bridge=True)
                                mx, my = 0.5 * (pa[0] + pb[0]), 0.5 * (pa[1] + pb[1])
                                has_fit_near = bool(cfg.get("bridge_pipe_fitting_gaps", False)) or any(
                                    math.hypot(fx - mx, fy - my) <= fit_snap_raw for fx, fy in fit_pts
                                )
                                if has_fit_near and gap_d < best_gap:
                                    best_gap = gap_d
                                    best_ib = ib
                            if best_ib >= 0:
                                sb, eb, pb, _ = pipe_ends[best_ib]
                                used_ends.add((sa, ea))
                                used_ends.add((sb, eb))
                                fit_bridge_raw += best_gap
                                fit_bridge_cnt += 1
                                measured_geoms_by_group[group_key].append(LineString([pa, pb]))
                        if fit_bridge_raw > 1e-6:
                            fb_m = round(fit_bridge_raw * scope_unit_scale, 4)
                            group_rows.append(
                                QTOEntityRow(
                                    row_id=f"R{row_seq:04d}",
                                    group_key=group_key,
                                    group_title=group_title,
                                    code=code,
                                    discipline=discipline,
                                    location_storey=location,
                                    grid_ref="",
                                    room_ref="",
                                    layer_or_class=lname,
                                    entity_handle_or_id=f"MOM_FITTING_BRIDGE_{fit_bridge_cnt}",
                                    entity_type="MOM_PIPE_OVER_FITTINGS",
                                    measurement_mode=mode,
                                    count=float(fit_bridge_cnt),
                                    length_m=fb_m,
                                    width_or_thk_m=0.0,
                                    height_m=0.0,
                                    gross_qty=fb_m,
                                    deduction_qty=0.0,
                                    net_qty=fb_m,
                                    unit=unit_str,
                                    dimension_source=dim_source,
                                    decision_source=dec_source,
                                    notes=f"MOM={mom_rules['code']} measure_pipes_over_fittings ({fit_bridge_cnt} fitting gaps bridged)",
                                )
                            )
                            row_seq += 1

                elif mode in ("paired_centerline_length", "vertical_wall_area"):
                    is_duct_layer = bool(
                        re.search(r"duct|hvac|ahu|fcu|vav", f"{lname} {group_title} {discipline}", re.I)
                    )
                    default_max_thk = 1.50 if is_duct_layer else 0.85
                    min_thk_m = float(cfg.get("min_wall_thickness_m", 0.06))
                    max_thk_m = float(cfg.get("max_wall_thickness_m", default_max_thk))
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
                            s
                            for it in line_candidates
                            if it.geom is not None
                            for s in _iter_boundary_linestrings(it.geom)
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
                        # Curved multi-vertex wall fallback (where individual arc chords are shorter than 0.35 * w_raw)
                        for s in _segs:
                            coords = list(s.coords)
                            if len(coords) < 3 or s.length < max(0.35 * w_raw, 1e-4):
                                continue
                            sd = s.distance(op_pt)
                            if sd > min(near_tol, snap_r, _band_raw):
                                continue
                            cum_len = 0.0
                            best_proj = 0.0
                            best_seg_d = float("inf")
                            for k in range(len(coords) - 1):
                                a, b = coords[k], coords[k + 1]
                                dx, dy = b[0] - a[0], b[1] - a[1]
                                elen = math.hypot(dx, dy)
                                if elen < 1e-6:
                                    continue
                                t_proj = ((op_pt.x - a[0]) * dx + (op_pt.y - a[1]) * dy) / elen
                                t_cl = max(0.0, min(elen, t_proj))
                                ed = math.hypot(op_pt.x - (a[0] + (t_cl / elen) * dx), op_pt.y - (a[1] + (t_cl / elen) * dy))
                                if ed < best_seg_d:
                                    best_seg_d = ed
                                    best_proj = cum_len + t_cl
                                cum_len += elen
                            margin_c = min(0.22 * w_raw, 0.25 * cum_len)
                            if best_seg_d <= min(near_tol, snap_r, _band_raw) and margin_c <= best_proj <= (cum_len - margin_c):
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
                                if _opening_bridged_by_wall(op_pt, w_m, snap_r_raw):
                                    consumed_opening_handles.add(op_h)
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
                        # When multiple distinct widths (e.g. 300/400/600 mm GI ducts) coexist on one layer,
                        # emit one ledger row per distinct width band while preserving exact group subtotal.
                        width_bands_m: dict[float, float] = defaultdict(float)
                        if use_pairing and cfg.get("thickness_m") is None and getattr(pw, "pair_widths_raw", None):
                            for w_raw_item, l_raw_item in pw.pair_widths_raw:
                                w_m_band = round(float(w_raw_item) * scope_unit_scale, 2)
                                if w_m_band > 0 and l_raw_item > 1e-6:
                                    width_bands_m[w_m_band] += float(l_raw_item) * scope_unit_scale
                        if len(width_bands_m) >= 2 and ded_len_m <= 1e-6:
                            band_keys = sorted(width_bands_m.keys())
                            band_sum = sum(width_bands_m.values())
                            scale_adj = (eff_len_m / band_sum) if band_sum > 1e-6 else 1.0
                            running_l = 0.0
                            for b_idx, w_band in enumerate(band_keys):
                                if b_idx == len(band_keys) - 1:
                                    b_len = max(0.0, round(eff_len_m - running_l, 4))
                                else:
                                    b_len = round(width_bands_m[w_band] * scale_adj, 4)
                                    running_l += b_len
                                if b_len <= 1e-5:
                                    continue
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
                                        entity_handle_or_id=f"{lname}_W{round(w_band * 1000)}mm",
                                        entity_type="PAIRED_WALL_CENTERLINE",
                                        measurement_mode=mode,
                                        count=1.0,
                                        length_m=b_len,
                                        width_or_thk_m=w_band,
                                        height_m=0.0,
                                        gross_qty=b_len,
                                        deduction_qty=0.0,
                                        net_qty=b_len,
                                        unit=unit_str,
                                        dimension_source=dim_source,
                                        decision_source=dec_source,
                                        bbox_m=[round(v * scope_unit_scale, 4) for v in agg_raw_b],
                                        notes=f"Width band {w_band * 1000:.0f} mm (Paired CL={b_len:.2f} m)",
                                    )
                                )
                                row_seq += 1
                        else:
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
                                if not _opening_bridged_by_wall(op_pt, w_m, snap_r_raw):
                                    skipped_gapped_openings += 1
                                    continue
                                consumed_opening_handles.add(op_h)
                                op_area = round(w_m * min(oh_m, h_m), 4)
                                if should_deduct_void(
                                    op_area,
                                    min_ded_area,
                                    exclusive=bool(mom_rules.get("exclusive_void_threshold", False)),
                                ):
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

                # Support 2-line parallel walls (e.g. retaining walls) under volume_extruded when no closed polygons exist
                line_vol_candidates = [x for x in l_items if x.geom_kind in ("curve_or_line", "open_poly")]
                if is_vol and (bool(cfg.get("double_line_wall", False)) or (not target_area_items and line_vol_candidates)):
                    min_thk_m = float(cfg.get("min_wall_thickness_m", 0.06))
                    max_thk_m = float(cfg.get("max_wall_thickness_m", 1.50))
                    pw_v, _ov_v, base_segs_v = compute_paired_wall_centerlines_from_items(
                        line_vol_candidates,
                        min_thickness_raw=min_thk_m / scope_unit_scale,
                        max_thickness_raw=max_thk_m / scope_unit_scale,
                        collinear_tol=collinear_tol_raw,
                        dedup_overlaps=dedup_overlaps,
                    )
                    eff_len_m = round(pw_v.centerline_length * scope_unit_scale, 4)
                    thk_m = (
                        round(float(cfg["thickness_m"]), 4)
                        if cfg.get("thickness_m") is not None
                        else (round(pw_v.detected_thicknesses[0] * scope_unit_scale, 4) if pw_v.detected_thicknesses else 0.0)
                    )
                    if eff_len_m > 1e-5 and thk_m > 1e-5:
                        wall_geoms_v = list(base_segs_v) if base_segs_v else [it.geom for it in line_vol_candidates if it.geom is not None]
                        measured_geoms_by_group[group_key].extend(wall_geoms_v)
                        gross_v = round(eff_len_m * thk_m * h_m, 4)
                        all_bv = [it.geom.bounds for it in line_vol_candidates if it.geom]
                        agg_raw_bv = (
                            [
                                min(b[0] for b in all_bv),
                                min(b[1] for b in all_bv),
                                max(b[2] for b in all_bv),
                                max(b[3] for b in all_bv),
                            ]
                            if all_bv
                            else [0.0] * 4
                        )
                        sample_hv = ",".join(it.root_handle for it in line_vol_candidates[:5])
                        group_rows.append(
                            QTOEntityRow(
                                row_id=f"R{row_seq:04d}",
                                group_key=group_key,
                                group_title=group_title,
                                code=code,
                                discipline=discipline,
                                location_storey=location,
                                grid_ref=locate_on_grid(grid_sys, agg_raw_bv),
                                room_ref="",
                                layer_or_class=lname,
                                entity_handle_or_id=sample_hv or lname,
                                entity_type="WALL_VOLUME_EXTRUSION",
                                measurement_mode=mode,
                                count=1.0,
                                length_m=eff_len_m,
                                width_or_thk_m=thk_m,
                                height_m=h_m,
                                gross_qty=gross_v,
                                deduction_qty=0.0,
                                net_qty=gross_v,
                                unit=unit_str,
                                dimension_source=dim_source,
                                decision_source=dec_source,
                                bbox_m=[round(v * scope_unit_scale, 4) for v in agg_raw_bv],
                                notes=f"2-Line Wall Extrusion (L={eff_len_m:.2f} m, T={thk_m:.3f} m, H={h_m:.2f} m)",
                            )
                        )
                        row_seq += 1

                # Surface any self-intersecting bowtie polygons transparently
                si_handles = [
                    it.root_handle for it in target_area_items if bool((it.metadata or {}).get("self_intersecting", False))
                ]
                if si_handles:
                    quarantined.append(
                        DefectItem(
                            code="SELF_INTERSECTING_POLYGON",
                            severity="MEDIUM",
                            category="GEOMETRY_CLOSURE",
                            message=(
                                f"Layer '{lname}' contains {len(si_handles)} self-intersecting polygon(s); "
                                "repaired via planar lobe decomposition so net positive area is conserved."
                            ),
                            layer_or_class=lname,
                            entity_ids=si_handles[:20],
                        )
                    )

                # MOM-governed nested island / slab-void hole subtraction (both closed_poly islands & HATCH voids)
                min_void_m2 = float(mom_rules.get("min_slab_void_deduction_m2", 0.0))
                excl_void = bool(mom_rules.get("exclusive_void_threshold", False))
                min_void_raw = min_void_m2 / (scope_unit_scale ** 2) if scope_unit_scale > 0 else 0.0

                deduct_nested_islands = bool(cfg.get("deduct_nested_islands", True))
                void_info_by_id: dict[int, tuple[float, float, int, list[Any]]] = {}
                if target_area_items and deduct_nested_islands:
                    island_results = subtract_nested_island_polygons(
                        target_area_items,
                        min_void_area_raw=min_void_raw,
                        strict_gt=excl_void,
                    )
                    adjusted_items: list[ExtractedGeomItem] = []
                    for ir in island_results:
                        src_it = ir.item
                        adj_it = ExtractedGeomItem(
                            handle=src_it.handle,
                            root_handle=src_it.root_handle,
                            layer=src_it.layer,
                            dxftype=src_it.dxftype,
                            geom_kind=src_it.geom_kind,
                            geom=ir.net_geom,
                            raw_length=src_it.raw_length,
                            raw_area=ir.net_area_raw,
                            is_closed=src_it.is_closed,
                            open_gap_raw=src_it.open_gap_raw,
                            block_name=src_it.block_name,
                            effective_block_name=src_it.effective_block_name,
                            block_scale=src_it.block_scale,
                            attributes=dict(src_it.attributes),
                            metadata=dict(src_it.metadata),
                            gross_outer_area_raw=ir.gross_area_raw,
                            hole_areas_raw=list(src_it.hole_areas_raw),
                            hole_geoms=list(ir.deducted_hole_geoms),
                        )
                        adjusted_items.append(adj_it)
                        void_info_by_id[id(adj_it)] = (
                            ir.gross_area_raw,
                            ir.deducted_area_raw,
                            len(ir.skipped_small_void_areas_raw),
                            list(ir.deducted_hole_geoms),
                        )
                    target_area_items = adjusted_items

                # Conservation-of-Area Overlapping Polygon Decomposition (default ON; opt-out via deduplicate_polygon_overlaps=false)
                dedup_poly_ov = bool(cfg.get("deduplicate_polygon_overlaps", mapping.get("deduplicate_polygon_overlaps", True)))
                if dedup_poly_ov and len(target_area_items) >= 2:
                    decomposed = decompose_overlapping_polygons(target_area_items, precedence=str(cfg.get("overlap_precedence", "compact_first")))
                else:
                    decomposed = [(it, it.geom, None, 0.0, []) for it in target_area_items]

                total_poly_overlap_m2 = 0.0
                overlap_peer_handles: list[str] = []
                for it, net_geom, ded_geom, ded_area_raw, peers in decomposed:
                    scale_sq = scope_unit_scale ** 2
                    v_info = void_info_by_id.get(id(it))
                    gross_area_raw = v_info[0] if v_info is not None else it.raw_area
                    void_ded_raw = v_info[1] if v_info is not None else 0.0
                    skipped_void_cnt = v_info[2] if v_info is not None else 0

                    gross_area_m2 = round(gross_area_raw * scale_sq, 4)
                    void_ded_m2 = round(void_ded_raw * scale_sq, 4)
                    ov_ded_m2 = round(ded_area_raw * scale_sq, 4)
                    total_ded_area_m2 = round(void_ded_m2 + ov_ded_m2, 4)
                    net_area_m2 = max(0.0, round(gross_area_m2 - total_ded_area_m2, 4))
                    perim_m = round(it.raw_length * scope_unit_scale, 4)
                    if gross_area_m2 <= 1e-6:
                        continue
                    if net_geom is not None and not net_geom.is_empty:
                        measured_geoms_by_group[group_key].append(net_geom)
                    elif it.geom is not None:
                        measured_geoms_by_group[group_key].append(it.geom)
                    # Note: interior island/void holes are already punched out cleanly via net_geom.interiors
                    # so visualizer renders true hollow white cutouts rather than painting solid orange fill over them.
                    if ded_geom is not None and ov_ded_m2 > 1e-6:
                        deducted_geoms_by_group[group_key].append(ded_geom)
                        total_poly_overlap_m2 += ov_ded_m2
                        overlap_peer_handles.append(it.root_handle)
                    gross_q = round(gross_area_m2 * h_m, 4) if is_vol else gross_area_m2
                    ded_q = round(total_ded_area_m2 * h_m, 4) if is_vol else total_ded_area_m2
                    net_q = max(0.0, round(gross_q - ded_q, 4))
                    raw_b = list(it.geom.bounds) if it.geom else [0.0] * 4
                    base_note = f"Area={net_area_m2:.3f} m2, Perim={perim_m:.2f} m" if is_vol else f"Perim={perim_m:.2f} m"
                    if void_ded_m2 > 1e-5:
                        base_note += f"; Voids deducted={void_ded_m2:.3f} m2 (MOM={mom_rules['code']})"
                    if skipped_void_cnt:
                        op_sym = ">" if excl_void else ">="
                        base_note += f"; {skipped_void_cnt} voids not matching {op_sym}{min_void_m2:.2f} m2 skipped"
                    if ov_ded_m2 > 1e-5:
                        peer_str = ",".join(f"#{p}" for p in peers[:3])
                        base_note += f"; Overlap deducted={ov_ded_m2:.3f} m2" + (f" vs {peer_str}" if peer_str else "")

                    # Clean physical dimensions for volume_extruded (true L*W when rectangular, else length=0 & width=Area)
                    row_len_m = perim_m
                    row_w_m = 0.0
                    if is_vol:
                        bw_m = round((raw_b[2] - raw_b[0]) * scope_unit_scale, 4)
                        bh_m = round((raw_b[3] - raw_b[1]) * scope_unit_scale, 4)
                        rect_l, rect_w = (max(bw_m, bh_m), min(bw_m, bh_m))
                        if rect_l > 1e-4 and rect_w > 1e-4 and abs((rect_l * rect_w) - gross_area_m2) <= max(0.015, 0.005 * gross_area_m2):
                            row_len_m = rect_l
                            row_w_m = rect_w
                        else:
                            row_len_m = 0.0
                            row_w_m = gross_area_m2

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
                            length_m=row_len_m,
                            width_or_thk_m=row_w_m,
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
            elif mode == "electrical_device_drop":
                unit_str = "m"
                r_elev = round(float(cfg["routing_elevation_m"]), 4)
                m_elev = round(float(cfg["mounting_elevation_m"]), 4)
                drop_per_pt = round(abs(r_elev - m_elev), 4)
                inc_tail = bool(cfg.get("include_termination_tail", False))
                tail_m = round(float(cfg.get("termination_tail_m", 0.0) or 0.0), 4) if inc_tail else 0.0
                per_pt_total = round(drop_per_pt + tail_m, 4)
                rule_id = _alloc_rule_id(str(cfg.get("elevation_rule_id") or f"DROP_{len(electrical_params) + 1:02d}"))
                ev_basis = str(
                    cfg.get("dimension_evidence_ref")
                    or cfg.get("routing_elevation_evidence_ref")
                    or cfg.get("dimension_source")
                    or "Engineer Confirmed (EITL)"
                )
                electrical_params.append(
                    {
                        "rule_id": rule_id,
                        "kind": "device_drop",
                        "label": group_title,
                        "layer": lname,
                        "group_key": group_key,
                        "routing_elevation_m": r_elev,
                        "mounting_elevation_m": m_elev,
                        "drop_per_point_m": drop_per_pt,
                        "core_multiplier": 1,
                        "include_termination_tail": inc_tail,
                        "termination_tail_m": tail_m,
                        "evidence_basis": ev_basis,
                    }
                )
                if is_pdf:
                    req_cid = str(cfg.get("symbol_cluster_id") or "").strip()
                    if req_cid and phase2b_disc is not None and getattr(phase2b_disc, "active", False):
                        explicitly_mapped_sym_clusters.add(req_cid)
                        sym_insts = [s for s in phase2b_disc.symbol_instances if s.cluster_id == req_cid]
                        if cfg.get("confirmed_symbol_count") is not None:
                            exp_cnt = int(cfg["confirmed_symbol_count"])
                            if len(sym_insts) != exp_cnt:
                                raise EITLGateError(
                                    "E_PDF_SHATTERED_SYMBOL_BLOCKED",
                                    f"Flattened PDF symbol cluster '{req_cid}' counted {len(sym_insts)} discrete symbol(s), "
                                    f"which disagrees with confirmed_symbol_count={exp_cnt}.",
                                    [
                                        f"E_PDF_SHATTERED_SYMBOL_BLOCKED: Cluster '{req_cid}' counted {len(sym_insts)} vs confirmed_symbol_count={exp_cnt}."
                                    ],
                                )
                        for inst in sym_insts:
                            ib = list(inst.bbox_mm)
                            ig = box(ib[0], ib[1], ib[2], ib[3]) if (ib[2] > ib[0] and ib[3] > ib[1]) else Point(inst.centroid_mm[0], inst.centroid_mm[1])
                            measured_geoms_by_group[group_key].append(ig)
                            group_rows.append(
                                QTOEntityRow(
                                    row_id=f"R{row_seq:04d}",
                                    group_key=group_key,
                                    group_title=group_title,
                                    code=code,
                                    discipline=discipline,
                                    location_storey=location,
                                    grid_ref=locate_on_grid(grid_sys, ib),
                                    room_ref=_find_room(ig),
                                    layer_or_class=lname,
                                    entity_handle_or_id=inst.instance_id,
                                    entity_type=f"PDF_SYMBOL:{req_cid}",
                                    measurement_mode=mode,
                                    count=1.0,
                                    length_m=0.0,
                                    width_or_thk_m=0.0,
                                    height_m=drop_per_pt,
                                    gross_qty=per_pt_total,
                                    deduction_qty=0.0,
                                    net_qty=per_pt_total,
                                    unit=unit_str,
                                    dimension_source=dim_source,
                                    decision_source=dec_source,
                                    bbox_m=[round(v * scope_unit_scale, 4) for v in ib],
                                    notes=f"Routing {r_elev:.2f} m to Mounting {m_elev:.2f} m (Flattened PDF Symbol {req_cid})",
                                    metadata={
                                        "formula_kind": "device_drop",
                                        "param_rule_id": rule_id,
                                        "include_tail": inc_tail and tail_m > 0,
                                        "tail_m": tail_m,
                                        "symbol_cluster_id": req_cid,
                                    },
                                )
                            )
                            row_seq += 1
                    else:
                        # Phase 2A Verified PDF Vertical Device Drops anchored to discrete vector point symbols
                        discrete_closed = [
                            it
                            for it in l_items
                            if it.geom is not None and not it.geom.is_empty and it.geom_kind in ("closed_poly", "hatch")
                        ]
                        pdf_sym_items = (
                            discrete_closed
                            if discrete_closed
                            else [it for it in l_items if it.geom is not None and not it.geom.is_empty]
                        )
                        if cfg.get("confirmed_symbol_count") is not None:
                            exp_cnt = int(cfg["confirmed_symbol_count"])
                            if len(pdf_sym_items) != exp_cnt:
                                raise EITLGateError(
                                    "E_PDF_SHATTERED_SYMBOL_BLOCKED",
                                    f"PDF layer '{lname}' counted {len(pdf_sym_items)} discrete symbol(s), "
                                    f"which disagrees with confirmed_symbol_count={exp_cnt}.",
                                    [
                                        f"E_PDF_SHATTERED_SYMBOL_BLOCKED: Layer '{lname}' counted {len(pdf_sym_items)} vs confirmed_symbol_count={exp_cnt}."
                                    ],
                                )
                        for sym in pdf_sym_items:
                            raw_b = list(sym.geom.bounds) if sym.geom else [0.0, 0.0, 0.0, 0.0]
                            if sym.geom is not None:
                                measured_geoms_by_group[group_key].append(sym.geom)
                            group_rows.append(
                                QTOEntityRow(
                                    row_id=f"R{row_seq:04d}",
                                    group_key=group_key,
                                    group_title=group_title,
                                    code=code,
                                    discipline=discipline,
                                    location_storey=location,
                                    grid_ref=locate_on_grid(grid_sys, raw_b),
                                    room_ref=_find_room(sym.geom),
                                    layer_or_class=lname,
                                    entity_handle_or_id=sym.root_handle,
                                    entity_type=f"PDF_SYMBOL:{sym.dxftype}",
                                    measurement_mode=mode,
                                    count=1.0,
                                    length_m=0.0,
                                    width_or_thk_m=0.0,
                                    height_m=drop_per_pt,
                                    gross_qty=per_pt_total,
                                    deduction_qty=0.0,
                                    net_qty=per_pt_total,
                                    unit=unit_str,
                                    dimension_source=dim_source,
                                    decision_source=dec_source,
                                    bbox_m=_bbox_m(sym.geom, scope_unit_scale),
                                    notes=f"Routing {r_elev:.2f} m to Mounting {m_elev:.2f} m (PDF Vector Symbol)",
                                    metadata={
                                        "formula_kind": "device_drop",
                                        "param_rule_id": rule_id,
                                        "include_tail": inc_tail and tail_m > 0,
                                        "tail_m": tail_m,
                                    },
                                )
                            )
                            row_seq += 1
                else:
                    target_blocks = cfg.get("block_filter")
                    for br in l_brefs:
                        bname = br.effective_block_name or br.block_name
                        if target_blocks and bname not in target_blocks:
                            continue
                        raw_b = list(br.geom.bounds) if br.geom else [0.0, 0.0, 0.0, 0.0]
                        if br.geom is not None:
                            measured_geoms_by_group[group_key].append(br.geom)
                        attr_note = ""
                        if br.attributes:
                            kv_s = ", ".join(f"{ak}={av}" for ak, av in sorted(br.attributes.items())[:3] if av)
                            if kv_s:
                                attr_note = f"; {kv_s}"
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
                                height_m=drop_per_pt,
                                gross_qty=per_pt_total,
                                deduction_qty=0.0,
                                net_qty=per_pt_total,
                                unit=unit_str,
                                dimension_source=dim_source,
                                decision_source=dec_source,
                                bbox_m=_bbox_m(br.geom, scope_unit_scale),
                                notes=f"Routing {r_elev:.2f} m to Mounting {m_elev:.2f} m ({bname}){attr_note}",
                                metadata={
                                    "formula_kind": "device_drop",
                                    "param_rule_id": rule_id,
                                    "include_tail": inc_tail and tail_m > 0,
                                    "tail_m": tail_m,
                                },
                            )
                        )
                        row_seq += 1
                scope_drop_registry[lname] = {
                    "group_key": group_key,
                    "title": group_title,
                    "net_total": round(sum(r.net_qty for r in group_rows), 4),
                    "count": len(group_rows),
                    "rule_id": rule_id,
                    "geoms": list(measured_geoms_by_group[group_key]),
                }

            elif mode == "electrical_section_riser":
                unit_str = "m"
                verified_deltas, section_sum_m, _ = _resolve_verified_section_deltas(inspection_dict, cfg, approval_mode)
                term_h = round(float(cfg["termination_height_m"]), 4)
                riser_h = round(section_sum_m + term_h, 4)
                inc_tail = bool(cfg.get("include_termination_tail", False))
                tail_m = round(float(cfg.get("termination_tail_m", 0.0) or 0.0), 4) if inc_tail else 0.0
                per_riser_total = round(riser_h + tail_m, 4)
                rule_id = _alloc_rule_id(str(cfg.get("elevation_rule_id") or f"RISER_{len(electrical_params) + 1:02d}"))
                deltas_txt = " + ".join(f"{dv:.2f}" for dv in verified_deltas)
                ev_basis = str(
                    cfg.get("section_evidence_ref")
                    or cfg.get("dimension_evidence_ref")
                    or cfg.get("dimension_source")
                    or f"Section Deltas ({deltas_txt} m)"
                )

                # Optional conductor schedule attached directly to a standalone riser
                sched_ref = str(cfg.get("schedule_ref") or "").strip()
                circuit_no = str(cfg.get("circuit_no") or "").strip()
                panel_id = str(cfg.get("panel_id") or "").strip()
                basis = str(cfg.get("conductor_basis") or "").strip()
                _, ckt_obj = _resolve_schedule_circuit(inspection_dict, sched_ref, circuit_no, panel_id) if sched_ref else (None, None)
                riser_core_mult = 1
                if basis == "single_core_wire":
                    riser_core_mult = int(cfg.get("core_count") or (ckt_obj.get("core_count") if ckt_obj else 1) or 1)

                electrical_params.append(
                    {
                        "rule_id": rule_id,
                        "kind": "section_riser",
                        "label": group_title,
                        "layer": lname,
                        "group_key": group_key,
                        "section_deltas_m": verified_deltas,
                        "section_deltas_sum_m": section_sum_m,
                        "termination_height_m": term_h,
                        "riser_height_m": riser_h,
                        "core_multiplier": 1,
                        "include_termination_tail": inc_tail,
                        "termination_tail_m": tail_m,
                        "evidence_basis": ev_basis,
                    }
                )

                target_blocks = cfg.get("block_filter")
                matched_anchors: list[ExtractedGeomItem] = []
                for br in l_brefs:
                    bname = br.effective_block_name or br.block_name
                    if target_blocks and bname not in target_blocks:
                        continue
                    matched_anchors.append(br)
                if not matched_anchors and not target_blocks:
                    matched_anchors = [it for it in l_items if it.geom is not None and not it.geom.is_empty]

                for anc in matched_anchors:
                    raw_b = list(anc.geom.bounds) if anc.geom else [0.0, 0.0, 0.0, 0.0]
                    if anc.geom is not None:
                        measured_geoms_by_group[group_key].append(anc.geom)
                    anc_type = f"BLOCK:{anc.effective_block_name or anc.block_name}" if anc.geom_kind == "block_ref" else anc.dxftype
                    group_rows.append(
                        QTOEntityRow(
                            row_id=f"R{row_seq:04d}",
                            group_key=group_key,
                            group_title=group_title,
                            code=code,
                            discipline=discipline,
                            location_storey=location,
                            grid_ref=locate_on_grid(grid_sys, raw_b),
                            room_ref=_find_room(anc.geom),
                            layer_or_class=lname,
                            entity_handle_or_id=anc.handle if anc.geom_kind == "block_ref" else anc.root_handle,
                            entity_type=anc_type,
                            measurement_mode=mode,
                            count=1.0,
                            length_m=0.0,
                            width_or_thk_m=0.0,
                            height_m=riser_h,
                            gross_qty=per_riser_total,
                            deduction_qty=0.0,
                            net_qty=per_riser_total,
                            unit=unit_str,
                            dimension_source=dim_source,
                            decision_source=dec_source,
                            bbox_m=_bbox_m(anc.geom, scope_unit_scale),
                            notes=f"Section Deltas ({deltas_txt} m = {section_sum_m:.2f} m) + Termination {term_h:.2f} m",
                            metadata={
                                "formula_kind": "section_riser",
                                "param_rule_id": rule_id,
                                "include_tail": inc_tail and tail_m > 0,
                                "tail_m": tail_m,
                            },
                        )
                    )
                    row_seq += 1

                riser_net_total = round(sum(r.net_qty for r in group_rows), 4)
                scope_riser_registry[lname] = {
                    "group_key": group_key,
                    "title": group_title,
                    "net_total": riser_net_total,
                    "count": len(group_rows),
                    "rule_id": rule_id,
                    "geoms": list(measured_geoms_by_group[group_key]),
                }

                # Optional direct wire/CPC expansion on standalone electrical_section_riser when schedule_ref is given
                if group_rows and basis in ("single_core_wire", "multicore_cable"):
                    cpc_cores = int(
                        cfg.get("cpc_core_count")
                        if cfg.get("cpc_core_count") is not None
                        else (ckt_obj.get("cpc_core_count", 0) if ckt_obj else 0)
                    )
                    cpc_spec_txt = str(cfg.get("cpc_spec") or (ckt_obj.get("cpc_spec", "") if ckt_obj else "")).strip()
                    cond_spec_txt = str(cfg.get("conductor_spec_raw") or (ckt_obj.get("conductor_spec_raw", "") if ckt_obj else "")).strip()
                    agg_b_m = group_rows[0].bbox_m
                    if basis == "single_core_wire":
                        wire_rule_id = _alloc_rule_id(f"{rule_id}_WIRE")
                        wire_gkey = f"{group_key}_wire"
                        electrical_params.append(
                            {
                                "rule_id": wire_rule_id,
                                "kind": "conductor_multiplier",
                                "label": f"{group_title} - Single-Core Wire ({cond_spec_txt})" if cond_spec_txt else f"{group_title} - Single-Core Wire",
                                "layer": lname,
                                "group_key": wire_gkey,
                                "conductor_basis": "single_core_wire",
                                "core_multiplier": riser_core_mult,
                                "include_termination_tail": False,
                                "termination_tail_m": 0.0,
                                "evidence_basis": f"SCHEDULE:{sched_ref}" + (f" ({circuit_no})" if circuit_no else ""),
                            }
                        )
                        wire_total = round(riser_net_total * riser_core_mult, 4)
                        w_title = f"{group_title} - Single-Core Wire ({cond_spec_txt})" if cond_spec_txt else f"{group_title} - Single-Core Wire"
                        w_row = QTOEntityRow(
                            row_id=f"R{row_seq:04d}",
                            group_key=wire_gkey,
                            group_title=w_title,
                            code=code,
                            discipline=discipline,
                            location_storey=location,
                            grid_ref=group_rows[0].grid_ref,
                            room_ref=group_rows[0].room_ref,
                            layer_or_class=lname,
                            entity_handle_or_id=group_rows[0].entity_handle_or_id,
                            entity_type="SINGLE_CORE_RISER_WIRE",
                            measurement_mode="electrical_circuit_wire",
                            count=float(riser_core_mult),
                            length_m=0.0,
                            width_or_thk_m=0.0,
                            height_m=riser_net_total,
                            gross_qty=wire_total,
                            deduction_qty=0.0,
                            net_qty=wire_total,
                            unit="m",
                            dimension_source=f"DB Schedule {sched_ref} ({cond_spec_txt or 'single_core_wire'})",
                            decision_source=dec_source,
                            bbox_m=agg_b_m,
                            notes=f"Expanded riser wire: {riser_net_total:.2f} m x {riser_core_mult} cores",
                            metadata={
                                "formula_kind": "wire_core_expansion",
                                "param_rule_id": wire_rule_id,
                                "horiz_group_key": "",
                                "horiz_row_count": 0,
                                "vert_group_keys": [group_key],
                                "core_multiplier": riser_core_mult,
                                "include_tail": False,
                            },
                        )
                        row_seq += 1
                        ledger_rows.append(w_row)
                        measured_geoms_by_group[wire_gkey].extend(measured_geoms_by_group[group_key])
                        groups.append(
                            QTOGroupSummary(
                                group_key=wire_gkey,
                                code=code,
                                title=w_title,
                                discipline=discipline,
                                location_storey=location,
                                layer_or_class=lname,
                                measurement_mode="electrical_circuit_wire",
                                unit="m",
                                item_count=1,
                                gross_total=wire_total,
                                deduction_total=0.0,
                                net_total=wire_total,
                                dimension_source=w_row.dimension_source,
                                decision_source=dec_source,
                                metadata=_elec_group_meta(
                                    lname,
                                    "Wire",
                                    {"sort_order": 1, "conductor_basis": "single_core_wire", "core_multiplier": riser_core_mult},
                                ),
                            )
                        )
                    if cpc_cores > 0:
                        cpc_rule_id = _alloc_rule_id(f"{rule_id}_CPC")
                        cpc_gkey = f"{group_key}_cpc"
                        electrical_params.append(
                            {
                                "rule_id": cpc_rule_id,
                                "kind": "conductor_multiplier",
                                "label": f"{group_title} - CPC Earth ({cpc_spec_txt})" if cpc_spec_txt else f"{group_title} - CPC Earth",
                                "layer": lname,
                                "group_key": cpc_gkey,
                                "conductor_basis": "cpc_earth",
                                "core_multiplier": cpc_cores,
                                "include_termination_tail": False,
                                "termination_tail_m": 0.0,
                                "evidence_basis": f"SCHEDULE:{sched_ref}" + (f" ({circuit_no})" if circuit_no else ""),
                            }
                        )
                        cpc_total = round(riser_net_total * cpc_cores, 4)
                        c_title = f"{group_title} - CPC Earth ({cpc_spec_txt})" if cpc_spec_txt else f"{group_title} - CPC Earth"
                        c_row = QTOEntityRow(
                            row_id=f"R{row_seq:04d}",
                            group_key=cpc_gkey,
                            group_title=c_title,
                            code=code,
                            discipline=discipline,
                            location_storey=location,
                            grid_ref=group_rows[0].grid_ref,
                            room_ref=group_rows[0].room_ref,
                            layer_or_class=lname,
                            entity_handle_or_id=group_rows[0].entity_handle_or_id,
                            entity_type="CPC_EARTH_CONDUCTOR",
                            measurement_mode="electrical_circuit_wire",
                            count=float(cpc_cores),
                            length_m=0.0,
                            width_or_thk_m=0.0,
                            height_m=riser_net_total,
                            gross_qty=cpc_total,
                            deduction_qty=0.0,
                            net_qty=cpc_total,
                            unit="m",
                            dimension_source=f"DB Schedule {sched_ref} (CPC {cpc_spec_txt or f'{cpc_cores}x'})",
                            decision_source=dec_source,
                            bbox_m=agg_b_m,
                            notes=f"Separate CPC earth conductor: {riser_net_total:.2f} m x {cpc_cores}",
                            metadata={
                                "formula_kind": "wire_core_expansion",
                                "param_rule_id": cpc_rule_id,
                                "horiz_group_key": "",
                                "horiz_row_count": 0,
                                "vert_group_keys": [group_key],
                                "core_multiplier": cpc_cores,
                                "include_tail": False,
                            },
                        )
                        row_seq += 1
                        ledger_rows.append(c_row)
                        measured_geoms_by_group[cpc_gkey].extend(measured_geoms_by_group[group_key])
                        groups.append(
                            QTOGroupSummary(
                                group_key=cpc_gkey,
                                code=code,
                                title=c_title,
                                discipline=discipline,
                                location_storey=location,
                                layer_or_class=lname,
                                measurement_mode="electrical_circuit_wire",
                                unit="m",
                                item_count=1,
                                gross_total=cpc_total,
                                deduction_total=0.0,
                                net_total=cpc_total,
                                dimension_source=c_row.dimension_source,
                                decision_source=dec_source,
                                metadata=_elec_group_meta(
                                    lname,
                                    "CPC / Earth",
                                    {"sort_order": 2, "conductor_basis": "cpc_earth", "core_multiplier": cpc_cores},
                                ),
                            )
                        )

            elif mode == "electrical_circuit_wire":
                unit_str = "m"
                sched_ref = str(cfg["schedule_ref"]).strip()
                circuit_no = str(cfg.get("circuit_no") or "").strip()
                panel_id = str(cfg.get("panel_id") or "").strip()
                basis = str(cfg["conductor_basis"]).strip()
                _, ckt_obj = _resolve_schedule_circuit(inspection_dict, sched_ref, circuit_no, panel_id)

                cond_spec_txt = str(
                    cfg.get("conductor_spec_raw") or (ckt_obj.get("conductor_spec_raw", "") if ckt_obj else "")
                ).strip()
                conduit_txt = str(
                    cfg.get("conduit_size") or (ckt_obj.get("conduit_size", "") if ckt_obj else "")
                ).strip()
                cpc_spec_txt = str(
                    cfg.get("cpc_spec") or (ckt_obj.get("cpc_spec", "") if ckt_obj else "")
                ).strip()
                cpc_cores = int(
                    cfg.get("cpc_core_count")
                    if cfg.get("cpc_core_count") is not None
                    else (ckt_obj.get("cpc_core_count", 0) if ckt_obj else 0)
                )
                core_mult = (
                    1
                    if basis == "multicore_cable"
                    else int(cfg.get("core_count") or (ckt_obj.get("core_count") if ckt_obj else 1) or 1)
                )
                inc_tail = bool(cfg.get("include_termination_tail", False))
                tail_m = round(float(cfg.get("termination_tail_m", 0.0) or 0.0), 4) if inc_tail else 0.0
                ev_basis = f"SCHEDULE:{sched_ref}" + (f" ({circuit_no})" if circuit_no else "")

                # 1. Measure planar drawn horizontal runs (with standard collinear overlap deduplication)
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

                run_gkey = f"{group_key}_conduit" if basis == "single_core_wire" else f"{group_key}_cable"
                run_title = (
                    f"{group_title} - Conduit / Circuit Run" + (f" ({conduit_txt})" if conduit_txt else "")
                    if basis == "single_core_wire"
                    else (f"{group_title} - Multi-Core Cable ({cond_spec_txt})" if cond_spec_txt else f"{group_title} - Multi-Core Cable")
                )

                horiz_rows: list[QTOEntityRow] = []
                horiz_geoms: list[Any] = []
                if dedup_overlaps and ov.overlap_excess_length > collinear_tol_raw * 5:
                    for seg_idx, seg in enumerate(ov.merged_segments, start=1):
                        len_m = round(seg.length * scope_unit_scale, 4)
                        if len_m <= 1e-5:
                            continue
                        horiz_geoms.append(seg)
                        raw_b = list(seg.bounds)
                        horiz_rows.append(
                            QTOEntityRow(
                                row_id=f"R{row_seq:04d}",
                                group_key=run_gkey,
                                group_title=run_title,
                                code=code,
                                discipline=discipline,
                                location_storey=location,
                                grid_ref=locate_on_grid(grid_sys, raw_b),
                                room_ref=_find_room(seg),
                                layer_or_class=lname,
                                entity_handle_or_id=f"MERGED_{seg_idx}",
                                entity_type="DEDUP_SEGMENT",
                                measurement_mode="raw_length",
                                count=1.0,
                                length_m=len_m,
                                width_or_thk_m=0.0,
                                height_m=0.0,
                                gross_qty=len_m,
                                deduction_qty=0.0,
                                net_qty=len_m,
                                unit="m",
                                dimension_source="Drawn Horizontal Run (Planar CAD Only)",
                                decision_source=dec_source,
                                bbox_m=_bbox_m(seg, scope_unit_scale),
                                notes="Drawn horizontal run only (schematic homeruns excluded)",
                            )
                        )
                        row_seq += 1
                else:
                    for it in line_candidates:
                        len_m = round(it.raw_length * scope_unit_scale, 4)
                        if len_m <= 1e-5:
                            continue
                        if it.geom is not None:
                            horiz_geoms.append(it.geom)
                        raw_b = list(it.geom.bounds) if it.geom else [0.0] * 4
                        horiz_rows.append(
                            QTOEntityRow(
                                row_id=f"R{row_seq:04d}",
                                group_key=run_gkey,
                                group_title=run_title,
                                code=code,
                                discipline=discipline,
                                location_storey=location,
                                grid_ref=locate_on_grid(grid_sys, raw_b),
                                room_ref=_find_room(it.geom),
                                layer_or_class=lname,
                                entity_handle_or_id=it.root_handle,
                                entity_type=it.dxftype,
                                measurement_mode="raw_length",
                                count=1.0,
                                length_m=len_m,
                                width_or_thk_m=0.0,
                                height_m=0.0,
                                gross_qty=len_m,
                                deduction_qty=0.0,
                                net_qty=len_m,
                                unit="m",
                                dimension_source="Drawn Horizontal Run (Planar CAD Only)",
                                decision_source=dec_source,
                                bbox_m=_bbox_m(it.geom, scope_unit_scale),
                                notes="Drawn horizontal run only (schematic homeruns excluded)",
                            )
                        )
                        row_seq += 1

                horiz_total_m = round(sum(r.net_qty for r in horiz_rows), 4)
                all_hb = [r.bbox_m for r in horiz_rows if len(r.bbox_m) == 4]
                agg_horiz_bbox_m = (
                    [
                        min(b[0] for b in all_hb),
                        min(b[1] for b in all_hb),
                        max(b[2] for b in all_hb),
                        max(b[3] for b in all_hb),
                    ]
                    if all_hb
                    else [0.0, 0.0, 0.0, 0.0]
                )

                # 2. Link vertical drops and section risers from same scope
                vert_links: list[dict[str, Any]] = []
                for ldrop in cfg.get("linked_drop_layers") or []:
                    d_info = scope_drop_registry.get(str(ldrop))
                    if d_info:
                        vert_links.append({"kind": "drop", "layer": str(ldrop), **d_info})
                for lriser in cfg.get("linked_riser_layers") or []:
                    r_info = scope_riser_registry.get(str(lriser))
                    if r_info:
                        vert_links.append({"kind": "riser", "layer": str(lriser), **r_info})

                vert_total_m = round(sum(float(vl["net_total"]) for vl in vert_links), 4)
                run_rows: list[QTOEntityRow] = list(horiz_rows)

                # Add live-linked vertical drop/riser rows inside the Conduit/Cable run group
                for vl in vert_links:
                    v_tot = round(float(vl["net_total"]), 4)
                    if v_tot <= 0:
                        continue
                    v_lbl = "Linked Vertical Drops" if vl["kind"] == "drop" else "Linked Section Riser"
                    run_rows.append(
                        QTOEntityRow(
                            row_id=f"R{row_seq:04d}",
                            group_key=run_gkey,
                            group_title=run_title,
                            code=code,
                            discipline=discipline,
                            location_storey=location,
                            grid_ref="",
                            room_ref="",
                            layer_or_class=str(vl["layer"]),
                            entity_handle_or_id=f"LINK:{vl['rule_id']}",
                            entity_type="LINKED_VERTICAL_DROP" if vl["kind"] == "drop" else "LINKED_SECTION_RISER",
                            measurement_mode="electrical_linked_vertical",
                            count=1.0,
                            length_m=0.0,
                            width_or_thk_m=0.0,
                            height_m=v_tot,
                            gross_qty=v_tot,
                            deduction_qty=0.0,
                            net_qty=v_tot,
                            unit="m",
                            dimension_source=f"{v_lbl} ({vl['title']})",
                            decision_source=dec_source,
                            bbox_m=agg_horiz_bbox_m,
                            notes=f"Live-linked from {vl['title']}",
                            metadata={
                                "formula_kind": "linked_group_subtotal",
                                "source_group_key": str(vl["group_key"]),
                            },
                        )
                    )
                    row_seq += 1

                # Register conductor multiplier parameter rule with guaranteed-unique rule_id across panels/layers
                resolved_panel = panel_id or (str(ckt_obj.get("panel_id") or "").strip() if ckt_obj else "")
                if cfg.get("circuit_rule_id"):
                    raw_base_rid = str(cfg["circuit_rule_id"])
                elif resolved_panel and circuit_no:
                    raw_base_rid = f"{resolved_panel}_{circuit_no}"
                else:
                    raw_base_rid = f"CKT_{circuit_no or len(electrical_params) + 1}"
                base_rule_id = _alloc_rule_id(raw_base_rid)
                electrical_params.append(
                    {
                        "rule_id": base_rule_id,
                        "kind": "conductor_multiplier",
                        "label": f"{group_title} ({cond_spec_txt or basis})",
                        "layer": lname,
                        "group_key": f"{group_key}_wire" if basis == "single_core_wire" else run_gkey,
                        "conductor_basis": basis,
                        "core_multiplier": core_mult,
                        "include_termination_tail": inc_tail,
                        "termination_tail_m": tail_m,
                        "evidence_basis": ev_basis,
                    }
                )

                # Optional explicitly requested termination tail allowance row (0.00 m by default -> omitted)
                if inc_tail and tail_m > 0:
                    run_rows.append(
                        QTOEntityRow(
                            row_id=f"R{row_seq:04d}",
                            group_key=run_gkey,
                            group_title=run_title,
                            code=code,
                            discipline=discipline,
                            location_storey=location,
                            grid_ref="",
                            room_ref="",
                            layer_or_class=lname,
                            entity_handle_or_id=f"TAIL:{base_rule_id}",
                            entity_type="TERMINATION_TAIL",
                            measurement_mode="electrical_tail_allowance",
                            count=1.0,
                            length_m=tail_m,
                            width_or_thk_m=0.0,
                            height_m=0.0,
                            gross_qty=tail_m,
                            deduction_qty=0.0,
                            net_qty=tail_m,
                            unit="m",
                            dimension_source="Engineer Requested Termination Tail",
                            decision_source=dec_source,
                            bbox_m=agg_horiz_bbox_m,
                            notes=f"Editable termination/dressing tail allowance ({tail_m:.2f} m)",
                            metadata={
                                "formula_kind": "tail_param_ref",
                                "param_rule_id": base_rule_id,
                            },
                        )
                    )
                    row_seq += 1

                if run_rows:
                    run_net_total = round(sum(r.net_qty for r in run_rows), 4)
                    ledger_rows.extend(run_rows)
                    measured_geoms_by_group[run_gkey].extend(horiz_geoms)
                    groups.append(
                        QTOGroupSummary(
                            group_key=run_gkey,
                            code=code,
                            title=run_title,
                            discipline=discipline,
                            location_storey=location,
                            layer_or_class=lname,
                            measurement_mode=mode,
                            unit="m",
                            item_count=len(run_rows),
                            gross_total=run_net_total,
                            deduction_total=0.0,
                            net_total=run_net_total,
                            dimension_source=f"Drawn Runs + Linked Drops ({ev_basis})",
                            decision_source=dec_source,
                            metadata=_elec_group_meta(
                                lname,
                                "Conduit" if basis == "single_core_wire" else "Cable",
                                {
                                    "sort_order": 0,
                                    "conductor_basis": basis,
                                    "core_multiplier": 1,
                                    "horiz_row_count": len(horiz_rows),
                                    "schedule_ref": sched_ref,
                                    "circuit_no": circuit_no,
                                },
                            ),
                        )
                    )

                    # 3. For single_core_wire, emit Expanded Single-Core Wire group: (Horiz_m + Vert_m [+ Tail]) * Core_Count
                    if basis == "single_core_wire":
                        wire_gkey = f"{group_key}_wire"
                        wire_title = (
                            f"{group_title} - Single-Core Wire ({cond_spec_txt})"
                            if cond_spec_txt
                            else f"{group_title} - Single-Core Wire ({core_mult}x1C)"
                        )
                        wire_total_m = round((horiz_total_m + vert_total_m + tail_m) * core_mult, 4)
                        w_row = QTOEntityRow(
                            row_id=f"R{row_seq:04d}",
                            group_key=wire_gkey,
                            group_title=wire_title,
                            code=code,
                            discipline=discipline,
                            location_storey=location,
                            grid_ref=horiz_rows[0].grid_ref if horiz_rows else "",
                            room_ref=horiz_rows[0].room_ref if horiz_rows else "",
                            layer_or_class=lname,
                            entity_handle_or_id=f"WIRE:{circuit_no or lname}",
                            entity_type="SINGLE_CORE_WIRE_EXPANSION",
                            measurement_mode=mode,
                            count=float(core_mult),
                            length_m=horiz_total_m,
                            width_or_thk_m=0.0,
                            height_m=vert_total_m,
                            gross_qty=wire_total_m,
                            deduction_qty=0.0,
                            net_qty=wire_total_m,
                            unit="m",
                            dimension_source=f"DB Schedule {sched_ref} ({cond_spec_txt or f'{core_mult}x1C'})",
                            decision_source=dec_source,
                            bbox_m=agg_horiz_bbox_m,
                            notes=f"(Horiz {horiz_total_m:.2f} m + Vert {vert_total_m:.2f} m"
                            + (f" + Tail {tail_m:.2f} m" if (inc_tail and tail_m > 0) else "")
                            + f") x {core_mult} cores",
                            metadata={
                                "formula_kind": "wire_core_expansion",
                                "param_rule_id": base_rule_id,
                                "horiz_group_key": run_gkey,
                                "horiz_row_count": len(horiz_rows),
                                "vert_group_keys": [str(vl["group_key"]) for vl in vert_links],
                                "core_multiplier": core_mult,
                                "include_tail": inc_tail and tail_m > 0,
                            },
                        )
                        row_seq += 1
                        ledger_rows.append(w_row)
                        measured_geoms_by_group[wire_gkey].extend(horiz_geoms)
                        groups.append(
                            QTOGroupSummary(
                                group_key=wire_gkey,
                                code=code,
                                title=wire_title,
                                discipline=discipline,
                                location_storey=location,
                                layer_or_class=lname,
                                measurement_mode=mode,
                                unit="m",
                                item_count=1,
                                gross_total=wire_total_m,
                                deduction_total=0.0,
                                net_total=wire_total_m,
                                dimension_source=w_row.dimension_source,
                                decision_source=dec_source,
                                metadata=_elec_group_meta(
                                    lname,
                                    "Wire",
                                    {
                                        "sort_order": 1,
                                        "conductor_basis": "single_core_wire",
                                        "core_multiplier": core_mult,
                                        "schedule_ref": sched_ref,
                                        "circuit_no": circuit_no,
                                    },
                                ),
                            )
                        )

                    # 4. Separate CPC / Earth Conductor group whenever present in DB schedule (both single-core & multi-core)
                    if cpc_cores > 0:
                        cpc_gkey = f"{group_key}_cpc"
                        cpc_rule_id = _alloc_rule_id(f"{base_rule_id}_CPC")
                        cpc_title = (
                            f"{group_title} - CPC Earth Conductor ({cpc_spec_txt})"
                            if cpc_spec_txt
                            else f"{group_title} - CPC Earth Conductor ({cpc_cores}x)"
                        )
                        electrical_params.append(
                            {
                                "rule_id": cpc_rule_id,
                                "kind": "conductor_multiplier",
                                "label": cpc_title,
                                "layer": lname,
                                "group_key": cpc_gkey,
                                "conductor_basis": "cpc_earth",
                                "core_multiplier": cpc_cores,
                                "include_termination_tail": inc_tail,
                                "termination_tail_m": tail_m,
                                "tail_parent_rule_id": base_rule_id if (inc_tail and tail_m > 0) else "",
                                "evidence_basis": ev_basis,
                            }
                        )
                        cpc_total_m = round((horiz_total_m + vert_total_m + tail_m) * cpc_cores, 4)
                        c_row = QTOEntityRow(
                            row_id=f"R{row_seq:04d}",
                            group_key=cpc_gkey,
                            group_title=cpc_title,
                            code=code,
                            discipline=discipline,
                            location_storey=location,
                            grid_ref=horiz_rows[0].grid_ref if horiz_rows else "",
                            room_ref=horiz_rows[0].room_ref if horiz_rows else "",
                            layer_or_class=lname,
                            entity_handle_or_id=f"CPC:{circuit_no or lname}",
                            entity_type="CPC_EARTH_CONDUCTOR",
                            measurement_mode=mode,
                            count=float(cpc_cores),
                            length_m=horiz_total_m,
                            width_or_thk_m=0.0,
                            height_m=vert_total_m,
                            gross_qty=cpc_total_m,
                            deduction_qty=0.0,
                            net_qty=cpc_total_m,
                            unit="m",
                            dimension_source=f"DB Schedule {sched_ref} (CPC {cpc_spec_txt or f'{cpc_cores}x'})",
                            decision_source=dec_source,
                            bbox_m=agg_horiz_bbox_m,
                            notes=f"Separate CPC earth: (Horiz {horiz_total_m:.2f} m + Vert {vert_total_m:.2f} m"
                            + (f" + Tail {tail_m:.2f} m" if (inc_tail and tail_m > 0) else "")
                            + f") x {cpc_cores}",
                            metadata={
                                "formula_kind": "wire_core_expansion",
                                "param_rule_id": cpc_rule_id,
                                "tail_param_rule_id": base_rule_id,
                                "horiz_group_key": run_gkey,
                                "horiz_row_count": len(horiz_rows),
                                "vert_group_keys": [str(vl["group_key"]) for vl in vert_links],
                                "core_multiplier": cpc_cores,
                                "include_tail": inc_tail and tail_m > 0,
                            },
                        )
                        row_seq += 1
                        ledger_rows.append(c_row)
                        measured_geoms_by_group[cpc_gkey].extend(horiz_geoms)
                        groups.append(
                            QTOGroupSummary(
                                group_key=cpc_gkey,
                                code=code,
                                title=cpc_title,
                                discipline=discipline,
                                location_storey=location,
                                layer_or_class=lname,
                                measurement_mode=mode,
                                unit="m",
                                item_count=1,
                                gross_total=cpc_total_m,
                                deduction_total=0.0,
                                net_total=cpc_total_m,
                                dimension_source=c_row.dimension_source,
                                decision_source=dec_source,
                                metadata=_elec_group_meta(
                                    lname,
                                    "CPC / Earth",
                                    {
                                        "sort_order": 2,
                                        "conductor_basis": "cpc_earth",
                                        "core_multiplier": cpc_cores,
                                        "schedule_ref": sched_ref,
                                        "circuit_no": circuit_no,
                                    },
                                ),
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
                if mode == "electrical_device_drop":
                    cat_lbl = "Vertical Drops"
                elif mode == "electrical_section_riser":
                    cat_lbl = "Risers"
                elif mode in ("entity_count", "block_count"):
                    cat_lbl = "Fixtures / Devices"
                else:
                    cat_lbl = "Conduit"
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
                        metadata=_elec_group_meta(lname, cat_lbl),
                    )
                )

        # Phase 2B Flattened-PDF Auto-Emitted Symbol Counts & Drawn Inter-Fixture Circuit Runs
        phase2b_sym_groups: list[QTOGroupSummary] = []
        phase2b_ckt_groups: list[QTOGroupSummary] = []
        if phase2b_disc is not None and getattr(phase2b_disc, "active", False) and p2b_enabled:
            is_rtl_p2b = bool((mapping.get("sheet_spec") or {}).get("rtl", False))
            p2b_disc_lbl = str(eff_p2b_cfg.get("discipline") or ("أعمال كهربائية" if is_rtl_p2b else "Electrical"))
            p2b_loc_lbl = str(
                eff_p2b_cfg.get("location")
                or (location_default if location_default != "Main Level" else ("المستوى الرئيسي" if is_rtl_p2b else "Main Level"))
            )
            p2b_dec_src = (
                ("اكتشاف رموز موثّق بدليل الرموز" if is_rtl_p2b else "Legend-Anchored Flattened PDF Discovery")
                if phase2b_disc.discovery_mode == "LEGEND_ANCHORED"
                else ("مؤكد عبر معرض الرموز (EITL)" if is_rtl_p2b else "Confirmed Visual Symbol Gallery (EITL)")
            )

            # A. Confirmed Symbol Counts (Measured, No.)
            if bool(eff_p2b_cfg.get("auto_emit_symbol_counts", True)):
                conf_cl = eff_p2b_cfg.get("confirmed_clusters")
                insts_by_cid: dict[str, list[Any]] = defaultdict(list)
                for inst in phase2b_disc.symbol_instances:
                    insts_by_cid[inst.cluster_id].append(inst)
                for cl in phase2b_disc.symbol_clusters:
                    if cl.is_panel or cl.cluster_id in explicitly_mapped_sym_clusters:
                        continue
                    cl_override: dict[str, Any] = {}
                    if isinstance(conf_cl, dict):
                        if cl.cluster_id not in conf_cl or conf_cl[cl.cluster_id] is False:
                            continue
                        if isinstance(conf_cl[cl.cluster_id], dict):
                            cl_override = conf_cl[cl.cluster_id]
                    elif isinstance(conf_cl, list) and cl.cluster_id not in conf_cl:
                        continue
                    cl_insts = insts_by_cid.get(cl.cluster_id, [])
                    if not cl_insts:
                        continue
                    g_code = str(cl_override.get("code") or (f"26 51 {cl.type_code}" if cl.type_code else f"26 51 {cl.cluster_id}"))
                    g_title = str(
                        cl_override.get("title")
                        or (
                            (
                                f"مفتاح / تحكم {cl.type_code or cl.cluster_id}"
                                if cl.is_switch
                                else (
                                    f"كشاف {cl.type_code}" + (f" - {cl.legend_description}" if cl.legend_description else "")
                                    if cl.type_code
                                    else f"كشاف غير مسمّى ({cl.cluster_id})"
                                )
                            )
                            if is_rtl_p2b
                            else cl.label
                        )
                    )
                    raw_g_sys = str(cl_override.get("electrical_system") or cl.electrical_system_hint or "").strip()
                    g_sys = raw_g_sys if raw_g_sys in ("Normal", "Emergency", "CBS") else "Uncategorized"
                    g_key = f"{group_prefix}_P2B_SYM_{cl.cluster_id}".strip("_")
                    c_rows: list[QTOEntityRow] = []
                    gal_page_rel = _symbol_gallery_page_name(cl.cluster_no)
                    for inst in cl_insts:
                        ib = list(inst.bbox_mm)
                        ig = box(ib[0], ib[1], ib[2], ib[3]) if (ib[2] > ib[0] and ib[3] > ib[1]) else Point(inst.centroid_mm[0], inst.centroid_mm[1])
                        c_rows.append(
                            QTOEntityRow(
                                row_id=f"R{row_seq:04d}",
                                group_key=g_key,
                                group_title=g_title,
                                code=g_code,
                                discipline=p2b_disc_lbl,
                                location_storey=p2b_loc_lbl,
                                grid_ref=locate_on_grid(grid_sys, ib),
                                room_ref=_find_room(ig),
                                layer_or_class=f"PDF_CLUSTER:{cl.cluster_id}",
                                entity_handle_or_id=inst.instance_id,
                                entity_type=f"PDF_SYMBOL:{cl.type_code or cl.cluster_id}",
                                measurement_mode="entity_count",
                                count=1.0,
                                length_m=0.0,
                                width_or_thk_m=0.0,
                                height_m=0.0,
                                gross_qty=1.0,
                                deduction_qty=0.0,
                                net_qty=1.0,
                                unit="No.",
                                dimension_source=(
                                    "تطابق رموز المخطط المسطح" if is_rtl_p2b else "Flattened PDF Symbol Discovery"
                                ),
                                decision_source=p2b_dec_src,
                                bbox_m=[round(v * scope_unit_scale, 4) for v in ib],
                                proof_image_rel=gal_page_rel,
                                notes=f"Cluster {cl.cluster_id} ({inst.bound_circuit_id or 'Unbound'})",
                                metadata={"phase2b_cluster_id": cl.cluster_id, "phase2b_cluster_no": cl.cluster_no},
                            )
                        )
                        row_seq += 1
                    ledger_rows.extend(c_rows)
                    sym_grp = QTOGroupSummary(
                        group_key=g_key,
                        code=g_code,
                        title=g_title,
                        discipline=p2b_disc_lbl,
                        location_storey=p2b_loc_lbl,
                        layer_or_class=f"PDF_CLUSTER:{cl.cluster_id}",
                        measurement_mode="entity_count",
                        unit="No.",
                        item_count=len(c_rows),
                        gross_total=float(len(c_rows)),
                        deduction_total=0.0,
                        net_total=float(len(c_rows)),
                        dimension_source=(
                            "تطابق رموز المخطط المسطح" if is_rtl_p2b else "Flattened PDF Symbol Discovery"
                        ),
                        decision_source=p2b_dec_src,
                        metadata={
                            "phase2b_auto_group": True,
                            "phase2b_kind": "symbol_cluster",
                            "phase2b_cluster_id": cl.cluster_id,
                            "phase2b_cluster_no": cl.cluster_no,
                            "electrical_system": g_sys,
                            "electrical_category": "Fixtures / Devices",
                            "self_contained_emergency": bool(cl_override.get("self_contained_emergency", cl.self_contained_emergency)),
                        },
                    )
                    groups.append(sym_grp)
                    phase2b_sym_groups.append(sym_grp)

            # B. Traced Drawn Inter-Fixture Circuit Runs (Measured drawn run + Calculated DB-matched wire/CPC; 0.00 m for ambiguous/homeruns)
            if bool(eff_p2b_cfg.get("auto_emit_traced_circuits", True)):
                db_ckt_by_pair: dict[tuple[str, str], dict[str, Any]] = {}
                db_ckt_by_cno: dict[str, list[dict[str, Any]]] = defaultdict(list)
                for sc in intel.get("schedules") or []:
                    if not isinstance(sc, dict) or sc.get("schedule_type") != "ELECTRICAL_DB":
                        continue
                    sid = str(sc.get("schedule_id") or "")
                    for ckt in sc.get("electrical_circuits") or []:
                        if not isinstance(ckt, dict):
                            continue
                        if str(ckt.get("parse_status") or "").upper() == "SPARE":
                            continue
                        npid = re.sub(r"\s+", "", str(ckt.get("panel_id") or "")).upper()
                        ncno = canonicalize_circuit_id(str(ckt.get("circuit_no") or ""))
                        if not ncno:
                            continue
                        crec = {**ckt, "_schedule_id": sid}
                        if npid:
                            db_ckt_by_pair[(npid, ncno)] = crec
                        db_ckt_by_cno[ncno].append(crec)

                edge_by_id = {e.edge_id: e for e in phase2b_disc.wire_edges}
                for tc in phase2b_disc.traced_circuits:
                    # Strictly quarantine ambiguous shared-trunk/boundary circuits (0.00 m measured here; surfaced as Unresolved by Soft Gate)
                    if tc.is_ambiguous or tc.drawn_length_m <= 1e-4:
                        continue
                    npid = re.sub(r"\s+", "", tc.panel_id or "").upper()
                    ncno = canonicalize_circuit_id(tc.circuit_no or "")
                    is_confirmed_db_binding = tc.binding_status in ("EXPLICIT_DB", "ZONE_CONFIRMED", "SINGLE_DB_INFERRED")
                    matched_db: dict[str, Any] | None = None
                    if is_confirmed_db_binding:
                        if npid and ncno and (npid, ncno) in db_ckt_by_pair:
                            matched_db = db_ckt_by_pair[(npid, ncno)]
                        elif not npid and ncno and len(db_ckt_by_cno.get(ncno, [])) == 1:
                            matched_db = db_ckt_by_cno[ncno][0]

                    if tc.wire_style == "MIXED":
                        sys_lbl = str((matched_db or {}).get("electrical_system") or "Uncategorized")
                        if sys_lbl not in ("Normal", "Emergency", "CBS"):
                            sys_lbl = "Uncategorized"
                    else:
                        sys_lbl = str(
                            (matched_db or {}).get("electrical_system")
                            or tc.electrical_system_hint
                            or ("Emergency" if tc.wire_style == "DASHED" else "Normal")
                        )
                        if sys_lbl not in ("Normal", "Emergency", "CBS"):
                            sys_lbl = "Emergency" if tc.wire_style == "DASHED" else "Uncategorized"

                    ckt_ref_lbl = (
                        f"{tc.panel_id}/{tc.circuit_no}"
                        if (tc.panel_id and tc.circuit_no)
                        else (tc.raw_tag or tc.circuit_id)
                    )
                    db_basis = str((matched_db or {}).get("conductor_basis") or "").strip().lower()
                    db_status = str((matched_db or {}).get("parse_status") or "").upper()
                    db_cores = int((matched_db or {}).get("core_count") or 0) if db_status == "PARSED" else 0
                    db_spec = str((matched_db or {}).get("conductor_spec_raw") or "").strip()
                    db_cpc_cores = int((matched_db or {}).get("cpc_core_count") or 0) if db_status == "PARSED" else 0
                    db_cpc_spec = str((matched_db or {}).get("cpc_spec") or "").strip()
                    db_sid = str((matched_db or {}).get("_schedule_id") or "")

                    is_multicore = db_basis == "multicore_cable"
                    run_cat = "Cable" if is_multicore else "Conduit"
                    style_lbl = ("طوارئ متقطع" if is_rtl_p2b else "Emergency Dashed") if tc.wire_style == "DASHED" else ("عادي متصل" if is_rtl_p2b else "Normal Solid")
                    run_title = (
                        f"مسار دائرة {ckt_ref_lbl} ({style_lbl} - بين الكشافات فقط)"
                        if is_rtl_p2b
                        else f"Circuit {ckt_ref_lbl} - Drawn Inter-Fixture {run_cat} ({style_lbl})"
                    )
                    run_code = f"26 05 {tc.circuit_id}"
                    run_gkey = f"{group_prefix}_P2B_{tc.circuit_id}_run".strip("_")

                    tc_pts_x: list[float] = []
                    tc_pts_y: list[float] = []
                    for eid in tc.edge_ids:
                        eo = edge_by_id.get(eid)
                        if eo and eo.points_mm:
                            for px, py in eo.points_mm:
                                tc_pts_x.append(px)
                                tc_pts_y.append(py)
                    tc_raw_b = (
                        [min(tc_pts_x), min(tc_pts_y), max(tc_pts_x), max(tc_pts_y)]
                        if tc_pts_x
                        else [0.0, 0.0, 0.0, 0.0]
                    )
                    hr_note = (
                        "; هوم ران غير مرسوم (+0.00 م)"
                        if (is_rtl_p2b and tc.has_homerun_arrow)
                        else ("; HOMERUN_NOT_DRAWN (+0.00 m)" if tc.has_homerun_arrow else "")
                    )
                    run_row = QTOEntityRow(
                        row_id=f"R{row_seq:04d}",
                        group_key=run_gkey,
                        group_title=run_title,
                        code=run_code,
                        discipline=p2b_disc_lbl,
                        location_storey=p2b_loc_lbl,
                        grid_ref=locate_on_grid(grid_sys, tc_raw_b),
                        room_ref="",
                        layer_or_class=f"PDF_CIRCUIT:{tc.wire_style}",
                        entity_handle_or_id=tc.circuit_id,
                        entity_type=f"TRACED_CIRCUIT_{tc.wire_style}",
                        measurement_mode="electrical_circuit_wire",
                        count=float(tc.fixture_count),
                        length_m=tc.drawn_length_m,
                        width_or_thk_m=0.0,
                        height_m=0.0,
                        gross_qty=tc.drawn_length_m,
                        deduction_qty=0.0,
                        net_qty=tc.drawn_length_m,
                        unit="m",
                        dimension_source=(
                            "تتبع المسارات المرسومة بين الكشافات فقط"
                            if is_rtl_p2b
                            else "Drawn Inter-Fixture Runs Only (Phase 2B)"
                        ),
                        decision_source=p2b_dec_src,
                        bbox_m=[round(v * scope_unit_scale, 4) for v in tc_raw_b],
                        proof_image_rel="proof_traced_circuits_overview.png",
                        notes=f"{tc.fixture_count} fixtures, {len(tc.edge_ids)} segments, binding={tc.binding_status}{hr_note}",
                        metadata={
                            "phase2b_circuit_id": tc.circuit_id,
                            "electrical_category": run_cat,
                            "electrical_system": sys_lbl,
                        },
                    )
                    row_seq += 1
                    ledger_rows.append(run_row)
                    run_grp = QTOGroupSummary(
                        group_key=run_gkey,
                        code=run_code,
                        title=run_title,
                        discipline=p2b_disc_lbl,
                        location_storey=p2b_loc_lbl,
                        layer_or_class=f"PDF_CIRCUIT:{tc.wire_style}",
                        measurement_mode="electrical_circuit_wire",
                        unit="m",
                        item_count=1,
                        gross_total=tc.drawn_length_m,
                        deduction_total=0.0,
                        net_total=tc.drawn_length_m,
                        dimension_source=run_row.dimension_source,
                        decision_source=p2b_dec_src,
                        metadata={
                            "phase2b_auto_group": True,
                            "phase2b_kind": "traced_circuit",
                            "phase2b_circuit_id": tc.circuit_id,
                            "electrical_system": sys_lbl,
                            "electrical_category": run_cat,
                            "conductor_basis": db_basis or ("multicore_cable" if is_multicore else "single_core_wire"),
                            "core_multiplier": 1,
                            "horiz_row_count": 1,
                            "schedule_ref": db_sid,
                            "panel_id": tc.panel_id,
                            "circuit_no": tc.circuit_no,
                            "sort_order": 0,
                        },
                    )
                    groups.append(run_grp)
                    phase2b_ckt_groups.append(run_grp)

                    # Expand single-core wire & separate CPC deterministically ONLY when matched to a parsed DB circuit
                    if db_basis == "single_core_wire" and db_cores >= 1:
                        w_rule_id = _alloc_rule_id(f"P2B_{tc.circuit_id}")
                        electrical_params.append(
                            {
                                "rule_id": w_rule_id,
                                "kind": "conductor_multiplier",
                                "label": f"{ckt_ref_lbl} ({db_spec or f'{db_cores}x1C'})",
                                "layer": f"PDF_CIRCUIT:{tc.wire_style}",
                                "group_key": run_gkey,
                                "conductor_basis": "single_core_wire",
                                "core_multiplier": db_cores,
                                "include_termination_tail": False,
                                "termination_tail_m": 0.0,
                                "evidence_basis": f"SCHEDULE:{db_sid}:{ckt_ref_lbl}",
                            }
                        )
                        w_gkey = f"{group_prefix}_P2B_{tc.circuit_id}_wire".strip("_")
                        w_title = (
                            f"أسلاك دائرة {ckt_ref_lbl} ({db_spec or f'{db_cores}x1C'})"
                            if is_rtl_p2b
                            else f"Circuit {ckt_ref_lbl} - Single-Core Wire ({db_spec or f'{db_cores}x1C'})"
                        )
                        w_total = round(tc.drawn_length_m * db_cores, 4)
                        w_row = QTOEntityRow(
                            row_id=f"R{row_seq:04d}",
                            group_key=w_gkey,
                            group_title=w_title,
                            code=run_code,
                            discipline=p2b_disc_lbl,
                            location_storey=p2b_loc_lbl,
                            grid_ref=run_row.grid_ref,
                            room_ref="",
                            layer_or_class=f"PDF_CIRCUIT:{tc.wire_style}",
                            entity_handle_or_id=f"WIRE:{tc.circuit_id}",
                            entity_type="SINGLE_CORE_WIRE_EXPANSION",
                            measurement_mode="electrical_circuit_wire",
                            count=float(db_cores),
                            length_m=tc.drawn_length_m,
                            width_or_thk_m=0.0,
                            height_m=0.0,
                            gross_qty=w_total,
                            deduction_qty=0.0,
                            net_qty=w_total,
                            unit="m",
                            dimension_source=(
                                f"جدول الأحمال {db_sid} ({db_spec or f'{db_cores}x1C'})"
                                if is_rtl_p2b
                                else f"DB Schedule {db_sid} ({db_spec or f'{db_cores}x1C'})"
                            ),
                            decision_source=p2b_dec_src,
                            bbox_m=run_row.bbox_m,
                            proof_image_rel="proof_traced_circuits_overview.png",
                            notes=f"Drawn {tc.drawn_length_m:.2f} m x {db_cores} cores (inter-fixture only)",
                            metadata={
                                "formula_kind": "wire_core_expansion",
                                "param_rule_id": w_rule_id,
                                "horiz_group_key": run_gkey,
                                "horiz_row_count": 1,
                                "vert_group_keys": [],
                                "core_multiplier": db_cores,
                                "include_tail": False,
                                "electrical_category": "Wire",
                                "electrical_system": sys_lbl,
                            },
                        )
                        row_seq += 1
                        ledger_rows.append(w_row)
                        w_grp = QTOGroupSummary(
                            group_key=w_gkey,
                            code=run_code,
                            title=w_title,
                            discipline=p2b_disc_lbl,
                            location_storey=p2b_loc_lbl,
                            layer_or_class=f"PDF_CIRCUIT:{tc.wire_style}",
                            measurement_mode="electrical_circuit_wire",
                            unit="m",
                            item_count=1,
                            gross_total=w_total,
                            deduction_total=0.0,
                            net_total=w_total,
                            dimension_source=w_row.dimension_source,
                            decision_source=p2b_dec_src,
                            metadata={
                                "phase2b_auto_group": True,
                                "phase2b_kind": "traced_circuit",
                                "phase2b_circuit_id": tc.circuit_id,
                                "electrical_system": sys_lbl,
                                "electrical_category": "Wire",
                                "conductor_basis": "single_core_wire",
                                "core_multiplier": db_cores,
                                "schedule_ref": db_sid,
                                "panel_id": tc.panel_id,
                                "circuit_no": tc.circuit_no,
                                "sort_order": 1,
                            },
                        )
                        groups.append(w_grp)
                        phase2b_ckt_groups.append(w_grp)

                    if db_cpc_cores > 0:
                        cpc_rule_id = _alloc_rule_id(f"P2B_{tc.circuit_id}_CPC")
                        electrical_params.append(
                            {
                                "rule_id": cpc_rule_id,
                                "kind": "conductor_multiplier",
                                "label": f"{ckt_ref_lbl} CPC ({db_cpc_spec or f'{db_cpc_cores}x'})",
                                "layer": f"PDF_CIRCUIT:{tc.wire_style}",
                                "group_key": f"{group_prefix}_P2B_{tc.circuit_id}_cpc".strip("_"),
                                "conductor_basis": "cpc_earth",
                                "core_multiplier": db_cpc_cores,
                                "include_termination_tail": False,
                                "termination_tail_m": 0.0,
                                "evidence_basis": f"SCHEDULE:{db_sid}:{ckt_ref_lbl}",
                            }
                        )
                        cpc_gkey = f"{group_prefix}_P2B_{tc.circuit_id}_cpc".strip("_")
                        cpc_title = (
                            f"سلك تأريض دائرة {ckt_ref_lbl} ({db_cpc_spec or f'{db_cpc_cores}x'})"
                            if is_rtl_p2b
                            else f"Circuit {ckt_ref_lbl} - CPC Earth ({db_cpc_spec or f'{db_cpc_cores}x'})"
                        )
                        cpc_total = round(tc.drawn_length_m * db_cpc_cores, 4)
                        cpc_row = QTOEntityRow(
                            row_id=f"R{row_seq:04d}",
                            group_key=cpc_gkey,
                            group_title=cpc_title,
                            code=run_code,
                            discipline=p2b_disc_lbl,
                            location_storey=p2b_loc_lbl,
                            grid_ref=run_row.grid_ref,
                            room_ref="",
                            layer_or_class=f"PDF_CIRCUIT:{tc.wire_style}",
                            entity_handle_or_id=f"CPC:{tc.circuit_id}",
                            entity_type="CPC_EARTH_CONDUCTOR",
                            measurement_mode="electrical_circuit_wire",
                            count=float(db_cpc_cores),
                            length_m=tc.drawn_length_m,
                            width_or_thk_m=0.0,
                            height_m=0.0,
                            gross_qty=cpc_total,
                            deduction_qty=0.0,
                            net_qty=cpc_total,
                            unit="m",
                            dimension_source=(
                                f"جدول الأحمال {db_sid} (تأريض {db_cpc_spec or f'{db_cpc_cores}x'})"
                                if is_rtl_p2b
                                else f"DB Schedule {db_sid} (CPC {db_cpc_spec or f'{db_cpc_cores}x'})"
                            ),
                            decision_source=p2b_dec_src,
                            bbox_m=run_row.bbox_m,
                            proof_image_rel="proof_traced_circuits_overview.png",
                            notes=f"Separate CPC earth: Drawn {tc.drawn_length_m:.2f} m x {db_cpc_cores}",
                            metadata={
                                "formula_kind": "wire_core_expansion",
                                "param_rule_id": cpc_rule_id,
                                "horiz_group_key": run_gkey,
                                "horiz_row_count": 1,
                                "vert_group_keys": [],
                                "core_multiplier": db_cpc_cores,
                                "include_tail": False,
                                "electrical_category": "CPC / Earth",
                                "electrical_system": sys_lbl,
                            },
                        )
                        row_seq += 1
                        ledger_rows.append(cpc_row)
                        cpc_grp = QTOGroupSummary(
                            group_key=cpc_gkey,
                            code=run_code,
                            title=cpc_title,
                            discipline=p2b_disc_lbl,
                            location_storey=p2b_loc_lbl,
                            layer_or_class=f"PDF_CIRCUIT:{tc.wire_style}",
                            measurement_mode="electrical_circuit_wire",
                            unit="m",
                            item_count=1,
                            gross_total=cpc_total,
                            deduction_total=0.0,
                            net_total=cpc_total,
                            dimension_source=cpc_row.dimension_source,
                            decision_source=p2b_dec_src,
                            metadata={
                                "phase2b_auto_group": True,
                                "phase2b_kind": "traced_circuit",
                                "phase2b_circuit_id": tc.circuit_id,
                                "electrical_system": sys_lbl,
                                "electrical_category": "CPC / Earth",
                                "conductor_basis": "cpc_earth",
                                "core_multiplier": db_cpc_cores,
                                "schedule_ref": db_sid,
                                "panel_id": tc.panel_id,
                                "circuit_no": tc.circuit_no,
                                "sort_order": 2,
                            },
                        )
                        groups.append(cpc_grp)
                        phase2b_ckt_groups.append(cpc_grp)

        groups.sort(key=lambda g: (_discipline_sort_rank(g.discipline), g.code, int(g.metadata.get("sort_order", 0)), g.title))
        non_p2b_groups = [g for g in groups if not (g.metadata or {}).get("phase2b_auto_group")]
        if scope_proofs_dir is not None and non_p2b_groups:
            non_p2b_gkeys = {g.group_key for g in non_p2b_groups}
            render_dxf_quantity_proofs(
                all_items=filtered_items + filtered_brefs,
                groups=non_p2b_groups,
                ledger_rows=[r for r in ledger_rows if r.group_key in non_p2b_gkeys],
                unit_scale_to_m=scope_unit_scale,
                out_dir=scope_proofs_dir,
                proof_mode=proof_mode,
                deducted_geoms_by_group=deducted_geoms_by_group,
                measured_geoms_by_group=measured_geoms_by_group,
                license_info=license_info,
                pdf_backdrop_pages=pdf_backdrop_pages if is_pdf else None,
                calibration_anchors=scope_anchors,
            )

        # Render Phase 2B Visual Proofs (proof_symbol_gallery.png + proof_traced_circuits_overview.png)
        phase2b_proof_paths: list[str] = []
        phase2b_summary: dict[str, Any] = {}
        if phase2b_disc is not None and getattr(phase2b_disc, "active", False):
            phase2b_summary = phase2b_disc.to_summary_dict()
            if scope_proofs_dir is not None:
                p2b_imgs = render_flattened_electrical_proofs(
                    all_items=filtered_items,
                    discovery=phase2b_disc,
                    unit_scale_to_m=scope_unit_scale,
                    out_dir=scope_proofs_dir,
                    license_info=license_info,
                )
                gal_png = p2b_imgs.get("symbol_gallery")
                ov_png = p2b_imgs.get("traced_circuits_overview")
                gal_by_name: dict[str, str] = {}
                for k_img, p_img in p2b_imgs.items():
                    if k_img == "symbol_gallery" or k_img.startswith("symbol_gallery_p"):
                        phase2b_proof_paths.append(p_img)
                        gal_by_name[Path(p_img).name] = p_img
                if gal_png:
                    for sg in phase2b_sym_groups:
                        cno_sg = int((sg.metadata or {}).get("phase2b_cluster_no", 1) or 1)
                        pg_name = _symbol_gallery_page_name(cno_sg)
                        sg.proof_images = [gal_by_name.get(pg_name, gal_png)]
                if ov_png:
                    phase2b_proof_paths.append(ov_png)
                    for cg in phase2b_ckt_groups:
                        cg.proof_images = [ov_png]
                for r in ledger_rows:
                    if r.proof_image_rel.startswith("proof_symbol_gallery") and r.proof_image_rel not in gal_by_name:
                        r.proof_image_rel = Path(gal_png).name if gal_png else (Path(ov_png).name if ov_png else "")
                    elif r.proof_image_rel == "proof_traced_circuits_overview.png" and not ov_png:
                        r.proof_image_rel = Path(gal_png).name if gal_png else ""

        # Automatic Bidirectional Plan-vs-DB Load Schedule Cross-Check & Visual QA Proof Overlays
        qa_report, qa_flag_geoms, qa_defects = reconcile_plan_vs_db_schedules(
            inspection_dict=inspection_dict,
            dispositions=dispositions,
            items_by_layer=items_by_layer,
            brefs_by_layer=brefs_by_layer,
            texts=texts,
            scope_unit_scale=scope_unit_scale,
            crop_poly=crop_poly,
            mapping=mapping,
            phase2b_discovery=phase2b_disc,
        )
        if qa_report.get("active") and qa_report.get("flags"):
            quarantined.extend(qa_defects)
            if scope_proofs_dir is not None:
                render_electrical_qa_proofs(
                    all_items=filtered_items + filtered_brefs,
                    qa_report=qa_report,
                    flag_geoms_by_id=qa_flag_geoms,
                    unit_scale_to_m=scope_unit_scale,
                    out_dir=scope_proofs_dir,
                    license_info=license_info,
                    pdf_backdrop_pages=pdf_backdrop_pages if is_pdf else None,
                )
            row_seq = _append_unresolved_qa_rows(
                qa_report=qa_report,
                groups=groups,
                ledger_rows=ledger_rows,
                row_seq=row_seq,
                group_prefix=group_prefix,
                location_default=location_default,
                mapping=mapping,
            )
        if phase2b_proof_paths and qa_report.get("active"):
            qa_imgs = list(qa_report.get("proof_images") or [])
            for pp in phase2b_proof_paths:
                if pp not in qa_imgs:
                    qa_imgs.append(pp)
            qa_report["proof_images"] = qa_imgs

        _tag_scope_provenance(groups, ledger_rows)
        return groups, ledger_rows, quarantined, row_seq, electrical_params, qa_report, phase2b_summary, phase2b_proof_paths

    raw_plans = mapping.get("plans")
    if isinstance(raw_plans, list) and len(raw_plans) > 0:
        all_groups: list[QTOGroupSummary] = []
        all_rows: list[QTOEntityRow] = []
        all_quarantined: list[DefectItem] = list(conv_defects)
        plan_sections: list[QTOPlanSection] = []
        all_excluded: set[str] = set(excluded_layers)
        all_deferred: set[str] = set(deferred_layers)
        all_mapped_any: set[str] = set()
        all_elec_params: list[dict[str, Any]] = []
        elec_params_by_plan: dict[str, list[dict[str, Any]]] = {}
        qa_audits_by_plan: dict[str, dict[str, Any]] = {}
        p2b_summaries_by_plan: dict[str, dict[str, Any]] = {}
        all_p2b_proofs: list[str] = []
        use_subdirs = len(raw_plans) >= 2
        row_seq = 1
        shared_rule_ids: set[str] = set()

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

            p_groups, p_rows, p_quar, row_seq, p_elec, p_qa, p_p2b, p_p2b_imgs = _run_dxf_scope(
                dispositions=eff_disps,
                crop_poly=p_crop,
                location_default=plan_title,
                group_prefix=g_prefix,
                scope_proofs_dir=scope_proofs_dir,
                row_seq_start=row_seq,
                scope_unit_scale=p_scale,
                scope_anchors=p_anchors,
                used_rule_ids=shared_rule_ids,
                scope_p2b_cfg=p_cfg.get("flattened_pdf_electrical") if isinstance(p_cfg.get("flattened_pdf_electrical"), dict) else None,
            )
            all_groups.extend(p_groups)
            all_rows.extend(p_rows)
            all_quarantined.extend(p_quar)
            if p_elec:
                all_elec_params.extend(p_elec)
                elec_params_by_plan[plan_id] = p_elec
            if p_qa.get("active"):
                qa_audits_by_plan[plan_id] = p_qa
            if p_p2b.get("active"):
                p2b_summaries_by_plan[plan_id] = p_p2b
            if p_p2b_imgs:
                all_p2b_proofs.extend(p_p2b_imgs)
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

        audit_meta: dict[str, Any] = {
            "snap_gap_tolerance_m": snap_gap_tol_m,
            "deduplicate_collinear_overlaps": dedup_overlaps,
            "visual_proof_mode": proof_mode,
            "multi_plan_count": len(plan_sections),
            "source_format": inspection_dict.get("source_format", ""),
        }
        if all_elec_params:
            audit_meta["electrical_parameters"] = all_elec_params
            audit_meta["electrical_parameters_by_plan"] = elec_params_by_plan
            audit_meta["electrical_drawn_runs_disclosure"] = True
        sys_present = sorted({str(g.metadata.get("electrical_system")) for g in all_groups if g.metadata.get("electrical_system")})
        if sys_present:
            audit_meta["electrical_system_split_active"] = True
            audit_meta["electrical_systems_present"] = sys_present
            audit_meta["electrical_drawn_runs_disclosure"] = True
        multi_prov_summary = build_quantity_provenance_summary(all_groups, all_rows)
        # Weight provenance net_qty_by_unit by each plan section's floor_multiplier so building totals match Excel Summary & PDV
        if any(abs(float(ps.floor_multiplier or 1.0) - 1.0) > 1e-6 for ps in plan_sections):
            for tier_entry in multi_prov_summary.values():
                tier_entry["net_qty_by_unit"] = {}
            for ps in plan_sections:
                pmult = float(ps.floor_multiplier or 1.0)
                for grp in ps.groups:
                    u = str(grp.unit or "").strip()
                    if u:
                        entry = multi_prov_summary[grp.quantity_provenance]
                        prev = float(entry["net_qty_by_unit"].get(u, 0.0))
                        entry["net_qty_by_unit"][u] = round(prev + float(grp.net_total or 0.0) * pmult, 4)
        audit_meta["quantity_provenance_summary"] = multi_prov_summary
        if qa_audits_by_plan:
            all_qa_flags = [fl for qa in qa_audits_by_plan.values() for fl in (qa.get("flags") or [])]
            all_qa_proofs = [p for qa in qa_audits_by_plan.values() for p in (qa.get("proof_images") or [])]
            by_code_agg: dict[str, int] = defaultdict(int)
            for fl in all_qa_flags:
                by_code_agg[str(fl.get("code") or "")] += 1
            agg_pdv = _aggregate_pre_delivery_validation(list(qa_audits_by_plan.values()), multi_prov_summary)
            audit_meta["electrical_qa_audit_by_plan"] = qa_audits_by_plan
            audit_meta["electrical_qa_audit"] = {
                "active": True,
                "summary": {
                    "total_flags": len(all_qa_flags),
                    "by_code": dict(by_code_agg),
                    "added_estimated_route_m": 0.0,
                    "overall_validation_status": agg_pdv.get("overall_status"),
                },
                "pre_delivery_validation": agg_pdv,
                "flags": all_qa_flags,
                "proof_images": all_qa_proofs,
            }
            audit_meta["pre_delivery_validation"] = agg_pdv
            audit_meta["electrical_drawn_runs_disclosure"] = True
        if p2b_summaries_by_plan:
            first_p2b = next(iter(p2b_summaries_by_plan.values()))
            audit_meta["electrical_pdf_discovery"] = first_p2b
            audit_meta["electrical_pdf_discovery_by_plan"] = p2b_summaries_by_plan
        if all_p2b_proofs:
            audit_meta["phase2b_proof_images"] = all_p2b_proofs
        if inspection_dict.get("reference_files"):
            audit_meta["reference_files"] = [
                {"ref_id": r.get("ref_id"), "file_name": r.get("file_name"), "sha256": r.get("sha256")}
                for r in inspection_dict["reference_files"]
                if isinstance(r, dict)
            ]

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
            audit_metadata=audit_meta,
            plan_sections=(
                plan_sections
                if (len(plan_sections) >= 2 or (len(plan_sections) == 1 and abs(float(plan_sections[0].floor_multiplier or 1.0) - 1.0) > 1e-6))
                else []
            ),
        )

    crop_poly, _, _, _ = _resolve_plan_crop_info(mapping, views)
    top_anchors = _collect_scope_anchors(mapping, crop_poly)
    groups, ledger_rows, scope_quar, _, top_elec, top_qa, top_p2b, top_p2b_imgs = _run_dxf_scope(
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
    top_audit_meta: dict[str, Any] = {
        "snap_gap_tolerance_m": snap_gap_tol_m,
        "deduplicate_collinear_overlaps": dedup_overlaps,
        "visual_proof_mode": proof_mode,
    }
    if top_elec:
        top_audit_meta["electrical_parameters"] = top_elec
        top_audit_meta["electrical_drawn_runs_disclosure"] = True
    top_sys_present = sorted({str(g.metadata.get("electrical_system")) for g in groups if g.metadata.get("electrical_system")})
    if top_sys_present:
        top_audit_meta["electrical_system_split_active"] = True
        top_audit_meta["electrical_systems_present"] = top_sys_present
        top_audit_meta["electrical_drawn_runs_disclosure"] = True
    top_prov_summary = build_quantity_provenance_summary(groups, ledger_rows)
    top_audit_meta["quantity_provenance_summary"] = top_prov_summary
    if top_qa.get("active"):
        top_pdv = _aggregate_pre_delivery_validation([top_qa], top_prov_summary)
        top_qa["pre_delivery_validation"] = top_pdv
        top_audit_meta["electrical_qa_audit"] = top_qa
        top_audit_meta["pre_delivery_validation"] = top_pdv
        top_audit_meta["electrical_drawn_runs_disclosure"] = True
    if top_p2b.get("active"):
        top_audit_meta["electrical_pdf_discovery"] = top_p2b
    if top_p2b_imgs:
        top_audit_meta["phase2b_proof_images"] = top_p2b_imgs
    if inspection_dict.get("reference_files"):
        top_audit_meta["reference_files"] = [
            {"ref_id": r.get("ref_id"), "file_name": r.get("file_name"), "sha256": r.get("sha256")}
            for r in inspection_dict["reference_files"]
            if isinstance(r, dict)
        ]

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
        audit_metadata=top_audit_meta,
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

    is_pure_ifc_backend = (
        str((inspection_dict.get("conversion_info") or {}).get("extraction_backend") or "") == "pure_step_fallback"
        or str(getattr(adapter, "extraction_backend", "")) == "pure_step_fallback"
    )
    min_slab_void_m2 = float(mom_rules.get("min_slab_void_deduction_m2", 0.0))
    min_wall_op_m2 = float(mom_rules.get("min_wall_opening_deduction_m2", 0.0))
    excl_ifc_void = bool(mom_rules.get("exclusive_void_threshold", False))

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
                el_openings = list(getattr(el, "openings", None) or [])
                cls_low_el = str(el.ifc_class or "").lower()
                op_thresh_m2 = (
                    min_wall_op_m2
                    if any(w in cls_low_el for w in ("wall", "curtainwall", "covering"))
                    else min_slab_void_m2
                )
                addback_vol_m3 = 0.0
                addback_area_m2 = 0.0
                if el_openings and op_thresh_m2 > 1e-9:
                    for op in el_openings:
                        op_a = float(op.get("area_m2") or 0.0)
                        op_v = float(op.get("volume_m3") or 0.0)
                        if op_a > 1e-6 and not should_deduct_void(op_a, op_thresh_m2, exclusive=excl_ifc_void):
                            addback_area_m2 += op_a
                            addback_vol_m3 += op_v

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
                    net_q = round(el.net_volume_m3 + addback_vol_m3, 4)
                    gross_pset = float(el.qto_pset_values.get("GrossVolume", 0.0) or 0.0)
                    gross_q = round(gross_pset, 4) if (gross_pset >= net_q and gross_pset < net_q * 5.0) else net_q
                    ded_q = round(max(0.0, gross_q - net_q), 4)
                elif mode == "ifc_net_area":
                    unit_str = "m2"
                    if not el.has_geometry or el.net_area_m2 <= 1e-6:
                        continue
                    net_q = round(el.net_area_m2 + addback_area_m2, 4)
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

                el_is_pure = is_pure_ifc_backend or str(getattr(el, "extraction_backend", "")) == "pure_step_fallback"
                base_src_lbl = "Pure-Python IFC STEP Fallback" if el_is_pure else "3D BRep Mesh (ifcopenshell.geom)"
                dim_src = base_src_lbl + (" + Qto_ Audited" if el.has_qto_pset else " [No Qto_ Pset]")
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
                grp_dim_src = (
                    "Pure-Python IFC STEP Fallback"
                    if is_pure_ifc_backend
                    else "3D BRep Mesh (Openings Subtracted)"
                )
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
                        dimension_source=grp_dim_src,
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

    storey_multipliers: dict[str, Any] = mapping.get("storey_multipliers") or {}
    has_non_unit_storey_mult = any(
        abs(float(storey_multipliers.get(st, 1.0) or 1.0) - 1.0) > 1e-6 for st in distinct_storeys
    )
    plan_sections: list[QTOPlanSection] = []
    if (len(distinct_storeys) >= 2 or (len(distinct_storeys) == 1 and has_non_unit_storey_mult)) and not bool(mapping.get("single_sheet", False)):
        for idx, st_name in enumerate(distinct_storeys, start=1):
            st_groups = sorted(
                [g for g in groups if g.location_storey == st_name],
                key=lambda g: (_discipline_sort_rank(g.discipline), g.code, g.title),
            )
            st_gkeys = {g.group_key for g in st_groups}
            st_rows = [r for r in ledger_rows if r.group_key in st_gkeys]
            proof_subdir = _safe_plan_folder_name(idx, st_name, st_name) if len(distinct_storeys) >= 2 else ""
            if proofs_dir is not None and st_groups:
                render_ifc_quantity_proofs(
                    all_elements=unique_elements,
                    groups=st_groups,
                    ledger_rows=st_rows,
                    out_dir=(proofs_dir / proof_subdir) if proof_subdir else proofs_dir,
                    license_info=license_info,
                )
            mult_val = float(storey_multipliers.get(st_name, 1.0) or 1.0)
            plan_sections.append(
                QTOPlanSection(
                    plan_id=proof_subdir or _safe_plan_folder_name(idx, st_name, st_name),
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
    else:
        if has_non_unit_storey_mult:
            for g in groups:
                mult_val = float(storey_multipliers.get(g.location_storey, 1.0) or 1.0)
                if abs(mult_val - 1.0) > 1e-6:
                    g.gross_total = round(g.gross_total * mult_val, 4)
                    g.deduction_total = round(g.deduction_total * mult_val, 4)
                    g.net_total = round(g.net_total * mult_val, 4)
                    g.metadata = {**(g.metadata or {}), "floor_multiplier": mult_val}
            for r in ledger_rows:
                mult_val = float(storey_multipliers.get(r.location_storey, 1.0) or 1.0)
                if abs(mult_val - 1.0) > 1e-6:
                    r.count = round(r.count * mult_val, 4)
                    r.gross_qty = round(r.gross_qty * mult_val, 4)
                    r.deduction_qty = round(r.deduction_qty * mult_val, 4)
                    r.net_qty = round(r.net_qty * mult_val, 4)
        if proofs_dir is not None and groups:
            render_ifc_quantity_proofs(
                all_elements=unique_elements,
                groups=groups,
                ledger_rows=ledger_rows,
                out_dir=proofs_dir,
                license_info=license_info,
            )

    _tag_scope_provenance(groups, ledger_rows)
    ifc_prov_summary = build_quantity_provenance_summary(groups, ledger_rows)
    if plan_sections and any(abs(float(ps.floor_multiplier or 1.0) - 1.0) > 1e-6 for ps in plan_sections):
        for tier_entry in ifc_prov_summary.values():
            tier_entry["net_qty_by_unit"] = {}
        for ps in plan_sections:
            pmult = float(ps.floor_multiplier or 1.0)
            for grp in ps.groups:
                u = str(grp.unit or "").strip()
                if u:
                    entry = ifc_prov_summary[grp.quantity_provenance]
                    prev = float(entry["net_qty_by_unit"].get(u, 0.0))
                    entry["net_qty_by_unit"][u] = round(prev + float(grp.net_total or 0.0) * pmult, 4)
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
            "quantity_provenance_summary": ifc_prov_summary,
        },
        plan_sections=plan_sections,
    )
