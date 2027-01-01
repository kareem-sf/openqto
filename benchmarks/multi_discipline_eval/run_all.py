"""Master CLI runner for OpenQTO's 7-discipline randomized evaluation suite.

Executes all 6 multi-discipline evaluation modules in isolated subprocesses,
aggregates pass/fail metrics, core vs. roadmap pass rates, and wall-clock latency
into a structured JSON report and concise Markdown summary table.

Usage:
    PYTHONPATH=. python benchmarks/multi_discipline_eval/run_all.py --seeds 3 --out /tmp/mde_summary.json
    PYTHONPATH=. python benchmarks/multi_discipline_eval/run_all.py --seeds 1 --strict-core
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

ENGINE_ROOT = Path(__file__).resolve().parents[2]
EVAL_DIR = Path(__file__).resolve().parent

if not sys.path or sys.path[0] != str(ENGINE_ROOT):
    sys.path.insert(0, str(ENGINE_ROOT))

import openqto

# Tracked v0.1.0 architectural roadmap checks (reported honestly in overall totals,
# excluded from --strict-core regression gating).
TRACKED_ROADMAP_CHECK_IDS: frozenset[str] = frozenset(
    {
        "M2b_pdf_flattened_sprinkler_symbol_count",
    }
)


@dataclass(frozen=True)
class ModuleSpec:
    key: str
    label: str
    filename: str
    supports_skip_holdout: bool = False
    supports_skip_dwg: bool = False


MODULE_SPECS: tuple[ModuleSpec, ...] = (
    ModuleSpec(
        key="civil_structural",
        label="1. Civil & Structural",
        filename="eval_civil_structural.py",
    ),
    ModuleSpec(
        key="architectural_rtl",
        label="2. Architectural & Arabic RTL",
        filename="eval_architectural_rtl.py",
    ),
    ModuleSpec(
        key="mep_hvac_plumbing",
        label="3. Mechanical/HVAC & Plumbing/Fire",
        filename="eval_mep_hvac_plumbing.py",
        supports_skip_dwg=True,
    ),
    ModuleSpec(
        key="electrical",
        label="4. Electrical",
        filename="eval_electrical.py",
        supports_skip_holdout=True,
    ),
    ModuleSpec(
        key="infra_facade",
        label="5. Infra, Site, Landscape & Facade",
        filename="eval_infra_facade.py",
    ),
    ModuleSpec(
        key="adversarial_stress",
        label="6. Adversarial, Security & Surface",
        filename="eval_adversarial_stress.py",
    ),
)


@dataclass
class DisciplineSummary:
    key: str
    label: str
    script: str
    returncode: int
    status: str
    total_checks: int
    passed: int
    failed: int
    pass_rate_pct: float
    core_total: int
    core_passed: int
    core_failed: int
    core_pass_rate_pct: float
    roadmap_total: int
    roadmap_failed: int
    latency_sec: float
    module_reported_sec: float | None = None
    core_failing_check_ids: list[str] = field(default_factory=list)
    roadmap_failing_check_ids: list[str] = field(default_factory=list)
    notes: str = ""
    error_excerpt: str = ""


def _extract_checks(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalizes check records across all 6 module JSON schemas."""
    if isinstance(payload.get("checks"), list):
        return list(payload["checks"])
    per_seed = payload.get("per_seed")
    if isinstance(per_seed, list):
        merged: list[dict[str, Any]] = []
        for entry in per_seed:
            if isinstance(entry, dict) and isinstance(entry.get("checks"), list):
                merged.extend(entry["checks"])
        return merged
    return []


def _check_identifier(chk: dict[str, Any]) -> str:
    for field_name in ("case_id", "check_id", "name"):
        val = chk.get(field_name)
        if val:
            return str(val)
    return "unknown_check"


def _extract_reported_latency(payload: dict[str, Any]) -> float | None:
    if isinstance(payload.get("elapsed_sec"), (int, float)):
        return round(float(payload["elapsed_sec"]), 3)
    if isinstance(payload.get("elapsed_s"), (int, float)):
        return round(float(payload["elapsed_s"]), 3)
    perf = payload.get("performance")
    if isinstance(perf, dict) and isinstance(perf.get("total_latency_sec"), (int, float)):
        return round(float(perf["total_latency_sec"]), 3)
    return None


def _extract_notes(spec: ModuleSpec, payload: dict[str, Any], roadmap_failed: int) -> str:
    notes_parts: list[str] = []
    if spec.key == "electrical":
        e4 = (payload.get("suite_metrics") or {}).get("E4") or {}
        if e4.get("skipped"):
            notes_parts.append("E4 holdout skipped (unset/absent)")
        elif e4.get("available"):
            notes_parts.append("E4 holdout active")
    if roadmap_failed > 0:
        notes_parts.append(f"{roadmap_failed} tracked v0.1.0 roadmap check(s)")
    return "; ".join(notes_parts) if notes_parts else "OK"


