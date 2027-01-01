"""Comprehensive Phase 2A Ground-Truth, Adversarial & LibreOffice E2E Test Suite (SIG-OQ-002).

Verifies:
- Deterministic Normal / Emergency / CBS electrical system classification (EN & Arabic) with zero silent default to Normal.
- Verified PDF vertical device drops (electrical_device_drop on clean vector OCG PDFs) + hard blocks on flattened
  shattered open-stroke clusters, unconfirmed style clusters, scanned rasters, and ungrounded elevations.
- Full calibrated multi-file Electrical Lighting PDF Packet (Layout + Bilingual DB Schedule + Section) with
  Normal/Emergency/CBS live =SUMIFS summary blocks, all 5 bidirectional Plan-vs-DB QA flags, strict Flag-Only
  HOMERUN_NOT_DRAWN policy (0.00 m added, zero ESTIMATED_ROUTE column), EN & Arabic RTL headless LibreOffice
  live recalculation & blue-cell edit cascade, and clickable color-coded QA overlay PNGs inside QTO_Package.zip.
- JSON-only PDF page-stream parse caching (zero pickle) and 0.000% parity.
"""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
import openpyxl
import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, TextStringObject

from openqto.adapters import create_adapter
from openqto.calculator import compute_inspection_hash, run_calculation, validate_mapping_contract
from openqto.cli import main as cli_main
from openqto.electrical import (
    attach_reference_inspections,
    classify_electrical_system,
    normalize_electrical_system_override,
)
from openqto.models import EITLGateError
from openqto.pdf_stream import clear_pdf_stream_cache, parse_pdf_page_vectors

MM_TO_PT = 72.0 / 25.4


def _pt(mm: float) -> str:
    return f"{mm * MM_TO_PT:.3f}"


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _pdf_line(x1: float, y1: float, x2: float, y2: float) -> str:
    return f"{_pt(x1)} {_pt(y1)} m {_pt(x2)} {_pt(y2)} l S\n"


def _pdf_rect(x: float, y: float, w: float, h: float, op: str = "f") -> str:
    return f"{_pt(x)} {_pt(y)} {_pt(w)} {_pt(h)} re {op}\n"


def _pdf_text(x: float, y: float, text: str, size: float = 8.0) -> str:
    return f"BT /F1 {size:.1f} Tf 1 0 0 1 {_pt(x)} {_pt(y)} Tm ({_esc(text)}) Tj ET\n"


def _write_vector_pdf(
    out_path: Path,
    w_mm: float,
    h_mm: float,
    stream_text: str,
    ocg_map: dict[str, str] | None = None,
) -> Path:
    writer = PdfWriter()
    page = writer.add_blank_page(width=w_mm * MM_TO_PT, height=h_mm * MM_TO_PT)
    font_ref = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    resources = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})})
    if ocg_map:
        props = DictionaryObject()
        ocg_refs: list[Any] = []
        for tag, lname in ocg_map.items():
            ref = writer._add_object(
                DictionaryObject({NameObject("/Type"): NameObject("/OCG"), NameObject("/Name"): TextStringObject(lname)})
            )
            props[NameObject(f"/{tag}")] = ref
            ocg_refs.append(ref)
        resources[NameObject("/Properties")] = props
        writer._root_object[NameObject("/OCProperties")] = DictionaryObject(
            {
                NameObject("/OCGs"): ArrayObject(ocg_refs),
                NameObject("/D"): DictionaryObject({NameObject("/Order"): ArrayObject(ocg_refs)}),
            }
        )
    page[NameObject("/Resources")] = resources
    stream_obj = DecodedStreamObject()
    stream_obj.set_data(stream_text.encode("latin-1", errors="replace"))
    page[NameObject("/Contents")] = writer._add_object(stream_obj)
    with out_path.open("wb") as fh:
        writer.write(fh)
    return out_path


def _has_libreoffice() -> bool:
    return shutil.which("libreoffice") is not None


