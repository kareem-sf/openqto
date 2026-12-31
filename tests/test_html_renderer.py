"""Unit, adversarial, and integration tests for OpenQTO's Stitch v7 offline HTML report renderer and Approved #02 Excel palette."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

import openpyxl
from PIL import Image

from openqto.adapters import create_adapter
from openqto.calculator import compute_inspection_hash
from openqto.cli import main as cli_main
from openqto.excel_renderer import package_qto_deliverable_zip, render_single_sheet_qto_excel
from openqto.html_renderer import render_qto_html_report
from openqto.models import (
    DefectItem,
    QTOEntityRow,
    QTOGroupSummary,
    QTOPlanSection,
    QTOResult,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CALIBRATED_DXF = REPO_ROOT / "benchmarks" / "corpus" / "calibrated" / "20_MENA_Arabic_Torture_Villa_GroundTruth.dxf"


def _make_dummy_png(path: Path, color: tuple[int, int, int] = (37, 99, 235)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (160, 100), color=color)
    img.save(str(path), format="PNG")
    return path


def _sample_multi_plan_result(tmp_path: Path, *, with_proofs: bool = True, failed_pdv: bool = False) -> QTOResult:
    proofs_dir = tmp_path / "proofs"
    p1_img = str(_make_dummy_png(proofs_dir / "proof_walls.png", (220, 40, 40))) if with_proofs else ""
    p2_img = str(_make_dummy_png(proofs_dir / "proof_slabs.png", (37, 99, 235))) if with_proofs else ""
    qa_img = str(_make_dummy_png(proofs_dir / "proof_qa_overview.png", (16, 185, 129))) if with_proofs else ""

    g1 = QTOGroupSummary(
        group_key="GF_WALL",
        code="04 22 00",
        title="200mm Exterior Blockwork Walls",
        discipline="Architectural",
        location_storey="Ground Floor",
        layer_or_class="A-WALL-200",
        measurement_mode="vertical_wall_area",
        unit="m2",
        item_count=2,
        gross_total=150.0,
        deduction_total=10.0,
        net_total=140.0,
        dimension_source="Spot Level Delta (+3.60 - +0.20)",
        decision_source="STRICT_EITL",
        proof_images=[p1_img] if p1_img else [],
        quantity_provenance="Calculated",
    )
    r1 = QTOEntityRow(
        row_id="R1",
        group_key="GF_WALL",
        group_title=g1.title,
        code=g1.code,
        discipline=g1.discipline,
        location_storey="Ground Floor",
        grid_ref="A-1",
        room_ref="Living Hall",
        layer_or_class="A-WALL-200",
        entity_handle_or_id="1A2F",
        entity_type="LWPOLYLINE",
        measurement_mode="vertical_wall_area",
        count=1.0,
        length_m=44.1176,
        width_or_thk_m=0.20,
        height_m=3.40,
        gross_qty=150.0,
        deduction_qty=10.0,
        net_qty=140.0,
        unit="m2",
        dimension_source=g1.dimension_source,
        decision_source="STRICT_EITL",
        proof_image_rel="proof_walls.png" if p1_img else "",
        quantity_provenance="Calculated",
    )
    g2 = QTOGroupSummary(
        group_key="TYP_SLAB",
        code="03 30 00",
        title="Reinforced Concrete Suspended Slab",
        discipline="Structural",
        location_storey="Typical Floor",
        layer_or_class="S-SLAB-200",
        measurement_mode="closed_polygon_area",
        unit="m2",
        item_count=1,
        gross_total=220.0,
        deduction_total=0.0,
        net_total=220.0,
        dimension_source="Closed Boundary Geometry",
        decision_source="STRICT_EITL",
        proof_images=[p2_img] if p2_img else [],
        quantity_provenance="Measured",
    )
    r2 = QTOEntityRow(
        row_id="R2",
        group_key="TYP_SLAB",
        group_title=g2.title,
        code=g2.code,
        discipline=g2.discipline,
        location_storey="Typical Floor",
        grid_ref="B-2",
        room_ref="Core",
        layer_or_class="S-SLAB-200",
        entity_handle_or_id="2B4C",
        entity_type="LWPOLYLINE",
        measurement_mode="closed_polygon_area",
        count=1.0,
        length_m=0.0,
        width_or_thk_m=0.0,
        height_m=0.0,
        gross_qty=220.0,
        deduction_qty=0.0,
        net_qty=220.0,
        unit="m2",
        dimension_source=g2.dimension_source,
        decision_source="STRICT_EITL",
        proof_image_rel="proof_slabs.png" if p2_img else "",
        quantity_provenance="Measured",
    )
    p1 = QTOPlanSection(
        plan_id="GF",
        title="Ground Floor",
        tab_name="01_Ground_Floor",
        floor_multiplier=1.0,
        groups=[g1],
        ledger_rows=[r1],
    )
    p2 = QTOPlanSection(
        plan_id="TYP",
        title="Typical Floor",
        tab_name="02_Typical_Floor",
        floor_multiplier=3.0,
        groups=[g2],
        ledger_rows=[r2],
    )
    pdv = {
        "active": True,
        "overall_status": "ACTION_REQUIRED" if failed_pdv else "PASS",
        "gate_mode": "SOFT_GATE",
        "passed_checks": 5 if failed_pdv else 6,
        "failed_checks": 1 if failed_pdv else 0,
        "total_checks": 6,
        "checks": [
            {
                "check_no": idx,
                "name_en": f"Pre-Delivery Check #{idx}",
                "name_ar": f"فحص ما قبل التسليم رقم {idx}",
                "status": "ACTION_REQUIRED" if (failed_pdv and idx == 4) else "PASS",
                "defect_count": 2 if (failed_pdv and idx == 4) else 0,
                "granularity_note": "Verified deterministically.",
                "granularity_note_ar": "تم التحقق حتمياً.",
                "proof_image": qa_img,
            }
            for idx in range(1, 7)
        ],
    }
    qa_audit = {
        "active": True,
        "overview_proof_image": qa_img,
        "flags": (
            [
                {
                    "flag_id": "QA_001",
                    "code": "INCOMPLETE_OR_ESTIMATED_ROUTE",
                    "sub_code": "HOMERUN_NOT_DRAWN",
                    "panel_id": "DB-GF",
                    "circuit_no": "R1",
                    "electrical_system": "Normal",
                    "message": "Schematic homerun arrow excluded (0.00 m guessed).",
                    "proof_image": qa_img,
                }
            ]
            if failed_pdv
            else []
        ),
    }
    return QTOResult(
        calculation_id="CALC-HTML-TEST-01",
        source_files=["/tmp/Villa_Tower.dxf"],
        source_sha256="abcdef0123456789" * 4,
        inspection_sha256="1234567890abcdef" * 4,
        mom_standard="POMI",
        mom_rules_applied={},
        coding_system="CSI_MASTERFORMAT",
        approval_mode="STRICT_EITL",
        unit_scale_to_m=1.0,
        groups=[g1, g2],
        ledger_rows=[r1, r2],
        quarantined_defects=[
            DefectItem(
                code="DEDUPLICATED_OVERLAPPING_SEGMENTS",
                severity="INFO",
                category="GEOMETRY",
                message="Removed 4.20 m of duplicate collinear overlap on 'A-WALL-200'.",
                layer_or_class="A-WALL-200",
            )
        ],
        excluded_layers=["A-ANNO-TEXT", "DEFPOINTS"],
        deferred_layers=["A-3D-MASS"],
        plan_sections=[p1, p2],
        audit_metadata={
            "pre_delivery_validation": pdv,
            "electrical_qa_audit": qa_audit,
            "electrical_drawn_runs_disclosure": True,
        },
    )


def test_html_report_stitch_v7_offline_brand_tokens_rtl_and_base64_proofs(tmp_path: Path) -> None:
    res = _sample_multi_plan_result(tmp_path, with_proofs=True)
    html_en = tmp_path / "QTO_Report_EN.html"
    info_en = render_qto_html_report(res, html_en, proofs_dir=tmp_path / "proofs")

    assert html_en.is_file()
    assert info_en["default_lang"] == "en"
    assert info_en["groups_rendered"] == 2
    assert info_en["plans_rendered"] == 2
    assert info_en["embedded_proofs_count"] == 3  # walls + slabs + qa_overview

    raw_en = html_en.read_text(encoding="utf-8")

    # 1. Strictly 100% offline (zero external CDNs, stylesheets, scripts, or http(s) fetches)
    assert "http://" not in raw_en
    assert "https://" not in raw_en
    assert "fonts.googleapis.com" not in raw_en
    assert "cdn.tailwindcss.com" not in raw_en
    assert "cdn.jsdelivr.net" not in raw_en
    assert "unpkg.com" not in raw_en
    assert "<script src=" not in raw_en
    assert 'rel="stylesheet"' not in raw_en

    # 2. Approved #02 Interlocked Ribbon-Q inline SVG + embedded base64 SVG favicon (zero old Q-ring logo)
    assert 'rel="icon" type="image/svg+xml" href="data:image/svg+xml;base64,' in raw_en
    assert "M63.32 27.39" in raw_en
    assert "M91.71 85.55" in raw_en
    assert 'id="oq-hdr-crescent"' in raw_en
    assert 'id="oq-ftr-crescent"' in raw_en
    assert "M 60.5,78.5 A 36.0,36.0" not in raw_en

    # 3. Zero em dashes
    assert "\u2014" not in raw_en

    # 4. Stitch v7 Warm Charcoal dark-first + Warm Paper light + Precision Cobalt tokens & structural landmarks
    assert '<html lang="en" dir="ltr" class="dark">' in raw_en
    assert "#11100E" in raw_en
    assert "#181614" in raw_en
    assert "#151311" in raw_en
    assert "#0D0C0B" in raw_en
    assert "#FAF8F5" in raw_en
    assert "#2563EB" in raw_en
    assert "#3B82F6" in raw_en
    assert "#1D4ED8" in raw_en
    assert "#4F8BF9" in raw_en
    assert "@media print" in raw_en
    assert 'id="site-header"' in raw_en
    assert 'id="lang-toggle-btn"' in raw_en
    assert 'id="theme-toggle-btn"' in raw_en
    assert 'id="print-btn"' in raw_en
    assert 'id="kpi-strip"' in raw_en
    assert 'id="stage-tablist"' in raw_en
    assert 'id="tab-2d"' in raw_en
    assert 'id="tab-3d"' in raw_en
    assert 'id="zoom-loupe"' in raw_en
    assert 'id="lightbox-modal"' in raw_en
    assert 'id="boq-search"' in raw_en

    # 5. Inline base64 proofs embedded cleanly (standalone without proofs/ dir)
    assert raw_en.count("data:image/png;base64,") == 3

    # 6. Embedded JSON payload parses cleanly and carries accurate multi-plan totals
    m = re.search(r'<script id="openqto-data" type="application/json">(.*?)</script>', raw_en, flags=re.DOTALL)
    assert m is not None
    data = json.loads(m.group(1))
    assert data["kpis"]["groups_count"] == 2
    assert data["kpis"]["provenance"]["Estimated"]["groups"] == 0
    # 140 * 1 + 220 * 3 = 800 m2
    assert data["kpis"]["unit_totals"][0]["unit"] == "m2"
    assert abs(data["kpis"]["unit_totals"][0]["total"] - 800.0) < 1e-6

    # 7. Arabic RTL default mode sets dir="rtl", lang="ar", uses <bdi dir="ltr"> inline isolation, and preserves zero em dashes
    html_ar = tmp_path / "QTO_Report_AR.html"
    info_ar = render_qto_html_report(
        res,
        html_ar,
        sheet_spec={"rtl": True, "banner_title": "تقرير حصر الكميات - برج فيلا"},
        proofs_dir=tmp_path / "proofs",
    )
    assert info_ar["default_lang"] == "ar"
    raw_ar = html_ar.read_text(encoding="utf-8")
    assert '<html lang="ar" dir="rtl" class="dark">' in raw_ar
    assert "تقرير حصر الكميات - برج فيلا" in raw_ar
    assert '<span class="kpi-num"><bdi dir="ltr">' in raw_ar
    assert '<span class="kpi-qty-line"><bdi dir="ltr">' in raw_ar
    assert '<div class="proof-rail-metric"><bdi dir="ltr">' in raw_ar
    assert 'esc(discLabel(r.discipline))' in raw_ar
    assert 'role="dialog" aria-modal="true"' in raw_ar
    assert "\u2014" not in raw_ar


def test_html_report_adversarial_empty_large_boq_and_failed_pdv_flags(tmp_path: Path) -> None:
    # 1. Empty QTOResult (zero groups, zero ledger rows, zero proofs)
    empty_res = QTOResult(
        calculation_id="CALC-EMPTY",
        source_files=[],
        source_sha256="",
        inspection_sha256="",
        mom_standard="POMI",
        mom_rules_applied={},
        coding_system="CUSTOM",
        approval_mode="STRICT_EITL",
        unit_scale_to_m=1.0,
        groups=[],
        ledger_rows=[],
        quarantined_defects=[],
        excluded_layers=[],
        deferred_layers=[],
    )
    empty_html = tmp_path / "QTO_Empty.html"
    info_empty = render_qto_html_report(empty_res, empty_html)
    assert empty_html.is_file()
    assert info_empty["groups_rendered"] == 0
    assert info_empty["embedded_proofs_count"] == 0
    raw_empty = empty_html.read_text(encoding="utf-8")
    assert "buildFallbackSchematicSvg" in raw_empty
    assert "data:image/png;base64," not in raw_empty

    # 2. Failed PDV Soft Gate with QA flags + Electrical Systems
    res_fail = _sample_multi_plan_result(tmp_path, with_proofs=True, failed_pdv=True)
    res_fail.groups[0].metadata = {"electrical_system": "Normal", "electrical_category": "Lighting Fixtures"}
    res_fail.groups[1].metadata = {"electrical_system": "Emergency", "electrical_category": "Circuit Runs"}
    fail_html = tmp_path / "QTO_Failed_PDV.html"
    render_qto_html_report(res_fail, fail_html, proofs_dir=tmp_path / "proofs")
    m = re.search(r'<script id="openqto-data" type="application/json">(.*?)</script>', fail_html.read_text(encoding="utf-8"), flags=re.DOTALL)
    assert m is not None
    payload = json.loads(m.group(1))
    assert payload["kpis"]["gate"]["status"] == "ACTION_REQUIRED"
    assert len(payload["pre_delivery_validation"]["flags"]) == 1
    assert len(payload["electrical_systems"]) == 2

    # 3. Large BOQ stress test (220 groups, 2,200 entity rows)
    big_groups: list[QTOGroupSummary] = []
    big_rows: list[QTOEntityRow] = []
    for gi in range(220):
        gk = f"G{gi:03d}"
        big_groups.append(
            QTOGroupSummary(
                group_key=gk,
                code=f"26 51 {gi % 99:02d}",
                title=f"Lighting Circuit Group {gi + 1}",
                discipline="Electrical" if gi % 2 == 0 else "Architectural",
                location_storey="Ground Floor",
                layer_or_class=f"E-LTG-{gi % 12:02d}",
                measurement_mode="raw_length",
                unit="m",
                item_count=10,
                gross_total=25.5,
                deduction_total=0.5,
                net_total=25.0,
                dimension_source="Calibrated Vector",
                decision_source="STRICT_EITL",
                quantity_provenance="Measured",
            )
        )
        for ri in range(10):
            big_rows.append(
                QTOEntityRow(
                    row_id=f"R-{gi}-{ri}",
                    group_key=gk,
                    group_title=f"Lighting Circuit Group {gi + 1}",
                    code=f"26 51 {gi % 99:02d}",
                    discipline="Electrical" if gi % 2 == 0 else "Architectural",
                    location_storey="Ground Floor",
                    grid_ref="A-1",
                    room_ref="Zone 1",
                    layer_or_class=f"E-LTG-{gi % 12:02d}",
                    entity_handle_or_id=f"H{gi:03X}{ri:02X}",
                    entity_type="LWPOLYLINE",
                    measurement_mode="raw_length",
                    count=1.0,
                    length_m=2.5,
                    width_or_thk_m=0.0,
                    height_m=0.0,
                    gross_qty=2.55,
                    deduction_qty=0.05,
                    net_qty=2.5,
                    unit="m",
                    dimension_source="Calibrated Vector",
                    decision_source="STRICT_EITL",
                    quantity_provenance="Measured",
                )
            )
    big_res = QTOResult(
        calculation_id="CALC-STRESS-220",
        source_files=["/tmp/Huge_Hospital_Lighting.pdf"],
        source_sha256="9" * 64,
        inspection_sha256="8" * 64,
        mom_standard="POMI",
        mom_rules_applied={},
        coding_system="CSI_MASTERFORMAT",
        approval_mode="STRICT_EITL",
        unit_scale_to_m=0.1,
        groups=big_groups,
        ledger_rows=big_rows,
        quarantined_defects=[],
        excluded_layers=[],
        deferred_layers=[],
    )
    big_html = tmp_path / "QTO_Huge.html"
    info_big = render_qto_html_report(big_res, big_html)
    assert info_big["groups_rendered"] == 220
    assert big_html.stat().st_size < 2 * 1024 * 1024  # stays lean (<2 MB without images)


def test_html_report_strict_xss_and_script_breakout_neutralization(tmp_path: Path) -> None:
    hostile_payload = '</script><img src=x onerror=alert("xss")>&\u2028\u2029\u2014'
    g = QTOGroupSummary(
        group_key="G1",
        code=hostile_payload,
        title=f"Wall {hostile_payload}",
        discipline="<b>Arch</b>",
        location_storey="Ground",
        layer_or_class=hostile_payload,
        measurement_mode="raw_length",
        unit="m",
        item_count=1,
        gross_total=12.5,
        deduction_total=0.0,
        net_total=12.5,
        dimension_source=hostile_payload,
        decision_source="STRICT_EITL",
        quantity_provenance="Measured",
    )
    r = QTOEntityRow(
        row_id="R1",
        group_key="G1",
        group_title=g.title,
        code=g.code,
        discipline=g.discipline,
        location_storey="Ground",
        grid_ref=hostile_payload,
        room_ref=hostile_payload,
        layer_or_class=g.layer_or_class,
        entity_handle_or_id=hostile_payload,
        entity_type="LINE",
        measurement_mode="raw_length",
        count=1.0,
        length_m=12.5,
        width_or_thk_m=0.0,
        height_m=0.0,
        gross_qty=12.5,
        deduction_qty=0.0,
        net_qty=12.5,
        unit="m",
        dimension_source=hostile_payload,
        decision_source="STRICT_EITL",
        notes=hostile_payload,
        quantity_provenance="Measured",
    )
    res = QTOResult(
        calculation_id="CALC-XSS",
        source_files=[f"/tmp/{hostile_payload}.dxf"],
        source_sha256="0" * 64,
        inspection_sha256="1" * 64,
        mom_standard="POMI",
        mom_rules_applied={},
        coding_system="CUSTOM",
        approval_mode="STRICT_EITL",
        unit_scale_to_m=1.0,
        groups=[g],
        ledger_rows=[r],
        quarantined_defects=[
            DefectItem(code="XSS_TEST", severity="INFO", category="TEST", message=hostile_payload)
        ],
        excluded_layers=[hostile_payload],
        deferred_layers=[],
    )
    out_html = tmp_path / "QTO_XSS.html"
    render_qto_html_report(res, out_html, sheet_spec={"banner_title": hostile_payload})
    raw = out_html.read_text(encoding="utf-8")

    # Raw unescaped breakout sequences, line separators, and em dashes MUST NOT appear anywhere in HTML or JSON script block
    assert '<img src=x onerror=alert("xss")>' not in raw
    assert "\u2028" not in raw
    assert "\u2029" not in raw
    assert "\u2014" not in raw
    # Exactly 2 </script> closing tags (openqto-data JSON + main inline script)
    assert raw.count("</script>") == 2
    assert "\\u003c/script\\u003e" in raw


def test_excel_approved02_executive_summary_barchart_and_zip_backwards_compat(tmp_path: Path) -> None:
    res = _sample_multi_plan_result(tmp_path, with_proofs=True)
    xlsx_path = tmp_path / "QTO_Takeoff.xlsx"
    html_path = tmp_path / "QTO_Report.html"
    render_single_sheet_qto_excel(res, xlsx_path, proofs_dir=tmp_path / "proofs")
    render_qto_html_report(res, html_path, proofs_dir=tmp_path / "proofs")

    wb = openpyxl.load_workbook(str(xlsx_path), data_only=False)
    ws_sum = wb["Summary"]
    # Approved #02 Warm Charcoal #11100E banner + Precision Cobalt #1D4ED8 bottom rule
    assert ws_sum["A1"].fill.start_color.rgb.endswith("11100E")
    assert ws_sum["A1"].font.color.rgb.endswith("F3EFEA")
    assert ws_sum["A1"].border.bottom.color.rgb.endswith("1D4ED8")
    # Strict 1-Page Landscape Executive Summary print setup
    assert ws_sum.page_setup.orientation == "landscape"
    assert ws_sum.page_setup.fitToWidth == 1
    assert ws_sum.page_setup.fitToHeight == 1
    # Native openpyxl Horizontal BarChart in Approved #02 Precision Cobalt #1D4ED8 & #3B82F6
    assert len(ws_sum._charts) == 1
    chart = ws_sum._charts[0]
    assert chart.type == "bar"
    assert len(chart.series) == 2
    assert chart.series[0].graphicalProperties.solidFill.srgbClr == "1D4ED8"
    assert chart.series[1].graphicalProperties.solidFill.srgbClr == "3B82F6"
    # Clickable View Proof hyperlinks in #1D4ED8 on Tab 1 Summary
    proof_links = [str(ws_sum.cell(r, ws_sum.max_column).value or "") for r in (4, 5)]
    assert all(lnk.startswith('=HYPERLINK("proofs/') and '"View Proof"' in lnk for lnk in proof_links)
    assert ws_sum.cell(4, ws_sum.max_column).font.color.rgb.endswith("1D4ED8")
    # KPI strip present with live COUNTA formula
    assert any(
        isinstance(ws_sum.cell(r, 1).value, str) and ws_sum.cell(r, 1).value.startswith("=COUNTA(")
        for r in range(6, ws_sum.max_row + 1)
    )

    # LibreOffice Calc zero formula error verification
    if shutil.which("libreoffice"):
        with tempfile.TemporaryDirectory() as td:
            res_lo = subprocess.run(
                ["libreoffice", "--headless", "--convert-to", "xlsx", "--outdir", td, str(xlsx_path)],
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert res_lo.returncode == 0, res_lo.stderr
            wb_eval = openpyxl.load_workbook(str(Path(td) / xlsx_path.name), data_only=True)
            for sname in wb_eval.sheetnames:
                ws_e = wb_eval[sname]
                for row in ws_e.iter_rows(values_only=True):
                    for val in row:
                        if isinstance(val, str):
                            for err in ("#REF!", "#NAME?", "#VALUE!", "#DIV/0!", "Err:"):
                                assert err not in val, f"Formula error {err} in {sname}: {val}"

    # Backwards compatibility: package_qto_deliverable_zip without html_path omits HTML; with html_path includes it
    zip_legacy = package_qto_deliverable_zip(xlsx_path, tmp_path / "proofs", tmp_path / "legacy.zip")
    with zipfile.ZipFile(str(zip_legacy), "r") as zf:
        assert "QTO_Takeoff.xlsx" in zf.namelist()
        assert "QTO_Report.html" not in zf.namelist()

    zip_full = package_qto_deliverable_zip(
        xlsx_path,
        tmp_path / "proofs",
        tmp_path / "full.zip",
        html_path=html_path,
    )
    with zipfile.ZipFile(str(zip_full), "r") as zf:
        assert "QTO_Takeoff.xlsx" in zf.namelist()
        assert "QTO_Report.html" in zf.namelist()


def test_cli_calculate_custom_html_out_and_zip_packaging(tmp_path: Path, capsys: object) -> None:
    adapter = create_adapter([CALIBRATED_DXF])
    insp = adapter.inspect().to_dict()
    insp["inspection_sha256"] = compute_inspection_hash(insp)
    insp_path = tmp_path / "inspection.json"
    insp_path.write_text(json.dumps(insp, ensure_ascii=False, indent=2), encoding="utf-8")

    disps = {layer["name"]: {"status": "EXCLUDED"} for layer in insp["layers_or_classes"]}
    disps["Layer1"] = {
        "status": "MAPPED",
        "code": "09 30 00",
        "title": "Ceramic Floor Tiling",
        "discipline": "Finishes",
        "location": "Ground Floor",
        "measurement_mode": "closed_polygon_area",
    }
    mapping = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "unit_scale_to_m": 1.0,
        "mom_standard": "POMI",
        "coding_system": "CSI_MASTERFORMAT",
        "visual_proof_mode": "links_only",
        "acknowledge_missing_xrefs": True,
        "snap_gap_tolerance_m": 0.005,
        "deduplicate_collinear_overlaps": True,
        "approval": {
            "status": "APPROVED",
            "mode": "STRICT_EITL",
            "authorized_by": "Lead QS",
            "confirmation_statement": "APPROVED",
        },
        "dispositions": disps,
    }
    map_path = tmp_path / "mapping.json"
    map_path.write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")

    out_dir = tmp_path / "out_cli"
    custom_html = out_dir / "Executive_QTO_Report.html"
    rc = cli_main(
        [
            "calculate",
            str(CALIBRATED_DXF),
            "--inspection",
            str(insp_path),
            "--mapping",
            str(map_path),
            "--out-dir",
            str(out_dir),
            "--html-out",
            str(custom_html),
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)  # type: ignore[union-attr]
    assert payload["status"] == "OK"
    assert payload["html_report"]["html_path"] == str(custom_html.resolve())
    assert payload["html_report"]["embedded_proofs_count"] >= 1
    assert custom_html.is_file()

    with zipfile.ZipFile(str(out_dir / "QTO_Package.zip"), "r") as zf:
        znames = set(zf.namelist())
        assert "QTO_Takeoff.xlsx" in znames
        assert "Executive_QTO_Report.html" in znames


def test_html_report_review_fixes_loupe_rtl_search_stable_keys_multiplier_and_image_allowlist(tmp_path: Path) -> None:
    proofs_dir = tmp_path / "proofs"
    valid_png = str(_make_dummy_png(proofs_dir / "valid_proof.png", (37, 99, 235)))
    bogus_svg = proofs_dir / "not_raster.svg"
    bogus_svg.write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")
    bogus_txt = proofs_dir / "notes.txt"
    bogus_txt.write_text("not an image", encoding="utf-8")

    # Single-plan QTOPlanSection with floor_multiplier != 1.0 + em dashes in electrical metadata and unit
    g1 = QTOGroupSummary(
        group_key="TYP_LTG",
        code="26 51 00",
        title="Typical Floor Luminaires",
        discipline="Electrical",
        location_storey="Typical Floor",
        layer_or_class="E-LTG-TYP",
        measurement_mode="entity_count",
        unit="No.\u2014ea",
        item_count=10,
        gross_total=10.0,
        deduction_total=0.0,
        net_total=10.0,
        dimension_source="Vector Blocks",
        decision_source="STRICT_EITL",
        proof_images=[valid_png, str(bogus_svg), str(bogus_txt)],
        quantity_provenance="Measured",
        metadata={
            "electrical_system": "Normal\u2014Main",
            "electrical_category": "Fixtures\u2014LED",
        },
    )
    r1 = QTOEntityRow(
        row_id="RT1",
        group_key="TYP_LTG",
        group_title=g1.title,
        code=g1.code,
        discipline="Electrical",
        location_storey="Typical Floor",
        grid_ref="A-1",
        room_ref="Office",
        layer_or_class="E-LTG-TYP",
        entity_handle_or_id="H100",
        entity_type="INSERT",
        measurement_mode="entity_count",
        count=10.0,
        length_m=0.0,
        width_or_thk_m=0.0,
        height_m=0.0,
        gross_qty=10.0,
        deduction_qty=0.0,
        net_qty=10.0,
        unit="No.\u2014ea",
        dimension_source="Vector Blocks",
        decision_source="STRICT_EITL",
        quantity_provenance="Measured",
    )
    single_mult_plan = QTOPlanSection(
        plan_id="TYP_ONLY",
        title="Typical Floors (x4)",
        tab_name="01_Typical",
        floor_multiplier=4.0,
        groups=[g1],
        ledger_rows=[r1],
    )
    res = QTOResult(
        calculation_id="CALC-REV-FIX",
        source_files=["/tmp/Typical_Lighting.pdf"],
        source_sha256="a" * 64,
        inspection_sha256="b" * 64,
        mom_standard="POMI",
        mom_rules_applied={},
        coding_system="CSI_MASTERFORMAT",
        approval_mode="STRICT_EITL",
        unit_scale_to_m=0.1,
        groups=[g1],
        ledger_rows=[r1],
        quarantined_defects=[],
        excluded_layers=[],
        deferred_layers=[],
        plan_sections=[single_mult_plan],
    )
    out_html = tmp_path / "QTO_Review_Fixes.html"
    info = render_qto_html_report(res, out_html, proofs_dir=proofs_dir)
    raw = out_html.read_text(encoding="utf-8")

    # 8. Defense-in-depth: only allowlisted raster extension (.png) embedded; .svg & .txt rejected
    assert info["embedded_proofs_count"] == 1
    assert raw.count("data:image/png;base64,") == 1
    assert "not_raster.svg" not in raw
    assert "notes.txt" not in raw

    # 4. Runtime electrical metadata & unit keys stripped of U+2014 em dashes
    assert "\u2014" not in raw
    m = re.search(r'<script id="openqto-data" type="application/json">(.*?)</script>', raw, flags=re.DOTALL)
    assert m is not None
    payload = json.loads(m.group(1))
    assert payload["groups"][0]["electrical_system"] == "Normal - Main"
    assert payload["groups"][0]["electrical_category"] == "Fixtures - LED"
    assert payload["groups"][0]["building_total"] == 40.0
    assert payload["groups"][0]["floor_multiplier"] == 4.0

    # 1. Specimen image uses natural layout box matching painted pixels for zoom loupe
    assert "width: auto;\n  height: auto;\n  max-width: 100%;\n  max-height: 370px;" in raw
    # 2. Segmented indicator subtracts list.clientLeft with .toFixed(2)
    assert "(tr.left - lr.left - list.clientLeft).toFixed(2)" in raw
    assert 'tr.width.toFixed(2) + "px"' in raw
    # 3. Lightbox mirrors chevrons in RTL and negates ArrowRight/ArrowLeft delta in RTL
    assert 'html[dir="rtl"] .lb-step-btn svg { transform: scaleX(-1); }' in raw
    assert 'const rtlSign = document.documentElement.dir === "rtl" ? -1 : 1;' in raw
    # 5. Arabic BOQ search haystack includes localized discipline, provenance, and electrical labels
    assert "discLabel(g.discipline)" in raw
    assert "provLabel(g.provenance)" in raw
    assert "g.electrical_system_ar" in raw
    assert "g.electrical_category_ar" in raw
    # 6. Stable expandedRowKey keyed by GROUP_ENTRIES original index, not filtered index
    assert "const GROUP_ENTRIES = GROUPS.map((g, origIdx)" in raw
    assert "const rk = stableKey;" in raw
    # 7. Single-plan floor_multiplier != 1 renders building_total + (xN) consistently with KPIs
    assert "const hasAnyMultiplier = isMulti || GROUPS.some" in raw
    assert "const rowHasMult = Math.abs(Number(g.floor_multiplier || 1) - 1) > 1e-6;" in raw
    # 8. Print stylesheet overrides --bar-track and --iso-stroke for white paper contrast
    print_idx = raw.index("@media print")
    print_block = raw[print_idx : print_idx + 1200]
    assert "--bar-track: rgba(0, 0, 0, 0.08);" in print_block
    assert "--iso-stroke: rgba(28, 25, 23, 0.16);" in print_block

    # Multi-plan p_unit_totals also cleans U+2014 out of plan unit keys
    res_mp = QTOResult(
        calculation_id="CALC-REV-MP",
        source_files=["/tmp/MP.pdf"],
        source_sha256="c" * 64,
        inspection_sha256="d" * 64,
        mom_standard="POMI",
        mom_rules_applied={},
        coding_system="CSI_MASTERFORMAT",
        approval_mode="STRICT_EITL",
        unit_scale_to_m=0.1,
        groups=[g1, g1],
        ledger_rows=[r1],
        quarantined_defects=[],
        excluded_layers=[],
        deferred_layers=[],
        plan_sections=[
            QTOPlanSection(plan_id="P1", title="Ground", tab_name="01_GF", floor_multiplier=1.0, groups=[g1], ledger_rows=[r1]),
            QTOPlanSection(plan_id="P2", title="Typical", tab_name="02_TYP", floor_multiplier=3.0, groups=[g1], ledger_rows=[r1]),
        ],
    )
    out_mp = tmp_path / "QTO_Review_MP.html"
    render_qto_html_report(res_mp, out_mp, proofs_dir=proofs_dir)
    raw_mp = out_mp.read_text(encoding="utf-8")
    assert "\u2014" not in raw_mp
    m_mp = re.search(r'<script id="openqto-data" type="application/json">(.*?)</script>', raw_mp, flags=re.DOTALL)
    assert m_mp is not None
    mp_payload = json.loads(m_mp.group(1))
    assert "No. - ea" in mp_payload["plans"][1]["unit_totals"]
    assert mp_payload["plans"][1]["unit_totals"]["No. - ea"] == 30.0
