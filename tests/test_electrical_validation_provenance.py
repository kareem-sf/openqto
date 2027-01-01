"""Comprehensive Pre-Delivery Electrical Validation Gate, 4-Tier Provenance & TPN DB Schedule Test Suite (SIG-OQ-003).

Verifies:
1. Mandatory 4-tier quantity_provenance classification (Measured / Calculated / Estimated / Unresolved) across
   architectural, structural, IFC, and electrical takeoffs, with Estimated hard-locked to 0 rows by engine invariant.
2. Real-world Excel-exported TPN Lighting DB Load Schedule PDF normalization: multi-row merged headers
   (RCBO / WIRE SIZE (mm2) CU/PVC / CONTROLLED BY / LOAD (WATT) [R | Y | B]), header-inherited single-core wire specs
   with bare cell values (2.5mm2 / - for SPARE and FUTURE LOAD), 3-phase Section+Phase IDs (1 R .. 12 B) bound to
   panel titles (DB-GF-01 style), compound luminaire count expressions (8 x 1 x 40 + 6 x 1 x 25 = 14), and hard guard
   against 0-circuit GENERIC fallback reporting false PASS.
3. Two new deterministic detectors: UNLINKED_CIRCUIT_TO_DB and SYSTEM_TYPE_MIXING (with locked rule permitting
   self-contained battery-pack emergency luminaires on Normal lighting circuits while flagging true Normal vs EDB/CBS
   cross-contamination), plus non-electrical deferred layer token-boundary regression (A-DETAIL, A-DOOR-SWING, S-EMBED).
4. Unified 6-check Pre-Delivery Electrical Validation Soft Gate (6/6 ACTION REQUIRED on planted-defect fixture vs
   6/6 PASS on clean control fixture), dedicated EN & Arabic RTL Pre-Delivery Validation tab with live =COUNTIFS /
   =SUMIFS formulas verified in headless LibreOffice with 0 errors and clickable proofs/... PNG overlays.
"""

from __future__ import annotations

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
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, TextStringObject

from openqto._geom_compat import LineString, box
from openqto.adapters import create_adapter
from openqto.cli import main as cli_main
from openqto.electrical import (
    parse_compound_luminaire_count,
    reconcile_plan_vs_db_schedules,
)
from openqto.geometry_ops import ExtractedGeomItem
from openqto.models import (
    VALID_QUANTITY_PROVENANCES,
    assert_zero_estimated_provenance,
    classify_quantity_provenance,
)

MM_TO_PT = 72.0 / 25.4


def _pt(mm: float) -> str:
    return f"{mm * MM_TO_PT:.3f}"


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _pdf_line(x1: float, y1: float, x2: float, y2: float) -> str:
    return f"{_pt(x1)} {_pt(y1)} m {_pt(x2)} {_pt(y2)} l S\n"


def _pdf_rect(x: float, y: float, w: float, h: float, op: str = "f") -> str:
    return f"{_pt(x)} {_pt(y)} {_pt(w)} {_pt(h)} re {op}\n"


def _pdf_text(x: float, y: float, text: str, size: float = 7.5) -> str:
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
    with tempfile.TemporaryDirectory(prefix="openqto_lo_s3_") as tmpd:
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


def _build_anonymized_tpn_db_pdf(
    out_pdf: Path,
    *,
    panel_id: str = "DB-GF-01",
    circuits: list[tuple[str, str, str, str, str, str, str, str, str]] | None = None,
) -> Path:
    """Generates an anonymized Excel-exported TPN Lighting DB Load Schedule PDF with multi-row merged headers.

    Each circuit tuple: (sec, cir, phase, rcbo, wire, desc, ctrl_by, load_r, load_y, load_b) or 9-tuple
    (cir, phase, rcbo, wire, desc, ctrl_by, load_r, load_y, load_b).
    Mirrors real-world Excel-exported TPN schedule geometry: partial horizontal row lines across merged SEC./CONTROLLED BY
    cells, 3-band merged column headers (RCBO / WIRE SIZE (mm2) CU/PVC / LOAD (WATT) [R | Y | B]), bare '2.5mm2' and '-'
    wire values, 'SPARE' / 'FUTURE LOAD' ways, compound luminaire descriptions, and TCL footer rows.
    """
    if circuits is None:
        circuits = [
            ("1", "R", "10A", "2.5mm2", "LIGHT 8 x 1 x 40 + 6 x 1 x 25", "SW's", "470", "", ""),
            ("1", "Y", "10A", "2.5mm2", "LIGHT 9 x 1 x 25 + 1 x 1 x 25 + 2 x 1 x 35", "SW's", "", "320", ""),
            ("1", "B", "10A", "2.5mm2", "LIGHT 7 x 1 x 40", "SW's", "", "", "280"),
            ("2", "R", "10A", "-", "SPARE", "", "", "", ""),
            ("2", "Y", "10A", "-", "FUTURE LOAD", "", "", "", ""),
            ("2", "B", "10A", "2.5mm2", "LIGHT 6 x 1 x 50", "SW's", "", "", "300"),
            ("12", "B", "10A", "2.5mm2", "LIGHT 4 x 1 x 40", "SW's", "", "", "160"),
        ]

    # Exact 10-column grid matching Excel TPN export proportions (mm on A4 portrait 210 x 297 mm)
    xs = [9.0, 14.5, 19.5, 23.5, 35.5, 48.0, 143.0, 158.0, 169.5, 181.0, 192.5]
    x_min, x_max = xs[0], xs[-1]
    y_top = 252.0
    row_h = 5.5

    ops: list[str] = ["q\n0 0 0 RG 0 0 0 rg 0.45 w\n"]
    # Outer header banner rows inside table box (Panel ID, Location, Isolator)
    y_b0 = y_top
    y_b1 = y_b0 - 6.0
    y_b2 = y_b1 - 6.0
    y_b3 = y_b2 - 8.0
    for yb in (y_b0, y_b1, y_b2, y_b3):
        ops.append(_pdf_line(x_min, yb, x_max, yb))
    ops.append(_pdf_text(10.0, y_b1 + 2.0, panel_id, 6.2))
    ops.append(_pdf_text(10.0, y_b2 + 2.0, "LOCATION : GROUND FLOOR - ELECTRICAL ROOM", 5.8))
    ops.append(_pdf_text(10.0, y_b3 + 2.5, "ISOLATOR: 40A TPN ON LOAD TYPE & 3No. BACKUP HRC FUSE 40A", 5.5))

    # Multi-row merged header band (15 mm tall: y_b3 down to y_hdr_bot)
    y_hdr_mid = y_b3 - 9.5
    y_hdr_bot = y_b3 - 15.0
    # Sub-header horizontal line ONLY under LOAD (WATT) spanning R | Y | B (partial horizontal segment!)
    ops.append(_pdf_line(xs[7], y_hdr_mid, x_max, y_hdr_mid))
    ops.append(_pdf_line(x_min, y_hdr_bot, x_max, y_hdr_bot))

    # Header texts spanning 3 vertical text lines inside the merged header band
    ops.append(_pdf_text(25.0, y_b3 - 4.0, "RCBO", 5.2))
    ops.append(_pdf_text(38.0, y_b3 - 4.0, "WIRE", 5.2))
    ops.append(_pdf_text(171.0, y_b3 - 4.0, "LOAD", 5.2))

    ops.append(_pdf_text(9.6, y_b3 - 8.2, "SEC.", 4.6))
    ops.append(_pdf_text(15.0, y_b3 - 8.2, "CIR.", 4.6))
    ops.append(_pdf_text(19.8, y_b3 - 8.2, "PHASE", 4.2))
    ops.append(_pdf_text(24.0, y_b3 - 8.2, "2P, 300mA", 4.6))
    ops.append(_pdf_text(36.0, y_b3 - 8.2, "SIZE (mm2)", 4.6))
    ops.append(_pdf_text(86.0, y_b3 - 8.2, "DESCRIPTION", 5.2))
    ops.append(_pdf_text(143.5, y_b3 - 8.2, "CONTROLLED", 4.5))
    ops.append(_pdf_text(170.5, y_b3 - 8.2, "(WATT)", 4.8))

    ops.append(_pdf_text(25.2, y_hdr_bot + 1.4, "(AMPS)", 4.8))
    ops.append(_pdf_text(36.8, y_hdr_bot + 1.4, "CU/PVC", 4.8))
    ops.append(_pdf_text(148.0, y_hdr_bot + 1.4, "BY", 4.8))
    ops.append(_pdf_text(162.5, y_hdr_bot + 1.4, "R", 5.0))
    ops.append(_pdf_text(174.0, y_hdr_bot + 1.4, "Y", 5.0))
    ops.append(_pdf_text(185.5, y_hdr_bot + 1.4, "B", 5.0))

    # Data rows (with partial horizontal dividers starting at xs[1] inside 3-phase sections to simulate merged SEC. cells!)
    y_cur = y_hdr_bot
    for idx, (cir, ph, rcbo, wire, desc, ctrl, lr, ly, lb) in enumerate(circuits):
        y_next = y_cur - row_h
        # Every 3rd row draws full line; intermediate phase rows draw partial line starting at xs[1]
        hx0 = x_min if (idx % 3 == 2 or idx == len(circuits) - 1) else xs[1]
        ops.append(_pdf_line(hx0, y_next, x_max, y_next))
        ty = y_next + 1.8
        if idx % 3 == 0:
            ops.append(_pdf_text(10.5, ty, "S1", 5.0))
        ops.append(_pdf_text(15.2, ty, cir, 5.2))
        ops.append(_pdf_text(20.2, ty, ph, 5.2))
        ops.append(_pdf_text(25.5, ty, rcbo, 5.2))
        ops.append(_pdf_text(36.5, ty, wire, 5.2))
        ops.append(_pdf_text(50.0, ty, desc, 5.0))
        if ctrl:
            ops.append(_pdf_text(146.5, ty, ctrl, 5.0))
        if lr:
            ops.append(_pdf_text(161.5, ty, lr, 5.2))
        if ly:
            ops.append(_pdf_text(173.0, ty, ly, 5.2))
        if lb:
            ops.append(_pdf_text(184.5, ty, lb, 5.2))
        y_cur = y_next

    # TCL summary footer rows inside table
    y_tcl1 = y_cur - 6.0
    y_tcl2 = y_tcl1 - 6.0
    ops.append(_pdf_line(x_min, y_tcl1, x_max, y_tcl1))
    ops.append(_pdf_line(x_min, y_tcl2, x_max, y_tcl2))
    ops.append(_pdf_text(50.0, y_tcl1 + 1.8, "TCL = 1.530 KW (SUM)", 5.2))
    ops.append(_pdf_text(161.5, y_tcl1 + 1.8, "0.470", 5.2))
    ops.append(_pdf_text(173.0, y_tcl1 + 1.8, "0.320", 5.2))
    ops.append(_pdf_text(184.5, y_tcl1 + 1.8, "0.740", 5.2))
    ops.append(_pdf_text(50.0, y_tcl2 + 1.8, "1.530 KW (WIN)", 5.2))

    # Vertical grid lines: outer box full height, internal columns from y_b3 down to y_cur (R/Y/B from y_hdr_mid down to y_tcl2)
    ops.append(_pdf_line(x_min, y_tcl2, x_min, y_b0))
    ops.append(_pdf_line(x_max, y_tcl2, x_max, y_b0))
    for ci in range(1, len(xs) - 1):
        vx = xs[ci]
        v_top = y_hdr_mid if ci in (8, 9) else y_b3
        v_bot = y_tcl2 if ci >= 7 else y_cur
        ops.append(_pdf_line(vx, v_bot, vx, v_top))

    # Page footer
    ops.append(_pdf_text(80.0, 10.0, "Schedule of Loads and Points", 7.0))
    ops.append("Q\n")
    return _write_vector_pdf(out_pdf, 210.0, 297.0, "".join(ops))


def test_4tier_quantity_provenance_classification_and_zero_estimated_invariant() -> None:
    assert VALID_QUANTITY_PROVENANCES == ("Measured", "Calculated", "Estimated", "Unresolved")

    # Directly measured modes -> Measured
    for mode in (
        "raw_length",
        "paired_centerline_length",
        "closed_polygon_area",
        "hatch_area",
        "block_count",
        "entity_count",
        "ifc_net_volume",
        "ifc_net_area",
        "ifc_length",
        "ifc_count",
    ):
        assert classify_quantity_provenance(mode) == "Measured"

    # Deterministically derived modes -> Calculated
    for mode in (
        "vertical_wall_area",
        "volume_extruded",
        "electrical_device_drop",
        "electrical_section_riser",
    ):
        assert classify_quantity_provenance(mode) == "Calculated"

    # electrical_circuit_wire distinguishes pure horizontal conduit/cable vs expanded wire/CPC/linked drops
    assert classify_quantity_provenance("electrical_circuit_wire", metadata={"electrical_category": "Wire"}) == "Calculated"
    assert classify_quantity_provenance("electrical_circuit_wire", metadata={"electrical_category": "CPC / Earth"}) == "Calculated"
    assert classify_quantity_provenance("electrical_circuit_wire", metadata={"formula_kind": "wire_core_expansion"}) == "Calculated"
    assert classify_quantity_provenance("electrical_circuit_wire", metadata={"electrical_category": "Conduit", "has_linked_verticals": False}) == "Measured"
    assert classify_quantity_provenance("electrical_circuit_wire", metadata={"electrical_category": "Conduit", "has_linked_verticals": True}) == "Calculated"

    # Quarantined / defective -> Unresolved
    assert classify_quantity_provenance("unresolved_quarantine") == "Unresolved"
    assert classify_quantity_provenance("raw_length", is_unresolved=True) == "Unresolved"

    # Hard engine invariant: Estimated rows MUST always be 0 and rejected if attempted
    assert_zero_estimated_provenance(["Measured", "Calculated", "Unresolved"])
    with pytest.raises(ValueError, match="Estimated"):
        assert_zero_estimated_provenance(["Measured", "Estimated"])


