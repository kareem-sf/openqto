from __future__ import annotations

import copy
import io
import math
import zipfile
from pathlib import Path

import openpyxl
import pytest
from PIL import Image, ImageDraw
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

from openqto.adapters import PDFAdapter, create_adapter
from openqto.arabic_text import normalize_pdf_text
from openqto.calculator import compute_inspection_hash, run_calculation, validate_mapping_contract
from openqto.excel_renderer import package_qto_deliverable_zip, render_single_sheet_qto_excel
from openqto.models import EITLGateError, ExtractedSchedule
from openqto.pdf_text import parse_schedule_opening_lookup
from openqto.visualizer import render_layer_disambiguation

MM_TO_PT = 72.0 / 25.4


def _mm(val: float) -> str:
    return f"{val * MM_TO_PT:.4f}"


def _pdf_str(s: str) -> str:
    esc = s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return f"({esc})"


def _build_raw_pdf(
    out_path: Path,
    pages_spec: list[dict],
) -> Path:
    """Builds minimal, dependency-free valid PDFs via pypdf with optional OCG, UserUnit, CropBox, Rotate, and images."""
    writer = PdfWriter()
    ocg_refs: list = []

    for pspec in pages_spec:
        w_mm = float(pspec.get("w_mm", 297.0))
        h_mm = float(pspec.get("h_mm", 210.0))
        user_unit = float(pspec.get("user_unit", 1.0))
        page = writer.add_blank_page(width=(w_mm * MM_TO_PT) / user_unit, height=(h_mm * MM_TO_PT) / user_unit)
        if abs(user_unit - 1.0) > 1e-6:
            page[NameObject("/UserUnit")] = FloatObject(user_unit)
        if "crop_box_mm" in pspec:
            cx0, cy0, cx1, cy1 = pspec["crop_box_mm"]
            page[NameObject("/CropBox")] = ArrayObject(
                [
                    FloatObject((cx0 * MM_TO_PT) / user_unit),
                    FloatObject((cy0 * MM_TO_PT) / user_unit),
                    FloatObject((cx1 * MM_TO_PT) / user_unit),
                    FloatObject((cy1 * MM_TO_PT) / user_unit),
                ]
            )
        if "rotate" in pspec:
            page[NameObject("/Rotate")] = NumberObject(int(pspec["rotate"]))

        # Standard Helvetica font resource
        font_dict = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        font_ref = writer._add_object(font_dict)
        res = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})})

        # Optional OCG layers
        ocgs: dict[str, str] = pspec.get("ocgs") or {}
        if ocgs:
            props = DictionaryObject()
            for tag, ocg_name in ocgs.items():
                ocg_obj = DictionaryObject(
                    {
                        NameObject("/Type"): NameObject("/OCG"),
                        NameObject("/Name"): TextStringObject(ocg_name),
                    }
                )
                ref = writer._add_object(ocg_obj)
                props[NameObject(f"/{tag}")] = ref
                ocg_refs.append(ref)
            res[NameObject("/Properties")] = props

        # Optional embedded raster images (JPEG/Flate XObject)
        images: dict[str, Image.Image] = pspec.get("images") or {}
        if images:
            xobjs = DictionaryObject()
            for im_name, pil_img in images.items():
                rgb_img = pil_img.convert("RGB")
                buf = io.BytesIO()
                rgb_img.save(buf, format="JPEG", quality=92)
                img_stream = DecodedStreamObject()
                img_stream._data = buf.getvalue()
                img_stream[NameObject("/Type")] = NameObject("/XObject")
                img_stream[NameObject("/Subtype")] = NameObject("/Image")
                img_stream[NameObject("/Width")] = NumberObject(rgb_img.width)
                img_stream[NameObject("/Height")] = NumberObject(rgb_img.height)
                img_stream[NameObject("/ColorSpace")] = NameObject("/DeviceRGB")
                img_stream[NameObject("/BitsPerComponent")] = NumberObject(8)
                img_stream[NameObject("/Filter")] = NameObject("/DCTDecode")
                xobjs[NameObject(f"/{im_name}")] = writer._add_object(img_stream)
            res[NameObject("/XObject")] = xobjs

        page[NameObject("/Resources")] = res
        content = DecodedStreamObject()
        content.set_data(str(pspec["stream"]).encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(content)

    if ocg_refs:
        writer._root_object[NameObject("/OCProperties")] = DictionaryObject(
            {
                NameObject("/OCGs"): ArrayObject(ocg_refs),
                NameObject("/D"): DictionaryObject({NameObject("/Order"): ArrayObject(ocg_refs)}),
            }
        )

    with out_path.open("wb") as fh:
        writer.write(fh)
    return out_path


def _text_cmd(x_mm: float, y_mm: float, text: str, size_pt: float = 10.0) -> str:
    return f"BT /F1 {size_pt:.1f} Tf 1 0 0 1 {_mm(x_mm)} {_mm(y_mm)} Tm {_pdf_str(text)} Tj ET\n"


def _rect_cmd(x_mm: float, y_mm: float, w_mm: float, h_mm: float, op: str = "S") -> str:
    return f"{_mm(x_mm)} {_mm(y_mm)} {_mm(w_mm)} {_mm(h_mm)} re {op}\n"


def _line_cmd(x1: float, y1: float, x2: float, y2: float) -> str:
    return f"{_mm(x1)} {_mm(y1)} m {_mm(x2)} {_mm(y2)} l S\n"


def test_pdf_vector_ocg_exact_qto_and_excel_hygiene(tmp_path: Path) -> None:
    # 1:100 plan: 100mm x 80mm outer box -> 10.00m x 8.00m; inner double-line wall offset by 2mm (0.20m wall)
    # Centerline perimeter = 2*(9.8 + 7.8) = 35.20 m (Wait: outer 10.0x8.0, inner 9.6x7.6 -> mean girth = 2*(9.8+7.8) = 35.20m)
    # Actually let's set outer=10.1x8.1 (101x81mm) and inner=9.9x7.9 (99x79mm) -> exact centerline = 2*(10+8) = 36.00 m!
    stream = (
        "q 0 0 0 RG 0.8 w\n"
        "/OC /L1 BDC\n"
        + _rect_cmd(49.5, 49.5, 101.0, 81.0, "S")
        + _rect_cmd(50.5, 50.5, 99.0, 79.0, "S")
        + "EMC\n"
        + "/OC /L2 BDC\n"
        + "0.4 0.4 0.4 rg\n"
        + _rect_cmd(50.0, 50.0, 5.0, 5.0, "f")  # 0.5x0.5m = 0.25 m2
        + _rect_cmd(145.0, 50.0, 5.0, 5.0, "f")  # 0.25 m2
        + _rect_cmd(50.0, 125.0, 5.0, 5.0, "f")  # 0.25 m2
        + _rect_cmd(145.0, 125.0, 5.0, 5.0, "f")  # 0.25 m2 -> Total 1.00 m2
        + "EMC\n"
        + "/OC /L3 BDC\n"
        + "0 0 0 RG 0.3 w\n"
        + _line_cmd(50.0, 42.0, 150.0, 42.0)  # 100 mm = 10.00 m
        + _line_cmd(158.0, 50.0, 158.0, 130.0)  # 80 mm = 8.00 m
        + "EMC\n"
        + "/OC /L4 BDC\n"
        + "0 0 0 rg\n"
        + _text_cmd(92.0, 43.0, "10.00 m", 9.0)
        + _text_cmd(160.0, 88.0, "8.00 m", 9.0)
        + _text_cmd(50.0, 22.0, "GROUND FLOOR PLAN SCALE 1:100", 11.0)
        + _text_cmd(60.0, 100.0, "FFL +0.20", 8.0)
        + _text_cmd(60.0, 108.0, "TOS +3.40", 8.0)
        + "EMC\nQ\n"
    )
    pdf_path = _build_raw_pdf(
        tmp_path / "vector_ocg_1_100.pdf",
        [
            {
                "w_mm": 297.0,
                "h_mm": 210.0,
                "ocgs": {"L1": "A-WALL-200", "L2": "S-COLS", "L3": "A-DIM", "L4": "A-TEXT"},
                "stream": stream,
            }
        ],
    )

    adapter = create_adapter([pdf_path])
    assert isinstance(adapter, PDFAdapter)
    insp = adapter.inspect().to_dict()
    insp["inspection_sha256"] = compute_inspection_hash(insp)

    assert insp["source_format"] == "PDF"
    assert abs(insp["header_units"]["recommended_unit_scale_to_m"] - 0.1) < 1e-4
    layer_names = {lp["name"] for lp in insp["layers_or_classes"]}
    assert {"A-WALL-200", "S-COLS", "A-DIM"}.issubset(layer_names)

    disps = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
    disps["A-WALL-200"] = {
        "status": "MAPPED",
        "code": "04 22 00",
        "title": "200mm Exterior Walls",
        "discipline": "Architectural",
        "measurement_mode": "vertical_wall_area",
        "double_line_wall": True,
        "height_m": 3.20,
        "dimension_source": "Spot levels +0.20 to +3.40",
        "dimension_evidence_ref": "LEVEL_DELTA:0.2->3.4",
    }
    disps["S-COLS"] = {
        "status": "MAPPED",
        "code": "03 30 00",
        "title": "RC Columns",
        "discipline": "Structural",
        "measurement_mode": "hatch_area",
    }
    mapping = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "unit_scale_to_m": 0.1,
        "mom_standard": "POMI",
        "coding_system": "CSI_MASTERFORMAT",
        "approval": {
            "status": "APPROVED",
            "mode": "DELEGATED_BEST_PRACTICES",
            "authorized_by": "Lead QS",
            "confirmation_statement": "APPROVED",
        },
        "dispositions": disps,
    }
    proofs_dir = tmp_path / "proofs"
    res = run_calculation([pdf_path], copy.deepcopy(insp), mapping, proofs_dir=proofs_dir)
    by_code = {g.code: g for g in res.groups}

    # 36.00 m * 3.20 m = 115.20 m2 exact; 4 * 0.25 = 1.00 m2 exact
    assert abs(by_code["04 22 00"].net_total - 115.20) < 0.05
    assert abs(by_code["03 30 00"].net_total - 1.00) < 0.005

    xlsx_path = tmp_path / "QTO_Takeoff.xlsx"
    excel_info = render_single_sheet_qto_excel(res, xlsx_path, proofs_dir=proofs_dir)
    assert excel_info["formula_fallbacks"] == 0
    wb = openpyxl.load_workbook(str(xlsx_path), data_only=False)
    ws = wb.active
    for row in ws.iter_rows(values_only=True):
        for val in row:
            if isinstance(val, str):
                assert "\u2014" not in val
                assert "|" not in val

    pkg = package_qto_deliverable_zip(xlsx_path, proofs_dir, tmp_path / "QTO_Package.zip")
    with zipfile.ZipFile(str(pkg), "r") as zf:
        names = set(zf.namelist())
        assert "QTO_Takeoff.xlsx" in names
        assert sum(1 for n in names if n.startswith("proofs/") and n.endswith(".png")) == 2


