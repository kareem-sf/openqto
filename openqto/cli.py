"""JSON-first CLI entrypoint for the Deterministic QTO Engine."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import __version__
from .adapters import create_adapter
from .electrical import attach_reference_inspections
from .licensing import (
    activate_license,
    decode_license_input,
    inspect_deliverable_provenance,
    resolve_active_license,
    verify_license_document,
)
from .models import EITLGateError, compute_inspection_hash
from .updater import maybe_get_update_notice, run_self_update


def _flatten_ref_args(raw_refs: Sequence[Sequence[str]] | None) -> list[Path]:
    out: list[Path] = []
    for grp in raw_refs or []:
        if isinstance(grp, str):
            out.append(Path(grp))
        else:
            for item in grp:
                if item:
                    out.append(Path(item))
    return out


def _cmd_inspect(args: argparse.Namespace) -> int:
    cache_dir = Path(args.cache_dir) if args.cache_dir else None
    adapter = create_adapter(args.files, cache_dir=cache_dir)
    inspection = adapter.inspect()
    ref_paths = _flatten_ref_args(getattr(args, "ref", None))
    if ref_paths:
        attach_reference_inspections(inspection, ref_paths, cache_dir=cache_dir)
    payload = inspection.to_dict()
    payload["inspection_sha256"] = compute_inspection_hash(payload)

    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.out:
        out_p = Path(args.out).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(text, encoding="utf-8")
        summary: dict[str, object] = {
            "status": "OK",
            "openqto_version": __version__,
            "inspection_id": inspection.inspection_id,
            "source_format": inspection.source_format,
            "source_sha256": inspection.source_sha256,
            "inspection_sha256": payload["inspection_sha256"],
            "total_entities": inspection.total_entities,
            "layers_or_classes_count": len(inspection.layers_or_classes),
            "defects_count": len(inspection.defects),
            "defect_codes": [d.code for d in inspection.defects],
            "views_count": len(inspection.views),
            "reference_files_count": len(inspection.reference_files),
            "inspection_json": str(out_p),
        }
        epd_sum = inspection.intelligence.electrical_pdf_discovery
        if isinstance(epd_sum, dict) and epd_sum.get("active"):
            summary["electrical_pdf_discovery"] = {
                "discovery_mode": epd_sum.get("discovery_mode"),
                "stats": epd_sum.get("stats") or {},
                "proposed_db_zones": epd_sum.get("proposed_db_zones") or [],
            }
        conv_warns = inspection.conversion_info.get("warnings") or []
        if conv_warns:
            summary["conversion_warnings"] = conv_warns
        # Strictly opt-in via OPENQTO_CHECK_UPDATES=1 (returns None with 0 network calls by default)
        update_notice = maybe_get_update_notice()
        if update_notice is not None:
            summary["update_notice"] = update_notice
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(text)
    return 0


def _cmd_disambiguate(args: argparse.Namespace) -> int:
    adapter = create_adapter(args.files, cache_dir=Path(args.cache_dir) if args.cache_dir else None)
    if adapter.__class__.__name__ not in ("DXFAdapter", "PDFAdapter"):
        print(json.dumps({"status": "ERROR", "message": "Layer visual disambiguation applies to DWG, DXF, and PDF files."}))
        return 1
    target_layers: list[str] = []
    for lyr in list(args.layer or []) + list(args.layers or []):
        if lyr and lyr not in target_layers:
            target_layers.append(lyr)
    want_elec_gallery = bool(getattr(args, "electrical_gallery", False))
    if not target_layers and not want_elec_gallery:
        print(json.dumps({"status": "ERROR", "message": "Provide at least one target layer via -l/--layer, --layers, or --electrical-gallery."}))
        return 2
    out_dir = Path(args.out_dir).resolve()
    page_filter = getattr(args, "page", None)
    view_bbox = None
    view_id = getattr(args, "view", None)
    insp_v = adapter.inspect() if (view_id or want_elec_gallery) else None
    if view_id and insp_v is not None:
        matched_v = next((v for v in insp_v.views if v.view_id == view_id), None)
        if matched_v is not None:
            view_bbox = matched_v.bbox
            if matched_v.page_index is not None and page_filter is None:
                page_filter = int(matched_v.page_index)
    # Preload entities & PDF raster backdrops ONCE across all requested layers (cuts multi-page disambiguate from minutes to seconds!)
    preloaded_entities = adapter.extract_entities()
    preloaded_backdrops: list[dict[str, object]] | None = None
    if adapter.__class__.__name__ == "PDFAdapter" and target_layers:
        from pypdf import PdfReader

        from .pdf_raster import deskew_rgb_image, render_pdf_page_rgb

        preloaded_backdrops = []
        readers_cache: dict[str, PdfReader] = {}
        for prec in adapter.get_page_records():  # type: ignore[union-attr]
            gpi = int(prec.get("global_page_index", 0))
            if page_filter is not None and gpi != int(page_filter):
                continue
            sf = str(prec.get("source_file") or "")
            if not sf or not Path(sf).exists():
                continue
            if sf not in readers_cache:
                try:
                    readers_cache[sf] = PdfReader(sf)
                except Exception:
                    continue
            if int(prec.get("raw_path_op_count", 0)) > 120_000 and str(prec.get("page_mode", "")) != "SCANNED_RASTER":
                continue
            rgb = render_pdf_page_rgb(Path(sf), readers_cache[sf], int(prec.get("local_page_index", 1)), dpi=140)
            if rgb is not None:
                skew_deg = float(prec.get("skew_deg_corrected", 0.0) or 0.0)
                if abs(skew_deg) >= 0.25:
                    rgb = deskew_rgb_image(rgb, skew_deg)
                x0 = float(prec.get("x_offset_mm", 0.0))
                pw = float(prec.get("paper_width_mm", 297.0))
                ph = float(prec.get("paper_height_mm", 210.0))
                preloaded_backdrops.append({"rgb": rgb, "extent": [x0, x0 + pw, 0.0, ph], "page_index": gpi})
    from .visualizer import render_flattened_electrical_proofs, render_layer_disambiguation

    results = []
    skipped = []
    for lyr in target_layers:
        try:
            res = render_layer_disambiguation(
                adapter,
                target_layer=lyr,
                out_dir=out_dir,
                page_index=page_filter,
                view_bbox=view_bbox,
                preloaded_entities=preloaded_entities,
                preloaded_backdrops=preloaded_backdrops,
            )
            results.append(res)
        except ValueError as exc:
            skipped.append({"layer": lyr, "status": "SKIPPED_EMPTY", "message": str(exc)})
    payload: dict[str, object] = {"status": "OK" if results else "ERROR", "renders": results}
    if want_elec_gallery and adapter.__class__.__name__ == "PDFAdapter":
        disc_obj = adapter.get_electrical_pdf_discovery()  # type: ignore[union-attr]
        if disc_obj is not None and getattr(disc_obj, "active", False):
            out_dir.mkdir(parents=True, exist_ok=True)
            gal_imgs = render_flattened_electrical_proofs(
                all_items=preloaded_entities[0],
                discovery=disc_obj,
                unit_scale_to_m=float(getattr(disc_obj, "unit_scale_to_m", 0.1) or 0.1),
                out_dir=out_dir,
            )
            payload["electrical_gallery"] = {
                "discovery_mode": disc_obj.discovery_mode,
                "stats": disc_obj.stats,
                "proposed_db_zones": [z.to_dict() for z in disc_obj.proposed_db_zones],
                "proof_images": gal_imgs,
            }
            if gal_imgs:
                payload["status"] = "OK"
    if skipped:
        payload["skipped"] = skipped
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["status"] == "OK" else 1


def _cmd_validate(args: argparse.Namespace) -> int:
    from .calculator import validate_mapping_contract

    insp = json.loads(Path(args.inspection).read_text(encoding="utf-8"))
    mapping = json.loads(Path(args.mapping).read_text(encoding="utf-8"))
    merged_files = list(args.pos_files or []) + list(args.files or [])
    src_paths = [Path(p) for p in merged_files] if merged_files else None
    ref_paths = _flatten_ref_args(getattr(args, "ref", None)) or None
    try:
        res = validate_mapping_contract(insp, mapping, actual_source_paths=src_paths, actual_ref_paths=ref_paths)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except EITLGateError as gate_err:
        print(json.dumps(gate_err.to_dict(), ensure_ascii=False, indent=2))
        return 2


def _cmd_calculate(args: argparse.Namespace) -> int:
    from .calculator import run_calculation
    from .excel_renderer import package_qto_deliverable_zip, render_single_sheet_qto_excel
    from .html_renderer import render_qto_html_report

    insp = json.loads(Path(args.inspection).read_text(encoding="utf-8"))
    mapping = json.loads(Path(args.mapping).read_text(encoding="utf-8"))
    if args.out_dir:
        out_dir = Path(args.out_dir).resolve()
    else:
        stem = Path(args.files[0]).stem or "Drawing"
        out_dir = Path(f"QTO_{stem}").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir = out_dir / ".openqto_work"
    work_dir.mkdir(parents=True, exist_ok=True)
    proofs_dir = out_dir / "proofs"

    active_license = resolve_active_license(
        explicit_path=Path(args.license).expanduser() if args.license else None,
        explicit_key=args.license_key,
    )

    sheet_spec = None
    if args.sheet_spec:
        sheet_spec = json.loads(Path(args.sheet_spec).read_text(encoding="utf-8"))
    elif isinstance(mapping.get("sheet_spec"), dict):
        sheet_spec = mapping["sheet_spec"]

    ref_paths = _flatten_ref_args(getattr(args, "ref", None)) or None
    try:
        qto_res = run_calculation(
            source_paths=args.files,
            inspection_dict=insp,
            mapping=mapping,
            proofs_dir=proofs_dir,
            cache_dir=Path(args.cache_dir) if args.cache_dir else (work_dir / "cache"),
            license_info=active_license,
            ref_paths=ref_paths,
            sheet_spec=sheet_spec,
        )
    except EITLGateError as gate_err:
        print(json.dumps(gate_err.to_dict(), ensure_ascii=False, indent=2))
        return 2

    qto_json_path = work_dir / "qto_result.json"
    qto_json_path.write_text(json.dumps(qto_res.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")

    excel_out = Path(args.excel_out).resolve() if args.excel_out else (out_dir / "QTO_Takeoff.xlsx")
    excel_info = render_single_sheet_qto_excel(
        result=qto_res,
        out_xlsx_path=excel_out,
        sheet_spec=sheet_spec,
        proofs_dir=proofs_dir,
        license_info=active_license,
    )
    html_out = Path(args.html_out).resolve() if getattr(args, "html_out", None) else (out_dir / "QTO_Report.html")
    html_info = render_qto_html_report(
        result=qto_res,
        out_html_path=html_out,
        sheet_spec=sheet_spec,
        proofs_dir=proofs_dir,
        license_info=active_license,
    )
    active_proof_files: list[str] = []
    for grp in qto_res.groups:
        active_proof_files.extend(grp.proof_images)
    for psec in qto_res.plan_sections:
        for grp in psec.groups:
            active_proof_files.extend(grp.proof_images)
    qa_audit_meta = (qto_res.audit_metadata or {}).get("electrical_qa_audit") or {}
    if isinstance(qa_audit_meta, dict):
        active_proof_files.extend(str(p) for p in (qa_audit_meta.get("proof_images") or []) if p)
    qa_by_plan_meta = (qto_res.audit_metadata or {}).get("electrical_qa_audit_by_plan") or {}
    if isinstance(qa_by_plan_meta, dict):
        for p_qa in qa_by_plan_meta.values():
            if isinstance(p_qa, dict):
                active_proof_files.extend(str(p) for p in (p_qa.get("proof_images") or []) if p)
    p2b_proofs = (qto_res.audit_metadata or {}).get("phase2b_proof_images") or []
    if isinstance(p2b_proofs, list):
        active_proof_files.extend(str(p) for p in p2b_proofs if p)
    pkg_zip = package_qto_deliverable_zip(
        xlsx_path=excel_out,
        proofs_dir=proofs_dir,
        zip_out_path=out_dir / "QTO_Package.zip",
        html_path=html_out,
        license_info=active_license,
        calculation_id=qto_res.calculation_id,
        source_files=qto_res.source_files,
        active_proof_files=active_proof_files,
    )

    pdv_meta = (qto_res.audit_metadata or {}).get("pre_delivery_validation") or {}
    prov_meta = (qto_res.audit_metadata or {}).get("quantity_provenance_summary") or {}
    p2b_meta = (qto_res.audit_metadata or {}).get("electrical_pdf_discovery") or {}
    cli_payload: dict[str, Any] = {
        "status": "OK",
        "calculation_id": qto_res.calculation_id,
        "mom_standard": qto_res.mom_standard,
        "approval_mode": qto_res.approval_mode,
        "plans_count": len(qto_res.plan_sections) or 1,
        "groups_count": len(qto_res.groups),
        "ledger_rows_count": len(qto_res.ledger_rows),
        "quarantined_defects_count": len(qto_res.quarantined_defects),
        "quantity_provenance_summary": prov_meta,
        "license": active_license.to_public_dict(),
        "qto_result_json": str(qto_json_path),
        "excel": excel_info,
        "html_report": html_info,
        "package_zip": str(pkg_zip),
    }
    if isinstance(pdv_meta, dict) and pdv_meta.get("active"):
        cli_payload["pre_delivery_validation"] = {
            "overall_status": pdv_meta.get("overall_status"),
            "gate_mode": pdv_meta.get("gate_mode"),
            "passed_checks": pdv_meta.get("passed_checks"),
            "failed_checks": pdv_meta.get("failed_checks"),
            "total_checks": pdv_meta.get("total_checks"),
        }
    if isinstance(p2b_meta, dict) and p2b_meta.get("active"):
        cli_payload["electrical_pdf_discovery"] = {
            "discovery_mode": p2b_meta.get("discovery_mode"),
            "stats": p2b_meta.get("stats") or {},
        }
    print(json.dumps(cli_payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_update(args: argparse.Namespace) -> int:
    code, payload = run_self_update(check_only=bool(args.check), force=bool(args.force))
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def _cmd_license(args: argparse.Namespace) -> int:
    action = args.license_command or "status"
    if action == "status":
        info = resolve_active_license(
            explicit_path=Path(args.license).expanduser() if getattr(args, "license", None) else None,
            explicit_key=getattr(args, "license_key", None),
        )
        print(json.dumps(info.to_public_dict(), ensure_ascii=False, indent=2))
        return 0 if info.status != "INVALID" else 1

    if action == "verify":
        raw_in = str(args.source).strip()
        maybe_path = Path(raw_in).expanduser()
        if not raw_in.startswith("OPENQTO-LIC-") and maybe_path.is_file():
            doc = decode_license_input(maybe_path.read_text(encoding="utf-8"))
            src = f"file:{maybe_path}"
        else:
            doc = decode_license_input(raw_in)
            src = "token"
        info = verify_license_document(doc, source=src)
        print(json.dumps(info.to_public_dict(), ensure_ascii=False, indent=2))
        return 0 if info.status in ("COMMERCIAL_ACTIVE", "COMMERCIAL_PERPETUAL_RENEWAL_NEEDED") else 1

    if action == "activate":
        info, dest = activate_license(str(args.source))
        out = info.to_public_dict()
        if dest is not None:
            out["installed_to"] = str(dest)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if dest is not None else 1

    if action == "inspect":
        report = inspect_deliverable_provenance(Path(args.file))
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report.get("openqto_detected") else 1

    return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="openqto", description="OpenQTO: Deterministic CAD (DWG/DXF), BIM (IFC) & PDF Quantity Take-Off Engine")
    p.add_argument("-V", "--version", action="version", version=f"openqto {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    p_insp = sub.add_parser("inspect", help="Inspect DWG/DXF, IFC, or PDF file(s) and emit canonical JSON + defect report")
    p_insp.add_argument("files", nargs="+", help="Path(s) to .dwg, .dxf, .ifc, or .pdf file(s)")
    p_insp.add_argument(
        "--ref",
        action="append",
        nargs="+",
        default=[],
        help="Optional read-only reference drawing/schedule file(s) (.dwg/.dxf/.pdf) inspected for levels and schedules without merging CAD coordinates",
    )
    p_insp.add_argument("-o", "--out", help="Output path for canonical inspection JSON")
    p_insp.add_argument("--cache-dir", help="Optional directory for DWG->DXF conversion cache")
    p_insp.set_defaults(func=_cmd_inspect)

    p_dis = sub.add_parser("disambiguate", help="Render high-contrast overview + zoom PNGs for ambiguous CAD/PDF layer(s)")
    p_dis.add_argument("files", nargs="+", help="Path(s) to .dwg, .dxf, or .pdf file(s)")
    p_dis.add_argument("-l", "--layer", action="append", default=[], help="Target layer or PDF style cluster name (repeatable)")
    p_dis.add_argument("--layers", nargs="+", default=[], help="One or more target layers or PDF style cluster names")
    p_dis.add_argument(
        "--electrical-gallery",
        action="store_true",
        help="Render flattened-PDF numbered electrical symbol proof gallery and traced circuits preview before calculate",
    )
    p_dis.add_argument("--page", type=int, help="Optional 1-based global page index to focus multi-page PDF previews")
    p_dis.add_argument("--view", help="Optional view_id from inspection.json to focus multi-view previews")
    p_dis.add_argument("-d", "--out-dir", required=True, help="Output directory for PNG renders")
    p_dis.add_argument("--cache-dir", help="Optional directory for DWG->DXF conversion cache")
    p_dis.set_defaults(func=_cmd_disambiguate)

    p_val = sub.add_parser("validate", help="Validate mapping.json against the Hard Engine Lock Gate")
    p_val.add_argument("pos_files", nargs="*", help="Optional positional live source file(s) to verify SHA-256")
    p_val.add_argument("--inspection", required=True, help="Path to inspection.json")
    p_val.add_argument("--mapping", required=True, help="Path to mapping.json")
    p_val.add_argument("--files", nargs="*", help="Optional live source file(s) to verify SHA-256")
    p_val.add_argument("--ref", action="append", nargs="+", default=[], help="Optional live reference file(s) to verify SHA-256")
    p_val.set_defaults(func=_cmd_validate)

    p_calc = sub.add_parser("calculate", help="Run locked deterministic QTO calculation and generate adaptive Excel workbook, standalone HTML report, and QTO_Package.zip")
    p_calc.add_argument("files", nargs="+", help="Path(s) to .dwg, .dxf, .ifc, or .pdf file(s)")
    p_calc.add_argument("--inspection", required=True, help="Path to inspection.json")
    p_calc.add_argument("--mapping", required=True, help="Path to approved mapping.json")
    p_calc.add_argument("--ref", action="append", nargs="+", default=[], help="Optional live reference file(s) to verify SHA-256")
    p_calc.add_argument("--out-dir", help="Output delivery folder (default: QTO_<DrawingName>/)")
    p_calc.add_argument("--sheet-spec", help="Optional AI-authored DynamicSheetSpec JSON for custom Excel columns/header")
    p_calc.add_argument("--excel-out", help="Optional custom output path for the .xlsx workbook")
    p_calc.add_argument("--html-out", help="Optional custom output path for the standalone interactive HTML report")
    p_calc.add_argument("--cache-dir", help="Optional directory for DWG->DXF conversion cache")
    p_calc.add_argument("--license", help="Optional path to an offline openqto-license.json file")
    p_calc.add_argument("--license-key", help="Optional offline OPENQTO-LIC-... commercial license token")
    p_calc.set_defaults(func=_cmd_calculate)

    p_upd = sub.add_parser("update", help="Check for newer OpenQTO releases or update in-place directly from GitHub")
    p_upd.add_argument("--check", action="store_true", help="Check latest release status without installing")
    p_upd.add_argument("--force", action="store_true", help="Force reinstall from GitHub main even if version matches")
    p_upd.set_defaults(func=_cmd_update)

    p_lic = sub.add_parser("license", help="Inspect, verify, or activate an offline OpenQTO Commercial License")
    lic_sub = p_lic.add_subparsers(dest="license_command")
    p_lic_st = lic_sub.add_parser("status", help="Show active license status (offline)")
    p_lic_st.add_argument("--license", help="Optional path to an openqto-license.json file")
    p_lic_st.add_argument("--license-key", help="Optional OPENQTO-LIC-... token")
    p_lic_ver = lic_sub.add_parser("verify", help="Verify a commercial license file or OPENQTO-LIC-... token offline")
    p_lic_ver.add_argument("source", help="Path to openqto-license.json or an OPENQTO-LIC-... token")
    p_lic_act = lic_sub.add_parser("activate", help="Verify and install a commercial license into ~/.openqto/license.json")
    p_lic_act.add_argument("source", help="Path to openqto-license.json or an OPENQTO-LIC-... token")
    p_lic_ins = lic_sub.add_parser("inspect", help="Inspect embedded licensing provenance in an OpenQTO .xlsx, .png, or .zip deliverable")
    p_lic_ins.add_argument("file", help="Path to QTO_Takeoff.xlsx, a proof .png, or QTO_Package.zip")
    p_lic.set_defaults(func=_cmd_license)

    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(json.dumps({"status": "ERROR", "error": type(exc).__name__, "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