def test_tpn_db_schedule_multi_row_headers_header_specs_phase_ids_and_compound_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import openqto.pdf_text as pdf_text_mod

    # 1. Unit assertions for compound luminaire expression parser
    assert parse_compound_luminaire_count("LIGHT 8 x 1 x 40 + 6 x 1 x 25") == 14
    assert parse_compound_luminaire_count("9 x 1 x 25 + 1 x 1 x 25 + 2 x 1 x 35") == 12
    assert parse_compound_luminaire_count("12 x 1 x 25") == 12
    assert parse_compound_luminaire_count("8 x 40W + 6 x 25W") == 14
    assert parse_compound_luminaire_count("10 x 2 x 18W") == 10
    # Must NEVER misparse cable specs or room dimensions
    assert parse_compound_luminaire_count("3x2.5mm2 PVC Wire") is None
    assert parse_compound_luminaire_count("4 x 5 m room") is None
    assert parse_compound_luminaire_count("SPARE") is None

    # 2. Full PDF ingestion of anonymized TPN Lighting DB Load Schedule (verify BOTH default AND pure-Python pypdf fallback!)
    tpn_pdf = _build_anonymized_tpn_db_pdf(tmp_path / "DB_TPN_Schedule.pdf", panel_id="DB-GF-01")
    for force_pure_pypdf in (False, True):
        if force_pure_pypdf:
            monkeypatch.setattr(pdf_text_mod, "HAS_PYPDFIUM2", False)
        insp = create_adapter([tpn_pdf]).inspect()

        elec_scheds = [s for s in insp.intelligence.schedules if s.schedule_type == "ELECTRICAL_DB"]
        assert len(elec_scheds) == 1, f"Expected 1 ELECTRICAL_DB schedule (pure={force_pure_pypdf}), got: {[(s.schedule_type, s.title, s.headers) for s in insp.intelligence.schedules]}"
        sc = elec_scheds[0]
        assert "DB-GF-01" in sc.title.upper()
        assert len(sc.unparsed_rows) == 0, f"Unexpected unparsed rows (pure={force_pure_pypdf}): {sc.unparsed_rows}"

        by_ckt = {c["circuit_no"]: c for c in sc.electrical_circuits}
        # 5 active circuits + 2 spare/future ways = 7 total (TCL footer rows skipped!)
        active_ckts = [c for c in sc.electrical_circuits if c["parse_status"] == "PARSED"]
        spare_ckts = [c for c in sc.electrical_circuits if c["parse_status"] == "SPARE"]
        assert len(active_ckts) == 5
        assert len(spare_ckts) == 2

        assert by_ckt["1 R"]["panel_id"] == "DB-GF-01"
        assert by_ckt["1 R"]["conductor_basis"] == "single_core_wire"
        assert by_ckt["1 R"]["core_size_mm2"] == 2.5
        assert by_ckt["1 R"]["points_count"] == 14
        assert by_ckt["1 Y"]["points_count"] == 12
        assert by_ckt["1 B"]["points_count"] == 7
        assert by_ckt["2 B"]["points_count"] == 6
        assert by_ckt["12 B"]["points_count"] == 4
        assert by_ckt["2 R"]["parse_status"] == "SPARE"
        assert by_ckt["2 Y"]["parse_status"] == "SPARE"

    # 3. Hard guard: a GENERIC 0-circuit DB schedule fallback MUST emit ACTION REQUIRED / Unresolved (NEVER PASS!)
    failed_insp = {
        "reference_files": [{"ref_id": "REF_1", "file_name": "DB_Load_Schedule.pdf", "schedules_count": 1}],
        "intelligence": {
            "schedules": [
                {
                    "schedule_id": "REF_1_PDF_SCHED_1_1",
                    "title": "LOAD",
                    "schedule_type": "GENERIC",
                    "headers": ["R 470", "Y 80", "B"],
                    "rows": [{"R 470": "400", "Y 80": "400", "B": "400"}],
                    "source_file": "DB_Load_Schedule.pdf",
                    "ref_id": "REF_1",
                    "electrical_circuits": [],
                }
            ]
        },
    }
    line = LineString([(0.0, 0.0), (10.0, 0.0)])
    items_by_layer = {
        "E-LTG-WIRE": [ExtractedGeomItem("H1", "H1", "E-LTG-WIRE", "PDF_LINE", "curve_or_line", line, 10.0, 0.0, False)]
    }
    disps = {
        "E-LTG-WIRE": {
            "status": "MAPPED",
            "discipline": "Electrical",
            "measurement_mode": "raw_length",
            "panel_id": "DB-GF-01",
            "circuit_no": "1 R",
        }
    }
    qa_rep, _, _ = reconcile_plan_vs_db_schedules(
        inspection_dict=failed_insp,
        dispositions=disps,
        items_by_layer=items_by_layer,
        brefs_by_layer={},
        texts=[],
        scope_unit_scale=1.0,
        mapping={"electrical_qa_audit": True},
    )
    assert qa_rep["active"] is True
    pdv = qa_rep["pre_delivery_validation"]
    assert pdv["overall_status"] == "ACTION REQUIRED"
    assert any(f["code"] == "DB_SCHEDULE_UNEXTRACTED" for f in qa_rep["flags"])
    checks_by_no = {c["check_no"]: c for c in pdv["checks"]}
    assert checks_by_no[2]["status"] == "ACTION REQUIRED"
    assert checks_by_no[3]["status"] == "ACTION REQUIRED"
    assert checks_by_no[5]["status"] == "ACTION REQUIRED"


def test_unlinked_circuit_to_db_system_mixing_self_contained_rule_and_non_elec_boundary() -> None:
    def _it(layer: str, h: str, closed: bool = False, x: float = 0.0) -> ExtractedGeomItem:
        g = box(x, 0.0, x + 1.0, 1.0) if closed else LineString([(0.0, 0.0), (8.0, 0.0)])
        return ExtractedGeomItem(h, h, layer, "PDF_FILL" if closed else "PDF_LINE", "closed_poly" if closed else "curve_or_line", g, g.length, g.area, closed)

    insp_dict = {
        "intelligence": {
            "schedules": [
                {
                    "schedule_id": "DB_S1",
                    "schedule_type": "ELECTRICAL_DB",
                    "electrical_circuits": [
                        {
                            "panel_id": "NDB-GF",
                            "circuit_no": "1 R",
                            "conductor_basis": "single_core_wire",
                            "parse_status": "PARSED",
                            "electrical_system": "Normal",
                            "points_count": 2,
                            "description": "Normal Office Lighting + Self-Contained Emergency",
                        },
                        {
                            "panel_id": "EDB-GF",
                            "circuit_no": "EM-1",
                            "conductor_basis": "single_core_wire",
                            "parse_status": "PARSED",
                            "electrical_system": "Emergency",
                            "points_count": 1,
                            "description": "Emergency Corridor Lighting",
                        },
                    ],
                }
            ]
        }
    }

    items_by_layer = {
        "E-NDB-1R-WIRE": [_it("E-NDB-1R-WIRE", "W1")],
        "E-NDB-1R-FIX": [_it("E-NDB-1R-FIX", "F1", closed=True, x=2.0)],
        "E-NDB-1R-SCEM": [_it("E-NDB-1R-SCEM", "F2", closed=True, x=5.0)],
        "E-EDB-EM1-WIRE": [_it("E-EDB-EM1-WIRE", "W2")],
        "E-EDB-EM1-MIXED-CBS": [_it("E-EDB-EM1-MIXED-CBS", "F3", closed=True, x=3.0)],
        "E-UNLINKED-WIRE": [_it("E-UNLINKED-WIRE", "W3")],
        "A-DETAIL": [_it("A-DETAIL", "D1", closed=True, x=20.0)],
        "A-DOOR-SWING": [_it("A-DOOR-SWING", "D2", closed=True, x=25.0)],
        "S-EMBED": [_it("S-EMBED", "D3", closed=True, x=30.0)],
    }

    disps: dict[str, Any] = {
        # Normal circuit with 1 normal luminaire + 1 PERMITTED self-contained emergency battery-pack luminaire (total 2 pts)
        "E-NDB-1R-FIX": {
            "status": "MAPPED",
            "discipline": "Electrical",
            "measurement_mode": "entity_count",
            "panel_id": "NDB-GF",
            "circuit_no": "1 R",
            "electrical_system": "Normal",
            "title": "Normal Office Luminaires",
        },
        "E-NDB-1R-SCEM": {
            "status": "MAPPED",
            "discipline": "Electrical",
            "measurement_mode": "entity_count",
            "panel_id": "NDB-GF",
            "circuit_no": "1 R",
            "self_contained_emergency": True,
            "title": "Self-Contained Battery-Pack Emergency Luminaire (3hr Integral Battery)",
        },
        "E-NDB-1R-WIRE": {
            "status": "MAPPED",
            "discipline": "Electrical",
            "measurement_mode": "electrical_circuit_wire",
            "schedule_ref": "DB_S1",
            "panel_id": "NDB-GF",
            "circuit_no": "1 R",
            "electrical_system": "Normal",
            "linked_fixture_layers": ["E-NDB-1R-FIX", "E-NDB-1R-SCEM"],
        },
        # Emergency circuit contaminated with a CBS fixture -> MUST flag SYSTEM_TYPE_MIXING!
        "E-EDB-EM1-MIXED-CBS": {
            "status": "MAPPED",
            "discipline": "Electrical",
            "measurement_mode": "entity_count",
            "panel_id": "EDB-GF",
            "circuit_no": "EM-1",
            "electrical_system": "CBS",
            "title": "CBS Central Battery Exit Luminaire",
        },
        "E-EDB-EM1-WIRE": {
            "status": "MAPPED",
            "discipline": "Electrical",
            "measurement_mode": "electrical_circuit_wire",
            "schedule_ref": "DB_S1",
            "panel_id": "EDB-GF",
            "circuit_no": "EM-1",
            "electrical_system": "Emergency",
            "linked_fixture_layers": ["E-EDB-EM1-MIXED-CBS"],
        },
        # Circuit with NO parent DB binding -> MUST flag UNLINKED_CIRCUIT_TO_DB!
        "E-UNLINKED-WIRE": {
            "status": "MAPPED",
            "discipline": "Electrical",
            "measurement_mode": "raw_length",
            "circuit_no": "L99",
            "electrical_system": "Normal",
            "title": "Unlinked Lighting Circuit L99",
        },
        # Non-electrical DEFERRED layers that previously matched substring tokens det/em -> MUST NOT trigger UNASSIGNED_SYMBOL!
        "A-DETAIL": {"status": "DEFERRED"},
        "A-DOOR-SWING": {"status": "DEFERRED"},
        "S-EMBED": {"status": "DEFERRED"},
    }

    qa_rep, _, _ = reconcile_plan_vs_db_schedules(
        inspection_dict=insp_dict,
        dispositions=disps,
        items_by_layer=items_by_layer,
        brefs_by_layer={},
        texts=[],
        scope_unit_scale=1.0,
    )
    flags = qa_rep["flags"]
    codes = {f["code"] for f in flags}
    assert "UNLINKED_CIRCUIT_TO_DB" in codes
    assert "SYSTEM_TYPE_MIXING" in codes
    assert "UNASSIGNED_SYMBOL" not in codes  # A-DETAIL, A-DOOR-SWING, S-EMBED must NOT false-trigger!

    # Verify self-contained emergency luminaire on NDB-GF/1 R was permitted (0 SYSTEM_TYPE_MIXING on NDB-GF/1 R)
    mixing_flags = [f for f in flags if f["code"] == "SYSTEM_TYPE_MIXING"]
    assert len(mixing_flags) == 1
    assert mixing_flags[0]["panel_id"] == "EDB-GF"
    assert qa_rep["pre_delivery_validation"]["self_contained_emergency_permitted_count"] >= 1