def test_pdf_real_viewport_clipping_w_operator(tmp_path: Path) -> None:
    # Active clip window [50, 50, 150, 100] mm inside q...Q:
    # 1) Line from (0, 75) to (250, 75) must be clipped to [50, 150] -> exact 100 mm!
    # 2) Line completely outside clip window (10, 10) to (30, 10) must be dropped (clipped_out_count >= 1)!
    # 3) Line after Q from (10, 150) to (40, 150) must survive unclipped -> exact 30 mm!
    stream = (
        "q 0 0 0 RG 1 w\n"
        "/OC /L1 BDC\n"
        "q\n"
        + _rect_cmd(50.0, 50.0, 100.0, 50.0, "W n")
        + _line_cmd(0.0, 75.0, 250.0, 75.0)
        + _line_cmd(10.0, 10.0, 30.0, 10.0)
        + "Q\n"
        + _line_cmd(10.0, 150.0, 40.0, 150.0)
        + "EMC\nQ\n"
    )
    pdf_path = _build_raw_pdf(
        tmp_path / "clip_w_test.pdf",
        [{"w_mm": 297.0, "h_mm": 210.0, "ocgs": {"L1": "CLIP-TEST"}, "stream": stream}],
    )
    adapter = create_adapter([pdf_path])
    assert isinstance(adapter, PDFAdapter)
    insp = adapter.inspect().to_dict()
    pages_meta = insp["intelligence"]["pdf_calibration"]["pages"]
    assert pages_meta[0]["clipped_out_count"] >= 1

    items, _, _ = adapter.extract_entities()
    lens = sorted(round(it.geom.length, 2) for it in items if it.layer == "CLIP-TEST" and it.geom is not None)
    assert len(lens) == 2
    assert abs(lens[0] - 30.0) < 0.05
    assert abs(lens[1] - 100.0) < 0.05