def _recalc_libreoffice(xlsx_path: Path) -> openpyxl.Workbook:
    lo = shutil.which("libreoffice")
    assert lo is not None
    with tempfile.TemporaryDirectory(prefix="openqto_lo_p2a_") as tmpd:
        proc = subprocess.run(
            [lo, "--headless", "--convert-to", "xlsx", "--outdir", tmpd, str(xlsx_path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert proc.returncode == 0, f"LibreOffice failed: {proc.stderr}"
        out_p = Path(tmpd) / xlsx_path.name
        assert out_p.exists()
        wb_v = openpyxl.load_workbook(str(out_p), data_only=True)
        err_tokens = ("#REF!", "#VALUE!", "#NAME?", "#DIV/0!", "#N/A", "Err:")
        for ws in wb_v.worksheets:
            if ws.sheet_state != "visible":
                continue
            for r_i, row in enumerate(ws.iter_rows(values_only=True), start=1):
                for c_i, val in enumerate(row, start=1):
                    if isinstance(val, str) and any(tok in val for tok in err_tokens):
                        raise AssertionError(f"LibreOffice formula error at {ws.title}!R{r_i}C{c_i}: {val}")
        return wb_v


def _build_calibrated_lighting_pdf_packet(tmp_path: Path) -> dict[str, Path]:
    """Creates a calibrated 3-file Electrical Lighting PDF Packet (1:100 Layout + DB Schedule + Section) with 5 planted QA defects."""
    # 1. Primary Lighting Layout PDF (A2 594x420mm, Scale 1:100 -> 10 mm paper = 1.00 m real; unit_scale_to_m = 0.100)
    ocgs = {
        "OC_DIM": "A-DIMS",
        "OC_TXT": "A-TEXT",
        "OC_N_WIRE": "E-LTG-NDB-N1-WIRE",
        "OC_N_SW": "E-LTG-NDB-N1-SW",
        "OC_N_FIX": "E-LTG-NDB-N1-FIX",
        "OC_EM_WIRE": "E-LTG-EDB-EM1-WIRE",
        "OC_EM_FIX": "E-LTG-EDB-EM1-FIX",
        "OC_CBS_CBL": "E-LTG-CBS-C1-CABLE",
        "OC_CBS_FIX": "E-LTG-CBS-C1-FIX",
        "OC_ORPHAN": "E-LTG-ORPHAN-FIX",
    }
    ops: list[str] = ["q\n"]

    # Verified Scale 1:100 dimension lines + callouts
    ops.append("/OC /OC_DIM BDC\n0.2 0.2 0.2 RG 0.4 w\n")
    ops.append(_pdf_line(60.0, 40.0, 260.0, 40.0))  # 200 mm = 20.00 m
    ops.append(_pdf_line(60.0, 36.0, 60.0, 44.0))
    ops.append(_pdf_line(260.0, 36.0, 260.0, 44.0))
    ops.append(_pdf_line(40.0, 80.0, 40.0, 280.0))  # 200 mm = 20.00 m
    ops.append(_pdf_line(36.0, 80.0, 44.0, 80.0))
    ops.append(_pdf_line(36.0, 280.0, 44.0, 280.0))
    ops.append("EMC\n")

    ops.append("/OC /OC_TXT BDC\n0 0 0 rg\n")
    ops.append(_pdf_text(145.0, 44.0, "20.00 m", 9.0))
    ops.append(_pdf_text(18.0, 178.0, "20.00 m", 9.0))
    ops.append(_pdf_text(60.0, 392.0, "GROUND FLOOR LIGHTING LAYOUT PLAN - SCALE 1:100", 11.0))
    ops.append(_pdf_text(60.0, 378.0, "ROUTING = 3.20m   MH = 1.20m", 8.5))
    # DB panel anchors on plan
    ops.append(_pdf_text(65.0, 100.0, "NDB-GF", 9.0))
    ops.append(_pdf_text(65.0, 210.0, "EDB-GF", 9.0))
    ops.append(_pdf_text(65.0, 300.0, "CBS-GF", 9.0))
    # Planted Defect #1: Unmatched plan circuit callout (absent from DB schedule)
    ops.append(_pdf_text(340.0, 120.0, "NDB-GF/L99", 8.5))
    # Planted Defect #5A: Schematic homerun arrow tag near open end of EM-L1 (stopping 8.00 m from EDB-GF)
    ops.append(_pdf_text(148.0, 215.0, "HR TO EDB-GF", 8.0))
    ops.append("EMC\n")

    # NORMAL Circuit NDB-GF / N-L1:
    # Drawn horizontal conduit reaching NDB-GF (65,100) -> (265,100) = 200mm (20m) + (265,100)->(265,200) = 100mm (10m) => 30.00 m exact!
    ops.append("/OC /OC_N_WIRE BDC\n0.0 0.35 0.85 RG 0.9 w\n")
    ops.append(_pdf_line(65.0, 100.0, 265.0, 100.0))
    ops.append(_pdf_line(265.0, 100.0, 265.0, 200.0))
    ops.append("EMC\n")
    # 4 discrete filled switches on E-LTG-NDB-N1-SW (3mm x 3mm filled squares -> PDF vertical drop 4 * 2.00 = 8.00 m)
    ops.append("/OC /OC_N_SW BDC\n0.0 0.25 0.75 rg\n")
    for sx, sy in ((95.0, 100.0), (145.0, 100.0), (195.0, 100.0), (265.0, 145.0)):
        ops.append(_pdf_rect(sx - 1.5, sy - 1.5, 3.0, 3.0, "f"))
    ops.append("EMC\n")
    # 6 discrete filled luminaires on E-LTG-NDB-N1-FIX (matches DB schedule Points = 6!)
    ops.append("/OC /OC_N_FIX BDC\n0.1 0.5 0.9 rg\n")
    for fx, fy in ((110.0, 100.0), (160.0, 100.0), (210.0, 100.0), (250.0, 100.0), (265.0, 130.0), (265.0, 185.0)):
        ops.append(_pdf_rect(fx - 2.0, fy - 2.0, 4.0, 4.0, "f"))
    ops.append("EMC\n")

    # EMERGENCY Circuit EDB-GF / EM-L1:
    # Drawn horizontal conduit starts at x=145 (80mm = 8.00 m short of EDB-GF at x=65!) to x=345 => 200mm = 20.00 m exact!
    # Triggers HOMERUN_NOT_DRAWN with 0.00 m added!
    ops.append("/OC /OC_EM_WIRE BDC\n0.85 0.1 0.1 RG 0.9 w\n")
    ops.append(_pdf_line(145.0, 210.0, 345.0, 210.0))
    ops.append("EMC\n")
    # Planted Defect #3: Only 3 discrete emergency fixtures on plan vs 4 in DB load schedule!
    ops.append("/OC /OC_EM_FIX BDC\n0.85 0.2 0.1 rg\n")
    for fx, fy in ((180.0, 210.0), (250.0, 210.0), (320.0, 210.0)):
        ops.append(_pdf_rect(fx - 2.0, fy - 2.0, 4.0, 4.0, "f"))
    ops.append("EMC\n")

    # CBS Circuit CBS-GF / CBS-C1:
    # Drawn multi-core cable split into 2 segments with a planted 20mm (2.00 m) break:
    # (65,300)->(145,300) = 80mm (8.00 m) + gap 20mm (2.00 m) + (165,300)->(235,300) = 70mm (7.00 m) => 15.00 m exact!
    ops.append("/OC /OC_CBS_CBL BDC\n0.05 0.65 0.25 RG 0.9 w\n")
    ops.append(_pdf_line(65.0, 300.0, 145.0, 300.0))
    ops.append(_pdf_line(165.0, 300.0, 235.0, 300.0))
    ops.append("EMC\n")
    # 3 discrete CBS exit luminaires on plan (matches DB schedule Points = 3!)
    ops.append("/OC /OC_CBS_FIX BDC\n0.05 0.65 0.25 rg\n")
    for fx, fy in ((90.0, 300.0), (130.0, 300.0), (220.0, 300.0)):
        ops.append(_pdf_rect(fx - 2.0, fy - 2.0, 4.0, 4.0, "f"))
    ops.append("EMC\n")

    # Planted Defect #4: 2 unassigned orphan lighting symbols far from circuits
    ops.append("/OC /OC_ORPHAN BDC\n0.75 0.1 0.55 rg\n")
    for ox, oy in ((430.0, 250.0), (470.0, 250.0)):
        ops.append(_pdf_rect(ox - 2.0, oy - 2.0, 4.0, 4.0, "f"))
    ops.append("EMC\n")

    ops.append("Q\n")
    plan_pdf = _write_vector_pdf(tmp_path / "Lighting_Layout.pdf", 594.0, 420.0, "".join(ops), ocg_map=ocgs)

    # 2. DB Load Schedule PDF (bordered vector grid with Panel, Circuit, Description, Points, Cable/Wire Spec, Conduit)
    col_xs = [20.0, 52.0, 82.0, 142.0, 166.0, 245.0, 282.0]
    rows_data = [
        ["Panel", "Circuit", "Description", "Points", "Cable / Wire Spec", "Conduit"],
        ["NDB-GF", "N-L1", "Normal Office Lighting", "6", "3x1C 2.5mm2 PVC Wire + 1x2.5mm2 CPC", "20mm PVC"],
        ["EDB-GF", "EM-L1", "Emergency Corridor Lighting", "4", "2x1C 2.5mm2 PVC Wire + 1x2.5mm2 CPC", "20mm PVC"],
        ["EDB-GF", "EM-L2", "Emergency Stairwell Lighting", "3", "2x1C 2.5mm2 PVC Wire + 1x2.5mm2 CPC", "20mm PVC"],
        ["EDB-GF", "SP1", "SPARE", "", "SPARE", ""],
        ["CBS-GF", "CBS-C1", "Central Battery Exit Signs", "3", "2C x 2.5mm2 FR/XLPE Cable", "20mm EMT"],
    ]
    top_y = 185.0
    row_h = 12.0
    s_ops: list[str] = ["q\n0 0 0 RG 0 0 0 rg 0.5 w\n"]
    s_ops.append(_pdf_text(22.0, top_y + 6.0, "ELECTRICAL DISTRIBUTION BOARD LOAD SCHEDULE", 10.0))
    for ri in range(len(rows_data) + 1):
        y = top_y - ri * row_h
        s_ops.append(_pdf_line(col_xs[0], y, col_xs[-1], y))
    bot_y = top_y - len(rows_data) * row_h
    for x in col_xs:
        s_ops.append(_pdf_line(x, bot_y, x, top_y))
    for ri, rvals in enumerate(rows_data):
        ty = top_y - (ri + 1) * row_h + 4.0
        for ci, txt in enumerate(rvals):
            if txt:
                s_ops.append(_pdf_text(col_xs[ci] + 2.0, ty, txt, 6.8))
    s_ops.append("Q\n")
    sched_pdf = _write_vector_pdf(tmp_path / "DB_Load_Schedule.pdf", 297.0, 210.0, "".join(s_ops))

    # 3. Building Section PDF with verified spot levels (+0.00m FFL, +3.60m SSL)
    sec_ops = (
        "q\n0 0 0 RG 0 0 0 rg 0.5 w\n"
        + _pdf_text(30.0, 190.0, "BUILDING SECTION A-A", 11.0)
        + _pdf_line(30.0, 60.0, 220.0, 60.0)
        + _pdf_text(35.0, 63.0, "FFL +0.00m", 9.0)
        + _pdf_line(30.0, 132.0, 220.0, 132.0)
        + _pdf_text(35.0, 135.0, "SSL +3.60m", 9.0)
        + "Q\n"
    )
    section_pdf = _write_vector_pdf(tmp_path / "Building_Section.pdf", 297.0, 210.0, sec_ops)

    return {"plan": plan_pdf, "schedule": sched_pdf, "section": section_pdf}


def test_deterministic_electrical_system_classifier_en_ar_and_zero_silent_default() -> None:
    # 1. Normal markers (EN & Arabic)
    assert classify_electrical_system(panel_id="NDB-GF", circuit_no="L1")["system"] == "Normal"
    assert classify_electrical_system(panel_id="LDB-1N", circuit_no="C1")["system"] == "Normal"
    assert classify_electrical_system(circuit_no="N-L1")["system"] == "Normal"
    assert classify_electrical_system(description="إنارة عادية للمكاتب")["system"] == "Normal"

    # 2. Emergency markers (EN & Arabic)
    assert classify_electrical_system(panel_id="EDB-GF", circuit_no="L1")["system"] == "Emergency"
    assert classify_electrical_system(panel_id="EMDB-01", circuit_no="C2")["system"] == "Emergency"
    assert classify_electrical_system(panel_id="LDB-1E", circuit_no="L2")["system"] == "Emergency"
    assert classify_electrical_system(circuit_no="EM-L2")["system"] == "Emergency"
    assert classify_electrical_system(description="إنارة طوارئ الممرات")["system"] == "Emergency"

    # 3. CBS markers (takes precedence over generic Emergency wording)
    assert classify_electrical_system(panel_id="CBS-01", circuit_no="C1")["system"] == "CBS"
    assert classify_electrical_system(panel_id="CBS-GF", description="Central Battery Emergency Lighting")["system"] == "CBS"
    assert classify_electrical_system(description="إنارة طوارئ نظام البطارية المركزية")["system"] == "CBS"

    # 4. ZERO silent default to Normal on generic panels/CAD discipline prefixes (E-LTG-WIRE must NEVER false-match Emergency!)
    assert classify_electrical_system(panel_id="DB-GF-01", circuit_no="L1", layer_name="E-LTG-WIRE")["system"] == "Uncategorized"
    assert classify_electrical_system(panel_id="DB-01", circuit_no="P1", layer_name="E-PWR-SOCK")["system"] == "Uncategorized"
    assert classify_electrical_system(layer_name="E-RISER", title="Feeder Riser")["system"] == "Uncategorized"

    # 5. Conflict quarantine (Normal panel vs Emergency circuit -> Uncategorized with source=CONFLICT)
    conflict = classify_electrical_system(panel_id="NDB-01", circuit_no="EM-L2")
    assert conflict["system"] == "Uncategorized"
    assert conflict["source"] == "CONFLICT"

    # 6. Explicit mapping overrides & validation
    assert normalize_electrical_system_override("عادي") == "Normal"
    assert normalize_electrical_system_override("طوارئ") == "Emergency"
    assert normalize_electrical_system_override("بطارية مركزية") == "CBS"
    with pytest.raises(ValueError):
        normalize_electrical_system_override("UnknownSystem")


def test_pdf_vertical_device_drops_verified_and_hard_blocks_shattered_and_raster(tmp_path: Path) -> None:
    # A. Flattened PDF with open-stroke shattered switch symbols (0 OCG layers -> STYLE_* with PDF_LINE strokes)
    flat_ops = (
        "q\n0 0 0 RG 0.5 w\n"
        + _pdf_line(40.0, 30.0, 240.0, 30.0)
        + _pdf_line(40.0, 26.0, 40.0, 34.0)
        + _pdf_line(240.0, 26.0, 240.0, 34.0)
        + _pdf_text(130.0, 34.0, "20.00 m", 8.0)
        + _pdf_text(40.0, 190.0, "LIGHTING LAYOUT PLAN SCALE 1:100   ROUTING = 3.20m   MH = 1.20m", 8.0)
        # Draw 3 switch glyphs made of shattered open lines
        + _pdf_line(80.0, 100.0, 84.0, 104.0)
        + _pdf_line(84.0, 100.0, 80.0, 104.0)
        + _pdf_line(120.0, 100.0, 124.0, 104.0)
        + _pdf_line(124.0, 100.0, 120.0, 104.0)
        + "Q\n"
    )
    flat_pdf = _write_vector_pdf(tmp_path / "Flattened_Shattered.pdf", 297.0, 210.0, flat_ops)
    ad_flat = create_adapter([flat_pdf])
    insp_flat = ad_flat.inspect().to_dict()
    insp_flat["inspection_sha256"] = compute_inspection_hash(insp_flat)
    style_layer = next(lp["name"] for lp in insp_flat["layers_or_classes"] if lp["source_kind"] == "PDF_STYLE_CLUSTER")
    base_map_flat: dict[str, Any] = {
        "inspection_id": insp_flat["inspection_id"],
        "source_sha256": insp_flat["source_sha256"],
        "unit_scale_to_m": 0.100,
        "mom_standard": "POMI",
        "approval": {"status": "APPROVED", "mode": "STRICT_EITL", "authorized_by": "QS", "confirmation_statement": "APPROVED"},
        "dispositions": {lp["name"]: {"status": "EXCLUDED"} for lp in insp_flat["layers_or_classes"]},
    }
    base_map_flat["dispositions"][style_layer] = {
        "status": "MAPPED",
        "measurement_mode": "electrical_device_drop",
        "routing_elevation_m": 3.20,
        "mounting_elevation_m": 1.20,
        "routing_elevation_evidence_ref": "CALLOUT:ROUTING = 3.20m",
        "mounting_elevation_evidence_ref": "CALLOUT:MH = 1.20m",
        "pdf_symbol_count_confirmed": True,
    }
    with pytest.raises(EITLGateError) as err_flat:
        validate_mapping_contract(insp_flat, base_map_flat, actual_source_paths=[flat_pdf])
    assert err_flat.value.code == "E_PDF_SHATTERED_SYMBOL_BLOCKED"

    # B. Clean vector OCG PDF packet negative hard blocks:
    #    1) Unverified elevation -> E_UNGROUNDED_DIMENSION_HALLUCINATION
    #    2) Confirmed symbol count mismatch -> E_PDF_SHATTERED_SYMBOL_BLOCKED
    #    3) Uncategorized electrical layer under active Normal/Emergency/CBS split -> E_UNCATEGORIZED_ELECTRICAL_SYSTEM
    #    4) Simulated raster layer -> E_PDF_SHATTERED_SYMBOL_BLOCKED
    pkt = _build_calibrated_lighting_pdf_packet(tmp_path)
    ad = create_adapter([pkt["plan"]])
    insp_obj = ad.inspect()
    attach_reference_inspections(insp_obj, [pkt["section"], pkt["schedule"]])
    insp = insp_obj.to_dict()
    insp["inspection_sha256"] = compute_inspection_hash(insp)
    sched_id = next(s["schedule_id"] for s in insp["intelligence"]["schedules"] if s["schedule_type"] == "ELECTRICAL_DB")

    def _mk_map(mode: str = "DELEGATED_BEST_PRACTICES") -> dict[str, Any]:
        return {
            "inspection_id": insp["inspection_id"],
            "source_sha256": insp["source_sha256"],
            "reference_sha256s": [rf["sha256"] for rf in insp["reference_files"]],
            "unit_scale_to_m": 0.100,
            "mom_standard": "POMI",
            "approval": {"status": "APPROVED", "mode": mode, "authorized_by": "QS", "confirmation_statement": "APPROVED"},
            "dispositions": {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]},
        }

    # B1. Ungrounded elevation on PDF drop -> E_UNGROUNDED_DIMENSION_HALLUCINATION
    m_ungrounded = _mk_map("DELEGATED_BEST_PRACTICES")
    m_ungrounded["dispositions"]["E-LTG-NDB-N1-SW"] = {
        "status": "MAPPED",
        "discipline": "Electrical",
        "measurement_mode": "electrical_device_drop",
        "routing_elevation_m": 3.20,
        "mounting_elevation_m": 1.20,
        "dimension_evidence_ref": "LEVEL_DELTA:FAKE_99",
    }
    with pytest.raises(EITLGateError) as err_ug:
        validate_mapping_contract(insp, m_ungrounded, actual_source_paths=[pkt["plan"]], actual_ref_paths=[pkt["section"], pkt["schedule"]])
    assert err_ug.value.code == "E_UNGROUNDED_DIMENSION_HALLUCINATION"

    # B2. Confirmed symbol count mismatch (actual=4 switches, mapping claims 9) -> E_PDF_SHATTERED_SYMBOL_BLOCKED
    m_bad_cnt = _mk_map("DELEGATED_BEST_PRACTICES")
    m_bad_cnt["dispositions"]["E-LTG-NDB-N1-SW"] = {
        "status": "MAPPED",
        "discipline": "Electrical",
        "measurement_mode": "electrical_device_drop",
        "routing_elevation_m": 3.20,
        "mounting_elevation_m": 1.20,
        "routing_elevation_evidence_ref": "CALLOUT:ROUTING = 3.20m",
        "mounting_elevation_evidence_ref": "CALLOUT:MH = 1.20m",
        "confirmed_symbol_count": 9,
    }
    with pytest.raises(EITLGateError) as err_cnt:
        run_calculation([pkt["plan"]], insp, m_bad_cnt, ref_paths=[pkt["section"], pkt["schedule"]])
    assert err_cnt.value.code == "E_PDF_SHATTERED_SYMBOL_BLOCKED"

    # B3. Uncategorized electrical layer when Normal/Emergency/CBS system split is active -> E_UNCATEGORIZED_ELECTRICAL_SYSTEM
    m_uncat = _mk_map("DELEGATED_BEST_PRACTICES")
    m_uncat["dispositions"]["E-LTG-NDB-N1-WIRE"] = {
        "status": "MAPPED",
        "discipline": "Electrical",
        "measurement_mode": "electrical_circuit_wire",
        "schedule_ref": sched_id,
        "panel_id": "NDB-GF",
        "circuit_no": "N-L1",
        "conductor_basis": "single_core_wire",
        "core_count": 3,
    }
    # Map E-LTG-ORPHAN-FIX (no Normal/Emergency/CBS marker!) without explicit electrical_system -> MUST HARD-BLOCK!
    m_uncat["dispositions"]["E-LTG-ORPHAN-FIX"] = {
        "status": "MAPPED",
        "discipline": "Electrical",
        "measurement_mode": "entity_count",
        "title": "Unclassified Luminaires",
    }
    with pytest.raises(EITLGateError) as err_unc:
        validate_mapping_contract(insp, m_uncat, actual_source_paths=[pkt["plan"]], actual_ref_paths=[pkt["section"], pkt["schedule"]])
    assert err_unc.value.code == "E_UNCATEGORIZED_ELECTRICAL_SYSTEM"

    # B4. Scanned raster layer attempting electrical_device_drop -> E_PDF_SHATTERED_SYMBOL_BLOCKED
    insp_rast = copy.deepcopy(insp)
    for lp in insp_rast["layers_or_classes"]:
        if lp["name"] == "E-LTG-NDB-N1-SW":
            lp["source_kind"] = "PDF_RASTER_CLASS"
            lp["confidence_tier"] = "RASTER_CALIBRATED"
    m_rast = _mk_map("STRICT_EITL")
    m_rast["dispositions"]["E-LTG-NDB-N1-SW"] = {
        "status": "MAPPED",
        "discipline": "Electrical",
        "measurement_mode": "electrical_device_drop",
        "routing_elevation_m": 3.20,
        "mounting_elevation_m": 1.20,
        "routing_elevation_evidence_ref": "CALLOUT:ROUTING = 3.20m",
        "mounting_elevation_evidence_ref": "CALLOUT:MH = 1.20m",
        "pdf_symbol_count_confirmed": True,
    }
    with pytest.raises(EITLGateError) as err_rast:
        validate_mapping_contract(insp_rast, m_rast, actual_source_paths=[pkt["plan"]], actual_ref_paths=[pkt["section"], pkt["schedule"]])
    assert err_rast.value.code == "E_PDF_SHATTERED_SYMBOL_BLOCKED"


def test_calibrated_electrical_lighting_pdf_packet_normal_emergency_cbs_sumifs_and_5_qa_flags(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkt = _build_calibrated_lighting_pdf_packet(tmp_path)
    out_dir = tmp_path / "QTO_Lighting_PDF_EN"
    work_dir = out_dir / ".openqto_work"
    work_dir.mkdir(parents=True)
    insp_path = work_dir / "inspection.json"
    map_path = work_dir / "mapping.json"

    # 1. Inspect multi-file PDF packet via --ref
    assert cli_main(
        ["inspect", str(pkt["plan"]), "--ref", str(pkt["section"]), "--ref", str(pkt["schedule"]), "-o", str(insp_path)]
    ) == 0
    _ = capsys.readouterr()
    insp = json.loads(insp_path.read_text(encoding="utf-8"))

    # Verify DB schedule parsed points_count + Normal/Emergency/CBS classifications + SPARE exclusion
    db_sched = next(s for s in insp["intelligence"]["schedules"] if s["schedule_type"] == "ELECTRICAL_DB")
    sched_id = db_sched["schedule_id"]
    ckts_by_no = {c["circuit_no"]: c for c in db_sched["electrical_circuits"]}
    assert ckts_by_no["N-L1"]["electrical_system"] == "Normal" and ckts_by_no["N-L1"]["points_count"] == 6
    assert ckts_by_no["EM-L1"]["electrical_system"] == "Emergency" and ckts_by_no["EM-L1"]["points_count"] == 4
    assert ckts_by_no["EM-L2"]["electrical_system"] == "Emergency" and ckts_by_no["EM-L2"]["points_count"] == 3
    assert ckts_by_no["SP1"]["parse_status"] == "SPARE"
    assert ckts_by_no["CBS-C1"]["electrical_system"] == "CBS" and ckts_by_no["CBS-C1"]["points_count"] == 3

    # Verify section level delta extracted from --ref Building_Section.pdf
    assert any(abs(float(d["delta"]) - 3.60) <= 0.02 for d in insp["intelligence"]["inferred_level_deltas"])

    # 2. Build approved mapping covering Normal, Emergency, and CBS circuits + PDF vertical drops + deferred orphan symbols
    disps: dict[str, Any] = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
    disps["E-LTG-NDB-N1-SW"] = {
        "status": "MAPPED",
        "code": "26 05 01",
        "title": "Normal Lighting Switches - Vertical Drops",
        "discipline": "Electrical",
        "location": "Ground Floor",
        "measurement_mode": "electrical_device_drop",
        "routing_elevation_m": 3.20,
        "mounting_elevation_m": 1.20,
        "routing_elevation_evidence_ref": "CALLOUT:ROUTING = 3.20m",
        "mounting_elevation_evidence_ref": "CALLOUT:MH = 1.20m",
        "confirmed_symbol_count": 4,
        "elevation_rule_id": "SW_NORM_DROP",
    }
    disps["E-LTG-NDB-N1-FIX"] = {
        "status": "MAPPED",
        "code": "26 51 01",
        "title": "Normal Office Luminaires",
        "discipline": "Electrical",
        "location": "Ground Floor",
        "measurement_mode": "entity_count",
        "panel_id": "NDB-GF",
        "circuit_no": "N-L1",
    }
    disps["E-LTG-NDB-N1-WIRE"] = {
        "status": "MAPPED",
        "code": "26 05 02",
        "title": "Normal Lighting Circuit N-L1",
        "discipline": "Electrical",
        "location": "Ground Floor",
        "measurement_mode": "electrical_circuit_wire",
        "schedule_ref": sched_id,
        "panel_id": "NDB-GF",
        "circuit_no": "N-L1",
        "conductor_basis": "single_core_wire",
        "core_count": 3,
        "linked_drop_layers": ["E-LTG-NDB-N1-SW"],
        "linked_fixture_layers": ["E-LTG-NDB-N1-FIX"],
        "circuit_rule_id": "CKT_NL1",
    }
    disps["E-LTG-EDB-EM1-FIX"] = {
        "status": "MAPPED",
        "code": "26 52 01",
        "title": "Emergency Corridor Luminaires",
        "discipline": "Electrical",
        "location": "Ground Floor",
        "measurement_mode": "entity_count",
        "panel_id": "EDB-GF",
        "circuit_no": "EM-L1",
    }
    disps["E-LTG-EDB-EM1-WIRE"] = {
        "status": "MAPPED",
        "code": "26 05 03",
        "title": "Emergency Lighting Circuit EM-L1",
        "discipline": "Electrical",
        "location": "Ground Floor",
        "measurement_mode": "electrical_circuit_wire",
        "schedule_ref": sched_id,
        "panel_id": "EDB-GF",
        "circuit_no": "EM-L1",
        "conductor_basis": "single_core_wire",
        "core_count": 2,
        "linked_fixture_layers": ["E-LTG-EDB-EM1-FIX"],
        "circuit_rule_id": "CKT_EML1",
    }
    disps["E-LTG-CBS-C1-FIX"] = {
        "status": "MAPPED",
        "code": "26 53 01",
        "title": "CBS Central Battery Exit Signs",
        "discipline": "Electrical",
        "location": "Ground Floor",
        "measurement_mode": "entity_count",
        "panel_id": "CBS-GF",
        "circuit_no": "CBS-C1",
    }
    disps["E-LTG-CBS-C1-CABLE"] = {
        "status": "MAPPED",
        "code": "26 05 04",
        "title": "CBS Circuit CBS-C1",
        "discipline": "Electrical",
        "location": "Ground Floor",
        "measurement_mode": "electrical_circuit_wire",
        "schedule_ref": sched_id,
        "panel_id": "CBS-GF",
        "circuit_no": "CBS-C1",
        "conductor_basis": "multicore_cable",
        "core_multiplier": 1,
        "linked_fixture_layers": ["E-LTG-CBS-C1-FIX"],
        "circuit_rule_id": "CKT_CBSC1",
    }
    disps["E-LTG-ORPHAN-FIX"] = {"status": "DEFERRED"}

    mapping: dict[str, Any] = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "reference_sha256s": [rf["sha256"] for rf in insp["reference_files"]],
        "unit_scale_to_m": 0.100,
        "mom_standard": "POMI",
        "coding_system": "CSI_MASTERFORMAT",
        "visual_proof_mode": "embedded_summary",
        "electrical_system_split": True,
        "approval": {
            "status": "APPROVED",
            "mode": "DELEGATED_BEST_PRACTICES",
            "authorized_by": "Lead Electrical QS",
            "confirmation_statement": "APPROVED",
        },
        "dispositions": disps,
    }
    map_path.write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")

    # 3. Validate & Calculate (English)
    assert cli_main(
        ["validate", str(pkt["plan"]), "--ref", str(pkt["section"]), "--ref", str(pkt["schedule"]), "--inspection", str(insp_path), "--mapping", str(map_path)]
    ) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "VALID"

    assert cli_main(
        ["calculate", str(pkt["plan"]), "--ref", str(pkt["section"]), "--ref", str(pkt["schedule"]), "--inspection", str(insp_path), "--mapping", str(map_path), "--out-dir", str(out_dir)]
    ) == 0
    calc_out = json.loads(capsys.readouterr().out)
    assert calc_out["status"] == "OK"
    assert calc_out["excel"]["formula_fallbacks"] == 0

    qto_data = json.loads((work_dir / "qto_result.json").read_text(encoding="utf-8"))
    by_title = {g["title"]: g for g in qto_data["groups"]}

    # 4. Verify 0.000 m Ground-Truth Quantities (INCLUDING 0.00 m added on HOMERUN_NOT_DRAWN & BROKEN_DRAWN_ROUTE!)
    assert abs(by_title["Normal Lighting Switches - Vertical Drops"]["net_total"] - 8.000) < 1e-6
    assert abs(by_title["Normal Office Luminaires"]["net_total"] - 6.000) < 1e-6
    assert abs(by_title["Normal Lighting Circuit N-L1 - Conduit / Circuit Run (20mm PVC)"]["net_total"] - 38.000) < 1e-6
    assert abs(by_title["Normal Lighting Circuit N-L1 - Single-Core Wire (3x1C 2.5mm2 PVC Wire + 1x2.5mm2 CPC)"]["net_total"] - 114.000) < 1e-6
    assert abs(by_title["Normal Lighting Circuit N-L1 - CPC Earth Conductor (1x2.5mm2)"]["net_total"] - 38.000) < 1e-6

    assert abs(by_title["Emergency Corridor Luminaires"]["net_total"] - 3.000) < 1e-6
    # EM-L1 has HOMERUN_NOT_DRAWN -> MUST stay strictly 20.000 m (0.00 m added!)
    assert abs(by_title["Emergency Lighting Circuit EM-L1 - Conduit / Circuit Run (20mm PVC)"]["net_total"] - 20.000) < 1e-6
    assert abs(by_title["Emergency Lighting Circuit EM-L1 - Single-Core Wire (2x1C 2.5mm2 PVC Wire + 1x2.5mm2 CPC)"]["net_total"] - 40.000) < 1e-6
    assert abs(by_title["Emergency Lighting Circuit EM-L1 - CPC Earth Conductor (1x2.5mm2)"]["net_total"] - 20.000) < 1e-6

    assert abs(by_title["CBS Central Battery Exit Signs"]["net_total"] - 3.000) < 1e-6
    # CBS-C1 is 2C multi-core cable with 2.00m break -> MUST stay strictly 15.000 m (1x cable, 0.00 m added!)
    assert abs(by_title["CBS Circuit CBS-C1 - Multi-Core Cable (2C x 2.5mm2 FR/XLPE Cable)"]["net_total"] - 15.000) < 1e-6

    # 5. Verify ALL 5 Bidirectional Plan-vs-DB QA Flag Classes & Strict Homerun Policy
    qa_audit = qto_data["audit_metadata"]["electrical_qa_audit"]
    assert qa_audit["active"] is True
    assert qa_audit["summary"]["added_estimated_route_m"] == 0.0
    assert qa_audit["summary"]["db_spare_circuits"] == 1
    by_code = qa_audit["summary"]["by_code"]
    assert by_code["UNMATCHED_PLAN_CIRCUIT"] == 1
    assert by_code["MISSING_PLAN_CIRCUIT"] == 1
    assert by_code["CIRCUIT_POINT_COUNT_MISMATCH"] == 1
    assert by_code["UNASSIGNED_SYMBOL"] == 1
    assert by_code["INCOMPLETE_OR_ESTIMATED_ROUTE"] == 2  # 1 HOMERUN_NOT_DRAWN + 1 BROKEN_DRAWN_ROUTE

    flags = qa_audit["flags"]
    assert any(f["code"] == "UNMATCHED_PLAN_CIRCUIT" and f["circuit_no"] == "L99" for f in flags)
    assert any(f["code"] == "MISSING_PLAN_CIRCUIT" and f["circuit_no"] == "EM-L2" for f in flags)
    assert not any(f["circuit_no"] == "SP1" for f in flags)  # SPARE never flagged!
    assert any(f["code"] == "CIRCUIT_POINT_COUNT_MISMATCH" and f["circuit_no"] == "EM-L1" and f["plan_count"] == 3 and f["schedule_count"] == 4 for f in flags)
    assert any(f["code"] == "UNASSIGNED_SYMBOL" and f["layer_or_class"] == "E-LTG-ORPHAN-FIX" and f["plan_count"] == 2 for f in flags)
    assert any(f["code"] == "INCOMPLETE_OR_ESTIMATED_ROUTE" and f["sub_code"] == "HOMERUN_NOT_DRAWN" and f["circuit_no"] == "EM-L1" and f["added_measured_length_m"] == 0.0 for f in flags)
    assert any(f["code"] == "INCOMPLETE_OR_ESTIMATED_ROUTE" and f["sub_code"] == "BROKEN_DRAWN_ROUTE" and f["circuit_no"] == "CBS-C1" and f["added_measured_length_m"] == 0.0 for f in flags)

    # Zero standalone ESTIMATED_ROUTE column/field anywhere in qto_result.json (outside QA flag code INCOMPLETE_OR_ESTIMATED_ROUTE)
    assert "ESTIMATED_ROUTE" not in json.dumps(qto_data).replace("INCOMPLETE_OR_ESTIMATED_ROUTE", "")
    assert "estimated_route_m" not in json.dumps(qto_data).replace("added_estimated_route_m", "")

    # 6. Verify English Workbook Aesthetics, Live =SUMIFS Formulas, Zero ESTIMATED_ROUTE, & QTO_Package.zip QA Proofs
    xlsx_path = out_dir / "QTO_Takeoff.xlsx"
    wb_f = openpyxl.load_workbook(str(xlsx_path), data_only=False)
    ws_f = wb_f.active
    assert ws_f.views.sheetView[0].showGridLines is False
    allowed_fills = ("11100E", "F3EFEA", "FAF8F5")
    allowed_fonts = ("11100E", "F3EFEA", "57534E", "1D4ED8")
    all_str_cells: list[str] = []
    proof_rels: list[str] = []
    sw_param_row: int | None = None
    sumifs_cells: list[tuple[int, str, str, str]] = []

    for r_i in range(1, ws_f.max_row + 1):
        if ws_f.cell(r_i, 1).value == "SW_NORM_DROP":
            sw_param_row = r_i
        c5_val = ws_f.cell(r_i, 5).value
        if isinstance(c5_val, str) and "SUMIFS(" in c5_val:
            sumifs_cells.append((r_i, str(ws_f.cell(r_i, 1).value), str(ws_f.cell(r_i, 2).value), str(ws_f.cell(r_i, 3).value)))
        for c_i in range(1, ws_f.max_column + 1):
            cell = ws_f.cell(r_i, c_i)
            if cell.fill.fill_type is not None:
                assert cell.fill.fill_type == "solid"
                assert any(cell.fill.start_color.rgb.endswith(hx) for hx in allowed_fills)
            if cell.value is not None and cell.font and cell.font.color and cell.font.color.rgb:
                assert any(cell.font.color.rgb.endswith(hx) for hx in allowed_fonts)
            if cell.border:
                assert getattr(cell.border.left, "style", None) is None
                assert getattr(cell.border.right, "style", None) is None
                assert getattr(cell.border.top, "style", None) != "double"
                assert getattr(cell.border.bottom, "style", None) != "double"
            if isinstance(cell.value, str):
                assert "\u2014" not in cell.value
                assert "|" not in cell.value
                all_str_cells.append(cell.value)
                if cell.value.startswith('=HYPERLINK("proofs/'):
                    proof_rels.append(cell.value.split('"')[1])

    joined_all = " ".join(all_str_cells)
    assert "ESTIMATED_ROUTE" not in joined_all.replace("INCOMPLETE_OR_ESTIMATED_ROUTE", "")
    assert "estimated route" not in joined_all.lower()
    assert "unit rate" not in joined_all.lower() and "wastage" not in joined_all.lower() and "total cost" not in joined_all.lower()
    assert "Normal System Summary" in joined_all
    assert "Emergency System Summary" in joined_all
    assert "CBS (Central Battery) System Summary" in joined_all
    assert "Plan vs DB Load Schedule Cross-Check" in joined_all
    assert sw_param_row is not None
    assert len(sumifs_cells) >= 9

    # Every hyperlink (quantity proofs + all 5 QA overlay PNGs) must exist in QTO_Package.zip and be non-blank RGB images
    with zipfile.ZipFile(str(out_dir / "QTO_Package.zip"), "r") as zf:
        znames = set(zf.namelist())
        assert "proofs/proof_qa_electrical_overview.png" in znames
        for rel in set(proof_rels):
            assert rel in znames, f"Missing proof {rel} in QTO_Package.zip"
            img_p = out_dir / rel
            assert img_p.exists() and img_p.stat().st_size > 8000
            arr = np.asarray(Image.open(img_p).convert("RGB"))
            assert arr.shape[0] > 400 and arr.shape[1] > 500
            non_white = int(((arr[:, :, 0] < 245) | (arr[:, :, 1] < 245) | (arr[:, :, 2] < 245)).sum())
            assert non_white > 1000

    # 7. Headless LibreOffice Live Recalculation + Blue-Cell Edit Cascade into =SUMIFS System Blocks (EN)
    if _has_libreoffice():
        wb_v0 = _recalc_libreoffice(xlsx_path)
        ws_v0 = wb_v0.active
        eval_sumifs = {(sys_s, cat_s): float(ws_v0.cell(r_i, 5).value) for r_i, sys_s, cat_s, _u in sumifs_cells}
        assert abs(eval_sumifs[("Normal", "Conduit")] - 38.000) < 1e-6
        assert abs(eval_sumifs[("Normal", "Wire")] - 114.000) < 1e-6
        assert abs(eval_sumifs[("Normal", "CPC / Earth")] - 38.000) < 1e-6
        assert abs(eval_sumifs[("Normal", "Vertical Drops")] - 8.000) < 1e-6
        assert abs(eval_sumifs[("Normal", "Fixtures / Devices")] - 6.000) < 1e-6
        assert abs(eval_sumifs[("Emergency", "Conduit")] - 20.000) < 1e-6
        assert abs(eval_sumifs[("Emergency", "Wire")] - 40.000) < 1e-6
        assert abs(eval_sumifs[("Emergency", "CPC / Earth")] - 20.000) < 1e-6
        assert abs(eval_sumifs[("Emergency", "Fixtures / Devices")] - 3.000) < 1e-6
        assert abs(eval_sumifs[("CBS", "Cable")] - 15.000) < 1e-6
        assert abs(eval_sumifs[("CBS", "Fixtures / Devices")] - 3.000) < 1e-6

        # Edit blue Mounting Elevation of SW_NORM_DROP: 1.20 -> 1.40 (drop/pt 2.00 -> 1.80, drops 8.00 -> 7.20)
        wb_edit = openpyxl.load_workbook(str(xlsx_path), data_only=False)
        wb_edit.active.cell(sw_param_row, 4).value = 1.40
        edited_p = tmp_path / "QTO_Lighting_Edited.xlsx"
        wb_edit.save(str(edited_p))
        wb_v1 = _recalc_libreoffice(edited_p)
        ws_v1 = wb_v1.active
        eval_v1 = {(sys_s, cat_s): float(ws_v1.cell(r_i, 5).value) for r_i, sys_s, cat_s, _u in sumifs_cells}
        assert abs(eval_v1[("Normal", "Vertical Drops")] - 7.200) < 1e-6
        assert abs(eval_v1[("Normal", "Conduit")] - 37.200) < 1e-6
        assert abs(eval_v1[("Normal", "Wire")] - 111.600) < 1e-6
        assert abs(eval_v1[("Normal", "CPC / Earth")] - 37.200) < 1e-6
        # Emergency & CBS remain untouched!
        assert abs(eval_v1[("Emergency", "Conduit")] - 20.000) < 1e-6
        assert abs(eval_v1[("CBS", "Cable")] - 15.000) < 1e-6

    # 8. Arabic RTL Workbook Recalculation Check
    ar_dir = tmp_path / "QTO_Lighting_PDF_AR"
    ar_map = copy.deepcopy(mapping)
    ar_map["sheet_spec"] = {
        "sheet_title": "حصر_الإنارة",
        "rtl": True,
        "banner_title": "حصر أعمال الإنارة - الدور الأرضي",
        "columns": [
            {"field": "code", "label": "الكود"},
            {"field": "group_title", "label": "بيان البند"},
            {"field": "count", "label": "العدد"},
            {"field": "length_m", "label": "الطول الأفقي (م)"},
            {"field": "height_m", "label": "النزول (م)"},
            {"field": "net_qty", "label": "الكمية الصافية"},
            {"field": "unit", "label": "الوحدة"},
            {"field": "proof_link", "label": "الإثبات"},
        ],
    }
    ar_map_p = tmp_path / "mapping_ar.json"
    ar_map_p.write_text(json.dumps(ar_map, ensure_ascii=False, indent=2), encoding="utf-8")
    assert cli_main(
        ["calculate", str(pkt["plan"]), "--ref", str(pkt["section"]), "--ref", str(pkt["schedule"]), "--inspection", str(insp_path), "--mapping", str(ar_map_p), "--out-dir", str(ar_dir)]
    ) == 0
    _ = capsys.readouterr()

    ar_xlsx = ar_dir / "QTO_Takeoff.xlsx"
    wb_ar_f = openpyxl.load_workbook(str(ar_xlsx), data_only=False)
    ws_ar_f = wb_ar_f.active
    assert ws_ar_f.sheet_view.rightToLeft is True
    ar_sumifs = [
        (r_i, str(ws_ar_f.cell(r_i, 1).value), str(ws_ar_f.cell(r_i, 2).value))
        for r_i in range(1, ws_ar_f.max_row + 1)
        if isinstance(ws_ar_f.cell(r_i, 5).value, str) and "SUMIFS(" in str(ws_ar_f.cell(r_i, 5).value)
    ]
    assert len(ar_sumifs) >= 9
    if _has_libreoffice():
        wb_ar_v = _recalc_libreoffice(ar_xlsx)
        ws_ar_v = wb_ar_v.active
        ar_vals = {(s, c): float(ws_ar_v.cell(r_i, 5).value) for r_i, s, c in ar_sumifs}
        assert abs(ar_vals[("عادي", "مواسير")] - 38.000) < 1e-6
        assert abs(ar_vals[("عادي", "أسلاك")] - 114.000) < 1e-6
        assert abs(ar_vals[("طوارئ", "مواسير")] - 20.000) < 1e-6
        assert abs(ar_vals[("بطارية مركزية (CBS)", "كابلات")] - 15.000) < 1e-6


def test_pdf_stream_json_cache_and_zero_pickle_parity(tmp_path: Path) -> None:
    pkt = _build_calibrated_lighting_pdf_packet(tmp_path)
    cache_dir = tmp_path / "pdf_cache"
    reader = PdfReader(str(pkt["plan"]))

    clear_pdf_stream_cache()
    cold = parse_pdf_page_vectors(reader, 1, cache_key="test_sha_abc", cache_dir=cache_dir)

    # Confirm strictly JSON-only cache persisted (zero pickle files)
    cache_files = list(cache_dir.glob("*"))
    assert len(cache_files) == 1 and cache_files[0].suffix == ".json"
    assert not list(cache_dir.glob("*.pkl")) and not list(cache_dir.glob("*.pickle"))
    parsed_json = json.loads(cache_files[0].read_text(encoding="utf-8"))
    assert parsed_json["schema"] == "pdf_stream_v1"

    # Warm disk-JSON cache hit after clearing RAM cache must have 0.000% delta
    clear_pdf_stream_cache()
    warm_disk = parse_pdf_page_vectors(reader, 1, cache_key="test_sha_abc", cache_dir=cache_dir)
    assert len(warm_disk.items) == len(cold.items)
    assert abs(sum(it.raw_length for it in warm_disk.items) - sum(it.raw_length for it in cold.items)) < 1e-5
    assert abs(sum(it.raw_area for it in warm_disk.items) - sum(it.raw_area for it in cold.items)) < 1e-5

    # Warm RAM cache hit must also match with 0.000% delta
    warm_ram = parse_pdf_page_vectors(reader, 1, cache_key="test_sha_abc", cache_dir=cache_dir)
    assert len(warm_ram.items) == len(cold.items)
    assert abs(sum(it.raw_length for it in warm_ram.items) - sum(it.raw_length for it in cold.items)) < 1e-5


def test_panel_suffix_regex_no_false_classification() -> None:
    """Finding 1 regression: ordinary panel names ending in E/N must NOT misclassify as Emergency/Normal."""
    for uncat_panel in ("DB-OFFICE", "LP-ZONE", "DB-CORE", "PP-STORE", "DB-MAIN", "DB-GEN", "DB-RECEPTION", "DB-1-OFFICE", "DB-GF-01"):
        res = classify_electrical_system(panel_id=uncat_panel)
        assert res["system"] == "Uncategorized", f"Expected Uncategorized for {uncat_panel}, got {res}"

    for em_panel in ("LDB-1E", "DB-GF-E", "DB-E", "LP-02-E"):
        res = classify_electrical_system(panel_id=em_panel)
        assert res["system"] == "Emergency", f"Expected Emergency for {em_panel}, got {res}"

    for norm_panel in ("LDB-1N", "DB-01-N", "DB-N", "PP-2N"):
        res = classify_electrical_system(panel_id=norm_panel)
        assert res["system"] == "Normal", f"Expected Normal for {norm_panel}, got {res}"

    assert classify_electrical_system(panel_id="DB-OFFICE", description="Normal Office Lighting")["system"] == "Normal"
    assert classify_electrical_system(panel_id="DB-GEN", description="Emergency Generator Lighting")["system"] == "Emergency"


def test_qa_flags_excel_formula_injection_and_hygiene(tmp_path: Path) -> None:
    """Finding 2 regression: hostile QA flag panel/circuit/message strings must never emit formulas or leak | / em-dash."""
    from openqto.excel_renderer import render_single_sheet_qto_excel
    from openqto.models import QTOEntityRow, QTOGroupSummary, QTOResult

    ent = QTOEntityRow(
        row_id="R1",
        group_key="G1",
        group_title="Lighting Conduit",
        code="E-01",
        discipline="Electrical",
        location_storey="GF",
        grid_ref="",
        room_ref="",
        layer_or_class="E-LTG-WIRE",
        entity_handle_or_id="H1",
        entity_type="PDF_LINE",
        measurement_mode="raw_length",
        count=1.0,
        length_m=10.0,
        width_or_thk_m=0.0,
        height_m=0.0,
        gross_qty=10.0,
        deduction_qty=0.0,
        net_qty=10.0,
        unit="m",
        dimension_source="Vector PDF",
        decision_source="STRICT_EITL",
    )
    grp = QTOGroupSummary(
        group_key="G1",
        code="E-01",
        title="Lighting Conduit",
        discipline="Electrical",
        location_storey="GF",
        layer_or_class="E-LTG-WIRE",
        measurement_mode="raw_length",
        unit="m",
        item_count=1,
        gross_total=10.0,
        deduction_total=0.0,
        net_total=10.0,
        dimension_source="Vector PDF",
        decision_source="STRICT_EITL",
        metadata={"electrical_system": "Normal", "electrical_category": "Conduit"},
    )
    res = QTOResult(
        calculation_id="CALC-QA-INJ",
        source_files=["hostile.pdf"],
        source_sha256="a" * 64,
        inspection_sha256="b" * 64,
        mom_standard="POMI",
        mom_rules_applied={},
        coding_system="CUSTOM",
        approval_mode="STRICT_EITL",
        unit_scale_to_m=0.1,
        groups=[grp],
        ledger_rows=[ent],
        quarantined_defects=[],
        excluded_layers=[],
        deferred_layers=[],
        audit_metadata={
            "electrical_qa_audit": {
                "flags": [
                    {
                        "flag_id": "QA_001",
                        "code": "UNMATCHED_PLAN_CIRCUIT",
                        "panel_id": "=1+1",
                        "circuit_no": "L1|BAD\u2014X",
                        "electrical_system": "Normal",
                        "message": "=CMD|' /C calc'!A0 \u2014 hostile",
                    },
                    {
                        "flag_id": "QA_002",
                        "code": "UNASSIGNED_SYMBOL",
                        "panel_id": "+2+2",
                        "circuit_no": "",
                        "layer_or_class": "@SUM(A1)",
                        "electrical_system": "",
                        "message": "-1+1|pipe",
                    },
                    {
                        "flag_id": "QA_003",
                        "code": "MISSING_PLAN_CIRCUIT",
                        "panel_id": "",
                        "circuit_no": "",
                        "layer_or_class": "",
                        "electrical_system": "",
                        "message": "Plain missing circuit",
                    },
                ],
            },
        },
    )
    xlsx_path = tmp_path / "QTO_Hostile_QA.xlsx"
    render_single_sheet_qto_excel(res, xlsx_path)

    wb = openpyxl.load_workbook(str(xlsx_path), data_only=False)
    ws = wb.active
    qa_rows = [r for r in range(1, ws.max_row + 1) if str(ws.cell(r, 1).value or "").startswith("QA_")]
    assert len(qa_rows) == 3
    for r in qa_rows:
        for c in range(1, 6):
            cell = ws.cell(r, c)
            assert cell.data_type == "s", f"Expected string cell at R{r}C{c}, got {cell.data_type} ({cell.value!r})"
            s = str(cell.value or "")
            assert "|" not in s and "\u2014" not in s, f"Leaked pipe or em-dash at R{r}C{c}: {s!r}"
    assert str(ws.cell(qa_rows[0], 3).value).startswith("'=1+1/")
    assert str(ws.cell(qa_rows[0], 5).value).startswith("'=CMD")
    assert str(ws.cell(qa_rows[1], 3).value).startswith("'+2+2")
    assert str(ws.cell(qa_rows[1], 5).value).startswith("'-1+1")
    # Empty panel/circuit/layer preserves literal "-"
    assert ws.cell(qa_rows[2], 3).value == "-"
    assert ws.cell(qa_rows[2], 4).value == "-"

    with zipfile.ZipFile(str(xlsx_path), "r") as zf:
        sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert "<f>=1+1" not in sheet_xml and "<f>=CMD" not in sheet_xml and "<f>1+1" not in sheet_xml

    if _has_libreoffice():
        _recalc_libreoffice(xlsx_path)


def test_dense_outlined_pdf_preserves_doc_title_after_reader_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding 3 regression: closing PdfReader on >=100k-op sheets must not drop PDF /Title metadata."""
    import openqto.adapters.pdf_adapter as pdf_adapter_mod

    writer = PdfWriter()
    page = writer.add_blank_page(width=297.0 * MM_TO_PT, height=210.0 * MM_TO_PT)
    stream_obj = DecodedStreamObject()
    ops = "q\n0 0 0 RG 0.5 w\n" + _pdf_line(20.0, 20.0, 220.0, 20.0) + _pdf_line(20.0, 20.0, 20.0, 150.0) + "Q\n"
    stream_obj.set_data(ops.encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(stream_obj)
    writer.add_metadata({"/Title": "GROUND FLOOR LIGHTING PLAN"})
    pdf_p = tmp_path / "dense_outlined.pdf"
    with pdf_p.open("wb") as fh:
        writer.write(fh)

    orig_parse = pdf_adapter_mod.parse_pdf_page_vectors

    def _wrapped_parse(*args: Any, **kwargs: Any) -> Any:
        vd = orig_parse(*args, **kwargs)
        vd.raw_path_op_count = 150_000
        vd.images = []
        return vd

    monkeypatch.setattr(pdf_adapter_mod, "parse_pdf_page_vectors", _wrapped_parse)
    adapter = create_adapter([pdf_p])
    insp = adapter.inspect().to_dict()
    assert insp["views"]
    v0 = insp["views"][0]
    assert v0["view_type"] == "PLAN"
    assert v0["sheet_role"] == "PLAN"
    assert any("GROUND FLOOR LIGHTING PLAN" in str(t).upper() for t in (v0.get("evidence_texts") or []))


def test_multiplan_electrical_system_split_validates_effective_disps(tmp_path: Path) -> None:
    """Finding 4 regression: multi-plan system split must check effective_disps and never false-fail [default]."""
    pkt = _build_calibrated_lighting_pdf_packet(tmp_path)
    adapter = create_adapter([pkt["plan"]])
    insp = attach_reference_inspections(adapter.inspect(), [pkt["section"], pkt["schedule"]]).to_dict()
    ihash = compute_inspection_hash(insp)
    all_layers = [lp["name"] for lp in insp["layers_or_classes"]]

    # Case A: uncategorized electrical layer in top-level base_disps + classified layer in plans[0] (no top electrical_system_split)
    base_a: dict[str, Any] = {ln: {"status": "EXCLUDED"} for ln in all_layers}
    base_a["E-LTG-ORPHAN-FIX"] = {
        "status": "MAPPED",
        "discipline": "Electrical",
        "group_title": "Generic Lighting Fixtures",
        "measurement_mode": "entity_count",
    }
    plan_a_disps = {
        "E-LTG-EDB-EM1-WIRE": {
            "status": "MAPPED",
            "discipline": "Electrical",
            "group_title": "Emergency Lighting Conduit",
            "measurement_mode": "electrical_circuit_wire",
            "schedule_ref": insp["intelligence"]["schedules"][0]["schedule_id"],
            "panel_id": "EDB-GF",
            "circuit_no": "EM-L1",
            "conductor_basis": "single_core_wire",
        }
    }
    map_a = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "inspection_hash": ihash,
        "unit_scale_to_m": 0.100,
        "mom_standard": "POMI",
        "approval": {
            "status": "APPROVED",
            "mode": "STRICT_EITL",
            "authorized_by": "QA Engineer",
            "confirmation_statement": "Confirmed multi-plan Case A",
        },
        "dispositions": base_a,
        "plans": [{"plan_id": "GF", "title": "Ground Floor", "view_id": "PDF_P01", "dispositions": plan_a_disps}],
    }
    with pytest.raises(EITLGateError) as ei:
        validate_mapping_contract(insp, map_a)
    assert any("E_UNCATEGORIZED_ELECTRICAL_SYSTEM" in v and "E-LTG-ORPHAN-FIX" in v for v in ei.value.violations)

    # Case B: electrical_system_split=True with base drop layer linked inside plans[0] -> must PASS (no false [default] fail)
    sched_id = insp["intelligence"]["schedules"][0]["schedule_id"]
    base_b: dict[str, Any] = {ln: {"status": "EXCLUDED"} for ln in all_layers}
    base_b["E-LTG-NDB-N1-SW"] = {
        "status": "MAPPED",
        "discipline": "Electrical",
        "group_title": "Switch Vertical Drops",
        "measurement_mode": "electrical_device_drop",
        "routing_elevation_m": 3.20,
        "mounting_elevation_m": 1.20,
        "dimension_evidence_ref": "USER_EXPLICIT_PROMPT",
        "pdf_symbol_count_confirmed": True,
    }
    plan_b_disps = {
        "E-LTG-NDB-N1-WIRE": {
            "status": "MAPPED",
            "discipline": "Electrical",
            "group_title": "Normal Lighting Conduit",
            "measurement_mode": "electrical_circuit_wire",
            "schedule_ref": sched_id,
            "panel_id": "NDB-GF",
            "circuit_no": "N-L1",
            "conductor_basis": "single_core_wire",
            "linked_drop_layers": ["E-LTG-NDB-N1-SW"],
        }
    }
    map_b = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "inspection_hash": ihash,
        "unit_scale_to_m": 0.100,
        "mom_standard": "POMI",
        "electrical_system_split": True,
        "approval": {
            "status": "APPROVED",
            "mode": "STRICT_EITL",
            "authorized_by": "QA Engineer",
            "confirmation_statement": "Confirmed multi-plan Case B",
        },
        "dispositions": base_b,
        "plans": [{"plan_id": "GF", "title": "Ground Floor", "view_id": "PDF_P01", "dispositions": plan_b_disps}],
    }
    res_b = validate_mapping_contract(insp, map_b)
    assert res_b["status"] == "VALID"


def test_multipanel_shared_circuit_no_no_fixture_cross_contamination() -> None:
    """Finding 5 regression: panels sharing circuit_no='L1' must never cross-contaminate fixture counts."""
    from openqto._geom_compat import LineString, box
    from openqto.electrical import reconcile_plan_vs_db_schedules
    from openqto.geometry_ops import ExtractedGeomItem

    def _sq(x: float, y: float, layer: str, h: str) -> ExtractedGeomItem:
        g = box(x, y, x + 2.0, y + 2.0)
        return ExtractedGeomItem(h, h, layer, "PDF_FILL", "closed_poly", g, 8.0, 4.0, True)

    def _ln(x1: float, y1: float, x2: float, y2: float, layer: str, h: str) -> ExtractedGeomItem:
        g = LineString([(x1, y1), (x2, y2)])
        return ExtractedGeomItem(h, h, layer, "PDF_LINE", "curve_or_line", g, g.length, 0.0, False)

    insp_dict = {
        "intelligence": {
            "schedules": [
                {
                    "schedule_id": "DB_S1",
                    "schedule_type": "ELECTRICAL_DB",
                    "electrical_circuits": [
                        {"panel_id": "NDB-1", "circuit_no": "L1", "conductor_basis": "single_core_wire", "points_count": 4, "electrical_system": "Normal"},
                        {"panel_id": "EDB-1", "circuit_no": "L1", "conductor_basis": "single_core_wire", "points_count": 2, "electrical_system": "Emergency"},
                    ],
                }
            ]
        }
    }
    disps = {
        "E-NDB-WIRE": {"status": "MAPPED", "measurement_mode": "electrical_circuit_wire", "panel_id": "NDB-1", "circuit_no": "L1", "linked_fixture_layers": ["E-NDB-FIX"]},
        "E-NDB-FIX": {"status": "MAPPED", "measurement_mode": "entity_count", "circuit_no": "L1"},
        "E-EDB-WIRE": {"status": "MAPPED", "measurement_mode": "electrical_circuit_wire", "panel_id": "EDB-1", "circuit_no": "L1", "linked_fixture_layers": ["E-EDB-FIX"]},
        "E-EDB-FIX": {"status": "MAPPED", "measurement_mode": "entity_count", "circuit_no": "L1"},
    }
    items = {
        "E-NDB-WIRE": [_ln(0.0, 0.0, 20.0, 0.0, "E-NDB-WIRE", "W1")],
        "E-NDB-FIX": [_sq(i * 4.0, 0.0, "E-NDB-FIX", f"NF{i}") for i in range(4)],
        "E-EDB-WIRE": [_ln(0.0, 20.0, 20.0, 20.0, "E-EDB-WIRE", "W2")],
        "E-EDB-FIX": [_sq(i * 4.0, 20.0, "E-EDB-FIX", f"EF{i}") for i in range(2)],
    }
    qa_ok, _, _ = reconcile_plan_vs_db_schedules(
        inspection_dict=insp_dict,
        dispositions=disps,
        items_by_layer=items,
        brefs_by_layer={},
        texts=[],
        scope_unit_scale=0.1,
    )
    mismatches_ok = [f for f in qa_ok["flags"] if f["code"] == "CIRCUIT_POINT_COUNT_MISMATCH"]
    assert mismatches_ok == []

    # Now add 1 extra fixture to EDB-1/L1 (3 vs 2 expected) -> ONLY EDB-1/L1 flags with plan_count=3 (not 7)
    items["E-EDB-FIX"].append(_sq(12.0, 20.0, "E-EDB-FIX", "EF2"))
    qa_bad, _, _ = reconcile_plan_vs_db_schedules(
        inspection_dict=insp_dict,
        dispositions=disps,
        items_by_layer=items,
        brefs_by_layer={},
        texts=[],
        scope_unit_scale=0.1,
    )
    mismatches_bad = [f for f in qa_bad["flags"] if f["code"] == "CIRCUIT_POINT_COUNT_MISMATCH"]
    assert len(mismatches_bad) == 1
    assert mismatches_bad[0]["panel_id"] == "EDB-1"
    assert mismatches_bad[0]["plan_count"] == 3 and mismatches_bad[0]["schedule_count"] == 2


def test_multifloor_arabic_rtl_summary_and_detail_layout_heights_and_widths(tmp_path: Path) -> None:
    """Finding 6 regression: multi-floor RTL Summary cols J:K, electrical header heights, Col A CBS width, and detail title heights."""
    from openqto.excel_renderer import render_single_sheet_qto_excel
    from openqto.models import QTOEntityRow, QTOGroupSummary, QTOPlanSection, QTOResult

    def _make_pair(
        plan_id: str,
        code: str,
        title: str,
        sys_name: str,
        cat_name: str,
        qty: float,
        unit: str = "m",
    ) -> tuple[QTOGroupSummary, QTOEntityRow]:
        gkey = f"{plan_id}_{code}"
        ent = QTOEntityRow(
            row_id=f"{gkey}_1",
            group_key=gkey,
            group_title=title,
            code=code,
            discipline="Electrical",
            location_storey=plan_id,
            grid_ref="",
            room_ref="",
            layer_or_class=f"E-{code}",
            entity_handle_or_id=f"H_{gkey}",
            entity_type="PDF_LINE",
            measurement_mode="raw_length",
            count=1.0,
            length_m=qty if unit == "m" else 0.0,
            width_or_thk_m=0.0,
            height_m=0.0,
            gross_qty=qty,
            deduction_qty=0.0,
            net_qty=qty,
            unit=unit,
            dimension_source="Vector PDF",
            decision_source="STRICT_EITL",
        )
        grp = QTOGroupSummary(
            group_key=gkey,
            code=code,
            title=title,
            discipline="Electrical",
            location_storey=plan_id,
            layer_or_class=f"E-{code}",
            measurement_mode="raw_length",
            unit=unit,
            item_count=1,
            gross_total=qty,
            deduction_total=0.0,
            net_total=qty,
            dimension_source="Vector PDF",
            decision_source="STRICT_EITL",
            metadata={"electrical_system": sys_name, "electrical_category": cat_name},
        )
        return grp, ent

    qa_payload = {
        "flags": [
            {
                "flag_id": "QA_001",
                "code": "MISSING_PLAN_CIRCUIT",
                "panel_id": "CBS-GF",
                "circuit_no": "CBS-C2",
                "electrical_system": "CBS",
                "message": "Active DB circuit CBS-GF/CBS-C2 was not found on plan.",
            }
        ]
    }
    p1_pairs = [
        _make_pair("GF", "E1", "مواسير إنارة عادية", "Normal", "Conduit", 25.0),
        _make_pair("GF", "E2", "كابلات بطارية مركزية", "CBS", "Cable", 15.0),
    ]
    p2_pairs = [
        _make_pair("TYP", "E1", "مواسير إنارة عادية", "Normal", "Conduit", 20.0),
        _make_pair("TYP", "E2", "كابلات بطارية مركزية", "CBS", "Cable", 12.0),
    ]
    p1 = QTOPlanSection(
        plan_id="GF",
        title="الدور الأرضي",
        tab_name="الدور_الأرضي",
        floor_multiplier=1.0,
        groups=[g for g, _ in p1_pairs],
        ledger_rows=[e for _, e in p1_pairs],
    )
    p2 = QTOPlanSection(
        plan_id="TYP",
        title="الأدوار المتكررة",
        tab_name="الأدوار_المتكررة",
        floor_multiplier=3.0,
        groups=[g for g, _ in p2_pairs],
        ledger_rows=[e for _, e in p2_pairs],
    )
    res = QTOResult(
        calculation_id="CALC-MULTI-RTL",
        source_files=["tower.pdf"],
        source_sha256="a" * 64,
        inspection_sha256="b" * 64,
        mom_standard="POMI",
        mom_rules_applied={},
        coding_system="CUSTOM",
        approval_mode="STRICT_EITL",
        unit_scale_to_m=0.1,
        groups=p1.groups + p2.groups,
        ledger_rows=p1.ledger_rows + p2.ledger_rows,
        quarantined_defects=[],
        excluded_layers=[],
        deferred_layers=[],
        plan_sections=[p1, p2],
        audit_metadata={"electrical_qa_audit_by_plan": {"GF": qa_payload}},
    )
    xlsx_path = tmp_path / "QTO_Multi_RTL.xlsx"
    render_single_sheet_qto_excel(res, xlsx_path, sheet_spec={"rtl": True, "banner_title": "حصر أعمال الكهرباء"})

    wb = openpyxl.load_workbook(str(xlsx_path), data_only=False)
    ws_sum = wb.worksheets[0]
    assert ws_sum.sheet_view.rightToLeft is True
    assert ws_sum.max_column == 11

    # 1. Discipline Rollup extends cleanly across J:K (H:K merged with header fill + borders across cols 10 & 11)
    disc_hdr_row = next(r for r in range(1, ws_sum.max_row + 1) if ws_sum.cell(r, 1).value == "التخصص" and r > 3)
    merged_strs = {str(rng) for rng in ws_sum.merged_cells.ranges}
    assert f"H{disc_hdr_row}:K{disc_hdr_row}" in merged_strs
    assert f"H{disc_hdr_row + 1}:K{disc_hdr_row + 1}" in merged_strs
    assert ws_sum.cell(disc_hdr_row, 8).fill.fill_type == "solid"
    assert ws_sum.cell(disc_hdr_row, 10).border.bottom.style is not None
    assert ws_sum.cell(disc_hdr_row, 11).border.bottom.style is not None
    assert ws_sum.cell(disc_hdr_row + 1, 10).border.bottom.style is not None
    assert ws_sum.cell(disc_hdr_row + 1, 11).border.bottom.style is not None

    # 2. Building Electrical System Summary section title & sub-header heights stay >= 24.0 (not overwritten to 21.5)
    elec_title_row = next(r for r in range(1, ws_sum.max_row + 1) if "ملخص الأنظمة الكهربائية" in str(ws_sum.cell(r, 1).value or ""))
    assert float(ws_sum.row_dimensions[elec_title_row].height or 0.0) >= 24.0
    elec_sub_hdr_rows = [r for r in range(elec_title_row + 1, ws_sum.max_row + 1) if ws_sum.cell(r, 1).value == "النظام"]
    assert len(elec_sub_hdr_rows) == 2
    for hr in elec_sub_hdr_rows:
        assert float(ws_sum.row_dimensions[hr].height or 0.0) >= 24.0

    # 3. Col A width expands to fit 20-char "بطارية مركزية (CBS)" without clipping
    assert float(ws_sum.column_dimensions["A"].width or 0.0) >= 24.0

    # 4. Detail sheet full-width merged section titles stay crisp single-line height (<= 30 pt, not 82/97 pt)
    ws_det = wb.worksheets[1]
    for r in range(1, ws_det.max_row + 1):
        val = str(ws_det.cell(r, 1).value or "")
        if "ملخص نظام" in val or "مراجعة مطابقة المخطط" in val:
            assert float(ws_det.row_dimensions[r].height or 0.0) <= 30.0, f"Bloated title row {r} ({val!r}): height={ws_det.row_dimensions[r].height}"

    if _has_libreoffice():
        _recalc_libreoffice(xlsx_path)


def test_pdf_stream_cache_miss_mutation_isolation_and_no_stray_tmp(tmp_path: Path) -> None:
    """Finding 7 regression: mutating cache-miss return must not poison RAM cache and no .tmp files remain."""
    pkt = _build_calibrated_lighting_pdf_packet(tmp_path)
    cache_dir = tmp_path / "pdf_cache_iso"
    reader = PdfReader(str(pkt["plan"]))

    clear_pdf_stream_cache()
    cold = parse_pdf_page_vectors(reader, 1, cache_key="iso_sha_123", cache_dir=cache_dir)
    assert cold.items
    orig_layer = cold.items[0].layer
    cold.items[0].layer = "CORRUPTED_BY_CALLER"

    warm = parse_pdf_page_vectors(reader, 1, cache_key="iso_sha_123", cache_dir=cache_dir)
    assert warm.items[0].layer == orig_layer
    assert not list(cache_dir.glob("*.tmp"))


def test_deferred_non_symbol_e_layers_do_not_trigger_unassigned_symbol() -> None:
    """Finding 8 regression: DEFERRED E-TEXT/E-DIMS/E-ANNO/E-CONDUIT layers must not trigger UNASSIGNED_SYMBOL."""
    from openqto._geom_compat import LineString, box
    from openqto.electrical import reconcile_plan_vs_db_schedules
    from openqto.geometry_ops import ExtractedGeomItem

    def _item(layer: str, h: str, closed: bool = False) -> ExtractedGeomItem:
        g = box(0.0, 0.0, 2.0, 2.0) if closed else LineString([(0.0, 0.0), (5.0, 0.0)])
        return ExtractedGeomItem(h, h, layer, "PDF_FILL" if closed else "PDF_LINE", "closed_poly" if closed else "curve_or_line", g, g.length, g.area, closed)

    insp_dict = {
        "intelligence": {
            "schedules": [
                {
                    "schedule_id": "DB_S1",
                    "schedule_type": "ELECTRICAL_DB",
                    "electrical_circuits": [
                        {"panel_id": "NDB-1", "circuit_no": "L1", "conductor_basis": "single_core_wire", "electrical_system": "Normal"},
                    ],
                }
            ]
        }
    }
    non_sym_layers = ["E-TEXT", "E-DIMS", "E-ANNO", "E-CONDUIT", "E-LTG-WIRE", "E-CBS-CABLE", "E-TRAY"]
    disps: dict[str, Any] = {ln: {"status": "DEFERRED"} for ln in non_sym_layers}
    disps["E-NDB-WIRE"] = {
        "status": "MAPPED",
        "discipline": "Electrical",
        "measurement_mode": "electrical_circuit_wire",
        "panel_id": "NDB-1",
        "circuit_no": "L1",
    }
    disps["E-LTG-ORPHAN-FIX"] = {"status": "DEFERRED"}
    items = {ln: [_item(ln, f"H_{i}", closed=(ln == "E-LTG-ORPHAN-FIX"))] for i, ln in enumerate(list(disps.keys()))}

    qa, _, _ = reconcile_plan_vs_db_schedules(
        inspection_dict=insp_dict,
        dispositions=disps,
        items_by_layer=items,
        brefs_by_layer={},
        texts=[],
        scope_unit_scale=0.1,
    )
    unassigned = [f["layer_or_class"] for f in qa["flags"] if f["code"] == "UNASSIGNED_SYMBOL"]
    assert unassigned == ["E-LTG-ORPHAN-FIX"]