def _build_6check_lighting_packet(tmp_path: Path, *, clean: bool) -> dict[str, Path]:
    """Builds either a clean control packet (6/6 PASS) or a planted-defect packet (6/6 ACTION REQUIRED) using TPN DB layout."""
    # Scale 1:100 (10 mm paper = 1.00 m real -> unit_scale_to_m = 0.100)
    ocgs = {
        "OC_DIM": "A-DIMS",
        "OC_TXT": "A-TEXT",
        "OC_N_WIRE": "E-LTG-1R-WIRE",
        "OC_N_FIX": "E-LTG-1R-FIX",
        "OC_N_SCEM": "E-LTG-1R-SCEM",
        "OC_N_SW": "E-LTG-1R-SW",
        "OC_EM_WIRE": "E-LTG-EM1-WIRE",
        "OC_EM_FIX": "E-LTG-EM1-FIX",
    }
    if not clean:
        ocgs["OC_UNLINKED"] = "E-LTG-UNLINKED-WIRE"
        ocgs["OC_ORPHAN"] = "E-LTG-ORPHAN-FIX"

    ops: list[str] = ["q\n"]
    # Verified 1:100 dimensions
    ops.append("/OC /OC_DIM BDC\n0.2 0.2 0.2 RG 0.4 w\n")
    ops.append(_pdf_line(60.0, 40.0, 260.0, 40.0))
    ops.append(_pdf_line(60.0, 36.0, 60.0, 44.0))
    ops.append(_pdf_line(260.0, 36.0, 260.0, 44.0))
    ops.append(_pdf_line(40.0, 80.0, 40.0, 280.0))
    ops.append(_pdf_line(36.0, 80.0, 44.0, 80.0))
    ops.append(_pdf_line(36.0, 280.0, 44.0, 280.0))
    ops.append("EMC\n")

    ops.append("/OC /OC_TXT BDC\n0 0 0 rg\n")
    ops.append(_pdf_text(145.0, 44.0, "20.00 m", 9.0))
    ops.append(_pdf_text(18.0, 178.0, "20.00 m", 9.0))
    ops.append(_pdf_text(60.0, 392.0, "GROUND FLOOR LIGHTING LAYOUT PLAN - SCALE 1:100", 11.0))
    ops.append(_pdf_text(60.0, 378.0, "ROUTING = 3.20m   MH = 1.20m", 8.5))
    ops.append(_pdf_text(65.0, 110.0, "NDB-GF-01", 9.0))
    ops.append(_pdf_text(65.0, 220.0, "EDB-GF-01", 9.0))
    if not clean:
        ops.append(_pdf_text(148.0, 225.0, "HR TO EDB-GF-01", 8.0))
    ops.append("EMC\n")

    # Normal Circuit NDB-GF-01 / 1 R: drawn continuous from NDB-GF-01 (65,110) -> (265,110) = 20.00 m
    ops.append("/OC /OC_N_WIRE BDC\n0.0 0.35 0.85 RG 0.9 w\n")
    ops.append(_pdf_line(65.0, 110.0, 265.0, 110.0))
    ops.append("EMC\n")
    # 12 normal luminaires + 2 permitted self-contained emergency battery-pack luminaires = 14 points (matches 8x1x40 + 6x1x25 = 14!)
    ops.append("/OC /OC_N_FIX BDC\n0.1 0.5 0.9 rg\n")
    for k in range(12):
        fx = 80.0 + k * 15.0
        ops.append(_pdf_rect(fx - 1.5, 108.5, 3.0, 3.0, "f"))
    ops.append("EMC\n")
    ops.append("/OC /OC_N_SCEM BDC\n0.1 0.65 0.45 rg\n")
    for fx in (110.0, 220.0):
        ops.append(_pdf_rect(fx - 1.5, 114.0, 3.0, 3.0, "f"))
    ops.append("EMC\n")
    # 2 discrete switches for verified PDF vertical drops (2 * 2.00 m = 4.00 m)
    ops.append("/OC /OC_N_SW BDC\n0.0 0.25 0.75 rg\n")
    for sx in (95.0, 200.0):
        ops.append(_pdf_rect(sx - 1.5, 102.0, 3.0, 3.0, "f"))
    ops.append("EMC\n")

    # Emergency Circuit EDB-GF-01 / 1 Y:
    # Clean: drawn continuous from EDB-GF-01 (65,220) -> (265,220) = 20.00 m, 4 fixtures (matches 4 x 1 x 40 = 4)
    # Defective: stops at x=145 (8.00 m short of EDB-GF-01 -> HOMERUN_NOT_DRAWN), 3 fixtures vs 4 in DB (COUNT MISMATCH), and CBS-tagged fixture (SYSTEM_TYPE_MIXING)
    ops.append("/OC /OC_EM_WIRE BDC\n0.85 0.1 0.1 RG 0.9 w\n")
    em_x0 = 65.0 if clean else 145.0
    ops.append(_pdf_line(em_x0, 220.0, 265.0, 220.0))
    ops.append("EMC\n")
    ops.append("/OC /OC_EM_FIX BDC\n0.85 0.2 0.1 rg\n")
    n_em_fix = 4 if clean else 3
    for k in range(n_em_fix):
        fx = (90.0 if clean else 160.0) + k * 30.0
        ops.append(_pdf_rect(fx - 1.5, 218.5, 3.0, 3.0, "f"))
    ops.append("EMC\n")

    if not clean:
        # Check #2 defect: Unlinked circuit with no parent DB
        ops.append("/OC /OC_UNLINKED BDC\n0.9 0.5 0.0 RG 0.9 w\n")
        ops.append(_pdf_line(310.0, 110.0, 390.0, 110.0))
        ops.append("EMC\n")
        # Check #1 defect: 2 unassigned orphan symbols
        ops.append("/OC /OC_ORPHAN BDC\n0.75 0.1 0.55 rg\n")
        for ox in (350.0, 380.0):
            ops.append(_pdf_rect(ox - 1.5, 250.0, 3.0, 3.0, "f"))
        ops.append("EMC\n")

    ops.append("Q\n")
    plan_pdf = _write_vector_pdf(tmp_path / f"Plan_{'clean' if clean else 'defective'}.pdf", 594.0, 420.0, "".join(ops), ocg_map=ocgs)

    # TPN Normal DB schedule
    ndb_ckts = [
        ("1", "R", "10A", "2.5mm2", "LIGHT 8 x 1 x 40 + 6 x 1 x 25", "SW's", "470", "", ""),
        ("2", "R", "10A", "-", "SPARE", "", "", "", ""),
    ]
    if not clean:
        # Check #3 defect: active DB circuit 1 B missing on drawing!
        ndb_ckts.append(("1", "B", "10A", "2.5mm2", "LIGHT 5 x 1 x 40", "SW's", "", "", "200"))
    ndb_pdf = _build_anonymized_tpn_db_pdf(tmp_path / f"NDB_{'clean' if clean else 'defective'}.pdf", panel_id="NDB-GF-01", circuits=ndb_ckts)

    # TPN Emergency DB schedule
    edb_ckts = [
        ("1", "Y", "10A", "2.5mm2", "EMERGENCY LIGHT 4 x 1 x 40", "SW's", "", "160", ""),
        ("2", "Y", "10A", "-", "FUTURE LOAD", "", "", "", ""),
    ]
    edb_pdf = _build_anonymized_tpn_db_pdf(tmp_path / f"EDB_{'clean' if clean else 'defective'}.pdf", panel_id="EDB-GF-01", circuits=edb_ckts)

    sec_ops = (
        "q\n0 0 0 RG 0 0 0 rg 0.5 w\n"
        + _pdf_text(30.0, 190.0, "BUILDING SECTION A-A", 11.0)
        + _pdf_line(30.0, 60.0, 220.0, 60.0)
        + _pdf_text(35.0, 63.0, "FFL +0.00m", 9.0)
        + _pdf_line(30.0, 132.0, 220.0, 132.0)
        + _pdf_text(35.0, 135.0, "SSL +3.60m", 9.0)
        + "Q\n"
    )
    sec_pdf = _write_vector_pdf(tmp_path / f"Section_{'clean' if clean else 'defective'}.pdf", 297.0, 210.0, sec_ops)

    return {"plan": plan_pdf, "ndb": ndb_pdf, "edb": edb_pdf, "section": sec_pdf}


def _run_packet_cli(
    tmp_path: Path,
    pkt: dict[str, Path],
    *,
    clean: bool,
    is_rtl: bool,
    capsys: pytest.CaptureFixture[str],
) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    tag = f"{'clean' if clean else 'defective'}_{'ar' if is_rtl else 'en'}"
    out_dir = tmp_path / f"QTO_{tag}"
    work_dir = out_dir / ".openqto_work"
    work_dir.mkdir(parents=True)
    insp_path = work_dir / "inspection.json"
    map_path = work_dir / "mapping.json"

    assert (
        cli_main(
            [
                "inspect",
                str(pkt["plan"]),
                "--ref",
                str(pkt["section"]),
                "--ref",
                str(pkt["ndb"]),
                "--ref",
                str(pkt["edb"]),
                "-o",
                str(insp_path),
            ]
        )
        == 0
    )
    _ = capsys.readouterr()
    insp = json.loads(insp_path.read_text(encoding="utf-8"))
    elec_scheds = [s for s in insp["intelligence"]["schedules"] if s["schedule_type"] == "ELECTRICAL_DB"]
    ndb_sid = next(s["schedule_id"] for s in elec_scheds if "NDB-GF-01" in s["title"].upper())
    edb_sid = next(s["schedule_id"] for s in elec_scheds if "EDB-GF-01" in s["title"].upper())

    disps: dict[str, Any] = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
    disps["E-LTG-1R-SW"] = {
        "status": "MAPPED",
        "code": "26 05 01",
        "title": "نزولات مفاتيح الإنارة العادية" if is_rtl else "Normal Lighting Switch Vertical Drops",
        "discipline": "أعمال كهربائية" if is_rtl else "Electrical",
        "location": "الدور الأرضي" if is_rtl else "Ground Floor",
        "measurement_mode": "electrical_device_drop",
        "electrical_system": "Normal",
        "panel_id": "NDB-GF-01",
        "circuit_no": "1 R",
        "routing_elevation_m": 3.20,
        "mounting_elevation_m": 1.20,
        "routing_elevation_evidence_ref": "CALLOUT:ROUTING = 3.20m",
        "mounting_elevation_evidence_ref": "CALLOUT:MH = 1.20m",
        "confirmed_symbol_count": 2,
        "elevation_rule_id": "SW_NORM_DROP",
    }
    disps["E-LTG-1R-FIX"] = {
        "status": "MAPPED",
        "code": "26 51 01",
        "title": "كشافات الإنارة العادية" if is_rtl else "Normal Office Luminaires",
        "discipline": "أعمال كهربائية" if is_rtl else "Electrical",
        "location": "الدور الأرضي" if is_rtl else "Ground Floor",
        "measurement_mode": "entity_count",
        "electrical_system": "Normal",
        "panel_id": "NDB-GF-01",
        "circuit_no": "1 R",
    }
    disps["E-LTG-1R-SCEM"] = {
        "status": "MAPPED",
        "code": "26 51 02",
        "title": "كشافات طوارئ ببطارية مدمجة" if is_rtl else "Self-Contained Battery-Pack Emergency Luminaires",
        "discipline": "أعمال كهربائية" if is_rtl else "Electrical",
        "location": "الدور الأرضي" if is_rtl else "Ground Floor",
        "measurement_mode": "entity_count",
        "electrical_system": "Normal",
        "self_contained_emergency": True,
        "panel_id": "NDB-GF-01",
        "circuit_no": "1 R",
    }
    disps["E-LTG-1R-WIRE"] = {
        "status": "MAPPED",
        "code": "26 05 02",
        "title": "دائرة الإنارة العادية 1 R" if is_rtl else "Normal Lighting Circuit 1 R",
        "discipline": "أعمال كهربائية" if is_rtl else "Electrical",
        "location": "الدور الأرضي" if is_rtl else "Ground Floor",
        "measurement_mode": "electrical_circuit_wire",
        "schedule_ref": ndb_sid,
        "panel_id": "NDB-GF-01",
        "circuit_no": "1 R",
        "electrical_system": "Normal",
        "conductor_basis": "single_core_wire",
        "core_count": 2,
        "linked_drop_layers": ["E-LTG-1R-SW"],
        "linked_fixture_layers": ["E-LTG-1R-FIX", "E-LTG-1R-SCEM"],
        "circuit_rule_id": "CKT_1R",
    }
    disps["E-LTG-EM1-FIX"] = {
        "status": "MAPPED",
        "code": "26 52 01",
        "title": ("كشافات بطارية مركزية" if not clean else "كشافات الطوارئ") if is_rtl else ("CBS Exit Luminaires" if not clean else "Emergency Corridor Luminaires"),
        "discipline": "أعمال كهربائية" if is_rtl else "Electrical",
        "location": "الدور الأرضي" if is_rtl else "Ground Floor",
        "measurement_mode": "entity_count",
        "electrical_system": "Emergency" if clean else "CBS",  # Planted Check #6 SYSTEM_TYPE_MIXING on defective!
        "panel_id": "EDB-GF-01",
        "circuit_no": "1 Y",
    }
    disps["E-LTG-EM1-WIRE"] = {
        "status": "MAPPED",
        "code": "26 05 03",
        "title": "دائرة إنارة الطوارئ 1 Y" if is_rtl else "Emergency Lighting Circuit 1 Y",
        "discipline": "أعمال كهربائية" if is_rtl else "Electrical",
        "location": "الدور الأرضي" if is_rtl else "Ground Floor",
        "measurement_mode": "electrical_circuit_wire",
        "schedule_ref": edb_sid,
        "panel_id": "EDB-GF-01",
        "circuit_no": "1 Y",
        "electrical_system": "Emergency",
        "conductor_basis": "single_core_wire",
        "core_count": 2,
        "linked_fixture_layers": ["E-LTG-EM1-FIX"],
        "circuit_rule_id": "CKT_1Y",
    }
    if not clean:
        disps["E-LTG-UNLINKED-WIRE"] = {
            "status": "MAPPED",
            "code": "26 05 09",
            "title": "دائرة إنارة غير مربوطة بلوحة" if is_rtl else "Unlinked Lighting Circuit L99",
            "discipline": "أعمال كهربائية" if is_rtl else "Electrical",
            "location": "الدور الأرضي" if is_rtl else "Ground Floor",
            "measurement_mode": "raw_length",
            "circuit_no": "L99",
            "electrical_system": "Normal",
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
        "sheet_spec": {
            "rtl": is_rtl,
            "sheet_title": "حصر_الكهرباء" if is_rtl else "Electrical_QTO",
            "banner_title": "حصر أعمال إنارة الدور الأرضي" if is_rtl else "Ground Floor Electrical Lighting QTO",
        },
    }
    map_path.write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")

    assert (
        cli_main(
            [
                "calculate",
                str(pkt["plan"]),
                "--ref",
                str(pkt["section"]),
                "--ref",
                str(pkt["ndb"]),
                "--ref",
                str(pkt["edb"]),
                "--inspection",
                str(insp_path),
                "--mapping",
                str(map_path),
                "--out-dir",
                str(out_dir),
            ]
        )
        == 0
    )
    calc_out = json.loads(capsys.readouterr().out)
    assert calc_out["status"] == "OK"
    qto_data = json.loads((work_dir / "qto_result.json").read_text(encoding="utf-8"))
    return out_dir, calc_out, qto_data