def test_pdf_flattened_style_clusters_and_visual_disambiguation(tmp_path: Path) -> None:
    # No OCG layers at all: distinguish thick black walls, thin blue MEP pipe, and gray filled column
    stream = (
        "q\n"
        # Thick black double line (1.0 pt ~ 0.35 mm)
        + "0 0 0 RG 1.0 w\n"
        + _line_cmd(40.0, 80.0, 140.0, 80.0)
        + _line_cmd(40.0, 82.0, 140.0, 82.0)
        # Thin blue pipe (0.6 pt ~ 0.21 mm)
        + "0 0.2 0.85 RG 0.6 w\n"
        + _line_cmd(40.0, 110.0, 120.0, 110.0)
        # Gray filled column
        + "0.5 0.5 0.5 rg\n"
        + _rect_cmd(50.0, 50.0, 6.0, 6.0, "f")
        # Scale + dims
        + "0 0 0 RG 0.25 w\n"
        + _line_cmd(40.0, 70.0, 140.0, 70.0)
        + "0 0 0 rg\n"
        + _text_cmd(82.0, 71.0, "10.00 m", 8.0)
        + _text_cmd(40.0, 25.0, "FLOOR PLAN SCALE 1:100", 10.0)
        + "Q\n"
    )
    pdf_path = _build_raw_pdf(tmp_path / "flattened_styles.pdf", [{"w_mm": 297.0, "h_mm": 210.0, "stream": stream}])
    adapter = create_adapter([pdf_path])
    assert isinstance(adapter, PDFAdapter)
    insp = adapter.inspect().to_dict()
    assert all(lp["source_kind"] == "PDF_STYLE_CLUSTER" for lp in insp["layers_or_classes"])
    names = [lp["name"] for lp in insp["layers_or_classes"]]
    blue_layer = next(n for n in names if "BLUE" in n)
    gray_layer = next(n for n in names if "FILLED" in n)
    assert blue_layer and gray_layer

    out = render_layer_disambiguation(adapter, blue_layer, tmp_path / "disambig")
    assert Path(out["overview_image"]).exists()
    assert Path(out["zoom_context_image"]).exists()


