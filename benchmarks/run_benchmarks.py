#!/usr/bin/env python3
"""End-to-End Performance, Isolated Peak RAM, Geometric Accuracy & Defect Benchmark Runner."""

from __future__ import annotations

import json
import resource
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ENGINE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE_ROOT))

from openqto.adapters import create_adapter
from openqto.calculator import compute_inspection_hash, run_calculation
from openqto.excel_renderer import render_single_sheet_qto_excel


def build_best_practice_mapping(insp: dict[str, Any], mom: str = "POMI") -> dict[str, Any]:
    """Builds an automated grounded best-practices mapping.json from an inspection dictionary."""
    is_ifc = insp["source_format"] in ("IFC", "IFC_FEDERATED")
    unit_scale = float(
        insp["header_units"].get("header_scale_to_m")
        or insp["header_units"].get("heuristic_evidence_scale_to_m")
        or 1.0
    )
    views = insp.get("views", [])
    active_views = [views[0]["view_id"]] if len(views) > 1 else []

    dispositions: dict[str, dict[str, Any]] = {}
    for lyr in insp.get("layers_or_classes", []):
        name = lyr["name"]
        role = lyr["suggested_role"]
        if role in ("CANDIDATE_ANNOTATION", "XREF_BACKGROUND") or lyr.get("is_xref"):
            dispositions[name] = {"status": "EXCLUDED"}
            continue

        if is_ifc:
            cls_low = name.lower()
            if any(w in cls_low for w in ("wall", "covering", "window", "curtainwall", "roof")):
                mode = "ifc_net_area" if lyr["area_stats_raw"].get("net_area_sum_m2", 0) > 0 else "ifc_count"
            elif any(w in cls_low for w in ("slab", "column", "footing", "foundation", "pile")):
                mode = "ifc_net_volume" if lyr["area_stats_raw"].get("net_volume_sum_m3", 0) > 0 else "ifc_count"
            elif any(w in cls_low for w in ("pipe", "duct", "beam", "member", "railing", "cable")):
                mode = "ifc_length" if lyr["length_stats_raw"].get("sum_m", 0) > 0 else "ifc_count"
            else:
                mode = "ifc_count"
            dispositions[name] = {
                "status": "MAPPED",
                "title": name.replace("::", " - "),
                "discipline": "BIM",
                "measurement_mode": mode,
            }
        else:
            if lyr.get("closed_polyline_count", 0) > 0:
                mode = "closed_polygon_area"
            elif lyr.get("hatch_count", 0) > 0 and lyr.get("length_stats_raw", {}).get("count", 0) == 0:
                mode = "hatch_area"
            elif lyr.get("parallel_pair_ratio", 0.0) >= 0.55:
                mode = "paired_centerline_length"
            elif lyr.get("length_stats_raw", {}).get("count", 0) > 0:
                mode = "raw_length"
            elif lyr.get("block_names"):
                mode = "block_count"
            else:
                dispositions[name] = {"status": "DEFERRED"}
                continue

            dispositions[name] = {
                "status": "MAPPED",
                "title": f"Layer {name}",
                "discipline": "CAD",
                "measurement_mode": mode,
                "double_line_wall": mode == "paired_centerline_length",
            }

    return {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "unit_scale_to_m": unit_scale,
        "mom_standard": mom,
        "coding_system": "CSI_MASTERFORMAT",
        "visual_proof_mode": "links_only",
        "acknowledge_missing_xrefs": True,
        "active_view_ids": active_views,
        "snap_gap_tolerance_m": 0.005,
        "deduplicate_collinear_overlaps": True,
        "approval": {
            "status": "APPROVED",
            "mode": "DELEGATED_BEST_PRACTICES",
            "authorized_by": "Benchmark Harness (User Delegated)",
            "confirmation_statement": "APPROVED for benchmark evaluation",
        },
        "dispositions": dispositions,
    }