def test_6check_pre_delivery_validation_gate_defective_vs_clean_en_and_ar_rtl_libreoffice(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkt_def = _build_6check_lighting_packet(tmp_path, clean=False)
    pkt_clean = _build_6check_lighting_packet(tmp_path, clean=True)

    # 1. Defective Packet (EN & Arabic RTL): 6/6 ACTION REQUIRED, Soft Gate exports Excel + proofs + 0.00 Unresolved rows
    for is_rtl in (False, True):
        out_dir, calc_out, qto_data = _run_packet_cli(tmp_path, pkt_def, clean=False, is_rtl=is_rtl, capsys=capsys)
        assert calc_out["excel"]["formula_fallbacks"] == 0

        pdv = qto_data["audit_metadata"]["pre_delivery_validation"]
        assert pdv["active"] is True
        assert pdv["gate_mode"] == "SOFT_GATE"
        assert pdv["overall_status"] == "ACTION REQUIRED"
        assert pdv["passed_checks"] == 0
        assert pdv["failed_checks"] == 6
        assert len(pdv["checks"]) == 6
        assert all(c["status"] == "ACTION REQUIRED" and c["defect_count"] >= 1 for c in pdv["checks"])
        assert pdv["self_contained_emergency_permitted_count"] >= 1

        # Provenance invariants across JSON
        prov_sum = qto_data["audit_metadata"]["quantity_provenance_summary"]
        assert prov_sum["Estimated"]["groups"] == 0
        assert prov_sum["Estimated"]["rows"] == 0
        assert prov_sum["Measured"]["groups"] >= 1
        assert prov_sum["Calculated"]["groups"] >= 1
        assert prov_sum["Unresolved"]["groups"] >= 6
        assert all(g["quantity_provenance"] in ("Measured", "Calculated", "Unresolved") for g in qto_data["groups"])
        assert all(r["quantity_provenance"] in ("Measured", "Calculated", "Unresolved") for r in qto_data["ledger_rows"])
        unresolved_groups = [g for g in qto_data["groups"] if g["quantity_provenance"] == "Unresolved"]
        assert all(abs(float(g["net_total"])) < 1e-9 for g in unresolved_groups)
        assert all(bool(g["proof_images"]) for g in unresolved_groups)

        # Verify Excel workbook (Provenance column + dedicated Pre-Delivery Validation tab + Tufte/Few + RTL + links)
        xlsx_path = out_dir / "QTO_Takeoff.xlsx"
        wb_f = openpyxl.load_workbook(str(xlsx_path), data_only=False)
        vis_tabs = [ws for ws in wb_f.worksheets if ws.sheet_state == "visible"]
        assert len(vis_tabs) == 2
        ws_qto, ws_pdv = vis_tabs[0], vis_tabs[1]
        assert ws_qto.sheet_view.rightToLeft is is_rtl
        assert ws_pdv.sheet_view.rightToLeft is is_rtl
        assert ws_pdv.title == ("التحقق_قبل_التسليم" if is_rtl else "Pre-Delivery Validation")

        # Check Approved #02 Executive Boardroom aesthetics & zero em-dash/pipe across BOTH tabs
        allowed_fills = ("11100E", "F3EFEA", "FAF8F5")
        allowed_fonts = ("11100E", "F3EFEA", "57534E", "1D4ED8")
        pdv_proof_rels: list[str] = []
        has_countifs = False
        has_sumifs = False
        for ws_chk in (ws_qto, ws_pdv):
            assert ws_chk.views.sheetView[0].showGridLines is False
            for r_i in range(1, ws_chk.max_row + 1):
                for c_i in range(1, ws_chk.max_column + 1):
                    cell = ws_chk.cell(r_i, c_i)
                    if cell.fill.fill_type is not None:
                        assert cell.fill.fill_type == "solid"
                        assert any(cell.fill.start_color.rgb.endswith(hx) for hx in allowed_fills)
                    if cell.value is not None and cell.font and cell.font.color and cell.font.color.rgb:
                        assert any(cell.font.color.rgb.endswith(hx) for hx in allowed_fonts)
                    if cell.border:
                        assert getattr(cell.border.left, "style", None) is None
                        assert getattr(cell.border.right, "style", None) is None
                    if isinstance(cell.value, str):
                        assert "\u2014" not in cell.value
                        assert "|" not in cell.value
                        if ws_chk is ws_pdv and "COUNTIFS(" in cell.value:
                            has_countifs = True
                        if ws_chk is ws_pdv and "SUMIFS(" in cell.value:
                            has_sumifs = True
                        if ws_chk is ws_pdv and cell.value.startswith('=HYPERLINK("proofs/'):
                            pdv_proof_rels.append(cell.value.split('"')[1])

        assert has_countifs and has_sumifs
        assert len(pdv_proof_rels) == 6  # All 6 failed checks link to visual QA proof PNGs!
        if is_rtl:
            qto_all_vals = {
                str(ws_qto.cell(r, c).value or "")
                for r in range(1, ws_qto.max_row + 1)
                for c in range(1, ws_qto.max_column + 1)
            }
            assert {"بيان البند", "الكمية الصافية", "مصدر الكمية"}.issubset(qto_all_vals)
            assert "Element Description" not in qto_all_vals
            pdv_col5_txts = [str(ws_pdv.cell(r, 5).value or "") for r in range(6, 12)]
            assert all(any("\u0600" <= ch <= "\u06FF" for ch in t) for t in pdv_col5_txts)
            pdv_col6_vals = " ".join(str(ws_pdv.cell(r, 6).value or "") for r in range(13, ws_pdv.max_row + 1))
            assert "موثّق" in pdv_col6_vals
            assert "مقفل (0)" in pdv_col6_vals
            assert "محجور (0.00)" in pdv_col6_vals

        # Verify all QA overlay PNGs exist and are non-blank inside QTO_Package.zip
        with zipfile.ZipFile(str(out_dir / "QTO_Package.zip"), "r") as zf:
            znames = set(zf.namelist())
            assert "proofs/proof_qa_unlinked_circuit_to_db.png" in znames
            assert "proofs/proof_qa_system_type_mixing.png" in znames
            for rel in set(pdv_proof_rels):
                assert rel in znames
                img_p = out_dir / rel
                assert img_p.exists() and img_p.stat().st_size > 8000
                arr = np.asarray(Image.open(img_p).convert("RGB"))
                assert arr.shape[0] > 400 and arr.shape[1] > 500

        # Headless LibreOffice live recalculation parity check
        if _has_libreoffice():
            wb_v = _recalc_libreoffice(xlsx_path)
            ws_pdv_v = wb_v[ws_pdv.title]
            # Locate 4-tier provenance rows and verify live evaluated counts & totals match JSON!
            tier_lbls = (
                {"Measured": "مقاس", "Calculated": "محسوب", "Estimated": "تقديري", "Unresolved": "غير محلول"}
                if is_rtl
                else {"Measured": "Measured", "Calculated": "Calculated", "Estimated": "Estimated", "Unresolved": "Unresolved"}
            )
            found_tiers: dict[str, int] = {}
            found_tier_totals: dict[str, float] = {}
            for r_i in range(1, ws_pdv_v.max_row + 1):
                c1 = str(ws_pdv_v.cell(r_i, 1).value or "").strip()
                for canon_t, loc_t in tier_lbls.items():
                    if c1 == loc_t:
                        cnt_val = round(float(ws_pdv_v.cell(r_i, 3).value or 0))
                        tot_val = float(ws_pdv_v.cell(r_i, 4).value or 0.0)
                        found_tiers[canon_t] = found_tiers.get(canon_t, 0) + cnt_val
                        found_tier_totals[canon_t] = found_tier_totals.get(canon_t, 0.0) + tot_val
            assert found_tiers.get("Estimated") == 0
            assert abs(found_tier_totals.get("Estimated", 0.0)) < 1e-9
            assert found_tiers.get("Unresolved") == prov_sum["Unresolved"]["groups"]
            assert abs(found_tier_totals.get("Unresolved", 0.0)) < 1e-9
            assert found_tiers.get("Measured") == prov_sum["Measured"]["groups"]
            assert found_tiers.get("Calculated") == prov_sum["Calculated"]["groups"]

    # 2. Clean Control Packet (EN): 6/6 PASS, 0 Unresolved, 0 Estimated!
    out_clean, calc_clean, qto_clean = _run_packet_cli(tmp_path, pkt_clean, clean=True, is_rtl=False, capsys=capsys)
    assert calc_clean["excel"]["formula_fallbacks"] == 0
    pdv_c = qto_clean["audit_metadata"]["pre_delivery_validation"]
    assert pdv_c["active"] is True
    assert pdv_c["overall_status"] == "PASS"
    assert pdv_c["passed_checks"] == 6
    assert pdv_c["failed_checks"] == 0
    assert all(c["status"] == "PASS" and c["defect_count"] == 0 for c in pdv_c["checks"])
    assert pdv_c["self_contained_emergency_permitted_count"] >= 1
    assert qto_clean["audit_metadata"]["quantity_provenance_summary"]["Estimated"]["groups"] == 0
    assert qto_clean["audit_metadata"]["quantity_provenance_summary"]["Unresolved"]["groups"] == 0
    if _has_libreoffice():
        wb_cv = _recalc_libreoffice(out_clean / "QTO_Takeoff.xlsx")
        ws_cv = wb_cv["Pre-Delivery Validation"]
        all_cv = " ".join(str(v) for row in ws_cv.iter_rows(values_only=True) for v in row if v is not None)
        assert "PASS" in all_cv
        assert "ACTION REQUIRED" not in all_cv


def test_non_electrical_provenance_parity_and_omitted_pre_delivery_tab(tmp_path: Path) -> None:
    """Provenance column renders uniformly on non-electrical CAD/IFC runs while Pre-Delivery Validation tab stays omitted."""
    import ezdxf

    from openqto.calculator import compute_inspection_hash, run_calculation
    from openqto.excel_renderer import render_single_sheet_qto_excel

    dxf_path = tmp_path / "Arch_Simple.dxf"
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 6
    msp = doc.modelspace()
    msp.add_line((0.0, 0.0), (10.0, 0.0), dxfattribs={"layer": "A-WALL"})
    msp.add_line((0.0, 0.2), (10.0, 0.2), dxfattribs={"layer": "A-WALL"})
    msp.add_lwpolyline([(0.0, 0.0), (5.0, 0.0), (5.0, 4.0), (0.0, 4.0)], close=True, dxfattribs={"layer": "A-FLOOR"})
    msp.add_text("H = 3.00m", dxfattribs={"layer": "A-TEXT", "height": 0.25, "insert": (2.0, 2.0)})
    doc.saveas(str(dxf_path))

    insp = create_adapter([dxf_path]).inspect().to_dict()
    insp["inspection_sha256"] = compute_inspection_hash(insp)
    disps: dict[str, Any] = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
    disps["A-WALL"] = {
        "status": "MAPPED",
        "code": "04 20 00",
        "title": "Masonry Partition Wall",
        "discipline": "Architectural",
        "measurement_mode": "vertical_wall_area",
        "double_line_wall": True,
        "height_m": 3.0,
        "dimension_evidence_ref": "CALLOUT:H = 3.00m",
    }
    disps["A-FLOOR"] = {
        "status": "MAPPED",
        "code": "09 60 00",
        "title": "Floor Finish",
        "discipline": "Architectural",
        "measurement_mode": "closed_polygon_area",
    }
    mapping = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "unit_scale_to_m": 1.0,
        "mom_standard": "POMI",
        "approval": {"status": "APPROVED", "mode": "DELEGATED_BEST_PRACTICES", "authorized_by": "QS", "confirmation_statement": "APPROVED"},
        "dispositions": disps,
    }
    res = run_calculation([dxf_path], insp, mapping)
    prov_sum = res.audit_metadata["quantity_provenance_summary"]
    assert prov_sum["Measured"]["groups"] == 1
    assert prov_sum["Calculated"]["groups"] == 1
    assert prov_sum["Estimated"]["groups"] == 0
    assert prov_sum["Unresolved"]["groups"] == 0
    assert "pre_delivery_validation" not in res.audit_metadata

    xlsx_p = tmp_path / "Arch_QTO.xlsx"
    info = render_single_sheet_qto_excel(res, xlsx_p)
    assert "quantity_provenance" in info["columns_rendered"]
    wb = openpyxl.load_workbook(str(xlsx_p), data_only=False)
    vis = [ws.title for ws in wb.worksheets if ws.sheet_state == "visible"]
    assert len(vis) == 1  # Pre-Delivery Validation tab strictly omitted on non-electrical runs!
    ws = wb.active
    all_vals = [str(ws.cell(r, c).value or "") for r in range(1, ws.max_row + 1) for c in range(1, ws.max_column + 1)]
    assert "Provenance" in all_vals
    assert "Measured" in all_vals
    assert "Calculated" in all_vals