def test_pdf_imperial_userunit_cropbox_rotate90(tmp_path: Path) -> None:
    # 1/4" = 1'-0" -> 1:48 -> scale = 0.048 m/mm
    # UserUnit = 2.0, CropBox shifted by (+10mm, +10mm), Rotate = 90
    # Draw a 100mm x 50mm rectangle in page-mm space (in PDF user units with UserUnit=2, divide coords by 2!)
    def _uu(v_mm: float) -> str:
        return f"{(v_mm * MM_TO_PT) / 2.0:.4f}"

    stream = (
        "q 0 0 0 RG 0.5 w\n"
        "/OC /L1 BDC\n"
        f"{_uu(40.0)} {_uu(40.0)} {_uu(100.0)} {_uu(50.0)} re S\n"
        "EMC\n"
        "/OC /L2 BDC\n"
        f"{_uu(40.0)} {_uu(30.0)} m {_uu(140.0)} {_uu(30.0)} l S\n"
        f"BT /F1 5 Tf 1 0 0 1 {_uu(80.0)} {_uu(31.0)} Tm (15'-9\") Tj ET\n"
        f"BT /F1 6 Tf 1 0 0 1 {_uu(40.0)} {_uu(16.0)} Tm (PLAN SCALE 1/4\" = 1'-0\") Tj ET\n"
        "EMC\nQ\n"
    )
    pdf_path = _build_raw_pdf(
        tmp_path / "imperial_uu_rot90.pdf",
        [
            {
                "w_mm": 297.0,
                "h_mm": 210.0,
                "user_unit": 2.0,
                "crop_box_mm": [10.0, 10.0, 287.0, 200.0],
                "rotate": 90,
                "ocgs": {"L1": "A-SLAB", "L2": "A-ANNO"},
                "stream": stream,
            }
        ],
    )
    adapter = create_adapter([pdf_path])
    insp = adapter.inspect().to_dict()
    # 100mm * 0.048 m/mm = 4.80 m; 50mm * 0.048 = 2.40 m -> area = 11.52 m2
    assert abs(insp["header_units"]["recommended_unit_scale_to_m"] - 0.048) < 1e-4
    items, _, _ = adapter.extract_entities()
    slab_areas_mm2 = [it.geom.area for it in items if it.layer == "A-SLAB" and it.geom is not None and it.geom.area > 1.0]
    assert slab_areas_mm2
    area_m2 = max(slab_areas_mm2) * (0.048**2)
    assert abs(area_m2 - 11.52) < 0.05


def test_pdf_scale_mismatch_trap_and_check8_lock_gate(tmp_path: Path) -> None:
    # Title block says 1:100, but 80mm line is labeled 16.00 m and 50mm line is labeled 10.00 m -> true 1:200 (0.200)!
    stream = (
        "q 0 0 0 RG 0.8 w\n"
        "/OC /L1 BDC\n"
        + _rect_cmd(50.0, 60.0, 80.0, 50.0, "S")
        + "EMC\n"
        + "/OC /L2 BDC\n"
        + "0.3 w\n"
        + _line_cmd(50.0, 52.0, 130.0, 52.0)
        + _line_cmd(138.0, 60.0, 138.0, 110.0)
        + "0 0 0 rg\n"
        + _text_cmd(82.0, 53.0, "16.00 m", 8.0)
        + _text_cmd(140.0, 84.0, "10.00 m", 8.0)
        + _text_cmd(50.0, 22.0, "SLAB PLAN SCALE 1:100 (A1 PRINTED ON A3)", 9.0)
        + "EMC\nQ\n"
    )
    pdf_path = _build_raw_pdf(
        tmp_path / "scale_mismatch_a1_a3.pdf",
        [{"w_mm": 297.0, "h_mm": 210.0, "ocgs": {"L1": "S-SLAB", "L2": "A-DIM"}, "stream": stream}],
    )
    insp = create_adapter([pdf_path]).inspect().to_dict()
    insp["inspection_sha256"] = compute_inspection_hash(insp)
    defect_codes = {d["code"] for d in insp["defects"]}
    assert "PDF_SCALE_MISMATCH" in defect_codes
    assert abs(insp["header_units"]["recommended_unit_scale_to_m"] - 0.200) < 1e-4

    disps = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
    disps["S-SLAB"] = {
        "status": "MAPPED",
        "code": "03 30 00",
        "title": "Slab",
        "discipline": "Structural",
        "measurement_mode": "closed_polygon_area",
    }
    # 1. Must BLOCK if scale mismatch is NOT acknowledged
    bad_map = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "unit_scale_to_m": 0.100,
        "mom_standard": "POMI",
        "coding_system": "CSI_MASTERFORMAT",
        "approval": {"status": "APPROVED", "mode": "STRICT_EITL", "authorized_by": "QS", "confirmation_statement": "APPROVED"},
        "dispositions": disps,
    }
    with pytest.raises(EITLGateError) as exc:
        validate_mapping_contract(insp, bad_map, [pdf_path])
    assert any("E_PDF_UNVERIFIED_SCALE" in str(v) for v in exc.value.violations)

    # 2. Must SUCCEED when acknowledged at verified 0.200 scale -> exact 16 * 10 = 160.00 m2
    ok_map = copy.deepcopy(bad_map)
    ok_map["unit_scale_to_m"] = 0.200
    ok_map["acknowledge_scale_mismatch"] = True
    res = run_calculation([pdf_path], copy.deepcopy(insp), ok_map, proofs_dir=tmp_path / "proofs")
    assert abs(res.groups[0].net_total - 160.0) < 0.05


