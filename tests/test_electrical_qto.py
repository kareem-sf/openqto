"""Comprehensive Phase 1 MVP tests for 2D Electrical Vertical Drops, Section Risers, Native ACAD_TABLE & DB Wire-Core Expansion (v0.0.6)."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import ezdxf
import numpy as np
import openpyxl
import pytest
from ezdxf.entities import factory as ez_factory
from ezdxf.lldxf.extendedtags import ExtendedTags
from ezdxf.lldxf.tags import Tags
from ezdxf.lldxf.types import DXFTag, DXFVertex
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from openqto.adapters import DXFAdapter, create_adapter
from openqto.calculator import compute_inspection_hash, run_calculation, validate_mapping_contract
from openqto.cli import main as cli_main
from openqto.electrical import attach_reference_inspections, parse_conductor_spec
from openqto.models import EITLGateError

MM_TO_PT = 72.0 / 25.4


def _add_native_acad_table_r2007(
    doc: ezdxf.document.Drawing,
    rows_grid: list[list[str]],
    *,
    insert: tuple[float, float] = (0.0, 100.0),
    col_width: float = 15.0,
    row_height: float = 4.0,
    merged_title_row: bool = True,
) -> None:
    """Appends an authentic unexploded DXF R2007+ ACAD_TABLE entity into Model Space."""
    nrows = len(rows_grid)
    ncols = len(rows_grid[0])
    handle = doc.entitydb.next_handle()
    tags = Tags(
        [
            DXFTag(0, "ACAD_TABLE"),
            DXFTag(5, handle),
            DXFTag(100, "AcDbEntity"),
            DXFTag(8, "E-SCHED"),
            DXFTag(100, "AcDbBlockReference"),
            DXFTag(2, "*T1"),
            DXFVertex(10, (insert[0], insert[1], 0.0)),
            DXFTag(100, "AcDbTable"),
            DXFTag(280, 0),
            DXFTag(91, nrows),
            DXFTag(92, ncols),
        ]
    )
    for _ in range(nrows):
        tags.append(DXFTag(141, row_height))
    for _ in range(ncols):
        tags.append(DXFTag(142, col_width))

    for r_i, row_vals in enumerate(rows_grid):
        for c_i, val in enumerate(row_vals):
            is_merged = 1 if (merged_title_row and r_i == 0 and c_i > 0) else 0
            tags.append(DXFTag(171, 1))
            tags.append(DXFTag(172, 0))
            tags.append(DXFTag(173, is_merged))
            tags.append(DXFTag(301, "CELL_VALUE"))
            if val:
                tags.append(DXFTag(90, 4))
                tags.append(DXFTag(302, val))
            else:
                tags.append(DXFTag(90, 0))
            tags.append(DXFTag(304, "ACVALUE_END"))

    ent = ez_factory.load(ExtendedTags(tags), doc)
    ez_factory.bind(ent, doc)
    doc.modelspace().add_entity(ent)


def _add_native_acad_table_r2004(
    doc: ezdxf.document.Drawing,
    rows_grid: list[list[str]],
    *,
    insert: tuple[float, float] = (0.0, 50.0),
) -> None:
    """Appends a DXF R2004-style ACAD_TABLE entity (group codes 171 + 1/2 text chunks)."""
    nrows = len(rows_grid)
    ncols = len(rows_grid[0])
    handle = doc.entitydb.next_handle()
    tags = Tags(
        [
            DXFTag(0, "ACAD_TABLE"),
            DXFTag(5, handle),
            DXFTag(100, "AcDbEntity"),
            DXFTag(8, "E-SCHED-AR"),
            DXFTag(100, "AcDbBlockReference"),
            DXFTag(2, "*T2"),
            DXFVertex(10, (insert[0], insert[1], 0.0)),
            DXFTag(100, "AcDbTable"),
            DXFTag(91, nrows),
            DXFTag(92, ncols),
        ]
    )
    for _ in range(nrows):
        tags.append(DXFTag(141, 4.0))
    for _ in range(ncols):
        tags.append(DXFTag(142, 12.0))
    for row_vals in rows_grid:
        for val in row_vals:
            tags.append(DXFTag(171, 1))
            tags.append(DXFTag(173, 0))
            if val:
                tags.append(DXFTag(1, val))
    ent = ez_factory.load(ExtendedTags(tags), doc)
    ez_factory.bind(ent, doc)
    doc.modelspace().add_entity(ent)


def _build_pdf_db_schedule(out_pdf: Path) -> Path:
    """Creates a clean bordered vector PDF electrical DB schedule for multi-file --ref testing."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=297.0 * MM_TO_PT, height=210.0 * MM_TO_PT)
    font_dict = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font_dict)
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})})

    def _m(v: float) -> str:
        return f"{v * MM_TO_PT:.3f}"

    def _line(x1: float, y1: float, x2: float, y2: float) -> str:
        return f"{_m(x1)} {_m(y1)} m {_m(x2)} {_m(y2)} l S\n"

    def _txt(x: float, y: float, s: str, sz_pt: float = 8.0) -> str:
        esc = s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        return f"BT /F1 {sz_pt:.1f} Tf {_m(x)} {_m(y)} Td ({esc}) Tj ET\n"

    xs = [20.0, 50.0, 85.0, 175.0, 225.0]
    ys = [170.0, 160.0, 150.0, 140.0, 130.0]
    ops = ["q 0 0 0 RG 0.6 w\n"]
    for y in ys:
        ops.append(_line(xs[0], y, xs[-1], y))
    for x in xs:
        ops.append(_line(x, ys[-1], x, ys[0]))
    ops.append(_txt(22.0, 174.0, "DISTRIBUTION BOARD SCHEDULE - DB-PDF-01", 10.0))
    table_rows = [
        ["Circuit", "Breaker", "Cable / Wire Spec", "Conduit"],
        ["L10", "10A MCB", "3x1C 2.5mm2 + 1x2.5mm2 CPC", "20mm PVC"],
        ["F10", "63A MCCB", "4C x 16mm2 XLPE/SWA/PVC", "Cable Tray"],
        ["P10", "20A MCB", "3x2.5mm2", ""],
    ]
    for r_i, rv in enumerate(table_rows):
        ty = ys[r_i] - 6.5
        for c_i, cell in enumerate(rv):
            if cell:
                ops.append(_txt(xs[c_i] + 2.0, ty, cell, 7.5))
    ops.append("Q\n")
    stream = DecodedStreamObject()
    stream.set_data("".join(ops).encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    with out_pdf.open("wb") as f:
        writer.write(f)
    return out_pdf


def _build_calibrated_electrical_packet(base_dir: Path) -> dict[str, Path]:
    """Builds a calibrated 3-file electrical tender packet (Plan DXF + Section DXF + Native ACAD_TABLE DB Schedule DXF)."""
    # 1. Primary 2D Electrical Plan (Meters, $INSUNITS = 6)
    plan_path = base_dir / "01_GF_Electrical_Plan.dxf"
    doc_p = ezdxf.new("R2018")
    doc_p.header["$INSUNITS"] = 6  # Meters
    msp_p = doc_p.modelspace()

    # Architectural room outline for clean visual proof context (20m x 12m)
    msp_p.add_lwpolyline([(0, 0), (20, 0), (20, 12), (0, 12)], close=True, dxfattribs={"layer": "A-WALL"})
    msp_p.add_text("GROUND FLOOR ELECTRICAL PLAN", dxfattribs={"layer": "E-ANNO", "height": 0.4}).set_placement((2.0, 13.0))
    msp_p.add_text("ROUTING = 3.20m", dxfattribs={"layer": "E-ANNO", "height": 0.25}).set_placement((2.0, 12.4))
    msp_p.add_text("MH = 1.20m (SWITCHES)", dxfattribs={"layer": "E-ANNO", "height": 0.25}).set_placement((7.0, 12.4))
    msp_p.add_text("MH = 0.40m (SOCKETS)", dxfattribs={"layer": "E-ANNO", "height": 0.25}).set_placement((13.0, 12.4))

    # Block definitions with ATTRIB tags
    for bname, r in (("SW_1G", 0.25), ("SOCK_DUP", 0.25), ("RISER_SMDB", 0.40)):
        blk = doc_p.blocks.new(name=bname)
        blk.add_circle((0, 0), r)

    # Layer E-LTG-WIRE: 2 drawn lighting circuit runs -> 12.500 m + 12.500 m = 25.000 m
    msp_p.add_lwpolyline([(1.0, 9.0), (13.5, 9.0)], dxfattribs={"layer": "E-LTG-WIRE"})
    msp_p.add_lwpolyline([(1.0, 6.0), (13.5, 6.0)], dxfattribs={"layer": "E-LTG-WIRE"})

    # Layer E-LTG-SW: 4 lighting switches with ATTRIB tags
    for idx, sx in enumerate((3.0, 7.0, 11.0, 15.0), start=1):
        ins = msp_p.add_blockref("SW_1G", (sx, 9.0), dxfattribs={"layer": "E-LTG-SW"})
        ins.add_attrib("CIRCUIT", "L1", insert=(sx, 9.3), dxfattribs={"layer": "E-ANNO", "height": 0.15})
        ins.add_attrib("PANEL", "DB-GF-01", insert=(sx, 9.6), dxfattribs={"layer": "E-ANNO", "height": 0.15})
        ins.add_attrib("TAG", f"SW-{idx}", insert=(sx, 9.9), dxfattribs={"layer": "E-ANNO", "height": 0.15})

    # Layer E-PWR-WIRE: 1 drawn power circuit run -> 18.0 m + 12.0 m = 30.000 m
    msp_p.add_lwpolyline([(1.0, 2.0), (19.0, 2.0), (19.0, 14.0 - 2.0)], dxfattribs={"layer": "E-PWR-WIRE"})
    # Make exact 30.000 m: (1,2)->(19,2) is 18.0 m, (19,2)->(19,12) is 10.0 m -> total 28.0 m; adjust to (1,1)->(19,1)->(19,11) + (19,11)->(17,11) = 30.000 m!
    doc_p.modelspace().delete_entity(list(msp_p.query('LWPOLYLINE[layer=="E-PWR-WIRE"]'))[-1])
    msp_p.add_lwpolyline([(1.0, 1.0), (19.0, 1.0), (19.0, 11.0), (17.0, 11.0)], dxfattribs={"layer": "E-PWR-WIRE"})

    # Layer E-PWR-SOCK: 6 duplex power sockets
    for sx in (2.0, 5.0, 8.0, 11.0, 14.0, 17.0):
        ins = msp_p.add_blockref("SOCK_DUP", (sx, 1.0), dxfattribs={"layer": "E-PWR-SOCK"})
        ins.add_attrib("CIRCUIT", "P1", insert=(sx, 1.3), dxfattribs={"layer": "E-ANNO", "height": 0.15})
        ins.add_attrib("PANEL", "DB-GF-01", insert=(sx, 1.6), dxfattribs={"layer": "E-ANNO", "height": 0.15})

    # Layer E-FDR-CABLE: 1 drawn sub-main feeder run -> 18.000 m
    msp_p.add_lwpolyline([(0.5, 4.0), (18.5, 4.0)], dxfattribs={"layer": "E-FDR-CABLE"})

    # Layer E-RISER: 1 multi-floor riser shaft block (MSB -> SMDB)
    r_ins = msp_p.add_blockref("RISER_SMDB", (18.5, 4.0), dxfattribs={"layer": "E-RISER"})
    r_ins.add_attrib("FEEDER", "F1", insert=(18.5, 4.5), dxfattribs={"layer": "E-ANNO", "height": 0.15})
    r_ins.add_attrib("ROUTE", "MSB-01 TO SMDB-02", insert=(18.5, 4.8), dxfattribs={"layer": "E-ANNO", "height": 0.15})

    doc_p.saveas(str(plan_path))

    # 2. Separate Building Section File (--ref) in an unrelated coordinate space (X=1000..1040)
    section_path = base_dir / "02_Building_Section_AA.dxf"
    doc_s = ezdxf.new("R2018")
    doc_s.header["$INSUNITS"] = 6
    msp_s = doc_s.modelspace()
    msp_s.add_lwpolyline([(1000.0, 0.0), (1040.0, 0.0), (1040.0, 7.0), (1000.0, 7.0)], close=True, dxfattribs={"layer": "SEC-OUTLINE"})
    msp_s.add_text("BUILDING SECTION A-A", dxfattribs={"layer": "SEC-ANNO", "height": 0.5}).set_placement((1010.0, 8.5))
    msp_s.add_text("FFL +0.00", dxfattribs={"layer": "SEC-LEVELS", "height": 0.3}).set_placement((1002.0, 0.1))
    msp_s.add_text("FFL +3.60", dxfattribs={"layer": "SEC-LEVELS", "height": 0.3}).set_placement((1002.0, 3.7))
    msp_s.add_text("FFL +7.00", dxfattribs={"layer": "SEC-LEVELS", "height": 0.3}).set_placement((1002.0, 7.1))
    doc_s.saveas(str(section_path))

    # 3. Separate Native ACAD_TABLE Electrical DB Schedule (--ref) in another coordinate space (X=5000..5100)
    sched_path = base_dir / "03_DB_GF_01_Schedule.dxf"
    doc_db = ezdxf.new("R2018")
    doc_db.header["$INSUNITS"] = 6
    _add_native_acad_table_r2007(
        doc_db,
        [
            ["{\\fArial|b1;DISTRIBUTION BOARD SCHEDULE - DB-GF-01}", "", "", "", ""],
            ["Circuit No", "Description", "Breaker", "Cable / Wire Spec", "Conduit"],
            ["L1", "Ground Floor Lighting", "10A MCB", "3x1C 2.5mm2 + 1x2.5mm2 CPC", "20mm PVC"],
            ["P1", "Duplex Power Sockets", "20A MCB", "2x1C 4mm2 + 1x4mm2 CPC", "25mm PVC"],
            ["F1", "Sub-Main Feeder MSB-SMDB", "63A MCCB", "4C x 16mm2 XLPE/SWA/PVC + 1x16mm2 CPC", "Cable Tray"],
            ["P2", "Ambiguous Kitchen Circuit", "20A MCB", "3x2.5mm2", ""],
            ["SP1", "Spare Way", "16A MCB", "SPARE", ""],
        ],
        insert=(5000.0, 5000.0),
    )
    doc_db.saveas(str(sched_path))

    return {"plan": plan_path, "section": section_path, "schedule": sched_path}


def _has_libreoffice() -> bool:
    return bool(shutil.which("libreoffice") or shutil.which("soffice"))


def _recalc_libreoffice(xlsx_path: Path) -> openpyxl.Workbook:
    lo = shutil.which("libreoffice") or shutil.which("soffice")
    assert lo, "LibreOffice must be installed to verify live Excel recalculation"
    with tempfile.TemporaryDirectory(prefix="openqto_elec_lo_") as tmpd:
        proc = subprocess.run(
            [lo, "--headless", "--convert-to", "xlsx", "--outdir", tmpd, str(xlsx_path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        recalc_p = Path(tmpd) / xlsx_path.name
        assert proc.returncode == 0 and recalc_p.exists(), f"LibreOffice failed: {proc.stderr}"
        wb = openpyxl.load_workbook(str(recalc_p), data_only=True)
        # Check zero formula errors across all visible sheets
        err_tokens = ("#REF!", "#VALUE!", "#NAME?", "#DIV/0!", "#N/A", "Err:")
        errors: list[str] = []
        for ws in wb.worksheets:
            if ws.sheet_state != "visible":
                continue
            for r_idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
                for c_idx, val in enumerate(row, start=1):
                    if isinstance(val, str) and any(tok in val for tok in err_tokens):
                        errors.append(f"{ws.title}!R{r_idx}C{c_idx}={val}")
        assert not errors, f"LibreOffice formula errors detected: {errors}"
        return wb


def test_conductor_spec_classifier_english_arabic_and_quarantine() -> None:
    # Unambiguous single-core conduit wiring
    s1 = parse_conductor_spec("3x1C 2.5mm2 + 1x2.5mm2 CPC", conduit_hint="20mm PVC")
    assert s1["conductor_basis"] == "single_core_wire"
    assert s1["core_count"] == 3 and s1["core_size_mm2"] == 2.5
    assert s1["cpc_core_count"] == 1 and s1["cpc_size_mm2"] == 2.5 and s1["cpc_spec"] == "1x2.5mm2"
    assert s1["conduit_size"] == "20mm PVC"

    s2 = parse_conductor_spec("2x(1x4mm2) + 1x4mm2 E in 25mm EMT conduit")
    assert s2["conductor_basis"] == "single_core_wire"
    assert s2["core_count"] == 2 and s2["core_size_mm2"] == 4.0 and s2["cpc_core_count"] == 1
    assert "25mm" in s2["conduit_size"]

    s3 = parse_conductor_spec("3x2.5mm2 PVC wires in 20mm PVC conduit")
    assert s3["conductor_basis"] == "single_core_wire"
    assert s3["core_count"] == 3 and s3["core_size_mm2"] == 2.5

    s4 = parse_conductor_spec("أسلاك مفردة ٣×٢.٥ مم٢ + ١×٢.٥ مم٢ أرضي داخل ماسورة ٢٠ مم")
    assert s4["conductor_basis"] == "single_core_wire"
    assert s4["core_count"] == 3 and s4["core_size_mm2"] == 2.5 and s4["cpc_core_count"] == 1

    # Unambiguous multi-core cables (never multiplied by core count!)
    m1 = parse_conductor_spec("4C x 16mm2 XLPE/SWA/PVC + 1C x 16mm2 ECC")
    assert m1["conductor_basis"] == "multicore_cable"
    assert m1["core_count"] == 4 and m1["core_size_mm2"] == 16.0
    assert m1["cpc_core_count"] == 1 and m1["cpc_size_mm2"] == 16.0

    m2 = parse_conductor_spec("3x70 + 1x35 mm2 XLPE/SWA/PVC + 1x35mm2 CPC")
    assert m2["conductor_basis"] == "multicore_cable"
    assert m2["core_count"] == 4 and m2["core_size_mm2"] == 70.0 and m2["cpc_core_count"] == 1

    m3 = parse_conductor_spec("كابل مسلح ٤×٧٠ مم٢ + ١×٣٥ مم٢ أرضي")
    assert m3["conductor_basis"] == "multicore_cable"
    assert m3["core_count"] == 4 and m3["core_size_mm2"] == 70.0 and m3["cpc_core_count"] == 1

    # CPC without explicit "1x" multiplier (inline and separate CPC column hint) must NEVER digit-split sizes!
    c1 = parse_conductor_spec("4C x 70mm2 XLPE/SWA/PVC + 35mm2 CPC")
    assert c1["conductor_basis"] == "multicore_cable"
    assert c1["cpc_core_count"] == 1 and c1["cpc_size_mm2"] == 35.0 and c1["cpc_spec"] == "1x35mm2"

    c2 = parse_conductor_spec("3x1C 2.5mm2 + 16mm2 CPC")
    assert c2["conductor_basis"] == "single_core_wire"
    assert c2["cpc_core_count"] == 1 and c2["cpc_size_mm2"] == 16.0 and c2["cpc_spec"] == "1x16mm2"

    c3 = parse_conductor_spec("3x1C 2.5mm2 + 2.5mm2 CPC")
    assert c3["conductor_basis"] == "single_core_wire"
    assert c3["cpc_core_count"] == 1 and c3["cpc_size_mm2"] == 2.5 and c3["cpc_spec"] == "1x2.5mm2"

    c4 = parse_conductor_spec("4C x 70mm2 XLPE/SWA/PVC", cpc_hint="25mm2")
    assert c4["conductor_basis"] == "multicore_cable"
    assert c4["cpc_core_count"] == 1 and c4["cpc_size_mm2"] == 25.0 and c4["cpc_spec"] == "1x25mm2"

    # Spare way cleanly separated
    sp = parse_conductor_spec("SPARE")
    assert sp["parse_status"] == "SPARE" and sp["conductor_basis"] == "SPARE"

    # Ambiguous / conflicting / placeholder / parallel multi-run / compound reduced-neutral single-core specs strictly quarantined
    for bad in (
        "3x2.5mm2",
        "2.5mm2",
        "4x",
        "TBD",
        "See Spec",
        "3x1C 2.5mm2 XLPE/SWA",
        "2x(4C x 185mm2 XLPE/SWA)",
        "2x(4x240mm2) XLPE/SWA/PVC",
        "2x(4x185mm2 XLPE/SWA/PVC)",
        "3x1C 70mm2 + 1x1C 35mm2 N + 1x35mm2 E",
        "3x1C 70mm2 + 1x1C 35mm2",
        "3x1C 2.5mm2 / 4C x 16mm2",
        "",
    ):
        res = parse_conductor_spec(bad)
        assert res["parse_status"] == "UNPARSED_CONDUCTOR_SPEC", f"Expected quarantine for {bad!r}, got {res}"
        assert res["conductor_basis"] == "UNPARSED_CONDUCTOR_SPEC"


def test_native_acad_table_r2007_r2004_merged_headers_and_arabic_rtl(tmp_path: Path) -> None:
    dxf_p = tmp_path / "acad_tables_mixed.dxf"
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 6
    _add_native_acad_table_r2007(
        doc,
        [
            ["{\\fArial|b1;PANEL SCHEDULE - DB-LP-01}", "", "", ""],
            ["Circuit", "Cable Spec", "Conduit", "Remarks"],
            ["L1", "3x1C 2.5mm2 + 1x2.5mm2 CPC", "20mm PVC", ""],
            ["F1", "4C x 25mm2 XLPE/SWA/PVC", "", "Main Feeder"],
            ["X1", "3x2.5mm2", "", "Ambiguous spec"],
        ],
        insert=(0.0, 100.0),
    )
    _add_native_acad_table_r2004(
        doc,
        [
            ["جدول لوحة توزيع DB-AR-01", "", ""],
            ["رقم الدائرة", "توصيف الكابل", "ماسورة"],
            ["د1", "أسلاك مفردة ٣×٢.٥ مم٢ + ١×٢.٥ مم٢ أرضي", "٢٠ مم"],
            ["م1", "كابل مسلح ٤×١٦ مم٢", "مجرى"],
        ],
        insert=(0.0, 40.0),
    )
    doc.saveas(str(dxf_p))

    adapter = create_adapter([dxf_p])
    assert isinstance(adapter, DXFAdapter)
    insp = adapter.inspect().to_dict()

    acad_scheds = [s for s in insp["intelligence"]["schedules"] if s["source_kind"] == "ACAD_TABLE"]
    assert len(acad_scheds) == 2
    assert all(s["schedule_type"] == "ELECTRICAL_DB" for s in acad_scheds)

    en_sched = acad_scheds[0]
    assert "DB-LP-01" in en_sched["title"]
    ckts_en = {c["circuit_no"]: c for c in en_sched["electrical_circuits"]}
    assert ckts_en["L1"]["conductor_basis"] == "single_core_wire"
    assert ckts_en["L1"]["core_count"] == 3 and ckts_en["L1"]["cpc_core_count"] == 1
    assert ckts_en["L1"]["conduit_size"] == "20mm PVC"
    assert ckts_en["F1"]["conductor_basis"] == "multicore_cable"
    assert ckts_en["F1"]["conduit_size"] == ""  # Empty cell did NOT shift 'Main Feeder' into Conduit!
    assert ckts_en["X1"]["parse_status"] == "UNPARSED_CONDUCTOR_SPEC"
    assert len(en_sched["unparsed_rows"]) == 1

    ar_sched = acad_scheds[1]
    ckts_ar = {c["circuit_no"]: c for c in ar_sched["electrical_circuits"]}
    assert ckts_ar["د1"]["conductor_basis"] == "single_core_wire"
    assert ckts_ar["د1"]["core_count"] == 3 and ckts_ar["د1"]["cpc_core_count"] == 1
    assert ckts_ar["م1"]["conductor_basis"] == "multicore_cable"

    assert any(d["code"] == "UNPARSED_CONDUCTOR_SPEC" and d["metrics"]["circuit_no"] == "X1" for d in insp["defects"])


def test_multifile_ref_inspection_no_coordinate_collision_and_block_attribs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pkt = _build_calibrated_electrical_packet(tmp_path)
    pdf_sched = _build_pdf_db_schedule(tmp_path / "04_DB_PDF_Schedule.pdf")
    insp_out = tmp_path / "inspection.json"

    rc = cli_main(
        [
            "inspect",
            str(pkt["plan"]),
            "--ref",
            str(pkt["section"]),
            "--ref",
            str(pkt["schedule"]),
            "--ref",
            str(pdf_sched),
            "-o",
            str(insp_out),
        ]
    )
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["reference_files_count"] == 3

    insp = json.loads(insp_out.read_text(encoding="utf-8"))
    # Primary extents and layers must NEVER merge coordinates from section (X=1000) or schedule (X=5000)
    assert insp["extents_bbox"][2] < 100.0
    layer_names = {lp["name"] for lp in insp["layers_or_classes"]}
    assert "SEC-OUTLINE" not in layer_names
    assert "E-SCHED" not in layer_names

    # SHA-256 provenance recorded for every --ref file
    assert len(insp["reference_files"]) == 3
    assert all(len(rf["sha256"]) == 64 for rf in insp["reference_files"])

    # Verified section deltas & native ACAD_TABLE + PDF DB schedules extracted cleanly
    deltas = [d["delta"] for d in insp["intelligence"]["inferred_level_deltas"]]
    assert any(abs(d - 3.60) < 1e-3 for d in deltas)
    assert any(abs(d - 3.40) < 1e-3 for d in deltas)
    sched_ids = {s["schedule_id"] for s in insp["intelligence"]["schedules"]}
    assert "REF_2_ACAD_TABLE_1" in sched_ids
    assert any(sid.startswith("REF_3_PDF_SCHED_") for sid in sched_ids)

    # CAD block ATTRIB tags exposed in inspection.json
    blk_attrs = insp["intelligence"]["block_attributes"]
    assert len(blk_attrs) == 11  # 4 SW_1G + 6 SOCK_DUP + 1 RISER_SMDB
    assert any(b["block_name"] == "SW_1G" and b["attributes"].get("CIRCUIT") == "L1" for b in blk_attrs)
    sw_prof = next(lp for lp in insp["layers_or_classes"] if lp["name"] == "E-LTG-SW")
    assert "SW_1G" in sw_prof["block_attribute_samples"]
    assert sw_prof["block_attribute_samples"]["SW_1G"][0]["PANEL"] == "DB-GF-01"

    # Ambiguous circuits P2 (CAD) and P10 (PDF) quarantined as UNPARSED_CONDUCTOR_SPEC
    unparsed_ckts = {d["metrics"]["circuit_no"] for d in insp["defects"] if d["code"] == "UNPARSED_CONDUCTOR_SPEC"}
    assert {"P2", "P10"} <= unparsed_ckts


def _valid_electrical_mapping(insp: dict[str, Any], *, include_tail: bool = False) -> dict[str, Any]:
    disps: dict[str, Any] = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
    disps["E-LTG-SW"] = {
        "status": "MAPPED",
        "code": "26 05 01",
        "title": "Lighting Switches - Vertical Drops",
        "discipline": "Electrical",
        "location": "Ground Floor",
        "measurement_mode": "electrical_device_drop",
        "block_filter": ["SW_1G"],
        "routing_elevation_m": 3.20,
        "mounting_elevation_m": 1.20,
        "routing_elevation_evidence_ref": "CALLOUT:ROUTING = 3.20m",
        "mounting_elevation_evidence_ref": "CALLOUT:MH = 1.20m",
        "elevation_rule_id": "SW_DROP",
    }
    disps["E-LTG-WIRE"] = {
        "status": "MAPPED",
        "code": "26 05 02",
        "title": "Lighting Circuit L1",
        "discipline": "Electrical",
        "location": "Ground Floor",
        "measurement_mode": "electrical_circuit_wire",
        "schedule_ref": "REF_2_ACAD_TABLE_1",
        "circuit_no": "L1",
        "conductor_basis": "single_core_wire",
        "core_count": 3,
        "linked_drop_layers": ["E-LTG-SW"],
        "circuit_rule_id": "CKT_L1",
        **({"include_termination_tail": True, "termination_tail_m": 1.50} if include_tail else {}),
    }
    disps["E-PWR-SOCK"] = {
        "status": "MAPPED",
        "code": "26 05 03",
        "title": "Power Sockets - Vertical Drops",
        "discipline": "Electrical",
        "location": "Ground Floor",
        "measurement_mode": "electrical_device_drop",
        "block_filter": ["SOCK_DUP"],
        "routing_elevation_m": 3.20,
        "mounting_elevation_m": 0.40,
        "routing_elevation_evidence_ref": "CALLOUT:ROUTING = 3.20m",
        "mounting_elevation_evidence_ref": "CALLOUT:MH = 0.40m",
        "elevation_rule_id": "SOCK_DROP",
    }
    disps["E-PWR-WIRE"] = {
        "status": "MAPPED",
        "code": "26 05 04",
        "title": "Power Circuit P1",
        "discipline": "Electrical",
        "location": "Ground Floor",
        "measurement_mode": "electrical_circuit_wire",
        "schedule_ref": "REF_2_ACAD_TABLE_1",
        "circuit_no": "P1",
        "conductor_basis": "single_core_wire",
        "core_count": 2,
        "linked_drop_layers": ["E-PWR-SOCK"],
        "circuit_rule_id": "CKT_P1",
    }
    disps["E-RISER"] = {
        "status": "MAPPED",
        "code": "26 05 10",
        "title": "SMDB Feeder Riser",
        "discipline": "Electrical",
        "location": "Ground to Second Floor",
        "measurement_mode": "electrical_section_riser",
        "block_filter": ["RISER_SMDB"],
        "from_level_m": 0.0,
        "to_level_m": 7.0,
        "termination_height_m": 1.80,
        "section_evidence_ref": "LEVEL_DELTA:0.0->7.0",
        "termination_evidence_ref": "USER_EXPLICIT_PROMPT",
        "elevation_rule_id": "SMDB_RISER",
    }
    disps["E-FDR-CABLE"] = {
        "status": "MAPPED",
        "code": "26 05 11",
        "title": "Sub-Main Feeder F1",
        "discipline": "Electrical",
        "location": "Ground to Second Floor",
        "measurement_mode": "electrical_circuit_wire",
        "schedule_ref": "REF_2_ACAD_TABLE_1",
        "circuit_no": "F1",
        "conductor_basis": "multicore_cable",
        "core_multiplier": 1,
        "linked_riser_layers": ["E-RISER"],
        "circuit_rule_id": "CKT_F1",
    }
    return {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "reference_sha256s": [rf["sha256"] for rf in insp["reference_files"]],
        "unit_scale_to_m": 1.0,
        "mom_standard": "POMI",
        "coding_system": "CSI_MASTERFORMAT",
        "visual_proof_mode": "embedded_summary",
        "approval": {
            "status": "APPROVED",
            "mode": "DELEGATED_BEST_PRACTICES",
            "authorized_by": "Lead Electrical QS",
            "confirmation_statement": "APPROVED",
        },
        "dispositions": disps,
    }


def test_electrical_ground_truth_exact_accuracy_and_live_libreoffice_recalculation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkt = _build_calibrated_electrical_packet(tmp_path)
    out_dir = tmp_path / "QTO_Electrical"
    work_dir = out_dir / ".openqto_work"
    work_dir.mkdir(parents=True)
    insp_path = work_dir / "inspection.json"
    map_path = work_dir / "mapping.json"

    assert cli_main(["inspect", str(pkt["plan"]), "--ref", str(pkt["section"]), "--ref", str(pkt["schedule"]), "-o", str(insp_path)]) == 0
    _ = capsys.readouterr()
    insp = json.loads(insp_path.read_text(encoding="utf-8"))

    mapping = _valid_electrical_mapping(insp)
    map_path.write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")

    assert cli_main(["validate", str(pkt["plan"]), "--ref", str(pkt["section"]), "--ref", str(pkt["schedule"]), "--inspection", str(insp_path), "--mapping", str(map_path)]) == 0
    val_out = json.loads(capsys.readouterr().out)
    assert val_out["status"] == "VALID"

    assert cli_main(["calculate", str(pkt["plan"]), "--ref", str(pkt["section"]), "--ref", str(pkt["schedule"]), "--inspection", str(insp_path), "--mapping", str(map_path), "--out-dir", str(out_dir)]) == 0
    calc_out = json.loads(capsys.readouterr().out)
    assert calc_out["status"] == "OK"
    assert calc_out["excel"]["formula_fallbacks"] == 0

    qto_data = json.loads((work_dir / "qto_result.json").read_text(encoding="utf-8"))
    by_title = {g["title"]: g for g in qto_data["groups"]}

    # 1. Exact 0.000 m Ground-Truth Verification across all 10 electrical BOQ groups
    assert abs(by_title["Lighting Switches - Vertical Drops"]["net_total"] - 8.000) < 1e-6
    assert abs(by_title["Lighting Circuit L1 - Conduit / Circuit Run (20mm PVC)"]["net_total"] - 33.000) < 1e-6
    assert abs(by_title["Lighting Circuit L1 - Single-Core Wire (3x1C 2.5mm2 + 1x2.5mm2 CPC)"]["net_total"] - 99.000) < 1e-6
    assert abs(by_title["Lighting Circuit L1 - CPC Earth Conductor (1x2.5mm2)"]["net_total"] - 33.000) < 1e-6

    assert abs(by_title["Power Sockets - Vertical Drops"]["net_total"] - 16.800) < 1e-6
    assert abs(by_title["Power Circuit P1 - Conduit / Circuit Run (25mm PVC)"]["net_total"] - 46.800) < 1e-6
    assert abs(by_title["Power Circuit P1 - Single-Core Wire (2x1C 4mm2 + 1x4mm2 CPC)"]["net_total"] - 93.600) < 1e-6
    assert abs(by_title["Power Circuit P1 - CPC Earth Conductor (1x4mm2)"]["net_total"] - 46.800) < 1e-6

    assert abs(by_title["SMDB Feeder Riser"]["net_total"] - 8.800) < 1e-6
    # Multi-core 4C x 16mm2 cable MUST be 1x = 26.800 m (NEVER 4x = 107.200 m!)
    assert abs(by_title["Sub-Main Feeder F1 - Multi-Core Cable (4C x 16mm2 XLPE/SWA/PVC + 1x16mm2 CPC)"]["net_total"] - 26.800) < 1e-6
    assert abs(by_title["Sub-Main Feeder F1 - CPC Earth Conductor (1x16mm2)"]["net_total"] - 26.800) < 1e-6

    # 2. Verify Excel Tufte/Few aesthetics, blue inputs, zero pricing/wastage, disclosure banner, and relative proof links
    xlsx_path = out_dir / "QTO_Takeoff.xlsx"
    wb_f = openpyxl.load_workbook(str(xlsx_path), data_only=False)
    ws_f = wb_f.active
    assert ws_f.views.sheetView[0].showGridLines is False
    assert "Drawn Horizontal Runs Only" in str(ws_f["A2"].value)
    assert "Electrical Elevations & Mounting Rules" in str(ws_f["A4"].value)

    allowed_fills = ("11100E", "F3EFEA", "FAF8F5")
    allowed_fonts = ("11100E", "F3EFEA", "57534E", "1D4ED8")
    all_text_cells: list[str] = []
    found_proof_rels: list[str] = []
    sw_param_row: int | None = None
    for r_i in range(1, ws_f.max_row + 1):
        if ws_f.cell(r_i, 1).value == "SW_DROP":
            sw_param_row = r_i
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
                all_text_cells.append(cell.value)
                if cell.value.startswith('=HYPERLINK("proofs/'):
                    rel = cell.value.split('"')[1]
                    found_proof_rels.append(rel)

    assert sw_param_row is not None
    assert ws_f.cell(sw_param_row, 3).font.color.rgb.endswith("1D4ED8")  # Blue editable Routing Elev
    assert ws_f.cell(sw_param_row, 4).font.color.rgb.endswith("1D4ED8")  # Blue editable Mounting Elev
    assert ws_f.cell(sw_param_row, 5).value == f"=ABS(C{sw_param_row}-D{sw_param_row})"
    # Zero commercial pricing or unrequested wastage columns
    joined_headers = " ".join(all_text_cells).lower()
    assert "unit rate" not in joined_headers and "wastage" not in joined_headers and "total cost" not in joined_headers
    assert "tail (m)" not in joined_headers  # Tails stay 0.00 m and hidden unless explicitly requested!

    # 100% of proof links resolve cleanly to valid PNGs inside QTO_Package.zip with red highlighted geometry
    assert len(found_proof_rels) >= len(qto_data["groups"])
    with zipfile.ZipFile(str(out_dir / "QTO_Package.zip"), "r") as zf:
        znames = set(zf.namelist())
        for rel in set(found_proof_rels):
            assert rel in znames, f"Missing proof {rel} in QTO_Package.zip"
            disk_p = out_dir / rel
            assert disk_p.exists()
            arr = np.asarray(Image.open(disk_p).convert("RGB"))
            red_px = int(((arr[:, :, 0] > 180) & (arr[:, :, 1] < 80) & (arr[:, :, 2] < 80)).sum())
            assert red_px > 50, f"Proof {rel} has no red highlighted geometry"

    def _find_subtotal_val(ws: Any, title_prefix: str) -> float:
        # Locate Net Qty and Description columns (supports both English and Arabic RTL headers)
        net_c = None
        desc_c = None
        hdr_r = None
        for r in range(1, ws.max_row + 1):
            row_vals = [str(ws.cell(r, c).value or "") for c in range(1, ws.max_column + 1)]
            if ("Net Qty" in row_vals or "الكمية الصافية" in row_vals) and (
                "Element Description" in row_vals or "بيان البند" in row_vals
            ):
                net_c = (row_vals.index("Net Qty") if "Net Qty" in row_vals else row_vals.index("الكمية الصافية")) + 1
                desc_c = (row_vals.index("Element Description") if "Element Description" in row_vals else row_vals.index("بيان البند")) + 1
                hdr_r = r
                break
        assert net_c and desc_c and hdr_r
        for r in range(hdr_r + 1, ws.max_row + 1):
            dv = str(ws.cell(r, desc_c).value or "")
            if dv.startswith(title_prefix):
                return float(ws.cell(r, net_c).value)
        raise AssertionError(f"Could not find group row starting with {title_prefix!r}")

    # 3. Headless LibreOffice Live Recalculation + Dynamic Blue Mounting-Height Edit Test (when LibreOffice is installed)
    if _has_libreoffice():
        wb_v0 = _recalc_libreoffice(xlsx_path)
        ws_v0 = wb_v0.active

        assert abs(float(ws_v0.cell(sw_param_row, 5).value) - 2.000) < 1e-6
        assert abs(_find_subtotal_val(ws_v0, "Lighting Switches - Vertical Drops") - 8.000) < 1e-6
        assert abs(_find_subtotal_val(ws_v0, "Lighting Circuit L1 - Conduit / Circuit Run") - 33.000) < 1e-6
        assert abs(_find_subtotal_val(ws_v0, "Lighting Circuit L1 - Single-Core Wire") - 99.000) < 1e-6
        assert abs(_find_subtotal_val(ws_v0, "Lighting Circuit L1 - CPC Earth Conductor") - 33.000) < 1e-6
        assert abs(_find_subtotal_val(ws_v0, "SMDB Feeder Riser") - 8.800) < 1e-6
        assert abs(_find_subtotal_val(ws_v0, "Sub-Main Feeder F1 - Multi-Core Cable") - 26.800) < 1e-6

        # Mutate blue Mounting Elevation of SW_DROP from 1.20 -> 1.40 and recalculate in headless LibreOffice!
        mutated_xlsx = tmp_path / "QTO_Takeoff_Edited.xlsx"
        wb_edit = openpyxl.load_workbook(str(xlsx_path), data_only=False)
        wb_edit.active.cell(sw_param_row, 4).value = 1.40
        wb_edit.save(str(mutated_xlsx))

        wb_v1 = _recalc_libreoffice(mutated_xlsx)
        ws_v1 = wb_v1.active
        assert abs(float(ws_v1.cell(sw_param_row, 5).value) - 1.800) < 1e-6  # Drop_Per_Point: ABS(3.20 - 1.40) = 1.80
        assert abs(_find_subtotal_val(ws_v1, "Lighting Switches - Vertical Drops") - 7.200) < 1e-6  # 4 * 1.80 = 7.20
        assert abs(_find_subtotal_val(ws_v1, "Lighting Circuit L1 - Conduit / Circuit Run") - 32.200) < 1e-6  # 25 + 7.2 = 32.2
        assert abs(_find_subtotal_val(ws_v1, "Lighting Circuit L1 - Single-Core Wire") - 96.600) < 1e-6  # 32.2 * 3 = 96.6
        assert abs(_find_subtotal_val(ws_v1, "Lighting Circuit L1 - CPC Earth Conductor") - 32.200) < 1e-6  # 32.2 * 1 = 32.2

    # 4. Verify explicit optional termination_tail_m + Arabic RTL workbook formulas & recalculation
    tail_dir = tmp_path / "QTO_Electrical_Tail_AR"
    tail_map = _valid_electrical_mapping(insp, include_tail=True)
    tail_map["sheet_spec"] = {
        "sheet_title": "حصر_الكهرباء",
        "rtl": True,
        "banner_title": "حصر الأعمال الكهربائية - الدور الأرضي",
        "columns": [
            {"field": "code", "label": "الكود"},
            {"field": "group_title", "label": "بيان البند"},
            {"field": "count", "label": "العدد"},
            {"field": "length_m", "label": "الطول الأفقي (م)"},
            {"field": "height_m", "label": "النزول / الارتفاع (م)"},
            {"field": "net_qty", "label": "الكمية الصافية"},
            {"field": "unit", "label": "الوحدة"},
            {"field": "proof_link", "label": "الإثبات"},
        ],
    }
    tail_map_p = tmp_path / "mapping_tail.json"
    tail_map_p.write_text(json.dumps(tail_map, ensure_ascii=False, indent=2), encoding="utf-8")
    assert cli_main(["calculate", str(pkt["plan"]), "--ref", str(pkt["section"]), "--ref", str(pkt["schedule"]), "--inspection", str(insp_path), "--mapping", str(tail_map_p), "--out-dir", str(tail_dir)]) == 0
    _ = capsys.readouterr()

    # With 1.50 m explicit tail on L1: Run = 25 + 8 + 1.5 = 34.50 m; Wire = 34.50 * 3 = 103.50 m; CPC = 34.50 m
    qto_tail = json.loads((tail_dir / ".openqto_work" / "qto_result.json").read_text(encoding="utf-8"))
    tail_by_t = {g["title"]: g for g in qto_tail["groups"]}
    assert abs(tail_by_t["Lighting Circuit L1 - Conduit / Circuit Run (20mm PVC)"]["net_total"] - 34.500) < 1e-6
    assert abs(tail_by_t["Lighting Circuit L1 - Single-Core Wire (3x1C 2.5mm2 + 1x2.5mm2 CPC)"]["net_total"] - 103.500) < 1e-6
    assert abs(tail_by_t["Lighting Circuit L1 - CPC Earth Conductor (1x2.5mm2)"]["net_total"] - 34.500) < 1e-6

    # Single source of truth for tail_m: CKT_L1_CPC Tail cell links via formula to CKT_L1 blue Tail cell
    wb_tail_raw = openpyxl.load_workbook(str(tail_dir / "QTO_Takeoff.xlsx"), data_only=False)
    ws_tr = wb_tail_raw.active
    assert ws_tr.sheet_view.rightToLeft is True
    l1_row = next(r for r in range(1, 35) if ws_tr.cell(r, 1).value == "CKT_L1")
    l1_cpc_row = next(r for r in range(1, 35) if ws_tr.cell(r, 1).value == "CKT_L1_CPC")
    assert str(ws_tr.cell(l1_cpc_row, 7).value) == f"=$G${l1_row}"

    if _has_libreoffice():
        wb_ar = _recalc_libreoffice(tail_dir / "QTO_Takeoff.xlsx")
        ws_ar = wb_ar.active
        assert ws_ar.sheet_view.rightToLeft is True
        # Mutating CKT_L1 Tail 1.50 -> 2.50 updates Conduit (35.50), Wire (106.50), AND CPC (35.50) together!
        ws_tr.cell(l1_row, 7).value = 2.50
        mut_tail_xlsx = tmp_path / "QTO_Tail_Edited.xlsx"
        wb_tail_raw.save(str(mut_tail_xlsx))
        wb_tail_v1 = _recalc_libreoffice(mut_tail_xlsx)
        ws_tv1 = wb_tail_v1.active
        assert abs(float(ws_tv1.cell(l1_cpc_row, 7).value) - 2.500) < 1e-6
        assert abs(_find_subtotal_val(ws_tv1, "Lighting Circuit L1 - Conduit / Circuit Run") - 35.500) < 1e-6
        assert abs(_find_subtotal_val(ws_tv1, "Lighting Circuit L1 - Single-Core Wire") - 106.500) < 1e-6
        assert abs(_find_subtotal_val(ws_tv1, "Lighting Circuit L1 - CPC Earth Conductor") - 35.500) < 1e-6


def test_electrical_negative_cases_hard_block_zero_silent_guesses(tmp_path: Path) -> None:
    pkt = _build_calibrated_electrical_packet(tmp_path)
    adapter = create_adapter([pkt["plan"]])
    insp_obj = adapter.inspect()
    attach_reference_inspections(insp_obj, [pkt["section"], pkt["schedule"]])
    insp = insp_obj.to_dict()
    insp["inspection_sha256"] = compute_inspection_hash(insp)
    base_map = _valid_electrical_mapping(insp)

    # 1. Ungrounded device drop elevation (missing evidence in DELEGATED_BEST_PRACTICES)
    m1 = copy.deepcopy(base_map)
    m1["dispositions"]["E-LTG-SW"].pop("mounting_elevation_evidence_ref")
    with pytest.raises(EITLGateError) as e1:
        validate_mapping_contract(insp, m1, [pkt["plan"]], [pkt["section"], pkt["schedule"]])
    assert e1.value.code == "E_UNGROUNDED_DIMENSION_HALLUCINATION"

    # 2. Fake elevation evidence (LEVEL_DELTA:FAKE) blocked even under STRICT_EITL
    m2 = copy.deepcopy(base_map)
    m2["approval"]["mode"] = "STRICT_EITL"
    m2["dispositions"]["E-LTG-SW"]["routing_elevation_evidence_ref"] = "LEVEL_DELTA:FAKE"
    with pytest.raises(EITLGateError) as e2:
        validate_mapping_contract(insp, m2, [pkt["plan"]], [pkt["section"], pkt["schedule"]])
    assert e2.value.code == "E_UNGROUNDED_DIMENSION_HALLUCINATION"

    # 3. Unverified section floor delta on electrical_section_riser
    m3 = copy.deepcopy(base_map)
    m3["dispositions"]["E-RISER"].pop("from_level_m")
    m3["dispositions"]["E-RISER"].pop("to_level_m")
    m3["dispositions"]["E-RISER"]["floor_deltas_m"] = [5.50]
    with pytest.raises(EITLGateError) as e3:
        validate_mapping_contract(insp, m3, [pkt["plan"]], [pkt["section"], pkt["schedule"]])
    assert e3.value.code == "E_UNGROUNDED_DIMENSION_HALLUCINATION"

    # 4. Unrequested non-zero termination tail (default is strictly 0.00 m)
    m4 = copy.deepcopy(base_map)
    m4["dispositions"]["E-LTG-WIRE"]["termination_tail_m"] = 0.50
    with pytest.raises(EITLGateError) as e4:
        validate_mapping_contract(insp, m4, [pkt["plan"]], [pkt["section"], pkt["schedule"]])
    assert e4.value.code == "E_UNGROUNDED_DIMENSION_HALLUCINATION"

    # 5. Ambiguous quarantined DB circuit P2 (3x2.5mm2 -> UNPARSED_CONDUCTOR_SPEC)
    m5 = copy.deepcopy(base_map)
    m5["dispositions"]["E-PWR-WIRE"]["circuit_no"] = "P2"
    with pytest.raises(EITLGateError) as e5:
        validate_mapping_contract(insp, m5, [pkt["plan"]], [pkt["section"], pkt["schedule"]])
    assert e5.value.code == "E_UNPARSED_CONDUCTOR_SPEC"

    # 6. Conflicting conductor_basis (claiming single_core_wire on multi-core cable F1)
    m6 = copy.deepcopy(base_map)
    m6["dispositions"]["E-FDR-CABLE"]["conductor_basis"] = "single_core_wire"
    m6["dispositions"]["E-FDR-CABLE"]["core_count"] = 4
    with pytest.raises(EITLGateError) as e6:
        validate_mapping_contract(insp, m6, [pkt["plan"]], [pkt["section"], pkt["schedule"]])
    assert e6.value.code == "E_UNPARSED_CONDUCTOR_SPEC"

    # 7. Multi-core cable core_multiplier != 1 violation (trying 4x on 4C x 16mm2!)
    m7 = copy.deepcopy(base_map)
    m7["dispositions"]["E-FDR-CABLE"]["core_multiplier"] = 4
    with pytest.raises(EITLGateError) as e7:
        validate_mapping_contract(insp, m7, [pkt["plan"]], [pkt["section"], pkt["schedule"]])
    assert e7.value.code == "E_MULTICORE_MULTIPLIER_VIOLATION"

    # 8. Tampered --ref file SHA-256 mismatch
    tampered_sec = tmp_path / "tampered_section.dxf"
    shutil.copy2(pkt["section"], tampered_sec)
    with tampered_sec.open("ab") as f:
        f.write(b"\n999\nTAMPERED\n")
    with pytest.raises(EITLGateError) as e8:
        validate_mapping_contract(insp, base_map, [pkt["plan"]], [tampered_sec, pkt["schedule"]])
    assert e8.value.code == "E_EITL_GATE_LOCKED"

    # 9. Not-To-Scale Single Line Diagram (SLD) CAD DXF hard-blocks geometric measurement!
    sld_dxf = tmp_path / "electrical_sld_nts.dxf"
    doc_sld = ezdxf.new("R2018")
    doc_sld.header["$INSUNITS"] = 6
    msp_sld = doc_sld.modelspace()
    msp_sld.add_text("ELECTRICAL SINGLE LINE DIAGRAM (N.T.S.)", dxfattribs={"layer": "E-ANNO", "height": 0.5}).set_placement((1.0, 12.0))
    msp_sld.add_line((1.0, 2.0), (15.0, 2.0), dxfattribs={"layer": "E-SLD-BUS"})
    doc_sld.saveas(str(sld_dxf))

    sld_insp = create_adapter([sld_dxf]).inspect().to_dict()
    assert sld_insp["views"][0]["is_nts"] is True
    assert any(d["code"] == "CAD_NTS_VIEW_DETECTED" for d in sld_insp["defects"])
    sld_map = {
        "inspection_id": sld_insp["inspection_id"],
        "source_sha256": sld_insp["source_sha256"],
        "unit_scale_to_m": 1.0,
        "mom_standard": "POMI",
        "approval": {"status": "APPROVED", "mode": "STRICT_EITL", "authorized_by": "QS", "confirmation_statement": "APPROVED"},
        "dispositions": {
            "E-ANNO": {"status": "EXCLUDED"},
            "E-SLD-BUS": {"status": "MAPPED", "measurement_mode": "raw_length", "title": "SLD Bus"},
        },
    }
    with pytest.raises(EITLGateError) as e9:
        run_calculation([sld_dxf], sld_insp, sld_map)
    assert e9.value.code == "E_NTS_SLD_BLOCKED"

    # 10. Omitting --ref during live calculate/validate when inspection has reference_files must hard-block!
    m10 = copy.deepcopy(base_map)
    m10.pop("reference_sha256s", None)
    with pytest.raises(EITLGateError) as e10:
        validate_mapping_contract(insp, m10, [pkt["plan"]], None)
    assert e10.value.code == "E_EITL_GATE_LOCKED"

    # 11. Nonexistent --ref file path returns clean EITLGateError (not unhandled FileNotFoundError)
    with pytest.raises(EITLGateError) as e11:
        validate_mapping_contract(insp, base_map, [pkt["plan"]], [tmp_path / "does_not_exist.dxf", pkt["schedule"]])
    assert e11.value.code == "E_EITL_GATE_LOCKED"

    # 12. Omitting circuit_no on electrical_circuit_wire cannot bypass UNPARSED_CONDUCTOR_SPEC quarantine!
    m12 = copy.deepcopy(base_map)
    m12["dispositions"]["E-PWR-WIRE"].pop("circuit_no")
    with pytest.raises(EITLGateError) as e12:
        validate_mapping_contract(insp, m12, [pkt["plan"]], [pkt["section"], pkt["schedule"]])
    assert e12.value.code == "E_UNPARSED_CONDUCTOR_SPEC"

    # 13. Pointing electrical_circuit_wire schedule_ref at a non-ELECTRICAL_DB schedule must hard-block!
    insp_non_db = copy.deepcopy(insp)
    insp_non_db["intelligence"]["schedules"].append(
        {"schedule_id": "DOOR_SCHED_1", "schedule_type": "DOOR_WINDOW", "title": "Door Schedule", "headers": ["Mark", "Width"], "rows": []}
    )
    m13 = copy.deepcopy(base_map)
    m13["dispositions"]["E-PWR-WIRE"]["schedule_ref"] = "DOOR_SCHED_1"
    with pytest.raises(EITLGateError) as e13:
        validate_mapping_contract(insp_non_db, m13, [pkt["plan"]], [pkt["section"], pkt["schedule"]])
    assert e13.value.code == "E_UNPARSED_CONDUCTOR_SPEC"

    # 14. LEVEL_DELTA evidence verification: exact ref_id works, LEVEL_DELTA:FAKE_3.6 blocked, fake riser section_evidence_ref blocked!
    from openqto.calculator import _verify_dimension_evidence_exists

    assert _verify_dimension_evidence_exists(insp, "LEVEL_DELTA:REF_1") is True
    assert _verify_dimension_evidence_exists(insp, "LEVEL_DELTA:FAKE_3.6") is False
    m14 = copy.deepcopy(base_map)
    m14["dispositions"]["E-RISER"]["section_evidence_ref"] = "LEVEL_DELTA:FAKE"
    with pytest.raises(EITLGateError) as e14:
        validate_mapping_contract(insp, m14, [pkt["plan"]], [pkt["section"], pkt["schedule"]])
    assert e14.value.code == "E_UNGROUNDED_DIMENSION_HALLUCINATION"

    # 15. Duplicate explicit elevation_rule_id across two layers must be blocked!
    m15 = copy.deepcopy(base_map)
    m15["dispositions"]["E-PWR-SOCK"]["elevation_rule_id"] = "SW_DROP"
    with pytest.raises(EITLGateError) as e15:
        validate_mapping_contract(insp, m15, [pkt["plan"]], [pkt["section"], pkt["schedule"]])
    assert e15.value.code == "E_EITL_GATE_LOCKED"


def test_electrical_high_density_compaction_and_multi_panel_rule_ids_libreoffice(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verifies >120-row electrical compaction preserves live blue-cell drops and zero double-counting,
    and two panels both having circuit L1 without explicit circuit_rule_id never collide in Excel."""
    # --- Part A: High-density (>120 rows) switches + wire segments ---
    plan_hd = tmp_path / "hd_plan.dxf"
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 6
    msp = doc.modelspace()
    msp.add_text("ROUTING = 3.20m", dxfattribs={"layer": "E-ANNO", "height": 0.25}).set_placement((0.0, 20.0))
    msp.add_text("MH = 1.20m", dxfattribs={"layer": "E-ANNO", "height": 0.25}).set_placement((5.0, 20.0))
    blk = doc.blocks.new(name="SW_1G")
    blk.add_circle((0, 0), 0.1)
    # 130 switches -> 130 * 2.00 m = 260.0 m drops
    for i in range(130):
        msp.add_blockref("SW_1G", (float(i), 2.0), dxfattribs={"layer": "E-SW"})
    # 130 separate 1.0 m horizontal segments -> 130.0 m horizontal
    for i in range(130):
        msp.add_lwpolyline([(float(i), 5.0), (float(i) + 1.0, 5.0)], dxfattribs={"layer": "E-WIRE"})
    doc.saveas(str(plan_hd))

    sched_p = tmp_path / "hd_sched.dxf"
    doc_s = ezdxf.new("R2018")
    doc_s.header["$INSUNITS"] = 6
    _add_native_acad_table_r2007(
        doc_s,
        [
            ["DB SCHEDULE - DB-1", "", "", ""],
            ["Circuit No", "Description", "Cable / Wire Spec", "Conduit"],
            ["L1", "Lighting", "3x1C 2.5mm2 + 1x2.5mm2 CPC", "20mm PVC"],
        ],
    )
    doc_s.saveas(str(sched_p))

    insp_p = tmp_path / "hd_insp.json"
    assert cli_main(["inspect", str(plan_hd), "--ref", str(sched_p), "-o", str(insp_p)]) == 0
    _ = capsys.readouterr()
    insp = json.loads(insp_p.read_text(encoding="utf-8"))

    hd_map = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "reference_sha256s": [rf["sha256"] for rf in insp["reference_files"]],
        "unit_scale_to_m": 1.0,
        "mom_standard": "POMI",
        "approval": {"status": "APPROVED", "mode": "DELEGATED_BEST_PRACTICES", "authorized_by": "QS", "confirmation_statement": "APPROVED"},
        "dispositions": {
            "E-ANNO": {"status": "EXCLUDED"},
            "E-SW": {
                "status": "MAPPED",
                "code": "26 05 01",
                "title": "HD Switches Drops",
                "discipline": "Electrical",
                "measurement_mode": "electrical_device_drop",
                "block_filter": ["SW_1G"],
                "routing_elevation_m": 3.20,
                "mounting_elevation_m": 1.20,
                "routing_elevation_evidence_ref": "CALLOUT:ROUTING = 3.20m",
                "mounting_elevation_evidence_ref": "CALLOUT:MH = 1.20m",
                "elevation_rule_id": "SW_DROP",
            },
            "E-WIRE": {
                "status": "MAPPED",
                "code": "26 05 02",
                "title": "HD Lighting L1",
                "discipline": "Electrical",
                "measurement_mode": "electrical_circuit_wire",
                "schedule_ref": "REF_1_ACAD_TABLE_1",
                "circuit_no": "L1",
                "conductor_basis": "single_core_wire",
                "core_count": 3,
                "linked_drop_layers": ["E-SW"],
            },
        },
    }
    hd_map_p = tmp_path / "hd_map.json"
    hd_map_p.write_text(json.dumps(hd_map, indent=2), encoding="utf-8")
    hd_out = tmp_path / "hd_out"
    assert cli_main(["calculate", str(plan_hd), "--ref", str(sched_p), "--inspection", str(insp_p), "--mapping", str(hd_map_p), "--out-dir", str(hd_out)]) == 0
    _ = capsys.readouterr()

    def _subval(ws: Any, prefix: str) -> float:
        net_c, desc_c, hdr_r = None, None, None
        for r in range(1, ws.max_row + 1):
            vals = [str(ws.cell(r, c).value or "") for c in range(1, ws.max_column + 1)]
            if any("Net Qty" in v for v in vals) and any("Description" in v or "Item" in v for v in vals):
                for c, v in enumerate(vals, start=1):
                    if "Net Qty" in v:
                        net_c = c
                    if "Description" in v or "Item" in v:
                        desc_c = c
                hdr_r = r
                break
        assert net_c and desc_c and hdr_r
        for r in range(hdr_r + 1, ws.max_row + 1):
            if str(ws.cell(r, desc_c).value or "").startswith(prefix):
                return float(ws.cell(r, net_c).value)
        raise AssertionError(prefix)

    # Verify deterministic JSON totals & compacted Excel formula structure unconditionally across all platforms
    hd_qto = json.loads((hd_out / ".openqto_work" / "qto_result.json").read_text(encoding="utf-8"))
    hd_by_t = {g["title"]: g for g in hd_qto["groups"]}
    assert abs(next(v["net_total"] for k, v in hd_by_t.items() if k.startswith("HD Switches Drops")) - 260.0) < 1e-6
    assert abs(next(v["net_total"] for k, v in hd_by_t.items() if k.startswith("HD Lighting L1 - Conduit / Circuit Run")) - 390.0) < 1e-6
    assert abs(next(v["net_total"] for k, v in hd_by_t.items() if k.startswith("HD Lighting L1 - Single-Core Wire")) - 1170.0) < 1e-6
    assert abs(next(v["net_total"] for k, v in hd_by_t.items() if k.startswith("HD Lighting L1 - CPC Earth Conductor")) - 390.0) < 1e-6

    wb_raw = openpyxl.load_workbook(str(hd_out / "QTO_Takeoff.xlsx"), data_only=False)
    sw_r = next(r for r in range(1, 30) if wb_raw.active.cell(r, 1).value == "SW_DROP")
    assert wb_raw.active.cell(sw_r, 5).value == f"=ABS(C{sw_r}-D{sw_r})"

    if _has_libreoffice():
        wb0 = _recalc_libreoffice(hd_out / "QTO_Takeoff.xlsx")
        ws0 = wb0.active
        assert abs(_subval(ws0, "HD Switches Drops") - 260.0) < 1e-6
        assert abs(_subval(ws0, "HD Lighting L1 - Conduit / Circuit Run") - 390.0) < 1e-6
        assert abs(_subval(ws0, "HD Lighting L1 - Single-Core Wire") - 1170.0) < 1e-6  # (130+260)*3, NOT 1950!
        assert abs(_subval(ws0, "HD Lighting L1 - CPC Earth Conductor") - 390.0) < 1e-6  # (130+260)*1, NOT 650!

        # Mutate blue SW_DROP mounting 1.20 -> 1.40 -> Switches drop to 234.0, Conduit 364.0, Wire 1092.0, CPC 364.0!
        wb_raw.active.cell(sw_r, 4).value = 1.40
        hd_mut = tmp_path / "hd_mut.xlsx"
        wb_raw.save(str(hd_mut))
        wb1 = _recalc_libreoffice(hd_mut)
        ws1 = wb1.active
        assert abs(_subval(ws1, "HD Switches Drops") - 234.0) < 1e-6
        assert abs(_subval(ws1, "HD Lighting L1 - Conduit / Circuit Run") - 364.0) < 1e-6
        assert abs(_subval(ws1, "HD Lighting L1 - Single-Core Wire") - 1092.0) < 1e-6
        assert abs(_subval(ws1, "HD Lighting L1 - CPC Earth Conductor") - 364.0) < 1e-6

    # --- Part B: Two panels both having circuit L1 (3 cores vs 2 cores), omitting circuit_rule_id ---
    plan_mp = tmp_path / "mp_plan.dxf"
    doc2 = ezdxf.new("R2018")
    doc2.header["$INSUNITS"] = 6
    msp2 = doc2.modelspace()
    msp2.add_lwpolyline([(0.0, 0.0), (10.0, 0.0)], dxfattribs={"layer": "E-DB1-L1"})
    msp2.add_lwpolyline([(0.0, 5.0), (10.0, 5.0)], dxfattribs={"layer": "E-DB2-L1"})
    doc2.saveas(str(plan_mp))

    sched_mp = tmp_path / "mp_sched.dxf"
    doc_s2 = ezdxf.new("R2018")
    doc_s2.header["$INSUNITS"] = 6
    _add_native_acad_table_r2007(
        doc_s2,
        [
            ["MULTI PANEL DB SCHEDULE", "", "", ""],
            ["Panel", "Circuit No", "Cable / Wire Spec", "Conduit"],
            ["DB-1", "L1", "3x1C 2.5mm2", "20mm PVC"],
            ["DB-2", "L1", "2x1C 4mm2", "25mm PVC"],
        ],
    )
    doc_s2.saveas(str(sched_mp))

    insp2_p = tmp_path / "mp_insp.json"
    assert cli_main(["inspect", str(plan_mp), "--ref", str(sched_mp), "-o", str(insp2_p)]) == 0
    _ = capsys.readouterr()
    insp2 = json.loads(insp2_p.read_text(encoding="utf-8"))
    mp_map = {
        "inspection_id": insp2["inspection_id"],
        "source_sha256": insp2["source_sha256"],
        "reference_sha256s": [rf["sha256"] for rf in insp2["reference_files"]],
        "unit_scale_to_m": 1.0,
        "mom_standard": "POMI",
        "approval": {"status": "APPROVED", "mode": "STRICT_EITL", "authorized_by": "QS", "confirmation_statement": "APPROVED"},
        "dispositions": {
            "E-DB1-L1": {
                "status": "MAPPED",
                "code": "26 05 01",
                "title": "DB-1 Circuit L1",
                "discipline": "Electrical",
                "measurement_mode": "electrical_circuit_wire",
                "schedule_ref": "REF_1_ACAD_TABLE_1",
                "panel_id": "DB-1",
                "circuit_no": "L1",
                "conductor_basis": "single_core_wire",
                "core_count": 3,
            },
            "E-DB2-L1": {
                "status": "MAPPED",
                "code": "26 05 02",
                "title": "DB-2 Circuit L1",
                "discipline": "Electrical",
                "measurement_mode": "electrical_circuit_wire",
                "schedule_ref": "REF_1_ACAD_TABLE_1",
                "panel_id": "DB-2",
                "circuit_no": "L1",
                "conductor_basis": "single_core_wire",
                "core_count": 2,
            },
        },
    }
    mp_map_p = tmp_path / "mp_map.json"
    mp_map_p.write_text(json.dumps(mp_map, indent=2), encoding="utf-8")
    mp_out = tmp_path / "mp_out"
    assert cli_main(["calculate", str(plan_mp), "--ref", str(sched_mp), "--inspection", str(insp2_p), "--mapping", str(mp_map_p), "--out-dir", str(mp_out)]) == 0
    _ = capsys.readouterr()
    mp_qto = json.loads((mp_out / ".openqto_work" / "qto_result.json").read_text(encoding="utf-8"))
    mp_by_t = {g["title"]: g for g in mp_qto["groups"]}
    assert abs(next(v["net_total"] for k, v in mp_by_t.items() if k.startswith("DB-1 Circuit L1 - Single-Core Wire")) - 30.0) < 1e-6
    assert abs(next(v["net_total"] for k, v in mp_by_t.items() if k.startswith("DB-2 Circuit L1 - Single-Core Wire")) - 20.0) < 1e-6

    wb_mp_raw = openpyxl.load_workbook(str(mp_out / "QTO_Takeoff.xlsx"), data_only=False)
    mp_col_a = {str(wb_mp_raw.active.cell(r, 1).value or "") for r in range(1, 30)}
    assert {"DB-1_L1", "DB-2_L1"}.issubset(mp_col_a), f"Expected distinct multi-panel rule_ids DB-1_L1 & DB-2_L1, got {sorted(mp_col_a)}"

    if _has_libreoffice():
        wb_mp = _recalc_libreoffice(mp_out / "QTO_Takeoff.xlsx")
        ws_mp = wb_mp.active
        assert abs(_subval(ws_mp, "DB-1 Circuit L1 - Single-Core Wire") - 30.0) < 1e-6  # 10m * 3 cores (no clobber!)
        assert abs(_subval(ws_mp, "DB-2 Circuit L1 - Single-Core Wire") - 20.0) < 1e-6  # 10m * 2 cores