def test_multi_floor_rtl_pre_delivery_validation_tab_and_cross_sheet_formulas(tmp_path: Path) -> None:
    """Multi-floor Arabic RTL electrical workbook keeps Summary at 11 cols (A:K) and evaluates live cross-sheet Validation tab."""
    from openqto.excel_renderer import render_single_sheet_qto_excel
    from openqto.models import QTOEntityRow, QTOGroupSummary, QTOPlanSection, QTOResult

    def _mk_floor(pid: str, title: str, tab: str, *, has_flag: bool) -> QTOPlanSection:
        r_m = QTOEntityRow(
            f"{pid}_1", f"{pid}_G1", "كشافات إنارة عادية", "26 51 01", "أعمال كهربائية", title, "", "", "E-FIX", "#1",
            "PDF_FILL", "entity_count", 4.0, 0.0, 0.0, 0.0, 4.0, 0.0, 4.0, "No.", "Direct", "EITL",
            metadata={"electrical_system": "Normal", "electrical_category": "Fixtures / Devices"},
            quantity_provenance="Measured",
        )
        g_m = QTOGroupSummary(
            f"{pid}_G1", "26 51 01", "كشافات إنارة عادية", "أعمال كهربائية", title, "E-FIX", "entity_count", "No.",
            1, 4.0, 0.0, 4.0, "Direct", "EITL",
            metadata={"electrical_system": "Normal", "electrical_category": "Fixtures / Devices"},
            quantity_provenance="Measured",
        )
        r_c = QTOEntityRow(
            f"{pid}_2", f"{pid}_G2", "نزولات مفاتيح", "26 05 01", "أعمال كهربائية", title, "", "", "E-SW", "#2",
            "PDF_FILL", "electrical_device_drop", 2.0, 0.0, 0.0, 2.0, 4.0, 0.0, 4.0, "m", "Drop", "EITL",
            metadata={"electrical_system": "Normal", "electrical_category": "Vertical Drops"},
            quantity_provenance="Calculated",
        )
        g_c = QTOGroupSummary(
            f"{pid}_G2", "26 05 01", "نزولات مفاتيح", "أعمال كهربائية", title, "E-SW", "electrical_device_drop", "m",
            1, 4.0, 0.0, 4.0, "Drop", "EITL",
            metadata={"electrical_system": "Normal", "electrical_category": "Vertical Drops"},
            quantity_provenance="Calculated",
        )
        groups = [g_m, g_c]
        rows = [r_m, r_c]
        if has_flag:
            r_u = QTOEntityRow(
                f"{pid}_3", f"{pid}_U1", "Unresolved - UNASSIGNED_SYMBOL (E-ORPHAN)", "QA_001", "أعمال كهربائية", title,
                "", "", "E-ORPHAN", "QA_001", "UNASSIGNED_SYMBOL", "unresolved_quarantine",
                0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, "No.", "Audit", "Soft Gate",
                metadata={"unresolved": True}, quantity_provenance="Unresolved",
            )
            g_u = QTOGroupSummary(
                f"{pid}_U1", "QA_001", "Unresolved - UNASSIGNED_SYMBOL (E-ORPHAN)", "أعمال كهربائية", title, "E-ORPHAN",
                "unresolved_quarantine", "No.", 1, 0.0, 0.0, 0.0, "Audit", "Soft Gate",
                metadata={"unresolved": True}, quantity_provenance="Unresolved",
            )
            groups.append(g_u)
            rows.append(r_u)
        return QTOPlanSection(plan_id=pid, title=title, tab_name=tab, floor_multiplier=1.0, groups=groups, ledger_rows=rows)

    p1 = _mk_floor("GF", "الدور الأرضي", "01_الأرضي", has_flag=True)
    p2 = _mk_floor("F1", "الدور الأول", "02_الأول", has_flag=False)
    qa_gf = {
        "active": True,
        "flags": [{"flag_id": "QA_001", "code": "UNASSIGNED_SYMBOL", "sub_code": "", "layer_or_class": "E-ORPHAN", "message": "2 unassigned symbols"}],
        "proof_images": [],
    }
    pdv = {
        "active": True,
        "gate_mode": "SOFT_GATE",
        "overall_status": "ACTION REQUIRED",
        "passed_checks": 5,
        "failed_checks": 1,
        "total_checks": 6,
        "checks": [
            {"check_no": 1, "name_en": "Every fixture linked", "name_ar": "ربط كل كشاف بدائرة", "defect_count": 1, "status": "ACTION REQUIRED", "granularity_note": "Phase 2A", "granularity_note_ar": "نطاق المرحلة 2A"},
            {"check_no": 2, "name_en": "Every circuit linked to DB", "name_ar": "ربط كل دائرة بلوحة", "defect_count": 0, "status": "PASS", "granularity_note": "", "granularity_note_ar": "ربط جدول الأحمال"},
            {"check_no": 3, "name_en": "DB circuits on plan", "name_ar": "وجود دوائر اللوحة", "defect_count": 0, "status": "PASS", "granularity_note": "", "granularity_note_ar": "تغطية دوائر اللوحة"},
            {"check_no": 4, "name_en": "Drawn routes complete", "name_ar": "اكتمال المسارات", "defect_count": 0, "status": "PASS", "granularity_note": "Phase 2A", "granularity_note_ar": "نطاق المرحلة 2A"},
            {"check_no": 5, "name_en": "Count vs schedule match", "name_ar": "تطابق النقاط", "defect_count": 0, "status": "PASS", "granularity_note": "", "granularity_note_ar": "تطابق النقاط"},
            {"check_no": 6, "name_en": "System separation", "name_ar": "فصل الأنظمة", "defect_count": 0, "status": "PASS", "granularity_note": "", "granularity_note_ar": "فصل الأنظمة"},
        ],
    }
    res = QTOResult(
        calculation_id="CALC-MULTI-PDV",
        source_files=["Multi.pdf"],
        source_sha256="a" * 64,
        inspection_sha256="b" * 64,
        mom_standard="POMI",
        mom_rules_applied={},
        coding_system="CSI",
        approval_mode="STRICT_EITL",
        unit_scale_to_m=0.1,
        groups=p1.groups + p2.groups,
        ledger_rows=p1.ledger_rows + p2.ledger_rows,
        quarantined_defects=[],
        excluded_layers=[],
        deferred_layers=[],
        plan_sections=[p1, p2],
        audit_metadata={"electrical_qa_audit_by_plan": {"GF": qa_gf}, "pre_delivery_validation": pdv},
    )
    xlsx_p = tmp_path / "Multi_AR_PDV.xlsx"
    render_single_sheet_qto_excel(res, xlsx_p, sheet_spec={"rtl": True, "banner_title": "حصر أعمال الكهرباء"})

    wb_f = openpyxl.load_workbook(str(xlsx_p), data_only=False)
    vis = [ws for ws in wb_f.worksheets if ws.sheet_state == "visible"]
    assert len(vis) == 4  # Summary, 01_الأرضي, 02_الأول, التحقق_قبل_التسليم
    assert vis[0].max_column == 11  # Summary stays 11 cols A:K!
    assert vis[3].title == "التحقق_قبل_التسليم"
    assert vis[3].sheet_view.rightToLeft is True

    if _has_libreoffice():
        wb_v = _recalc_libreoffice(xlsx_p)
        ws_pdv_v = wb_v["التحقق_قبل_التسليم"]
        # Check #1 defect count must evaluate live to 1, Checks 2..6 to 0
        assert round(float(ws_pdv_v["D6"].value)) == 1
        for r in range(7, 12):
            assert round(float(ws_pdv_v[f"D{r}"].value)) == 0
        # Live provenance sums across BOTH floors: Measured (No.) = 2 groups / 8.00, Calculated (m) = 2 groups / 8.00, Estimated = 0, Unresolved = 1 group / 0.00
        seen_t: dict[str, tuple[int, float]] = {}
        for r in range(13, ws_pdv_v.max_row + 1):
            t_lbl = str(ws_pdv_v.cell(r, 1).value or "").strip()
            if t_lbl in ("مقاس", "محسوب", "تقديري", "غير محلول"):
                seen_t[t_lbl] = (round(float(ws_pdv_v.cell(r, 3).value or 0)), float(ws_pdv_v.cell(r, 4).value or 0.0))
        assert seen_t["مقاس"] == (2, 8.0)
        assert seen_t["محسوب"] == (2, 8.0)
        assert seen_t["تقديري"] == (0, 0.0)
        assert seen_t["غير محلول"] == (1, 0.0)


def test_negative_guards_non_elec_ref_schedule_ref_bbox_isolation_and_ar_self_contained() -> None:
    """Adversarial checks: non-electrical door_schedule.pdf never triggers DB_SCHEDULE_UNEXTRACTED; --ref bbox never masks plan texts; Arabic self-contained emergency permitted."""
    from openqto.intelligence import DecodedTextEntity

    line = LineString([(145.0, 220.0), (265.0, 220.0)])
    fix_g = box(170.0, 218.0, 174.0, 222.0)
    insp_dict = {
        "reference_files": [
            {"ref_id": "REF_1", "file_name": "door_schedule.pdf", "schedules_count": 1},
            {"ref_id": "REF_2", "file_name": "DB_Load_Schedule.pdf", "schedules_count": 1},
        ],
        "intelligence": {
            "schedules": [
                {
                    "schedule_id": "REF_1_PDF_SCHED_1_1",
                    "title": "DOOR SCHEDULE",
                    "schedule_type": "DOOR_WINDOW",
                    "headers": ["Mark", "Width", "Height"],
                    "rows": [{"Mark": "D1", "Width": "1.00", "Height": "2.10"}],
                    "bbox": [0.0, 0.0, 300.0, 300.0],  # Separate --ref file bbox overlapping plan coords!
                    "source_file": "door_schedule.pdf",
                    "ref_id": "REF_1",
                    "electrical_circuits": [],
                },
                {
                    "schedule_id": "REF_2_PDF_SCHED_1_1",
                    "title": "NDB-GF-01",
                    "schedule_type": "ELECTRICAL_DB",
                    "bbox": [5.0, 10.0, 200.0, 260.0],  # Separate --ref file bbox overlapping plan DB anchor at (65, 220)!
                    "source_file": "DB_Load_Schedule.pdf",
                    "ref_id": "REF_2",
                    "electrical_circuits": [
                        {
                            "panel_id": "NDB-GF-01",
                            "circuit_no": "1 R",
                            "conductor_basis": "single_core_wire",
                            "parse_status": "PARSED",
                            "electrical_system": "Normal",
                            "points_count": 1,
                        }
                    ],
                },
            ]
        },
    }
    texts = [
        DecodedTextEntity("T1", "PDF_TEXT", "NDB-GF-01", 65.0, 220.0, 3.0, True, False, "unicode"),
    ]
    items_by_layer = {
        "E-NDB-WIRE": [ExtractedGeomItem("W1", "W1", "E-NDB-WIRE", "PDF_LINE", "curve_or_line", line, line.length, 0.0, False)],
        "E-NDB-AR-SCEM": [ExtractedGeomItem("F1", "F1", "E-NDB-AR-SCEM", "PDF_FILL", "closed_poly", fix_g, fix_g.length, fix_g.area, True)],
    }
    disps = {
        "E-NDB-AR-SCEM": {
            "status": "MAPPED",
            "discipline": "أعمال كهربائية",
            "measurement_mode": "entity_count",
            "panel_id": "NDB-GF-01",
            "circuit_no": "1 R",
            "title": "كشاف طوارئ ببطارية مدمجة",
        },
        "E-NDB-WIRE": {
            "status": "MAPPED",
            "discipline": "أعمال كهربائية",
            "measurement_mode": "electrical_circuit_wire",
            "schedule_ref": "REF_2_PDF_SCHED_1_1",
            "panel_id": "NDB-GF-01",
            "circuit_no": "1 R",
            "electrical_system": "Normal",
            "linked_fixture_layers": ["E-NDB-AR-SCEM"],
        },
    }
    qa_rep, _, _ = reconcile_plan_vs_db_schedules(
        inspection_dict=insp_dict,
        dispositions=disps,
        items_by_layer=items_by_layer,
        brefs_by_layer={},
        texts=texts,
        scope_unit_scale=0.1,
    )
    codes = {f["code"] for f in qa_rep["flags"]}
    # door_schedule.pdf MUST NOT trigger DB_SCHEDULE_UNEXTRACTED!
    assert "DB_SCHEDULE_UNEXTRACTED" not in codes
    # Arabic self-contained emergency luminaire on Normal circuit MUST NOT trigger SYSTEM_TYPE_MIXING!
    assert "SYSTEM_TYPE_MIXING" not in codes
    assert qa_rep["pre_delivery_validation"]["self_contained_emergency_permitted_count"] >= 1
    # --ref bbox [5,10,200,260] MUST NOT mask primary plan anchor 'NDB-GF-01' at (65, 220) -> HOMERUN_NOT_DRAWN detected!
    assert any(f["sub_code"] == "HOMERUN_NOT_DRAWN" for f in qa_rep["flags"])