def test_pdf_same_page_mixed_scale_nts_elevation_and_borderless_schedule(tmp_path: Path) -> None:
    # Page 1: Left viewport (SCALE 1:100) + Right viewport (DETAIL NTS) using real clip rects
    p1_stream = (
        "q 0 0 0 RG 0.8 w\n"
        "/OC /L1 BDC\n"
        # Left viewport clip [20, 40, 140, 180]
        + "q\n"
        + _rect_cmd(20.0, 40.0, 120.0, 140.0, "W n")
        + _rect_cmd(30.0, 70.0, 80.0, 60.0, "S")
        + "Q\n"
        # Right viewport clip [165, 40, 275, 180]
        + "q\n"
        + _rect_cmd(165.0, 40.0, 110.0, 140.0, "W n")
        + _rect_cmd(180.0, 70.0, 70.0, 60.0, "S")
        + "Q\n"
        + "EMC\n"
        + "/OC /L2 BDC\n"
        + "0.3 w\n"
        + _line_cmd(30.0, 62.0, 110.0, 62.0)
        + "0 0 0 rg\n"
        + _text_cmd(62.0, 63.0, "8.00 m", 8.0)
        + _text_cmd(35.0, 45.0, "GROUND FLOOR PLAN SCALE 1:100", 8.5)
        + _text_cmd(185.0, 45.0, "TYPICAL WALL DETAIL SCALE NTS", 8.5)
        + "EMC\nQ\n"
    )
    # Page 2: Elevation sheet
    p2_stream = (
        "q 0 0 0 RG 0.8 w\n"
        "/OC /L1 BDC\n"
        + _rect_cmd(50.0, 50.0, 100.0, 60.0, "S")
        + "EMC\n"
        + "/OC /L2 BDC\n"
        + "0 0 0 rg\n"
        + _text_cmd(50.0, 25.0, "NORTH ELEVATION SCALE 1:100", 11.0)
        + "EMC\nQ\n"
    )
    # Page 3: Borderless column-aligned Door/Window schedule (NO grid borders!)
    p3_stream = (
        "q 0 0 0 rg\n"
        + _text_cmd(30.0, 175.0, "DOOR AND WINDOW SCHEDULE", 12.0)
        + _text_cmd(30.0, 155.0, "MARK", 9.0)
        + _text_cmd(70.0, 155.0, "DESCRIPTION", 9.0)
        + _text_cmd(150.0, 155.0, "SIZE", 9.0)
        + _text_cmd(200.0, 155.0, "QTY", 9.0)
        + _text_cmd(30.0, 145.0, "D1", 9.0)
        + _text_cmd(70.0, 145.0, "Timber Entry Door", 9.0)
        + _text_cmd(150.0, 145.0, "0.90 x 2.10", 9.0)
        + _text_cmd(200.0, 145.0, "4", 9.0)
        + _text_cmd(30.0, 135.0, "W1", 9.0)
        + _text_cmd(70.0, 135.0, "Aluminum Window", 9.0)
        + _text_cmd(150.0, 135.0, "1.50 x 1.20", 9.0)
        + _text_cmd(200.0, 135.0, "6", 9.0)
        + "Q\n"
    )
    pdf_path = _build_raw_pdf(
        tmp_path / "multiview_and_borderless_sched.pdf",
        [
            {"w_mm": 297.0, "h_mm": 210.0, "ocgs": {"L1": "A-PLAN", "L2": "A-ANNO"}, "stream": p1_stream},
            {"w_mm": 297.0, "h_mm": 210.0, "ocgs": {"L1": "A-PLAN", "L2": "A-ANNO"}, "stream": p2_stream},
            {"w_mm": 297.0, "h_mm": 210.0, "stream": p3_stream},
        ],
    )
    insp = create_adapter([pdf_path]).inspect().to_dict()
    insp["inspection_sha256"] = compute_inspection_hash(insp)

    # Verify same-page mixed-scale viewports split into 2 views on page 1 (1 scaled PLAN, 1 NTS)
    p1_views = [v for v in insp["views"] if v["page_index"] == 1]
    assert len(p1_views) == 2
    nts_views = [v for v in p1_views if v["is_nts"]]
    plan_views = [v for v in p1_views if not v["is_nts"]]
    assert len(nts_views) == 1 and len(plan_views) == 1

    # Verify page 2 is ELEVATION and page 3 is SCHEDULE_TABLE_SHEET with extracted borderless schedule!
    p2_views = [v for v in insp["views"] if v["page_index"] == 2]
    assert p2_views and p2_views[0]["view_type"] == "ELEVATION"
    pages_meta = insp["intelligence"]["pdf_calibration"]["pages"]
    assert pages_meta[2]["sheet_role"] == "SCHEDULE_TABLE_SHEET"

    scheds = [ExtractedSchedule(**s) for s in insp["intelligence"]["schedules"]]
    openings = parse_schedule_opening_lookup(scheds)
    assert "D1" in openings and "W1" in openings
    assert round(openings["D1"]["qty"]) == 4
    assert round(openings["W1"]["qty"]) == 6

    # Check 8 must block mapping the NTS viewport!
    disps = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
    bad_nts_map = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "unit_scale_to_m": 0.1,
        "mom_standard": "POMI",
        "coding_system": "CSI_MASTERFORMAT",
        "approval": {"status": "APPROVED", "mode": "STRICT_EITL", "authorized_by": "QS", "confirmation_statement": "APPROVED"},
        "dispositions": disps,
        "plans": [
            {
                "plan_id": "01_NTS",
                "title": "NTS Detail",
                "view_id": nts_views[0]["view_id"],
                "dispositions": {
                    "A-PLAN": {"status": "MAPPED", "code": "03 30 00", "title": "Detail", "discipline": "Arch", "measurement_mode": "closed_polygon_area"}
                },
            }
        ],
    }
    with pytest.raises(EITLGateError) as exc_nts:
        validate_mapping_contract(insp, bad_nts_map, [pdf_path])
    assert any("E_PDF_NTS_BLOCKED" in str(v) for v in exc_nts.value.violations)

    # Non-plan elevation extrusion must also be blocked!
    bad_elev_map = copy.deepcopy(bad_nts_map)
    bad_elev_map["plans"][0]["view_id"] = p2_views[0]["view_id"]
    bad_elev_map["plans"][0]["dispositions"]["A-PLAN"] = {
        "status": "MAPPED",
        "code": "04 22 00",
        "title": "Elev Wall",
        "discipline": "Arch",
        "measurement_mode": "vertical_wall_area",
        "height_m": 3.0,
    }
    with pytest.raises(EITLGateError) as exc_el:
        validate_mapping_contract(insp, bad_elev_map, [pdf_path])
    assert any("elevation/section" in str(v).lower() or "non-plan" in str(v).lower() for v in exc_el.value.violations)