def _run_module(
    spec: ModuleSpec,
    *,
    seeds: int,
    timeout_sec: int,
    skip_holdout: bool,
    skip_dwg: bool,
    tmp_dir: Path,
) -> tuple[DisciplineSummary, dict[str, Any] | None]:
    script_path = EVAL_DIR / spec.filename
    out_json = tmp_dir / f"{spec.key}.json"
    cmd: list[str] = [
        sys.executable,
        str(script_path),
        "--seeds",
        str(seeds),
        "--out",
        str(out_json),
    ]
    if spec.supports_skip_holdout and skip_holdout:
        cmd.append("--skip-holdout")
    if spec.supports_skip_dwg and skip_dwg:
        cmd.append("--skip-dwg")

    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "").strip()
    env["PYTHONPATH"] = f"{ENGINE_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(ENGINE_ROOT)
    env["OPENQTO_NO_UPDATE_CHECK"] = "1"

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(ENGINE_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        elapsed = round(time.perf_counter() - t0, 3)
        return (
            DisciplineSummary(
                key=spec.key,
                label=spec.label,
                script=spec.filename,
                returncode=124,
                status="TIMEOUT",
                total_checks=0,
                passed=0,
                failed=0,
                pass_rate_pct=0.0,
                core_total=0,
                core_passed=0,
                core_failed=0,
                core_pass_rate_pct=0.0,
                roadmap_total=0,
                roadmap_failed=0,
                latency_sec=elapsed,
                notes=f"Timed out after {timeout_sec}s",
                error_excerpt=str(exc)[:400],
            ),
            None,
        )

    elapsed = round(time.perf_counter() - t0, 3)
    if proc.returncode != 0 or not out_json.is_file():
        err_msg = (proc.stderr or proc.stdout or "").strip()
        return (
            DisciplineSummary(
                key=spec.key,
                label=spec.label,
                script=spec.filename,
                returncode=proc.returncode,
                status="ERROR",
                total_checks=0,
                passed=0,
                failed=0,
                pass_rate_pct=0.0,
                core_total=0,
                core_passed=0,
                core_failed=0,
                core_pass_rate_pct=0.0,
                roadmap_total=0,
                roadmap_failed=0,
                latency_sec=elapsed,
                notes=f"Exited rc={proc.returncode}",
                error_excerpt=err_msg[-600:],
            ),
            None,
        )

    payload = json.loads(out_json.read_text(encoding="utf-8"))
    checks = _extract_checks(payload)

    total_checks = len(checks)
    passed = sum(1 for c in checks if bool(c.get("passed")))
    failed = total_checks - passed

    core_total = 0
    core_passed = 0
    roadmap_total = 0
    roadmap_failed = 0
    core_failing_ids: set[str] = set()
    roadmap_failing_ids: set[str] = set()

    for chk in checks:
        cid = _check_identifier(chk)
        is_passed = bool(chk.get("passed"))
        if cid in TRACKED_ROADMAP_CHECK_IDS:
            roadmap_total += 1
            if not is_passed:
                roadmap_failed += 1
                roadmap_failing_ids.add(cid)
        else:
            core_total += 1
            if is_passed:
                core_passed += 1
            else:
                core_failing_ids.add(cid)

    core_failed = core_total - core_passed
    pass_rate = round((passed / total_checks) * 100.0, 2) if total_checks else 0.0
    core_pass_rate = round((core_passed / core_total) * 100.0, 2) if core_total else 0.0

    summary = DisciplineSummary(
        key=spec.key,
        label=spec.label,
        script=spec.filename,
        returncode=0,
        status="PASS" if core_failed == 0 else "FAIL",
        total_checks=total_checks,
        passed=passed,
        failed=failed,
        pass_rate_pct=pass_rate,
        core_total=core_total,
        core_passed=core_passed,
        core_failed=core_failed,
        core_pass_rate_pct=core_pass_rate,
        roadmap_total=roadmap_total,
        roadmap_failed=roadmap_failed,
        latency_sec=elapsed,
        module_reported_sec=_extract_reported_latency(payload),
        core_failing_check_ids=sorted(core_failing_ids),
        roadmap_failing_check_ids=sorted(roadmap_failing_ids),
        notes=_extract_notes(spec, payload, roadmap_failed),
    )
    return summary, payload


def render_markdown_table(report: dict[str, Any]) -> str:
    """Formats a concise Markdown summary table of all discipline results."""
    lines = [
        f"## OpenQTO Multi-Discipline Eval Summary (v{report['openqto_version']}, seeds={report['seeds']})",
        "",
        "| Discipline | Checks | Passed | Failed | Core Pass % | All Pass % | Latency (s) | Notes |",
        "|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for d in report["disciplines"]:
        lines.append(
            f"| {d['label']} | {d['total_checks']} | {d['passed']} | {d['failed']} | "
            f"{d['core_pass_rate_pct']:.2f}% | {d['pass_rate_pct']:.2f}% | "
            f"{d['latency_sec']:.2f} | {d['notes']} |"
        )
    tot = report["totals"]
    lines.append(
        f"| **TOTAL** | **{tot['total_checks']}** | **{tot['passed']}** | **{tot['failed']}** | "
        f"**{tot['core_pass_rate_pct']:.2f}%** | **{tot['pass_rate_pct']:.2f}%** | "
        f"**{tot['total_latency_sec']:.2f}** | "
        f"core_failed={tot['core_failed']}, roadmap_failed={tot['roadmap_failed']} |"
    )
    return "\n".join(lines)


def run_all(
    *,
    seeds: int = 3,
    only_keys: list[str] | None = None,
    skip_holdout: bool = False,
    skip_dwg: bool = False,
    timeout_sec: int = 600,
) -> dict[str, Any]:
    """Runs selected discipline eval modules and returns aggregated JSON report."""
    specs = list(MODULE_SPECS)
    if only_keys:
        wanted = {k.strip() for k in only_keys if k.strip()}
        valid_keys = {s.key for s in MODULE_SPECS}
        unknown = sorted(wanted - valid_keys)
        if unknown:
            raise ValueError(f"Unknown discipline key(s): {unknown}. Valid keys: {sorted(valid_keys)}")
        specs = [s for s in MODULE_SPECS if s.key in wanted]

    t_all = time.perf_counter()
    summaries: list[DisciplineSummary] = []

    with tempfile.TemporaryDirectory(prefix="openqto_mde_run_") as tmp_str:
        tmp_dir = Path(tmp_str)
        for spec in specs:
            summary, _ = _run_module(
                spec,
                seeds=seeds,
                timeout_sec=timeout_sec,
                skip_holdout=skip_holdout,
                skip_dwg=skip_dwg,
                tmp_dir=tmp_dir,
            )
            summaries.append(summary)

    total_latency = round(time.perf_counter() - t_all, 3)
    total_checks = sum(s.total_checks for s in summaries)
    total_passed = sum(s.passed for s in summaries)
    total_failed = sum(s.failed for s in summaries)
    core_total = sum(s.core_total for s in summaries)
    core_passed = sum(s.core_passed for s in summaries)
    core_failed = sum(s.core_failed for s in summaries)
    roadmap_total = sum(s.roadmap_total for s in summaries)
    roadmap_failed = sum(s.roadmap_failed for s in summaries)
    module_errors = sum(1 for s in summaries if s.returncode != 0)

    return {
        "benchmark": "openqto_multi_discipline_eval",
        "openqto_version": getattr(openqto, "__version__", "unknown"),
        "seeds": seeds,
        "holdout_elec_configured": bool(os.environ.get("OPENQTO_HOLDOUT_ELEC_DIR", "").strip()),
        "tracked_roadmap_check_ids": sorted(TRACKED_ROADMAP_CHECK_IDS),
        "totals": {
            "modules_run": len(summaries),
            "module_errors": module_errors,
            "total_checks": total_checks,
            "passed": total_passed,
            "failed": total_failed,
            "pass_rate_pct": round((total_passed / total_checks) * 100.0, 2) if total_checks else 0.0,
            "core_total": core_total,
            "core_passed": core_passed,
            "core_failed": core_failed,
            "core_pass_rate_pct": round((core_passed / core_total) * 100.0, 2) if core_total else 0.0,
            "roadmap_total": roadmap_total,
            "roadmap_failed": roadmap_failed,
            "total_latency_sec": total_latency,
        },
        "disciplines": [asdict(s) for s in summaries],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run OpenQTO's 7-discipline randomized evaluation suite across all 6 modules."
    )
    parser.add_argument("--seeds", type=int, default=3, help="Number of deterministic seeds per module (default: 3).")
    parser.add_argument("--out", type=Path, default=None, help="Optional path to write aggregated JSON report.")
    parser.add_argument(
        "--strict-core",
        action="store_true",
        help="Exit non-zero if any core (non-roadmap) check fails or any module crashes.",
    )
    parser.add_argument(
        "--only",
        type=str,
        default="",
        help="Optional comma-separated subset of discipline keys to run.",
    )
    parser.add_argument("--skip-holdout", action="store_true", help="Skip optional E4 electrical PDF holdout.")
    parser.add_argument("--skip-dwg", action="store_true", help="Skip 19.9MB DWG check in MEP suite M4.")
    parser.add_argument("--timeout", type=int, default=600, help="Per-module timeout in seconds (default: 600).")
    args = parser.parse_args(argv)

    only_keys = [k for k in args.only.split(",") if k.strip()] if args.only else None
    report = run_all(
        seeds=max(1, args.seeds),
        only_keys=only_keys,
        skip_holdout=args.skip_holdout,
        skip_dwg=args.skip_dwg,
        timeout_sec=max(30, args.timeout),
    )
    md_table = render_markdown_table(report)
    report["markdown_table"] = md_table

    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(md_table)

    tot = report["totals"]
    if tot["module_errors"] > 0:
        return 1
    if args.strict_core and tot["core_failed"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