def test_review_fix_1_db_schedule_unextracted_ignores_legends_and_revision_blocks() -> None:
    """Finding #1 regression: healthy DB + revision history table or lighting legend with WATT column MUST NOT trigger DB_SCHEDULE_UNEXTRACTED."""
    line = LineString([(0.0, 0.0), (10.0, 0.0)])
    fix_g = box(4.0, -1.0, 6.0, 1.0)
    items_by_layer = {
        "E-LTG-WIRE": [ExtractedGeomItem("W1", "W1", "E-LTG-WIRE", "PDF_LINE", "curve_or_line", line, 10.0, 0.0, False)],
        "E-LTG-FIX": [ExtractedGeomItem("F1", "F1", "E-LTG-FIX", "PDF_FILL", "closed_poly", fix_g, fix_g.length, fix_g.area, True)],
    }
    disps = {
        "E-LTG-FIX": {
            "status": "MAPPED",
            "discipline": "Electrical",
            "measurement_mode": "entity_count",
            "panel_id": "NDB-GF-01",
            "circuit_no": "1 R",
        },
        "E-LTG-WIRE": {
            "status": "MAPPED",
            "discipline": "Electrical",
            "measurement_mode": "electrical_circuit_wire",
            "schedule_ref": "REF_1_DB",
            "panel_id": "NDB-GF-01",
            "circuit_no": "1 R",
            "electrical_system": "Normal",
            "linked_fixture_layers": ["E-LTG-FIX"],
        },
    }
    insp_healthy = {
        "reference_files": [{"ref_id": "REF_1", "file_name": "DB_Load_Schedule.pdf", "schedules_count": 2}],
        "intelligence": {
            "schedules": [
                {
                    "schedule_id": "REF_1_DB",
                    "title": "NDB-GF-01 LOAD SCHEDULE",
                    "schedule_type": "ELECTRICAL_DB",
                    "source_file": "DB_Load_Schedule.pdf",
                    "ref_id": "REF_1",
                    "electrical_circuits": [
                        {
                            "panel_id": "NDB-GF-01",
                            "circuit_no": "1 R",
                            "conductor_basis": "single_core_wire",
                            "parse_status": "PARSED",
                            "electrical_system": "Normal",
                            "points_count": 1,
                        }
                    ],
                },
                # Trigger (a): GENERIC revision history table inside DB_Load_Schedule.pdf
                {
                    "schedule_id": "REF_1_REV",
                    "title": "REVISION HISTORY",
                    "schedule_type": "GENERIC",
                    "headers": ["REV", "DATE", "DESCRIPTION", "BY"],
                    "rows": [{"REV": "00", "DATE": "2026-01-01", "DESCRIPTION": "Issued", "BY": "KS"}],
                    "source_file": "DB_Load_Schedule.pdf",
                    "ref_id": "REF_1",
                    "electrical_circuits": [],
                },
                # Trigger (b): GENERIC lighting legend table on Plan.pdf with a WATT column
                {
                    "schedule_id": "PLAN_LEGEND",
                    "title": "LIGHTING LEGEND",
                    "schedule_type": "GENERIC",
                    "headers": ["SYMBOL", "DESCRIPTION", "WATT"],
                    "rows": [{"SYMBOL": "L1", "DESCRIPTION": "LED Panel", "WATT": "40W"}],
                    "source_file": "Plan.pdf",
                    "ref_id": "",
                    "electrical_circuits": [],
                },
            ]
        },
    }
    qa_rep, _, _ = reconcile_plan_vs_db_schedules(
        inspection_dict=insp_healthy,
        dispositions=disps,
        items_by_layer=items_by_layer,
        brefs_by_layer={},
        texts=[],
        scope_unit_scale=1.0,
    )
    assert not any(f["code"] == "DB_SCHEDULE_UNEXTRACTED" for f in qa_rep["flags"])
    assert qa_rep["pre_delivery_validation"]["overall_status"] == "PASS"


def test_review_fix_2_system_mixing_catches_db_conflict_and_standalone_fixture_layers() -> None:
    """Finding #2 regression: Check #6 catches unmapped DB-panel CONFLICT circuits and standalone fixture/drop mismatches."""
    from openqto.electrical import extract_electrical_db_circuits
    from openqto.models import ExtractedSchedule

    # Trigger (a): NDB-GF-01 with unmapped CBS circuit 1 Y -> extract_electrical_db_circuits marks CONFLICT -> Check #6 flags it
    sc_conflict = ExtractedSchedule(
        schedule_id="DB_CONFLICT_S1",
        title="NDB-GF-01",
        schedule_type="ELECTRICAL_DB",
        headers=["CIR.", "PHASE", "RCBO 2P (AMPS)", "WIRE SIZE (mm2) CU/PVC", "DESCRIPTION"],
        rows=[
            {"CIR.": "1", "PHASE": "R", "RCBO 2P (AMPS)": "16", "WIRE SIZE (mm2) CU/PVC": "2.5mm2", "DESCRIPTION": "NORMAL OFFICE LIGHTING"},
            {"CIR.": "1", "PHASE": "Y", "RCBO 2P (AMPS)": "16", "WIRE SIZE (mm2) CU/PVC": "2.5mm2", "DESCRIPTION": "CBS EXIT LIGHTING"},
        ],
        bbox=[0.0, 0.0, 10.0, 10.0],
        source_kind="PDF_VECTOR_GRID",
    )
    ckts, _ = extract_electrical_db_circuits(sc_conflict)
    by_c = {c["circuit_no"]: c for c in ckts}
    assert by_c["1 Y"]["system_source"] == "CONFLICT"

    line = LineString([(0.0, 0.0), (10.0, 0.0)])
    qa_a, _, _ = reconcile_plan_vs_db_schedules(
        inspection_dict={
            "intelligence": {
                "schedules": [
                    {
                        "schedule_id": sc_conflict.schedule_id,
                        "title": sc_conflict.title,
                        "schedule_type": "ELECTRICAL_DB",
                        "electrical_circuits": ckts,
                    }
                ]
            }
        },
        dispositions={
            "E-NDB-1R": {
                "status": "MAPPED",
                "discipline": "Electrical",
                "measurement_mode": "electrical_circuit_wire",
                "panel_id": "NDB-GF-01",
                "circuit_no": "1 R",
                "electrical_system": "Normal",
            }
        },
        items_by_layer={"E-NDB-1R": [ExtractedGeomItem("W1", "W1", "E-NDB-1R", "PDF_LINE", "curve_or_line", line, 10.0, 0.0, False)]},
        brefs_by_layer={},
        texts=[],
        scope_unit_scale=1.0,
    )
    chk6_a = next(c for c in qa_a["pre_delivery_validation"]["checks"] if c["check_no"] == 6)
    assert chk6_a["status"] == "ACTION REQUIRED"
    assert any(f["code"] == "SYSTEM_TYPE_MIXING" and f["circuit_no"] == "1 Y" for f in qa_a["flags"])

    # Trigger (b): Standalone fixture/drop layer (no circuit_wire_layers) tagged CBS on Emergency DB circuit EDB-GF-01/1 Y
    fix_g = box(2.0, 2.0, 3.0, 3.0)
    qa_b, _, _ = reconcile_plan_vs_db_schedules(
        inspection_dict={
            "intelligence": {
                "schedules": [
                    {
                        "schedule_id": "EDB_S1",
                        "title": "EDB-GF-01",
                        "schedule_type": "ELECTRICAL_DB",
                        "electrical_circuits": [
                            {
                                "panel_id": "EDB-GF-01",
                                "circuit_no": "1 Y",
                                "conductor_basis": "single_core_wire",
                                "parse_status": "PARSED",
                                "electrical_system": "Emergency",
                                "system_source": "DETERMINISTIC_TAG",
                                "points_count": 1,
                            }
                        ],
                    }
                ]
            }
        },
        dispositions={
            "E-CBS-STANDALONE": {
                "status": "MAPPED",
                "discipline": "Electrical",
                "measurement_mode": "electrical_device_drop",
                "panel_id": "EDB-GF-01",
                "circuit_no": "1 Y",
                "electrical_system": "CBS",
            }
        },
        items_by_layer={"E-CBS-STANDALONE": [ExtractedGeomItem("F1", "F1", "E-CBS-STANDALONE", "PDF_FILL", "closed_poly", fix_g, fix_g.length, fix_g.area, True)]},
        brefs_by_layer={},
        texts=[],
        scope_unit_scale=1.0,
    )
    chk6_b = next(c for c in qa_b["pre_delivery_validation"]["checks"] if c["check_no"] == 6)
    assert chk6_b["status"] == "ACTION REQUIRED"
    assert any(f["code"] == "SYSTEM_TYPE_MIXING" and f["layer_or_class"] == "E-CBS-STANDALONE" for f in qa_b["flags"])


def test_review_fix_3_and_6_luminaire_dimensions_and_bare_mm2_pole_rules() -> None:
    """Findings #3 & #6 regressions: reject dimension/cable misparses and enforce explicit pole/phase evidence for bare mm2."""
    from openqto.electrical import extract_electrical_db_circuits, parse_conductor_spec
    from openqto.models import ExtractedSchedule

    # Finding #3: fixture dimensions, cable specs, and 3D room/mm dims MUST return None
    for hostile in (
        "LED PANEL 600x600x40W",
        "TROFFER 1200 x 300 x 36W",
        "4 x 1 x 2.5mm2",
        "ROOM 3 x 4 x 3 m",
        "3 x 1 x 400 mm",
    ):
        assert parse_compound_luminaire_count(hostile) is None, f"Unexpected parse for {hostile}"
    assert parse_compound_luminaire_count("LED PANEL 600x600 8x40W") == 8
    assert parse_compound_luminaire_count("LIGHT 8 x 1 x 40 + 6 x 1 x 25") == 14
    assert parse_compound_luminaire_count("LED PANEL 600x600x40W 8x40W") == 8

    # Finding #6: bare mm2 without phase or pole evidence MUST quarantine (zero silent core_count=2 guessing)
    unpoled = parse_conductor_spec(
        "16mm2",
        header_hint="WIRE SIZE (mm2) CU/PVC",
        breaker_hint="MCCB 63A",
        phase_hint="",
    )
    assert unpoled["parse_status"] == "UNPARSED_CONDUCTOR_SPEC"
    assert unpoled["core_count"] is None

    # Combined header+row breaker string AND separate row vs header hints MUST let row 3P override header 2P
    combined_3p = parse_conductor_spec(
        "16mm2",
        header_hint="WIRE SIZE (mm2) CU/PVC",
        breaker_hint="RCBO 2P (AMPS) 3P 32A",
        phase_hint="",
    )
    assert combined_3p["parse_status"] == "PARSED"
    assert combined_3p["core_count"] == 3

    sc_poles = ExtractedSchedule(
        schedule_id="DB_POLES",
        title="SMDB-01",
        schedule_type="ELECTRICAL_DB",
        headers=["CIR.", "RCBO 2P (AMPS)", "WIRE SIZE (mm2) CU/PVC", "DESCRIPTION"],
        rows=[
            {"CIR.": "F1", "RCBO 2P (AMPS)": "3P 32A", "WIRE SIZE (mm2) CU/PVC": "10mm2", "DESCRIPTION": "AHU FEEDER"},
            {"CIR.": "F2", "RCBO 2P (AMPS)": "4P 63A", "WIRE SIZE (mm2) CU/PVC": "16mm2", "DESCRIPTION": "SUB-DB FEEDER"},
        ],
        bbox=[0.0, 0.0, 10.0, 10.0],
        source_kind="PDF_VECTOR_GRID",
    )
    p_ckts, p_unp = extract_electrical_db_circuits(sc_poles)
    assert not p_unp
    by_f = {c["circuit_no"]: c for c in p_ckts}
    assert by_f["F1"]["core_count"] == 3
    assert by_f["F2"]["core_count"] == 4