def test_pdf_packet_and_manual_two_point_calibration_anchors(tmp_path: Path) -> None:
    # Uncalibrated plan PDF (zero scale text, zero dim text) + separate schedule PDF passed as PDF_PACKET
    plan_stream = "q 0 0 0 RG 0.8 w\n/OC /L1 BDC\n" + _rect_cmd(50.0, 50.0, 100.0, 60.0, "S") + "EMC\nQ\n"
    sched_stream = (
        "q 0 0 0 rg\n"
        + _text_cmd(30.0, 170.0, "DOOR SCHEDULE", 11.0)
        + _text_cmd(30.0, 150.0, "MARK", 9.0)
        + _text_cmd(100.0, 150.0, "SIZE", 9.0)
        + _text_cmd(160.0, 150.0, "QTY", 9.0)
        + _text_cmd(30.0, 140.0, "D1", 9.0)
        + _text_cmd(100.0, 140.0, "1.00 x 2.20", 9.0)
        + _text_cmd(160.0, 140.0, "3", 9.0)
        + "Q\n"
    )
    plan_pdf = _build_raw_pdf(tmp_path / "01_uncal_plan.pdf", [{"w_mm": 297.0, "h_mm": 210.0, "ocgs": {"L1": "A-SLAB"}, "stream": plan_stream}])
    sched_pdf = _build_raw_pdf(tmp_path / "02_door_sched.pdf", [{"w_mm": 297.0, "h_mm": 210.0, "stream": sched_stream}])

    adapter = create_adapter([plan_pdf, sched_pdf])
    assert isinstance(adapter, PDFAdapter)
    insp = adapter.inspect().to_dict()
    insp["inspection_sha256"] = compute_inspection_hash(insp)
    assert insp["source_format"] == "PDF_PACKET"
    assert len(insp["views"]) == 2
    assert any(d["code"] == "PDF_UNVERIFIED_SCALE" for d in insp["defects"])

    disps = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
    disps["A-SLAB"] = {
        "status": "MAPPED",
        "code": "03 30 00",
        "title": "Floor Slab",
        "discipline": "Structural",
        "measurement_mode": "closed_polygon_area",
    }
    # 1. DELEGATED_BEST_PRACTICES without manual anchors must BLOCK on unverified PDF scale!
    uncal_map = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "unit_scale_to_m": 0.1,
        "mom_standard": "POMI",
        "coding_system": "CSI_MASTERFORMAT",
        "active_view_ids": [insp["views"][0]["view_id"]],
        "approval": {"status": "APPROVED", "mode": "DELEGATED_BEST_PRACTICES", "authorized_by": "QS", "confirmation_statement": "APPROVED"},
        "dispositions": disps,
    }
    with pytest.raises(EITLGateError) as exc_uncal:
        validate_mapping_contract(insp, uncal_map, [plan_pdf, sched_pdf])
    assert any("E_PDF_UNVERIFIED_SCALE" in str(v) for v in exc_uncal.value.violations)

    # 2. Supplying manual two-point calibration anchor (100mm -> 15.0m => scale 0.15 m/mm) unlocks exact 15m * 9m = 135.00 m2!
    cal_map = copy.deepcopy(uncal_map)
    cal_map["unit_scale_to_m"] = 0.15
    cal_map["calibration_anchors"] = [
        {"p1_mm": [50.0, 50.0], "p2_mm": [150.0, 50.0], "real_length_m": 15.0, "label": "Known South Bay 15.0m"}
    ]
    res = run_calculation([plan_pdf, sched_pdf], copy.deepcopy(insp), cal_map, proofs_dir=tmp_path / "proofs")
    assert abs(res.groups[0].net_total - 135.0) < 0.05
    assert any((tmp_path / "proofs").glob("*.png"))