def run_single_workload_worker(file_paths: list[str], out_dir_str: str, label: str) -> dict[str, Any]:
    """Runs one workload in an isolated OS process so ru_maxrss reflects true Peak RAM MB with zero overhead."""
    fpaths = [Path(p).resolve() for p in file_paths]
    f_out = Path(out_dir_str).resolve()
    f_out.mkdir(parents=True, exist_ok=True)
    tmp_conv_dir = Path(tempfile.gettempdir()) / f"qto_worker_{f_out.name}"
    tmp_conv_dir.mkdir(parents=True, exist_ok=True)

    size_kb = round(sum(p.stat().st_size for p in fpaths) / 1024.0, 1)
    fmt = "IFC_FEDERATED" if len(fpaths) > 1 else fpaths[0].suffix.lower().lstrip(".").upper()
    t0 = time.perf_counter()

    try:
        adapter = create_adapter(fpaths, cache_dir=tmp_conv_dir)
        t_insp_0 = time.perf_counter()
        inspection = adapter.inspect()
        insp_dict = inspection.to_dict()
        insp_dict["inspection_sha256"] = compute_inspection_hash(insp_dict)
        t_insp = round(time.perf_counter() - t_insp_0, 4)

        conv_sec = float(insp_dict.get("conversion_info", {}).get("elapsed_sec", 0.0) or 0.0)
        parse_only_sec = round(max(0.0, t_insp - conv_sec), 4)
        (f_out / "inspection.json").write_text(json.dumps(insp_dict, ensure_ascii=False, indent=2), encoding="utf-8")

        mapping = build_best_practice_mapping(insp_dict)
        (f_out / "mapping.json").write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")

        t_calc_0 = time.perf_counter()
        qto_res = run_calculation(
            source_paths=fpaths,
            inspection_dict=insp_dict,
            mapping=mapping,
            proofs_dir=None,
            cache_dir=tmp_conv_dir,
        )
        t_calc = round(time.perf_counter() - t_calc_0, 4)

        t_xl_0 = time.perf_counter()
        xl_info = render_single_sheet_qto_excel(
            result=qto_res,
            out_xlsx_path=f_out / f"{f_out.name}_QTO.xlsx",
        )
        t_xl = round(time.perf_counter() - t_xl_0, 4)

        peak_rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)

        for cached_dxf in tmp_conv_dir.glob("*.dxf"):
            cached_dxf.unlink(missing_ok=True)
        try:
            tmp_conv_dir.rmdir()
        except Exception:
            pass

        return {
            "file": label,
            "format": fmt,
            "size_kb": size_kb,
            "status": "OK",
            "converter": insp_dict.get("conversion_info", {}).get("converter_used", ""),
            "conversion_sec": round(conv_sec, 4),
            "inspect_parse_sec": parse_only_sec,
            "inspect_total_sec": t_insp,
            "calculate_sec": t_calc,
            "excel_sec": t_xl,
            "total_sec": round(time.perf_counter() - t0, 4),
            "peak_rss_mb": peak_rss_mb,
            "entities": inspection.total_entities,
            "layers_or_classes": len(inspection.layers_or_classes),
            "views_detected": [f"{v.view_id}:{v.view_type}" for v in inspection.views],
            "defects": [d.code for d in inspection.defects],
            "schedules_extracted": len(inspection.intelligence.schedules),
            "spot_levels_extracted": len(inspection.intelligence.spot_levels),
            "qto_groups": len(qto_res.groups),
            "qto_ledger_rows": len(qto_res.ledger_rows),
            "excel_rendered_rows": xl_info["detail_rows_rendered"],
            "excel_formula_fallbacks": xl_info["formula_fallbacks"],
        }
    except Exception as exc:
        return {
            "file": label,
            "format": fmt,
            "size_kb": size_kb,
            "status": "FAILED",
            "error_type": type(exc).__name__,
            "error_message": str(exc)[:500],
            "total_sec": round(time.perf_counter() - t0, 4),
        }


def run_corpus_benchmark(tag: str) -> dict[str, Any]:
    corpus_dir = ENGINE_ROOT / "benchmarks" / "corpus" / "real_world"
    cal_dir = ENGINE_ROOT / "benchmarks" / "corpus" / "calibrated"
    out_root = ENGINE_ROOT / "benchmarks" / "results" / tag
    out_root.mkdir(parents=True, exist_ok=True)

    workloads: list[tuple[str, list[Path], Path]] = []
    for fpath in sorted(corpus_dir.glob("*")) + sorted(cal_dir.glob("*.dxf")):
        if fpath.suffix.lower() in (".dwg", ".dxf", ".ifc"):
            workloads.append((fpath.name, [fpath], out_root / fpath.stem))

    fed_files = [
        corpus_dir / "07_bSMART_Fed_Building_Arch_IFC4.ifc",
        corpus_dir / "08_bSMART_Fed_Building_Str_IFC4.ifc",
        corpus_dir / "09_bSMART_Fed_Building_Hvac_IFC4.ifc",
    ]
    if all(p.exists() for p in fed_files):
        workloads.append(("21_Federated_3File_Arch_Str_Hvac_IFC4", fed_files, out_root / "21_Federated_3File_Arch_Str_Hvac_IFC4"))

    records: list[dict[str, Any]] = []
    for label, fpaths, f_out in workloads:
        res_file = f_out / "_bench_record.json"
        f_out.mkdir(parents=True, exist_ok=True)
        cmd = [
            sys.executable,
            __file__,
            "--worker",
            label,
            str(f_out),
            str(res_file),
            *[str(p) for p in fpaths],
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
        if proc.returncode == 0 and res_file.exists():
            rec = json.loads(res_file.read_text(encoding="utf-8"))
        else:
            rec = {
                "file": label,
                "status": "FAILED",
                "error_type": f"SubprocessExit_{proc.returncode}",
                "error_message": (proc.stderr or proc.stdout)[:400],
            }
        records.append(rec)
        if rec["status"] == "OK":
            print(
                f"[OK] {rec['file']:48s} | {rec['entities']:6d} ents | "
                f"conv={rec['conversion_sec']:5.2f}s insp={rec['inspect_parse_sec']:5.2f}s "
                f"calc={rec['calculate_sec']:5.2f}s | RAM={rec['peak_rss_mb']:6.1f}MB | "
                f"groups={rec['qto_groups']:3d} defects={len(rec['defects'])}",
                flush=True,
            )
        else:
            print(f"[FAIL] {rec['file']:48s} -> {rec.get('error_type')}: {rec.get('error_message')}", flush=True)

    summary_path = out_root / "benchmark_summary.json"
    summary = {
        "tag": tag,
        "total_workloads": len(records),
        "passed": sum(1 for r in records if r["status"] == "OK"),
        "failed": sum(1 for r in records if r["status"] != "OK"),
        "records": records,
    }
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n=== SUMMARY [{tag}]: {summary['passed']}/{summary['total_workloads']} PASSED, {summary['failed']} FAILED ===", flush=True)
    return summary


if __name__ == "__main__":
    if len(sys.argv) >= 5 and sys.argv[1] == "--worker":
        lbl = sys.argv[2]
        odir = sys.argv[3]
        rfile = Path(sys.argv[4])
        fps = sys.argv[5:]
        out = run_single_workload_worker(fps, odir, lbl)
        rfile.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        sys.exit(0)
    tag_arg = sys.argv[1] if len(sys.argv) > 1 else "v2_after"
    run_corpus_benchmark(tag_arg)