def test_review_fix_4_5_7_excel_formula_injection_unit_autoinsert_and_ar_unresolved(tmp_path: Path) -> None:
    """Findings #4, #5, #7 regressions: neutralize BOQ formula injection, auto-insert unit for mixed-unit provenance, localize AR unresolved rows."""
    from openqto.calculator import _append_unresolved_qa_rows
    from openqto.excel_renderer import render_single_sheet_qto_excel
    from openqto.models import QTOEntityRow, QTOGroupSummary, QTOPlanSection, QTOResult

    # Finding #4: hostile QA flag rendered into BOQ detail sheet with layer_or_class and notes columns
    groups: list[QTOGroupSummary] = []
    rows: list[QTOEntityRow] = []
    qa_hostile = {
        "active": True,
        "flags": [
            {
                "flag_id": "QA_001",
                "code": "UNASSIGNED_SYMBOL",
                "sub_code": "",
                "layer_or_class": "=1+1|bad\u2014x",
                "message": '=HYPERLINK("http://evil")|pipe\u2014dash',
            },
            {
                "flag_id": "QA_002",
                "code": "SYSTEM_TYPE_MIXING",
                "sub_code": "",
                "layer_or_class": "+SUM(A1:A2)",
                "message": "\t@CMD('calc')\r\n-2+3",
            },
        ],
        "pre_delivery_validation": {
            "active": True,
            "gate_mode": "SOFT_GATE",
            "overall_status": "ACTION REQUIRED",
            "passed_checks": 4,
            "failed_checks": 2,
            "total_checks": 6,
            "checks": [
                {"check_no": i, "name_en": f"Check {i}", "name_ar": f"فحص {i}", "defect_count": 1 if i in (1, 6) else 0, "status": "ACTION REQUIRED" if i in (1, 6) else "PASS", "granularity_note": "", "granularity_note_ar": ""}
                for i in range(1, 7)
            ],
        },
    }
    _append_unresolved_qa_rows(
        qa_report=qa_hostile,
        groups=groups,
        ledger_rows=rows,
        row_seq=1,
        group_prefix="P1",
        location_default="Main Level",
    )
    res_inj = QTOResult(
        calculation_id="CALC-INJ",
        source_files=["Hostile.pdf"],
        source_sha256="a" * 64,
        inspection_sha256="b" * 64,
        mom_standard="POMI",
        mom_rules_applied={},
        coding_system="CSI",
        approval_mode="STRICT_EITL",
        unit_scale_to_m=1.0,
        groups=groups,
        ledger_rows=rows,
        quarantined_defects=[],
        excluded_layers=[],
        deferred_layers=[],
        audit_metadata={"electrical_qa_audit": qa_hostile, "pre_delivery_validation": qa_hostile["pre_delivery_validation"]},
    )
    inj_xlsx = tmp_path / "Hostile_Unresolved.xlsx"
    render_single_sheet_qto_excel(
        res_inj,
        inj_xlsx,
        sheet_spec={
            "rtl": False,
            "columns": [
                {"field": "group_title"},
                {"field": "layer_or_class"},
                {"field": "entity_handle_or_id"},
                {"field": "net_qty"},
                {"field": "notes"},
            ],
        },
    )
    wb_inj = openpyxl.load_workbook(str(inj_xlsx), data_only=False)
    ws_boq = wb_inj.worksheets[0]
    hdr_map = {str(ws_boq.cell(3, c).value or ""): c for c in range(1, ws_boq.max_column + 1)}
    for r_i in range(4, ws_boq.max_row + 1):
        for col_name in ("Description", "Layer / IFC Class", "Handle / GlobalId", "Notes"):
            c_idx = hdr_map.get(col_name)
            if not c_idx:
                continue
            cell = ws_boq.cell(r_i, c_idx)
            if cell.value is not None:
                assert cell.data_type == "s", f"Formula injection at R{r_i}C{c_idx}: {cell.value!r} ({cell.data_type})"
                assert "|" not in str(cell.value)
                assert "\u2014" not in str(cell.value)
    if _has_libreoffice():
        _recalc_libreoffice(inj_xlsx)

    # Finding #5: custom sheet_spec omitting `unit` with mixed Measured m (20) and Measured No. (5) MUST NOT double-count!
    g_m_len = QTOGroupSummary("G_LEN", "E1", "Drawn Circuit Wire", "Electrical", "GF", "E-WIRE", "raw_length", "m", 1, 20.0, 0.0, 20.0, "Direct", "EITL", quantity_provenance="Measured")
    r_m_len = QTOEntityRow("R1", "G_LEN", "Drawn Circuit Wire", "E1", "Electrical", "GF", "", "", "E-WIRE", "#1", "PDF_LINE", "raw_length", 1.0, 20.0, 0.0, 0.0, 20.0, 0.0, 20.0, "m", "Direct", "EITL", quantity_provenance="Measured")
    g_m_no = QTOGroupSummary("G_NO", "E2", "Luminaires", "Electrical", "GF", "E-FIX", "entity_count", "No.", 1, 5.0, 0.0, 5.0, "Direct", "EITL", quantity_provenance="Measured")
    r_m_no = QTOEntityRow("R2", "G_NO", "Luminaires", "E2", "Electrical", "GF", "", "", "E-FIX", "#2", "PDF_FILL", "entity_count", 5.0, 0.0, 0.0, 0.0, 5.0, 0.0, 5.0, "No.", "Direct", "EITL", quantity_provenance="Measured")
    pdv_clean = {
        "active": True,
        "gate_mode": "SOFT_GATE",
        "overall_status": "PASS",
        "passed_checks": 6,
        "failed_checks": 0,
        "total_checks": 6,
        "checks": [
            {"check_no": i, "name_en": f"Check {i}", "name_ar": f"فحص {i}", "defect_count": 0, "status": "PASS", "granularity_note": "", "granularity_note_ar": ""}
            for i in range(1, 7)
        ],
    }
    res_mix = QTOResult(
        calculation_id="CALC-MIX-UNIT",
        source_files=["Mix.pdf"],
        source_sha256="a" * 64,
        inspection_sha256="b" * 64,
        mom_standard="POMI",
        mom_rules_applied={},
        coding_system="CSI",
        approval_mode="STRICT_EITL",
        unit_scale_to_m=1.0,
        groups=[g_m_len, g_m_no],
        ledger_rows=[r_m_len, r_m_no],
        quarantined_defects=[],
        excluded_layers=[],
        deferred_layers=[],
        audit_metadata={"pre_delivery_validation": pdv_clean},
    )
    mix_xlsx = tmp_path / "Mix_Unit_NoUnitSpec.xlsx"
    info_mix = render_single_sheet_qto_excel(
        res_mix,
        mix_xlsx,
        sheet_spec={"columns": [{"field": "group_title"}, {"field": "entity_handle_or_id"}, {"field": "net_qty"}]},
    )
    assert "unit" in info_mix["columns_rendered"]
    if _has_libreoffice():
        wb_mv = _recalc_libreoffice(mix_xlsx)
        ws_pv = wb_mv["Pre-Delivery Validation"]
        measured_by_u: dict[str, tuple[int, float]] = {}
        for r_i in range(13, ws_pv.max_row + 1):
            if str(ws_pv.cell(r_i, 1).value or "").strip() == "Measured":
                u_v = str(ws_pv.cell(r_i, 2).value or "").strip()
                measured_by_u[u_v] = (round(float(ws_pv.cell(r_i, 3).value or 0)), float(ws_pv.cell(r_i, 4).value or 0.0))
        assert measured_by_u["m"] == (1, 20.0)
        assert measured_by_u["No."] == (1, 5.0)

    # Finding #7: Arabic RTL unresolved BOQ rows inherit Arabic discipline/location and never split Summary by EN "Electrical"
    ar_groups = [
        QTOGroupSummary("AR_G1", "26 51 01", "كشافات إنارة", "أعمال كهربائية", "الدور الأرضي", "E-FIX", "entity_count", "No.", 1, 4.0, 0.0, 4.0, "قياس مباشر", "EITL", metadata={"electrical_system": "Normal", "electrical_category": "Fixtures / Devices"}, quantity_provenance="Measured"),
    ]
    ar_rows = [
        QTOEntityRow("R1", "AR_G1", "كشافات إنارة", "26 51 01", "أعمال كهربائية", "الدور الأرضي", "", "", "E-FIX", "#1", "PDF_FILL", "entity_count", 4.0, 0.0, 0.0, 0.0, 4.0, 0.0, 4.0, "No.", "قياس مباشر", "EITL", metadata={"electrical_system": "Normal", "electrical_category": "Fixtures / Devices"}, quantity_provenance="Measured"),
    ]
    qa_ar = {
        "active": True,
        "flags": [{"flag_id": "QA_001", "code": "CIRCUIT_POINT_COUNT_MISMATCH", "sub_code": "", "panel_id": "NDB-GF", "circuit_no": "1 R", "layer_or_class": "E-FIX", "message": "Mismatch"}],
    }
    _append_unresolved_qa_rows(
        qa_report=qa_ar,
        groups=ar_groups,
        ledger_rows=ar_rows,
        row_seq=2,
        group_prefix="GF",
        location_default="Main Level",
        mapping={"sheet_spec": {"rtl": True}},
    )
    unres_grp = next(g for g in ar_groups if g.measurement_mode == "unresolved_quarantine")
    assert unres_grp.discipline == "أعمال كهربائية"
    assert unres_grp.location_storey == "الدور الأرضي"
    assert "CIRCUIT_POINT_COUNT_MISMATCH" not in unres_grp.title
    assert "Quarantined Pre-Delivery Audit" not in unres_grp.dimension_source

    # Also verify multi-floor Arabic Summary merges legacy English "Electrical" unresolved groups under "أعمال كهربائية"
    p1 = QTOPlanSection("GF", "الدور الأرضي", "01_الأرضي", groups=ar_groups, ledger_rows=ar_rows)
    legacy_en_unres_g = QTOGroupSummary("F1_U1", "QA_002", "Unresolved - CIRCUIT_POINT_COUNT_MISMATCH (NDB-F1/1 R)", "Electrical", "Main Level", "E-FIX", "unresolved_quarantine", "No.", 1, 0.0, 0.0, 0.0, "Quarantined Pre-Delivery Audit (0.00 guessed)", "Pre-Delivery Validation Soft Gate", metadata={"unresolved": True, "qa_flag_code": "CIRCUIT_POINT_COUNT_MISMATCH", "qa_ref_label": "NDB-F1/1 R"}, quantity_provenance="Unresolved")
    legacy_en_unres_r = QTOEntityRow("R9", "F1_U1", "Unresolved - CIRCUIT_POINT_COUNT_MISMATCH (NDB-F1/1 R)", "QA_002", "Electrical", "Main Level", "", "", "E-FIX", "QA_002", "CIRCUIT_POINT_COUNT_MISMATCH", "unresolved_quarantine", 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, "No.", "Quarantined Pre-Delivery Audit (0.00 guessed)", "Pre-Delivery Validation Soft Gate", metadata={"unresolved": True, "qa_flag_code": "CIRCUIT_POINT_COUNT_MISMATCH", "qa_ref_label": "NDB-F1/1 R"}, quantity_provenance="Unresolved")
    p2 = QTOPlanSection("F1", "الدور الأول", "02_الأول", groups=[legacy_en_unres_g], ledger_rows=[legacy_en_unres_r])
    res_ar_m = QTOResult(
        calculation_id="CALC-AR-UNRES",
        source_files=["AR.pdf"],
        source_sha256="a" * 64,
        inspection_sha256="b" * 64,
        mom_standard="POMI",
        mom_rules_applied={},
        coding_system="CSI",
        approval_mode="STRICT_EITL",
        unit_scale_to_m=1.0,
        groups=p1.groups + p2.groups,
        ledger_rows=p1.ledger_rows + p2.ledger_rows,
        quarantined_defects=[],
        excluded_layers=[],
        deferred_layers=[],
        plan_sections=[p1, p2],
        audit_metadata={"pre_delivery_validation": pdv_clean},
    )
    ar_m_xlsx = tmp_path / "AR_Multi_Unres.xlsx"
    render_single_sheet_qto_excel(res_ar_m, ar_m_xlsx, sheet_spec={"rtl": True})
    wb_am = openpyxl.load_workbook(str(ar_m_xlsx), data_only=False)
    ws_sum = wb_am.worksheets[0]
    sum_vals = [str(ws_sum.cell(r, c).value or "") for r in range(1, ws_sum.max_row + 1) for c in range(1, ws_sum.max_column + 1)]
    assert "Electrical" not in sum_vals
    assert "Main Level" not in sum_vals
    assert not any("CIRCUIT_POINT_COUNT_MISMATCH" in v for v in sum_vals)
    ws_f1 = wb_am["02_الأول"]
    f1_vals = [str(ws_f1.cell(r, c).value or "") for r in range(1, ws_f1.max_row + 1) for c in range(1, ws_f1.max_column + 1)]
    assert "Main Level" not in f1_vals
    assert "Electrical" not in f1_vals
    assert not any("Quarantined Pre-Delivery Audit" in v for v in f1_vals)