def test_pdf_low_dpi_quarantine_and_arabic_normalization(tmp_path: Path) -> None:
    # 1. Arabic RTL & Presentation Forms normalization (zero LGPL python-bidi)
    norm_pres = normalize_pdf_text("\ufe8e\ufedf\ufee4\ufec4\ufe92\ufea8")  # المطبخ in presentation forms
    assert norm_pres.is_arabic and "المطبخ" in norm_pres.text
    norm_digits = normalize_pdf_text("١٢.٥٠ م")
    assert "12.50" in norm_digits.text

    # 2. Low-DPI blurry 65 DPI uncalibrated raster scan must be QUARANTINED and blocked by Check 8
    im = Image.new("RGB", (680, 480), (242, 240, 236))
    draw = ImageDraw.Draw(im)
    draw.rectangle([100, 100, 560, 380], outline=(80, 80, 80), width=4)
    stream = f"q {_mm(297.0)} 0 0 {_mm(210.0)} 0 0 cm /Im1 Do Q\n"
    pdf_path = _build_raw_pdf(tmp_path / "low_dpi_quarantine.pdf", [{"w_mm": 297.0, "h_mm": 210.0, "images": {"Im1": im}, "stream": stream}])
    insp = create_adapter([pdf_path]).inspect().to_dict()
    insp["inspection_sha256"] = compute_inspection_hash(insp)
    dcodes = {d["code"] for d in insp["defects"]}
    assert "PDF_LOW_DPI_UNMEASURABLE" in dcodes
    assert "PDF_UNVERIFIED_SCALE" in dcodes

    disps = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
    if not disps:
        disps = {}
    q_map = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "unit_scale_to_m": 0.1,
        "mom_standard": "POMI",
        "coding_system": "CSI_MASTERFORMAT",
        "approval": {"status": "APPROVED", "mode": "STRICT_EITL", "authorized_by": "QS", "confirmation_statement": "APPROVED"},
        "dispositions": disps,
        "plans": [
            {
                "plan_id": "01_Scan",
                "title": "Blurry Scan",
                "view_id": insp["views"][0]["view_id"],
                "dispositions": {
                    "PDF_RASTER_WALLS": {
                        "status": "MAPPED",
                        "code": "04 22 00",
                        "title": "Walls",
                        "discipline": "Arch",
                        "measurement_mode": "raw_length",
                    }
                },
            }
        ],
    }
    with pytest.raises(EITLGateError) as exc_q:
        validate_mapping_contract(insp, q_map, [pdf_path])
    assert any("E_PDF_RASTER_QUARANTINED" in str(v) for v in exc_q.value.violations)


def test_pdf_pure_python_tier0_fallback_without_pdfium(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Verify vector PDF inspection & exact QTO work with zero crashes when pypdfium2 is unavailable!
    import openqto.pdf_raster as pr_mod
    import openqto.pdf_text as pt_mod

    monkeypatch.setattr(pr_mod, "HAS_PYPDFIUM2", False)
    monkeypatch.setattr(pt_mod, "HAS_PYPDFIUM2", False)

    stream = (
        "q 0 0 0 RG 0.8 w\n"
        "/OC /L1 BDC\n"
        + _rect_cmd(50.0, 50.0, 120.0, 80.0, "S")
        + "EMC\n"
        + "/OC /L2 BDC\n"
        + "0.3 w\n"
        + _line_cmd(50.0, 42.0, 170.0, 42.0)
        + _line_cmd(178.0, 50.0, 178.0, 130.0)
        + "0 0 0 rg\n"
        + _text_cmd(100.0, 43.0, "12.00 m", 8.0)
        + _text_cmd(180.0, 88.0, "8.00 m", 8.0)
        + _text_cmd(50.0, 22.0, "FLOOR PLAN SCALE 1:100", 10.0)
        + "EMC\nQ\n"
    )
    pdf_path = _build_raw_pdf(
        tmp_path / "tier0_pure_python.pdf",
        [{"w_mm": 297.0, "h_mm": 210.0, "ocgs": {"L1": "A-SLAB", "L2": "A-DIM"}, "stream": stream}],
    )
    insp = create_adapter([pdf_path]).inspect().to_dict()
    insp["inspection_sha256"] = compute_inspection_hash(insp)
    assert abs(insp["header_units"]["recommended_unit_scale_to_m"] - 0.1) < 1e-4

    disps = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
    disps["A-SLAB"] = {
        "status": "MAPPED",
        "code": "03 30 00",
        "title": "Slab",
        "discipline": "Structural",
        "measurement_mode": "closed_polygon_area",
    }
    mapping = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "unit_scale_to_m": 0.1,
        "mom_standard": "POMI",
        "coding_system": "CSI_MASTERFORMAT",
        "approval": {"status": "APPROVED", "mode": "DELEGATED_BEST_PRACTICES", "authorized_by": "QS", "confirmation_statement": "APPROVED"},
        "dispositions": disps,
    }
    res = run_calculation([pdf_path], copy.deepcopy(insp), mapping, proofs_dir=tmp_path / "proofs")
    assert abs(res.groups[0].net_total - 96.0) < 0.05
    assert math.isfinite(res.groups[0].net_total)


def test_pdf_schedule_rejects_outer_structural_grid_and_detects_clinic_lab_rooms(tmp_path: Path) -> None:
    # A3 page (420x297mm) with outer sheet border + 3x3 structural grid (A,B,C / 1,2,3) + 4 rooms + small 3-row schedule
    stream = (
        "q 0 0 0 RG 0.4 w\n"
        # Outer sheet border + structural grid lines (giant bays >= 90mm tall!)
        + _rect_cmd(10.0, 10.0, 400.0, 277.0, "S")
        + _line_cmd(20.0, 40.0, 340.0, 40.0)
        + _line_cmd(20.0, 140.0, 340.0, 140.0)
        + _line_cmd(20.0, 240.0, 340.0, 240.0)
        + _line_cmd(40.0, 20.0, 40.0, 260.0)
        + _line_cmd(180.0, 20.0, 180.0, 260.0)
        + _line_cmd(320.0, 20.0, 320.0, 260.0)
        # 4 closed room polygons inside grid bays
        + "/OC /L1 BDC\n"
        + _rect_cmd(40.0, 40.0, 140.0, 100.0, "S")
        + _rect_cmd(180.0, 40.0, 140.0, 100.0, "S")
        + _rect_cmd(40.0, 140.0, 140.0, 100.0, "S")
        + _rect_cmd(180.0, 140.0, 140.0, 100.0, "S")
        + "EMC\n"
        # Compact real 3-row Door/Window schedule in top-right corner (row height = 8mm)
        + "/OC /L2 BDC\n"
        + _line_cmd(335.0, 268.0, 405.0, 268.0)
        + _line_cmd(335.0, 260.0, 405.0, 260.0)
        + _line_cmd(335.0, 252.0, 405.0, 252.0)
        + _line_cmd(335.0, 244.0, 405.0, 244.0)
        + _line_cmd(335.0, 236.0, 405.0, 236.0)
        + _line_cmd(335.0, 236.0, 335.0, 268.0)
        + _line_cmd(355.0, 236.0, 355.0, 268.0)
        + _line_cmd(380.0, 236.0, 380.0, 268.0)
        + _line_cmd(405.0, 236.0, 405.0, 268.0)
        + "0 0 0 rg\n"
        # Grid bubbles
        + _text_cmd(38.0, 264.0, "A", 8.0)
        + _text_cmd(178.0, 264.0, "B", 8.0)
        + _text_cmd(318.0, 264.0, "C", 8.0)
        + _text_cmd(14.0, 40.0, "1", 8.0)
        + _text_cmd(14.0, 140.0, "2", 8.0)
        + _text_cmd(14.0, 240.0, "3", 8.0)
        # 4 distinct room labels (clinic, lab, exam, reception)
        + _text_cmd(85.0, 90.0, "Clinic Exam 201", 9.0)
        + _text_cmd(225.0, 90.0, "Patient Reception 202", 9.0)
        + _text_cmd(85.0, 190.0, "Analysis Lab 203", 9.0)
        + _text_cmd(225.0, 190.0, "Sterilization 204", 9.0)
        # Real schedule texts
        + _text_cmd(340.0, 271.0, "DOOR SCHEDULE", 8.0)
        + _text_cmd(338.0, 262.0, "MARK", 7.0)
        + _text_cmd(358.0, 262.0, "SIZE", 7.0)
        + _text_cmd(384.0, 262.0, "QTY", 7.0)
        + _text_cmd(338.0, 254.0, "D1", 7.0)
        + _text_cmd(358.0, 254.0, "1.00 x 2.20", 7.0)
        + _text_cmd(384.0, 254.0, "2", 7.0)
        + _text_cmd(338.0, 246.0, "W1", 7.0)
        + _text_cmd(358.0, 246.0, "1.50 x 1.20", 7.0)
        + _text_cmd(384.0, 246.0, "3", 7.0)
        + _text_cmd(338.0, 238.0, "V1", 7.0)
        + _text_cmd(358.0, 238.0, "0.60 x 0.60", 7.0)
        + _text_cmd(384.0, 238.0, "1", 7.0)
        + _text_cmd(40.0, 16.0, "FLOOR PLAN SCALE 1:50", 9.0)
        + "EMC\nQ\n"
    )
    pdf_path = _build_raw_pdf(
        tmp_path / "grid_vs_schedule.pdf",
        [{"w_mm": 420.0, "h_mm": 297.0, "ocgs": {"L1": "A-FLOOR", "L2": "A-SCHED"}, "stream": stream}],
    )
    insp = create_adapter([pdf_path]).inspect().to_dict()
    scheds = insp["intelligence"]["schedules"]
    assert len(scheds) == 1, f"Outer structural grid must not be parsed as schedule, got: {scheds}"
    assert len(scheds[0]["rows"]) == 3
    rooms = insp["intelligence"]["rooms"]
    assert len(rooms) == 4, f"Expected all 4 rooms matched, got: {[r['name'] for r in rooms]}"


def test_pdf_colored_stamp_preserves_dark_wall_ink_and_separates_rooms() -> None:
    import numpy as np

    from openqto.pdf_raster import HAS_OPENCV, _extract_raster_walls_and_rooms, _preprocess_blueprint_image

    if not HAS_OPENCV:
        pytest.skip("OpenCV not installed")

    # 200 DPI sepia blueprint (1600x1200 px ~ 203x152mm) with two rooms separated by a dark interior wall
    # and a translucent red stamp overlapping the top of the interior partition wall!
    im = Image.new("RGBA", (1600, 1200), (242, 234, 214, 255))
    draw = ImageDraw.Draw(im)
    # Outer solid dark walls (width ~18 px = ~2.3 mm) + middle partition wall
    draw.rectangle([200, 200, 1400, 900], outline=(18, 16, 14, 255), width=20)
    draw.rectangle([790, 200, 810, 900], fill=(18, 16, 14, 255))
    # Translucent red review stamp right across the top of the middle partition wall
    overlay = Image.new("RGBA", (1600, 1200), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    odraw.rectangle([620, 220, 980, 360], fill=(210, 40, 40, 110), outline=(200, 25, 25, 160), width=6)
    composited = Image.alpha_composite(im, overlay).convert("RGB")
    rgb = np.asarray(composited)

    _deskew, binary, _skew, _cyan, had_stamp, _sharp = _preprocess_blueprint_image(rgb)
    assert had_stamp is True
    items, _wmask = _extract_raster_walls_and_rooms(binary, 203.2, 152.4, 1, 0.0)
    room_items = [it for it in items if it.layer == "PDF_RASTER_ROOMS"]
    assert len(room_items) == 2, f"Stamp over partition wall must NOT merge the two rooms (got {len(room_items)})"