def test_review_fix_8_and_9_finish_schedule_row1_and_multiplan_health_and_unextracted_callout(tmp_path: Path) -> None:
    """Findings #8 & #9 regressions: Finish schedule row 1 preserved, multi-plan db_schedule_health aggregated, DB_SCHEDULE_UNEXTRACTED callout positioned."""
    from openqto.calculator import _aggregate_pre_delivery_validation
    from openqto.visualizer import render_electrical_qa_proofs

    # Finding #8: Bordered non-numeric Finish schedule MUST keep Row 1 ("Lobby", "Marble Finish", ...) as data_rows[0]
    xs = [15.0, 55.0, 105.0, 155.0, 205.0]
    ys = [180.0, 168.0, 156.0, 144.0, 132.0]  # 4 rows: 1 header + 3 data rows
    stream: list[str] = ["0 0 0 RG 0.5 w\n"]
    for y in ys:
        stream.append(_pdf_line(xs[0], y, xs[-1], y))
    for x in xs:
        stream.append(_pdf_line(x, ys[-1], x, ys[0]))
    stream.append(_pdf_text(xs[0] + 2.0, ys[0] + 4.0, "FINISH SCHEDULE", size=9.0))
    grid_rows = [
        ["Room", "Floor Finish", "Wall Finish", "Ceiling Material"],
        ["Lobby", "Marble Finish", "Paint Material", "Gypsum Finish"],
        ["Corridor", "Porcelain Tile", "Acrylic Paint", "Acoustic Tile"],
        ["Office", "Carpet Tile", "Emulsion Coat", "Suspended Grid"],
    ]
    for r_i, rv in enumerate(grid_rows):
        cy = 0.5 * (ys[r_i] + ys[r_i + 1]) - 1.5
        for c_i, txt in enumerate(rv):
            stream.append(_pdf_text(xs[c_i] + 2.0, cy, txt, size=7.0))
    fin_pdf = _write_vector_pdf(tmp_path / "Finish_Schedule.pdf", 220.0, 210.0, "".join(stream))
    insp_fin = create_adapter([fin_pdf]).inspect()
    assert len(insp_fin.intelligence.schedules) >= 1
    sc_fin = insp_fin.intelligence.schedules[0]
    assert len(sc_fin.rows) == 3, f"Expected 3 finish data rows, got {len(sc_fin.rows)}: {sc_fin.rows}"
    assert sc_fin.rows[0][sc_fin.headers[0]] == "Lobby"

    # Finding #9a: Multi-plan db_schedule_health aggregates across all active_pdvs (Floor 1=0 + Floor 2=1 -> 1)
    def _mk_pdv(unex: int) -> dict[str, Any]:
        return {
            "active": True,
            "gate_mode": "SOFT_GATE",
            "overall_status": "PASS" if unex == 0 else "ACTION REQUIRED",
            "passed_checks": 6 if unex == 0 else 3,
            "failed_checks": 0 if unex == 0 else 3,
            "total_checks": 6,
            "db_schedule_health": {
                "schedules_found": 1,
                "electrical_db_schedules": 1 if unex == 0 else 0,
                "active_circuits_extracted": 5 if unex == 0 else 0,
                "spare_circuits_extracted": 2 if unex == 0 else 0,
                "unextracted_db_schedules": unex,
            },
            "self_contained_emergency_permitted_count": 0,
            "checks": [
                {"check_no": i, "check_id": f"C{i}", "defect_count": unex if i in (2, 3, 5) else 0, "status": "ACTION REQUIRED" if (unex and i in (2, 3, 5)) else "PASS"}
                for i in range(1, 7)
            ],
        }

    agg = _aggregate_pre_delivery_validation(
        [{"pre_delivery_validation": _mk_pdv(0)}, {"pre_delivery_validation": _mk_pdv(1)}],
        {"Measured": {"groups": 1, "rows": 1}, "Calculated": {"groups": 0, "rows": 0}, "Estimated": {"groups": 0, "rows": 0}, "Unresolved": {"groups": 1, "rows": 1}},
    )
    assert agg["overall_status"] == "ACTION REQUIRED"
    assert agg["db_schedule_health"]["unextracted_db_schedules"] == 1
    assert agg["db_schedule_health"]["schedules_found"] == 2
    assert agg["db_schedule_health"]["active_circuits_extracted"] == 5

    # Finding #9b: DB_SCHEDULE_UNEXTRACTED carries fallback position_raw so visualizer renders its callout box
    line = LineString([(10.0, 10.0), (50.0, 10.0)])
    it_w = ExtractedGeomItem("W1", "W1", "E-LTG-WIRE", "PDF_LINE", "curve_or_line", line, 40.0, 0.0, False)
    qa_unex, qa_geoms, _ = reconcile_plan_vs_db_schedules(
        inspection_dict={
            "reference_files": [{"ref_id": "REF_1", "file_name": "DB_Load_Schedule.pdf", "schedules_count": 1}],
            "intelligence": {"schedules": []},
        },
        dispositions={"E-LTG-WIRE": {"status": "MAPPED", "discipline": "Electrical", "measurement_mode": "raw_length", "panel_id": "DB-1", "circuit_no": "1 R"}},
        items_by_layer={"E-LTG-WIRE": [it_w]},
        brefs_by_layer={},
        texts=[],
        scope_unit_scale=1.0,
        mapping={"electrical_qa_audit": True},
    )
    unex_flag = next(f for f in qa_unex["flags"] if f["code"] == "DB_SCHEDULE_UNEXTRACTED")
    assert isinstance(unex_flag["position_raw"], list) and len(unex_flag["position_raw"]) == 2
    proof_out = tmp_path / "qa_unex_proofs"
    render_electrical_qa_proofs(
        all_items=[it_w],
        qa_report=qa_unex,
        flag_geoms_by_id=qa_geoms,
        unit_scale_to_m=1.0,
        out_dir=proof_out,
    )
    unex_png = proof_out / "proof_qa_db_schedule_unextracted.png"
    assert unex_png.exists() and unex_png.stat().st_size > 2000
    arr = np.array(Image.open(str(unex_png)).convert("RGB"))
    # Verify non-white rendered ink pixels including colored callout/marker pixels
    assert int(np.sum(np.any(arr < 245, axis=-1))) > 500


def test_qa_fix_floorplan_grid_not_swallowed_as_schedule_and_ar_qa_details_localized(tmp_path: Path) -> None:
    """QA Tester regressions: (a) floor-plan walls + dim chains MUST NOT collapse into a spurious GENERIC schedule; (b) Arabic QA Flags Details column localized without English prose."""
    from openqto.excel_renderer import render_single_sheet_qto_excel
    from openqto.models import QTOEntityRow, QTOGroupSummary, QTOResult

    # (a) Synthetic townhouse floor plan (100 mm wide x 200 mm tall) with closely spaced dimension bands at top & bottom,
    # a 140 mm empty room interior (>60 mm), and short interior partition walls (<45% of total height).
    stream: list[str] = ["0 0 0 RG 0.4 w\n"]
    x0, x1 = 40.0, 140.0
    # Top and bottom horizontal dimension/wall lines creating a 140 mm room bay in the middle
    for y in (20.0, 28.0, 36.0, 176.0, 184.0, 192.0):
        stream.append(_pdf_line(x0, y, x1, y))
    # Outer left/right walls + short interior partitions (35% of height, < 45%)
    stream.append(_pdf_line(x0, 20.0, x0, 192.0))
    stream.append(_pdf_line(x1, 20.0, x1, 192.0))
    stream.append(_pdf_line(75.0, 20.0, 75.0, 80.0))
    stream.append(_pdf_line(105.0, 132.0, 105.0, 192.0))
    # Dimension texts & room label inside the plan
    stream.append(_pdf_text(82.0, 187.0, "4800", size=7.5))
    stream.append(_pdf_text(82.0, 23.0, "4800", size=7.5))
    stream.append(_pdf_text(78.0, 105.0, "LIVING ROOM 42 m2", size=8.0))
    plan_pdf = _write_vector_pdf(tmp_path / "FloorPlan_Grid_Guard.pdf", 210.0, 230.0, "".join(stream))
    insp = create_adapter([plan_pdf]).inspect()
    # MUST NOT misclassify the floor plan as a GENERIC schedule table!
    assert len(insp.intelligence.schedules) == 0, f"Spurious schedule created on floor plan: {insp.intelligence.schedules}"

    # (b) Arabic RTL QA Flags 'التفاصيل' column renders crisp Arabic details (zero English QA prose) while escaping hostile payloads
    g1 = QTOGroupSummary("G1", "26 51 01", "كشافات إنارة", "أعمال كهربائية", "الدور الأرضي", "E-FIX", "entity_count", "No.", 1, 4.0, 0.0, 4.0, "قياس مباشر", "EITL", quantity_provenance="Measured")
    r1 = QTOEntityRow("R1", "G1", "كشافات إنارة", "26 51 01", "أعمال كهربائية", "الدور الأرضي", "", "", "E-FIX", "#1", "PDF_FILL", "entity_count", 4.0, 0.0, 0.0, 0.0, 4.0, 0.0, 4.0, "No.", "قياس مباشر", "EITL", quantity_provenance="Measured")
    qa_ar = {
        "active": True,
        "flags": [
            {"flag_id": "QA_001", "code": "CIRCUIT_POINT_COUNT_MISMATCH", "sub_code": "", "panel_id": "NDB-GF", "circuit_no": "1 R", "plan_count": 3, "schedule_count": 5, "message": "Circuit 'NDB-GF/1 R' has 3 discrete point(s) on plan vs 5 point(s) in DB schedule."},
            {"flag_id": "QA_002", "code": "INCOMPLETE_OR_ESTIMATED_ROUTE", "sub_code": "HOMERUN_NOT_DRAWN", "panel_id": "NDB-GF", "circuit_no": "1 R", "message": "HOMERUN_NOT_DRAWN on circuit 'NDB-GF/1 R'. 0.00 m added to measured quantities."},
            {"flag_id": "QA_003", "code": "UNLINKED_CIRCUIT_TO_DB", "sub_code": "", "layer_or_class": "E-UNLINKED", "message": "Mapped electrical circuit layer 'E-UNLINKED' has no parent DB panel or circuit binding."},
            {"flag_id": "QA_004", "code": "SYSTEM_TYPE_MIXING", "sub_code": "", "panel_id": "NDB-GF", "circuit_no": "1 R", "electrical_system": "CBS", "layer_or_class": "E-CBS", "message": "SYSTEM_TYPE_MIXING: fixture/device layer 'E-CBS' (CBS) is cross-connected onto Normal circuit."},
        ],
    }
    res_ar = QTOResult(
        calculation_id="CALC-AR-QA",
        source_files=["AR_Plan.pdf"],
        source_sha256="a" * 64,
        inspection_sha256="b" * 64,
        mom_standard="POMI",
        mom_rules_applied={},
        coding_system="CSI",
        approval_mode="STRICT_EITL",
        unit_scale_to_m=1.0,
        groups=[g1],
        ledger_rows=[r1],
        quarantined_defects=[],
        excluded_layers=[],
        deferred_layers=[],
        audit_metadata={"electrical_qa_audit": qa_ar},
    )
    ar_qa_xlsx = tmp_path / "AR_QA_Localized.xlsx"
    render_single_sheet_qto_excel(res_ar, ar_qa_xlsx, sheet_spec={"rtl": True})
    wb = openpyxl.load_workbook(str(ar_qa_xlsx), data_only=False)
    ws = wb.worksheets[0]
    qa_details: list[str] = []
    for r_i in range(1, ws.max_row + 1):
        if str(ws.cell(r_i, 1).value or "").startswith("QA_"):
            qa_details.append(str(ws.cell(r_i, 5).value or ""))
    assert len(qa_details) == 4
    for d_txt in qa_details:
        assert any("\u0600" <= ch <= "\u06FF" for ch in d_txt), f"Expected Arabic QA detail, got: {d_txt!r}"
        for banned_en in ("discrete point(s)", "HOMERUN_NOT_DRAWN on circuit", "has no parent DB", "is cross-connected"):
            assert banned_en not in d_txt



