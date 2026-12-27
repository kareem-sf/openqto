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


def test_pdf_dimdle_overhang_compensation_and_anti_hallucination_guards(tmp_path: Path) -> None:
    """Verifies DIMDLE (+3.0mm tick overhang) compensation, prose/comma-elevation rejection, and NTS guard."""
    from openqto.pdf_scale import parse_dimension_string_to_m

    # Prose museum captions, paper dimensions, leading-comma fragments, and signed elevations MUST be rejected
    assert parse_dimension_string_to_m("Druck auf Papier 52,9 x 40,8 cm") == (None, "")
    assert parse_dimension_string_to_m(",007m") == (None, "")
    assert parse_dimension_string_to_m("007m +12") == (None, "")
    assert parse_dimension_string_to_m("+3.60 m") == (None, "")
    assert parse_dimension_string_to_m("12.00 m") == (12.0, "metric")
    assert parse_dimension_string_to_m("4800") == (4.8, "bare_mm")

    # 1:100 plan where every dimension line has +3.00mm architectural tick overhang (DIMDLE=1.5mm each side)
    stream = (
        "q 0 0 0 RG 0.4 w\n"
        "/OC /L1 BDC\n"
        + _rect_cmd(50.0, 50.0, 120.0, 80.0, "S")
        + "EMC\n/OC /L2 BDC\n"
        + _line_cmd(48.5, 138.0, 81.5, 138.0)   # 30.0 + 3.0 = 33.0 mm for 3000 mm
        + _line_cmd(78.5, 138.0, 126.5, 138.0)  # 45.0 + 3.0 = 48.0 mm for 4500 mm
        + _line_cmd(48.5, 146.0, 171.5, 146.0)  # 120.0 + 3.0 = 123.0 mm for 12000 mm
        + _line_cmd(40.0, 48.5, 40.0, 131.5)    # 80.0 + 3.0 = 83.0 mm for 8000 mm
        + _text_cmd(61.0, 140.0, "3000", 7.0)
        + _text_cmd(98.0, 140.0, "4500", 7.0)
        + _text_cmd(105.0, 148.0, "12000", 7.0)
        + _text_cmd(32.0, 88.0, "8000", 7.0)
        + _text_cmd(50.0, 22.0, "GROUND FLOOR PLAN SCALE 1:100", 9.0)
        + "EMC\nQ\n"
    )
    pdf_path = _build_raw_pdf(
        tmp_path / "dimdle_overhang_1_100.pdf",
        [{"w_mm": 297.0, "h_mm": 210.0, "ocgs": {"L1": "A-WALL", "L2": "A-DIMS"}, "stream": stream}],
    )
    insp = create_adapter([pdf_path]).inspect().to_dict()
    cal = insp["intelligence"]["pdf_calibration"]["pages"][0]["calibration"]
    assert cal["has_scale_mismatch"] is False, f"DIMDLE overhang should NOT trigger false mismatch: {cal}"
    assert abs(cal["verified_scale_to_m"] - 0.100) < 0.001
    assert cal["anisotropic_drift_pct"] < 0.5


def test_strict_measurement_mode_gate_entity_count_and_pdf_opening_deduction(tmp_path: Path) -> None:
    """Verifies invalid measurement_mode is strictly locked, entity_count works, and PDF opening tags deduct cleanly."""
    stream = (
        "q 0 0 0 RG 0.8 w\n"
        "/OC /L1 BDC\n"
        + _line_cmd(50.0, 70.0, 150.0, 70.0)  # 10.00 m outer face at 1:100
        + _line_cmd(50.0, 72.0, 150.0, 72.0)  # 10.00 m inner face (0.20 m wall)
        + "EMC\n/OC /L2 BDC\n"
        + "0.1 0.1 0.1 rg\n"
        + _rect_cmd(50.0, 70.0, 3.0, 3.0, "f")
        + _rect_cmd(147.0, 70.0, 3.0, 3.0, "f")
        + "EMC\n/OC /L3 BDC\n"
        + _line_cmd(50.0, 58.0, 150.0, 58.0)
        + _line_cmd(40.0, 70.0, 40.0, 120.0)
        + _text_cmd(95.0, 60.0, "10.00 m", 8.0)
        + _text_cmd(32.0, 92.0, "5.00 m", 8.0)
        + _text_cmd(95.0, 71.0, "D1", 7.0)  # Door tag on wall!
        + _text_cmd(50.0, 20.0, "FLOOR PLAN SCALE 1:100", 8.0)
        + _text_cmd(50.0, 100.0, "FFL +0.00", 8.0)
        + _text_cmd(50.0, 110.0, "SSL +3.00", 8.0)
        + _text_cmd(80.0, 110.0, "CL-01", 8.0)
        + "EMC\nQ\n"
    )
    pdf_path = _build_raw_pdf(
        tmp_path / "strict_modes_and_openings.pdf",
        [{"w_mm": 297.0, "h_mm": 210.0, "ocgs": {"L1": "A-WALL", "L2": "S-COLS", "L3": "A-DIMS"}, "stream": stream}],
    )
    insp = create_adapter([pdf_path]).inspect().to_dict()
    insp["inspection_sha256"] = compute_inspection_hash(insp)

    # CL-01 finish tag must NOT be parsed as -1.00 m spot level
    lvl_vals = [lv["elevation_value"] for lv in insp["intelligence"]["spot_levels"]]
    assert -1.0 not in lvl_vals

    # 1. Invalid measurement_mode MUST lock validate (never silently drop!)
    bad_disps = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
    bad_disps["A-WALL"] = {"status": "MAPPED", "code": "04", "title": "Walls", "measurement_mode": "linear_length_bogus"}
    bad_map = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "unit_scale_to_m": 0.1,
        "mom_standard": "POMI",
        "approval": {"status": "APPROVED", "mode": "DELEGATED_BEST_PRACTICES", "authorized_by": "QS", "confirmation_statement": "OK"},
        "dispositions": bad_disps,
    }
    with pytest.raises(EITLGateError) as exc_info:
        validate_mapping_contract(insp, bad_map, [pdf_path])
    assert any("unrecognized measurement_mode" in v for v in exc_info.value.violations)

    # 2. Valid entity_count + PDF_TEXT opening deduction (D1 = 1.00 x 2.00 = 2.00 m2 deducted from 10*3 = 30.00 m2 -> 28.00 m2)
    good_disps = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
    good_disps["A-WALL"] = {
        "status": "MAPPED",
        "code": "04 22 00",
        "title": "Masonry Walls",
        "discipline": "Architectural",
        "measurement_mode": "vertical_wall_area",
        "double_line_wall": True,
        "height_m": 3.0,
        "dimension_evidence_ref": "LEVEL_DELTA:0.0->3.0",
    }
    good_disps["S-COLS"] = {
        "status": "MAPPED",
        "code": "03 30 00",
        "title": "Steel Column Symbols",
        "discipline": "Structural",
        "measurement_mode": "entity_count",
    }
    good_map = {
        **bad_map,
        "opening_schedule": {"D1": {"width_m": 1.0, "height_m": 2.0}},
        "dispositions": good_disps,
    }
    res = run_calculation([pdf_path], copy.deepcopy(insp), good_map)
    by_code = {g.code: g for g in res.groups}
    assert by_code["03 30 00"].net_total == 2.0
    assert by_code["03 30 00"].unit == "No."
    assert abs(by_code["04 22 00"].gross_total - 30.0) < 0.05
    assert abs(by_code["04 22 00"].deduction_total - 2.0) < 0.05
    assert abs(by_code["04 22 00"].net_total - 28.0) < 0.05


def test_multilingual_non_plan_classification_and_unresolved_ocg_fallback(tmp_path: Path) -> None:
    """Verifies German/Vietnamese/English Detail & Section roles plus unresolved /OC tag fallback to STYLE_*."""
    from openqto.pdf_text import classify_pdf_sheet_role

    vt1, sr1, _, _ = classify_pdf_sheet_role(["Schnitt A-A", "M 1:100"], vector_item_count=500, schedules_count=0, has_raster_plan=False)
    assert vt1 == "SECTION" and sr1 == "ELEVATION_OR_SECTION"

    vt2, sr2, _, _ = classify_pdf_sheet_role(["TYPICAL DETAILS", "1:10"], vector_item_count=80, schedules_count=0, has_raster_plan=False)
    assert vt2 == "DETAIL" and sr2 == "DETAIL_OR_NTS"

    vt3, sr3, _, _ = classify_pdf_sheet_role(
        ["KT-03"], vector_item_count=120, schedules_count=0, has_raster_plan=False, layer_entity_counts={"A-ELEV": 95, "A-ANNO": 25}
    )
    assert vt3 == "ELEVATION" and sr3 == "ELEVATION_OR_SECTION"

    # Unresolved /OC /MC0 without /Resources/Properties must fall back to STYLE_* clustering (not layer 'MC0')
    stream = "q 0 0 0 RG 0.8 w\n/OC /MC0 BDC\n" + _rect_cmd(50.0, 50.0, 80.0, 40.0, "S") + "EMC\nQ\n"
    pdf_path = _build_raw_pdf(tmp_path / "unresolved_ocg.pdf", [{"w_mm": 297.0, "h_mm": 210.0, "stream": stream}])
    insp = create_adapter([pdf_path]).inspect().to_dict()
    names = {lp["name"] for lp in insp["layers_or_classes"]}
    assert "MC0" not in names
    assert any(n.startswith("STYLE_") for n in names)


def test_table_row_stack_exclusion_and_cross_viewport_scale_isolation(tmp_path: Path) -> None:
    """Table row divider stacks carrying flow-rate/numeric cells must NEVER poison page or viewport scale calibration."""
    # Left: 1:50 floor plan with true 5.00 m (=100 mm) and 4.00 m (=80 mm) dimensions
    # Right: borderless table stack (4 identical-span horizontal lines 150 mm wide, 4.5 mm apart) with numbers 1.77, 1.85, 1.95
    stream = (
        "q 0 0 0 RG 0.5 w\n"
        + _rect_cmd(20.0, 40.0, 100.0, 80.0, "S")
        + _line_cmd(20.0, 32.0, 120.0, 32.0)
        + _line_cmd(12.0, 40.0, 12.0, 120.0)
        + _text_cmd(65.0, 34.0, "5.00 m", 7.0)
        + _text_cmd(5.0, 78.0, "4.00 m", 7.0)
        + _text_cmd(20.0, 15.0, "FLOOR PLAN SCALE 1:50", 8.0)
        # Table row stack (4 identical-span horizontal dividers 150 mm wide at 4.5 mm vertical pitch)
        + _line_cmd(140.0, 100.0, 290.0, 100.0)
        + _line_cmd(140.0, 95.5, 290.0, 95.5)
        + _line_cmd(140.0, 91.0, 290.0, 91.0)
        + _line_cmd(140.0, 86.5, 290.0, 86.5)
        + _text_cmd(212.0, 101.0, "1.77", 6.0)
        + _text_cmd(212.0, 96.5, "1.85", 6.0)
        + _text_cmd(212.0, 92.0, "1.95", 6.0)
        + _text_cmd(212.0, 87.5, "1.88", 6.0)
        + "Q\n"
    )
    pdf_path = _build_raw_pdf(tmp_path / "table_poison_guard.pdf", [{"w_mm": 320.0, "h_mm": 210.0, "stream": stream}])
    insp = create_adapter([pdf_path]).inspect().to_dict()
    cal = insp["intelligence"]["pdf_calibration"]["pages"][0]["calibration"]
    assert cal["has_scale_mismatch"] is False, f"Table row numbers must NOT poison scale: {cal}"
    assert abs(cal["verified_scale_to_m"] - 0.05) < 0.001
    assert cal["calibration_confidence"] in ("HIGH", "MEDIUM")


def test_smooth_bezier_pipe_bends_preserved_not_outlined_text(tmp_path: Path) -> None:
    """Small smooth stroked 180-degree Bezier U-turn bends must remain on vector layers (never diverted to PDF_OUTLINED_TEXT)."""
    # Build 20 smooth 3mm-diameter blue & black U-turn arcs using PDF cubic Bezier 'c' operator
    cmds = ["q 0 0 1 RG 0.4 w\n"]
    for i in range(10):
        x0 = (30.0 + i * 8.0) * MM_TO_PT
        y0 = 100.0 * MM_TO_PT
        r = 1.5 * MM_TO_PT
        k = r * 1.3333
        cmds.append(f"{x0:.2f} {y0:.2f} m {x0:.2f} {y0 + k:.2f} {x0 + 2*r:.2f} {y0 + k:.2f} {x0 + 2*r:.2f} {y0:.2f} c S\n")
    cmds.append("0 0 0 RG 0.4 w\n")
    for i in range(10):
        x0 = (30.0 + i * 8.0) * MM_TO_PT
        y0 = 80.0 * MM_TO_PT
        r = 1.5 * MM_TO_PT
        k = r * 1.3333
        cmds.append(f"{x0:.2f} {y0:.2f} m {x0:.2f} {y0 + k:.2f} {x0 + 2*r:.2f} {y0 + k:.2f} {x0 + 2*r:.2f} {y0:.2f} c S\n")
    cmds.append("Q\n")
    pdf_path = _build_raw_pdf(tmp_path / "pipe_bends.pdf", [{"w_mm": 297.0, "h_mm": 210.0, "stream": "".join(cmds)}])
    insp = create_adapter([pdf_path]).inspect().to_dict()
    counts = {lp["name"]: lp["entity_count"] for lp in insp["layers_or_classes"]}
    assert counts.get("PDF_OUTLINED_TEXT", 0) == 0, f"Smooth open pipe bends must NOT be classified as outlined text: {counts}"
    assert sum(v for k, v in counts.items() if k.startswith("STYLE_")) == 20


def test_cp1251_cyrillic_script_purity_and_collision_free_disambig_filenames() -> None:
    """CP1251 Russian mojibake recovers cleanly without Arabic corruption; non-ASCII layer slugs never collide."""
    from openqto.arabic_text import _try_cp1256_mojibake_recovery
    from openqto.visualizer import _safe_filename

    # Simulate Latin-1 misdecoded CP1251 Russian strings (mixed case + all-caps ВХОД)
    ru_plan_garbled = "Обмерный план".encode("cp1251").decode("latin-1")
    ru_vhod_garbled = "ВХОД".encode("cp1251").decode("latin-1")
    dec_plan, ch1 = _try_cp1256_mojibake_recovery(ru_plan_garbled)
    dec_vhod, ch2 = _try_cp1256_mojibake_recovery(ru_vhod_garbled)
    assert ch1 and dec_plan == "Обмерный план"
    assert ch2 and dec_vhod == "ВХОД"

    # Simulate Latin-1 misdecoded CP1256 Arabic string (must still recover to Arabic!)
    ar_garbled = "المسقط الأفقي".encode("cp1256").decode("latin-1")
    dec_ar, ch3 = _try_cp1256_mojibake_recovery(ar_garbled)
    assert ch3 and dec_ar == "المسقط الأفقي"

    # Collision-free non-ASCII filenames
    slugs = {_safe_filename(name) for name in ("стены", "фундамент", "حوائط", "أعمدة")}
    assert len(slugs) == 4


def test_datum_code_citations_ambiguous_role_and_unpaired_wall_gates(tmp_path: Path) -> None:
    """Verifies datum/code citations keep PLAN role, and Smart-Balance Gates 1 & 2 lock and unlock deterministically."""
    from openqto.pdf_text import classify_pdf_sheet_role

    vt, sr, _, _ = classify_pdf_sheet_role(
        ["BUILDING PLAN", "FINISH SURFACE ELEVATION RELATIVE TO DATUM", "PER CBC SECTION 907.2.10.3.", "PLANS AND SECTIONS."],
        vector_item_count=500,
        schedules_count=0,
        has_raster_plan=False,
    )
    assert vt == "PLAN" and sr == "PLAN"

    # Flattened STYLE_* PDF with NO plan title text (AMBIGUOUS role), outer sheet border, 1 double-line wall (10m at 1:100),
    # plus 14 unpaired diagonal/non-parallel stray strokes on the same black style -> triggers BOTH Ambiguous Role & Unpaired Wall Contamination gates!
    stray = "".join(_line_cmd(25.0 + i * 18.0, 130.0, 32.0 + i * 18.0, 135.0 + (i % 5) * 4.5) for i in range(14))
    stream = (
        "q 0 0 0 RG 0.8 w\n"
        + _rect_cmd(5.0, 5.0, 287.0, 200.0, "S")  # Outer sheet border (>85% sheet span -> auto-filtered on STYLE_*)
        + _line_cmd(50.0, 70.0, 150.0, 70.0)  # 10.0 m wall face 1
        + _line_cmd(50.0, 72.0, 150.0, 72.0)  # 10.0 m wall face 2 (0.20 m wall)
        + stray
        + _line_cmd(50.0, 55.0, 150.0, 55.0)
        + _line_cmd(40.0, 70.0, 40.0, 120.0)
        + _text_cmd(95.0, 57.0, "10.00 m", 7.0)
        + _text_cmd(32.0, 92.0, "5.00 m", 7.0)
        + _text_cmd(200.0, 20.0, "SCALE 1:100", 7.0)
        + "Q\n"
    )
    pdf_path = _build_raw_pdf(tmp_path / "flattened_ambiguous_walls.pdf", [{"w_mm": 297.0, "h_mm": 210.0, "stream": stream}])
    insp = create_adapter([pdf_path]).inspect().to_dict()
    insp["inspection_sha256"] = compute_inspection_hash(insp)

    assert insp["views"][0]["calibration_evidence"]["role_confidence"] == "AMBIGUOUS"
    wall_layer = next(lp["name"] for lp in insp["layers_or_classes"] if lp["name"].startswith("STYLE_"))
    disps = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
    disps[wall_layer] = {
        "status": "MAPPED",
        "code": "04 22 00",
        "title": "Masonry Walls",
        "discipline": "Architectural",
        "measurement_mode": "vertical_wall_area",
        "double_line_wall": True,
        "height_m": 3.0,
    }
    base_map = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "unit_scale_to_m": 0.1,
        "mom_standard": "POMI",
        "approval": {"status": "APPROVED", "mode": "STRICT_EITL", "authorized_by": "QS", "confirmation_statement": "APPROVED"},
        "dispositions": disps,
    }
    # Gate 1 + Gate 2 must BOTH fire!
    with pytest.raises(EITLGateError) as exc_both:
        validate_mapping_contract(insp, base_map, [pdf_path])
    viols = " | ".join(exc_both.value.violations)
    assert "E_PDF_AMBIGUOUS_SHEET_ROLE" in viols
    assert "E_PDF_UNPAIRED_WALL_CONTAMINATION" in viols

    # Unlock with confirmed_view_type="PLAN" + paired_only=True -> measures ONLY the clean 10.0 m * 3.0 m = 30.0 m2 wall (border + stray excluded!)
    clean_map = copy.deepcopy(base_map)
    clean_map["confirmed_view_type"] = "PLAN"
    clean_map["dispositions"][wall_layer]["paired_only"] = True
    res = run_calculation([pdf_path], copy.deepcopy(insp), clean_map)
    assert abs(res.groups[0].net_total - 30.0) < 0.2


def test_bare_room_tag_rejection_and_delegated_scale_lock_without_stated_scale(tmp_path: Path) -> None:
    """Bare room/area tags stacked next to alphabetic agency labels must NOT produce false calibration;
    delegated mode must lock >3% scale deviation even when stated_scale is blank."""
    # 1. Floor plan with ZERO stated scale and ZERO dim lines, only stacked room/area tags near wall lines
    stream_room = (
        "q 0 0 0 RG 0.5 w\n"
        + _line_cmd(80.0, 50.0, 80.0, 78.81)  # 28.81 mm vertical wall
        + _line_cmd(140.0, 50.0, 140.0, 78.85)  # 28.85 mm vertical wall
        + _line_cmd(200.0, 50.0, 200.0, 64.92)  # 14.92 mm vertical wall
        + _text_cmd(78.0, 66.0, "3052", 3.2)
        + _text_cmd(78.0, 62.4, "NAVY NCIS OFFICE", 3.2)
        + _text_cmd(78.0, 58.8, "1857", 3.2)
        + _text_cmd(138.0, 66.0, "3024", 3.2)
        + _text_cmd(138.0, 62.4, "NAVY REL SUITE", 3.2)
        + _text_cmd(198.0, 58.0, "1580", 3.2)
        + _text_cmd(198.0, 61.6, "NAVY USMC P&R RF", 3.2)
        + _text_cmd(20.0, 180.0, "ARCHITECTURAL FLOOR PLAN", 8.0)
        + "Q\n"
    )
    pdf_room = _build_raw_pdf(tmp_path / "room_tags_no_dims.pdf", [{"w_mm": 297.0, "h_mm": 210.0, "stream": stream_room}])
    insp_room = create_adapter([pdf_room]).inspect().to_dict()
    cal_room = insp_room["intelligence"]["pdf_calibration"]["pages"][0]["calibration"]
    assert cal_room["verification_method"] == "UNVERIFIED", f"Room tags must NOT calibrate scale: {cal_room}"
    assert cal_room["verified_scale_to_m"] is None

    # 2. Plan with NO stated_scale, verified via explicit metric dims (10.00 m = 100 mm -> 0.10 m/mm):
    #    DELEGATED_BEST_PRACTICES must block a +50% wrong unit_scale_to_m (0.15) even though has_scale_mismatch is False!
    stream_ver = (
        "q 0 0 0 RG 0.6 w\n"
        + _rect_cmd(50.0, 60.0, 100.0, 50.0, "S")
        + _line_cmd(50.0, 48.0, 150.0, 48.0)
        + _line_cmd(40.0, 60.0, 40.0, 110.0)
        + _text_cmd(95.0, 50.0, "10.00 m", 7.0)
        + _text_cmd(32.0, 82.0, "5.00 m", 7.0)
        + _text_cmd(50.0, 180.0, "FLOOR PLAN", 8.0)
        + "Q\n"
    )
    pdf_ver = _build_raw_pdf(tmp_path / "verified_blank_stated.pdf", [{"w_mm": 297.0, "h_mm": 210.0, "stream": stream_ver}])
    insp_ver = create_adapter([pdf_ver]).inspect().to_dict()
    insp_ver["inspection_sha256"] = compute_inspection_hash(insp_ver)
    cal_ver = insp_ver["intelligence"]["pdf_calibration"]["pages"][0]["calibration"]
    assert cal_ver["has_scale_mismatch"] is False
    assert abs(cal_ver["verified_scale_to_m"] - 0.10) < 0.001

    ly = next(lp["name"] for lp in insp_ver["layers_or_classes"] if lp["name"].startswith("STYLE_"))
    disps = {lp["name"]: {"status": "EXCLUDED"} for lp in insp_ver["layers_or_classes"]}
    disps[ly] = {"status": "MAPPED", "code": "03 30 00", "title": "Slab", "discipline": "Struct", "measurement_mode": "closed_polygon_area"}
    bad_del = {
        "inspection_id": insp_ver["inspection_id"],
        "source_sha256": insp_ver["source_sha256"],
        "unit_scale_to_m": 0.15,  # +50% off verified 0.10!
        "mom_standard": "POMI",
        "approval": {"status": "APPROVED", "mode": "DELEGATED_BEST_PRACTICES", "authorized_by": "QS", "confirmation_statement": "OK"},
        "dispositions": disps,
    }
    with pytest.raises(EITLGateError) as exc_del:
        validate_mapping_contract(insp_ver, bad_del, [pdf_ver])
    assert any("deviates >3%" in str(v) for v in exc_del.value.violations)


def test_gapped_dimension_line_tick_to_tick_snap(tmp_path: Path) -> None:
    """Symmetrically gapped dimension strokes (gap between stroke end and gridline) must snap tick-to-tick."""
    # 4 bays of 4000 mm across 5 vertical gridlines spaced 56.444 mm apart (true scale = 4.0 / 56.444 = 0.070866 m/mm),
    # drawn with a 3.528 mm gap on each side of every gridline (stroke length = 49.389 mm -> raw ratio would be 0.08099!)
    grid_xs = [40.0 + i * 56.444 for i in range(5)]
    cmds = ["q 0 0 0 RG 0.5 w\n"]
    for gx in grid_xs:
        cmds.append(_line_cmd(gx, 40.0, gx, 160.0))
    for i in range(4):
        sx0 = grid_xs[i] + 3.528
        sx1 = grid_xs[i + 1] - 3.528
        cmds.append(_line_cmd(sx0, 150.0, sx1, 150.0))
        cmds.append(_text_cmd((sx0 + sx1) * 0.5 - 5.0, 152.0, "4000", 5.0))
    cmds.append(_text_cmd(40.0, 20.0, "GROUND FLOOR PLAN SCALE 1:100", 7.0))
    cmds.append("Q\n")
    pdf_path = _build_raw_pdf(tmp_path / "gapped_dims.pdf", [{"w_mm": 320.0, "h_mm": 210.0, "stream": "".join(cmds)}])
    insp = create_adapter([pdf_path]).inspect().to_dict()
    cal = insp["intelligence"]["pdf_calibration"]["pages"][0]["calibration"]
    assert cal["has_scale_mismatch"] is True
    assert abs(cal["verified_scale_to_m"] - (4.0 / 56.444)) < 0.0005, f"Expected tick-to-tick 0.070866, got {cal}"


def test_revit_elevation_datum_bubbles_and_paired_only_proof_geoms() -> None:
    """Revit level datum markers ('01. Ground Floor') must not override Elevation role; paired_geoms excludes unpaired strokes."""
    from shapely.geometry import LineString

    from openqto.geometry_ops import compute_paired_wall_centerlines
    from openqto.pdf_text import classify_pdf_sheet_role

    vt_el, sr_el, _, _ = classify_pdf_sheet_role(
        ["ELEVATIONS", "North Elevation", "South Elevation", "East Elevation", "01. Ground Floor", "02. First Floor"],
        vector_item_count=2000,
        schedules_count=0,
        has_raster_plan=False,
    )
    assert vt_el == "ELEVATION" and sr_el == "ELEVATION_OR_SECTION"

    vt_pl, sr_pl, _, _ = classify_pdf_sheet_role(
        ["FLOOR PLANS", "01. Ground Floor", "02. First Floor"],
        vector_item_count=2000,
        schedules_count=0,
        has_raster_plan=False,
    )
    assert vt_pl == "PLAN" and sr_pl == "PLAN"

    vt_mep, sr_mep, _, _ = classify_pdf_sheet_role(
        ["STUDIO CLASSROOM HVAC PLAN"],
        vector_item_count=500,
        schedules_count=0,
        has_raster_plan=False,
    )
    assert vt_mep == "PLAN" and sr_mep == "PLAN"

    # Paired-only proof geoms must include ONLY the 2 paired wall faces, NOT the stray diagonal segment
    segs = [
        LineString([(0.0, 0.0), (10.0, 0.0)]),
        LineString([(0.0, 0.2), (10.0, 0.2)]),
        LineString([(20.0, 20.0), (25.0, 28.0)]),  # unpaired stray stroke
    ]
    pw = compute_paired_wall_centerlines(segs, min_thickness_raw=0.05, max_thickness_raw=0.85)
    assert len(pw.paired_geoms) == 2
    assert abs(pw.paired_segments_length - 10.0) < 0.05


def test_compound_pdf_fill_hole_subtraction_and_isolated_column_protection(tmp_path: Path) -> None:
    """ISO 32000-1 compound fill (slab minus stairwell hole) must subtract holes, and isolated 3mm columns stay on OCG."""
    from openqto.pdf_stream import PT_TO_MM

    mm_to_pt = 1.0 / PT_TO_MM

    def _r(x: float, y: float, w: float, h: float) -> str:
        return f"{x*mm_to_pt:.3f} {y*mm_to_pt:.3f} {w*mm_to_pt:.3f} {h*mm_to_pt:.3f} re\n"

    # 100x100mm slab (100 m2 at 1:100) minus 30x30mm stairwell cutout (9 m2) -> 91.0 m2 exact!
    # Plus 2 isolated 3x3mm circular columns on S-COLS spaced 50mm apart (must NOT be stolen by PDF_OUTLINED_TEXT!)
    import math as _m

    def _circle_path(cx: float, cy: float, r: float, n: int = 16) -> str:
        pts = [(cx + r * _m.cos(2 * _m.pi * i / n), cy + r * _m.sin(2 * _m.pi * i / n)) for i in range(n)]
        out = [f"{pts[0][0]*mm_to_pt:.3f} {pts[0][1]*mm_to_pt:.3f} m\n"]
        for px, py in pts[1:]:
            out.append(f"{px*mm_to_pt:.3f} {py*mm_to_pt:.3f} l\n")
        out.append("h f\n")
        return "".join(out)

    stream = (
        "q 0.3 0.3 0.3 rg\n"
        "/OC /L1 BDC\n"
        + _r(40.0, 40.0, 100.0, 100.0)
        + _r(70.0, 70.0, 30.0, 30.0)
        + "f*\nEMC\n"
        "0 0 0 rg\n/OC /L2 BDC\n"
        + _circle_path(50.0, 50.0, 1.5)
        + _circle_path(120.0, 50.0, 1.5)
        + "EMC\n/OC /L3 BDC\n"
        + _line_cmd(40.0, 32.0, 140.0, 32.0)
        + _text_cmd(84.0, 34.0, "10.00 m", 6.0)
        + _text_cmd(40.0, 15.0, "FLOOR PLAN SCALE 1:100", 7.0)
        + "EMC\nQ\n"
    )
    pdf_path = _build_raw_pdf(
        tmp_path / "compound_slab_and_cols.pdf",
        [{"w_mm": 220.0, "h_mm": 180.0, "ocgs": {"L1": "S-SLAB", "L2": "S-COLS", "L3": "A-DIMS"}, "stream": stream}],
    )
    ad = create_adapter([pdf_path])
    insp = ad.inspect().to_dict()
    slab_items = [it for it in ad._items if it.layer == "S-SLAB"]
    assert len(slab_items) == 1
    assert abs(slab_items[0].geom.area * 0.01 - 91.0) < 0.05, f"Expected 91.0 m2, got {slab_items[0].geom.area * 0.01}"
    col_items = [it for it in ad._items if it.layer == "S-COLS"]
    assert len(col_items) == 2, f"Isolated 3mm circular columns must stay on S-COLS, got {len(col_items)}"
    assert not any(lp["name"] == "PDF_OUTLINED_TEXT" for lp in insp["layers_or_classes"])


def test_polygon_overlap_conservation_and_isoperimetric_wall_guards() -> None:
    """Overlapping polygons conserve Area(Union) exact; circular columns & nested diffusers excluded from wall pairing."""
    import math as _m

    from openqto._geom_compat import LineString, Polygon, unary_union
    from openqto.geometry_ops import (
        ExtractedGeomItem,
        compute_paired_wall_centerlines_from_items,
        decompose_overlapping_polygons,
        isoperimetric_ribbon_ratio,
    )

    # 1. Beam-column overlap conservation: 2 columns (1x1) + 1 beam (10x0.5) crossing both columns
    c1 = Polygon([(0, 0), (1, 0), (1, 1), (0, 1)])
    c2 = Polygon([(9, 0), (10, 0), (10, 1), (9, 1)])
    b1 = Polygon([(0, 0.25), (10, 0.25), (10, 0.75), (0, 0.75)])
    items = [
        ExtractedGeomItem("C1", "C1", "S-OUT", "PDF_POLY", "closed_poly", c1, c1.length, c1.area, True),
        ExtractedGeomItem("C2", "C2", "S-OUT", "PDF_POLY", "closed_poly", c2, c2.length, c2.area, True),
        ExtractedGeomItem("B1", "B1", "S-OUT", "PDF_POLY", "closed_poly", b1, b1.length, b1.area, True),
    ]
    decomp = decompose_overlapping_polygons(items, precedence="compact_first")
    net_sum = sum(r[1].area for r in decomp)
    ded_sum = sum(r[3] for r in decomp)
    union_area = unary_union([c1, c2, b1]).area
    assert abs(net_sum - union_area) < 1e-6
    assert abs(ded_sum - 1.0) < 1e-6  # 2 * (1.0 * 0.5) = 1.0 deducted from beam!
    # Columns keep full 1.00 each (compact_first)
    by_h = {r[0].handle: r[1].area for r in decomp}
    assert abs(by_h["C1"] - 1.0) < 1e-6 and abs(by_h["C2"] - 1.0) < 1e-6 and abs(by_h["B1"] - 4.0) < 1e-6

    # 2. Circular porch column & nested square diffuser excluded; curved wall + straight wall paired!
    assert isoperimetric_ribbon_ratio(c1) >= 0.99
    circ = Polygon([(5 + 0.3 * _m.cos(2 * _m.pi * i / 24), 5 + 0.3 * _m.sin(2 * _m.pi * i / 24)) for i in range(24)])
    diff_out = Polygon([(15, 5), (15.6, 5), (15.6, 5.6), (15, 5.6)])
    diff_in = Polygon([(15.15, 5.15), (15.45, 5.15), (15.45, 5.45), (15.15, 5.45)])
    w_outer = LineString([(0, 0), (10, 0)])
    w_inner = LineString([(0, 0.2), (10, 0.2)])
    # Quarter-circle curved concentric wall (r=4.0 and r=4.2, length ~ 0.5*pi*4.1 = 6.44)
    c_out = LineString([(20 + 4.2 * _m.cos(t), 4.2 * _m.sin(t)) for t in [_m.pi * 0.5 * i / 20 for i in range(21)]])
    c_in = LineString([(20 + 4.0 * _m.cos(t), 4.0 * _m.sin(t)) for t in [_m.pi * 0.5 * i / 20 for i in range(21)]])
    w_items = [
        ExtractedGeomItem("W1", "W1", "A-WALL", "PDF_LINE", "curve_or_line", w_outer, w_outer.length, 0.0, False),
        ExtractedGeomItem("W2", "W2", "A-WALL", "PDF_LINE", "curve_or_line", w_inner, w_inner.length, 0.0, False),
        ExtractedGeomItem("CO", "CO", "A-WALL", "PDF_PATH", "open_poly", c_out, c_out.length, 0.0, False),
        ExtractedGeomItem("CI", "CI", "A-WALL", "PDF_PATH", "open_poly", c_in, c_in.length, 0.0, False),
        ExtractedGeomItem("PC", "PC", "A-WALL", "PDF_POLY", "closed_poly", circ, circ.length, circ.area, True),
        ExtractedGeomItem("DO", "DO", "A-WALL", "PDF_POLY", "closed_poly", diff_out, diff_out.length, diff_out.area, True),
        ExtractedGeomItem("DI", "DI", "A-WALL", "PDF_POLY", "closed_poly", diff_in, diff_in.length, diff_in.area, True),
    ]
    pw, _ov, _used_segs = compute_paired_wall_centerlines_from_items(w_items, min_thickness_raw=0.08, max_thickness_raw=0.50)
    expected_len = 10.0 + (0.5 * _m.pi * 4.1)
    assert abs(pw.paired_segments_length - expected_len) < 0.35, f"Expected ~{expected_len:.2f}, got {pw.paired_segments_length:.2f}"
    # Compact circular column & nested square diffuser must NOT inflate paired wall length
    assert pw.unpaired_segments_length < 0.05


def test_slope_ratio_rejection_ansi_broken_dim_and_pdf_block_count_lock(tmp_path: Path) -> None:
    """Slope 1:100 rejected, ANSI broken-around-text dim stitched, block_count blocked on PDF, positional validate works."""
    from openqto.cli import build_parser
    from openqto.pdf_scale import parse_scale_expression

    # 1. Slope / mix ratios MUST NOT spoof scale
    assert parse_scale_expression("ROOF SLOPE 1:100 TO DRAIN")[1] is None
    assert parse_scale_expression("MORTAR MIX 1:3")[1] is None
    lbl, den, is_nts = parse_scale_expression("GROUND FLOOR PLAN SCALE 1:50")
    assert den == 50.0 and not is_nts and "50" in lbl

    # 2. ANSI broken-around-text dimension line: |--- 10.00 m ---| (split into two 44mm halves around text -> 100mm total)
    stream = (
        "q 0 0 0 RG 0.5 w\n"
        "/OC /L1 BDC\n"
        + _rect_cmd(40.0, 50.0, 100.0, 60.0, "S")
        + "EMC\n/OC /L2 BDC\n"
        # Broken horizontal dim (left half 40..84, text at 85..95, right half 96..140 -> total 100mm for 10.00 m = 1:100!)
        + _line_cmd(40.0, 120.0, 84.0, 120.0)
        + _line_cmd(96.0, 120.0, 140.0, 120.0)
        + _text_cmd(86.0, 118.5, "10.00 m", 5.0)
        # Broken vertical dim (bottom 50..74, text at 75..85, top 86..110 -> total 60mm for 6.00 m = 1:100!)
        + _line_cmd(30.0, 50.0, 30.0, 74.0)
        + _line_cmd(30.0, 86.0, 30.0, 110.0)
        + _text_cmd(24.0, 78.5, "6.00 m", 5.0)
        + _text_cmd(40.0, 20.0, "FLOOR PLAN SCALE 1:100", 7.0)
        + "EMC\nQ\n"
    )
    pdf_path = _build_raw_pdf(
        tmp_path / "ansi_broken_dim.pdf",
        [{"w_mm": 210.0, "h_mm": 160.0, "ocgs": {"L1": "A-WALL", "L2": "A-DIMS"}, "stream": stream}],
    )
    insp = create_adapter([pdf_path]).inspect().to_dict()
    insp["inspection_sha256"] = compute_inspection_hash(insp)
    cal = insp["intelligence"]["pdf_calibration"]["pages"][0]["calibration"]
    assert cal["calibration_confidence"] == "HIGH", f"Expected HIGH from stitched ANSI broken dims, got {cal}"
    assert abs(cal["verified_scale_to_m"] - 0.100) < 0.001

    # 3. block_count MUST be blocked on PDF with redirect to entity_count
    disps = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
    disps["A-WALL"] = {"status": "MAPPED", "code": "08", "title": "Doors", "measurement_mode": "block_count"}
    bad_map = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "unit_scale_to_m": 0.100,
        "mom_standard": "POMI",
        "approval": {"status": "APPROVED", "mode": "STRICT_EITL", "authorized_by": "QS", "confirmation_statement": "OK"},
        "dispositions": disps,
    }
    with pytest.raises(EITLGateError) as exc_bc:
        validate_mapping_contract(insp, bad_map, [pdf_path])
    assert any("entity_count" in str(v) and "block_count" in str(v) for v in exc_bc.value.violations)

    # 4. CLI validate accepts both positional files and --files
    parser = build_parser()
    ns_pos = parser.parse_args(["validate", "a.pdf", "b.pdf", "--inspection", "i.json", "--mapping", "m.json"])
    assert ns_pos.pos_files == ["a.pdf", "b.pdf"]
    ns_flag = parser.parse_args(["validate", "--files", "a.pdf", "--inspection", "i.json", "--mapping", "m.json"])
    assert ns_flag.files == ["a.pdf"]
    ns_dis = parser.parse_args(["disambiguate", "a.pdf", "--layers", "L1", "L2", "--page", "2", "--out-dir", "p"])
    assert ns_dis.layers == ["L1", "L2"] and ns_dis.page == 2


def test_cycle2_nts_boilerplate_anisotropy_cavity_wall_and_pipe_pairing(tmp_path: Path) -> None:
    """Legal 'DO NOT SCALE' & corner NTS do not block scaled plans; X-vs-Y anisotropy caught; 4-line cavity wall=1x; decking=0; 4 pipes=4x."""
    from openqto._geom_compat import LineString
    from openqto.geometry_ops import compute_paired_wall_centerlines
    from openqto.pdf_scale import calibrate_pdf_page_scale, parse_scale_expression
    from openqto.pdf_text import PDFTextSpan, classify_pdf_sheet_role

    # 1. Legal boilerplate "DO NOT SCALE THE DRAWING." MUST NOT trigger is_nts
    assert parse_scale_expression("2. DO NOT SCALE THE DRAWING.")[2] is False
    assert parse_scale_expression("DETAIL A - N.T.S.")[2] is True
    vt_s, sr_s, _, _ = classify_pdf_sheet_role(
        ["JOIST AND GIRDER SCHEDULE", "MARK", "SECTION", "W200X71", "W530X92"],
        vector_item_count=1500,
        schedules_count=1,
        has_raster_plan=False,
    )
    assert vt_s == "SCHEDULE" and sr_s == "SCHEDULE_TABLE_SHEET"

    # Corner NTS inset photo alongside explicit main plan scale 1" = 10'-0" -> is_nts MUST stay False
    sp_main = PDFTextSpan('SCALE: 1" = 10\'-0"', 'SCALE: 1" = 10\'-0"', 10, 10, 40, 15, 4.0, 1, True, False, "native", "pypdf")
    sp_corner = PDFTextSpan("SITE PHOTO (NTS)", "SITE PHOTO (NTS)", 200, 180, 230, 185, 4.0, 1, True, False, "native", "pypdf")
    cal_corner = calibrate_pdf_page_scale(1, [], [sp_main, sp_corner])
    assert cal_corner.is_nts is False and abs((cal_corner.verified_scale_to_m or 0.0) - 0.12) < 0.001

    # 2. Independent per-axis RANSAC catches +8% X-vs-Y printer warp!
    stream_w = (
        "q 0 0 0 RG 0.5 w\n"
        "/OC /L1 BDC\n"
        + _line_cmd(40.0, 140.0, 148.0, 140.0)  # 108mm for 10.00 m (+8% X stretch!)
        + _line_cmd(40.0, 148.0, 148.0, 148.0)  # 108mm for 10.00 m
        + _line_cmd(30.0, 40.0, 30.0, 120.0)    # 80mm for 8.00 m (exact Y!)
        + _line_cmd(22.0, 40.0, 22.0, 120.0)    # 80mm for 8.00 m
        + _text_cmd(88.0, 142.0, "10.00 m", 5.0)
        + _text_cmd(88.0, 150.0, "10.00 m", 5.0)
        + _text_cmd(25.0, 78.0, "8.00 m", 5.0)
        + _text_cmd(15.0, 78.0, "8.00 m", 5.0)
        + _text_cmd(40.0, 15.0, "FLOOR PLAN SCALE 1:100", 7.0)
        + "EMC\nQ\n"
    )
    pdf_w = _build_raw_pdf(tmp_path / "aniso_warp.pdf", [{"w_mm": 220.0, "h_mm": 180.0, "ocgs": {"L1": "A-DIMS"}, "stream": stream_w}])
    insp_w = create_adapter([pdf_w]).inspect().to_dict()
    cal_w = insp_w["intelligence"]["pdf_calibration"]["pages"][0]["calibration"]
    assert cal_w["anisotropic_drift_pct"] >= 6.0, f"Expected >=6% anisotropic drift, got {cal_w}"
    assert cal_w["verification_method"] == "UNVERIFIED"
    assert cal_w["calibration_confidence"] == "UNVERIFIED"
    assert cal_w["verified_scale_to_m"] is None

    # 3. 4-line 300mm cavity wall (outer brick + 100mm cavity + inner block) MUST collapse to ~10.0 m (1x, NOT 20.0 m!)
    cavity_segs = [
        LineString([(0.0, 0.00), (10.0, 0.00)]),
        LineString([(0.0, 0.10), (10.0, 0.10)]),
        LineString([(0.0, 0.20), (10.0, 0.20)]),
        LineString([(0.0, 0.30), (10.0, 0.30)]),
    ]
    pw_cav = compute_paired_wall_centerlines(cavity_segs, min_thickness_raw=0.05, max_thickness_raw=0.50)
    assert abs(pw_cav.paired_segments_length - 10.0) < 0.05, f"4-line cavity wall should be 10.0 m (1x), got {pw_cav.paired_segments_length}"

    # 4. Periodic parallel wood decking planks (8 lines @ 0.15m spacing) MUST be rejected (0.0 m paired!)
    deck_segs = [LineString([(0.0, i * 0.15), (6.0, i * 0.15)]) for i in range(8)]
    pw_deck = compute_paired_wall_centerlines(deck_segs, min_thickness_raw=0.05, max_thickness_raw=0.50)
    assert pw_deck.paired_segments_length < 0.05, f"Periodic decking planks must not pair as walls, got {pw_deck.paired_segments_length}"

    # 5. 4 adjacent parallel insulated pipes (dia=0.10m, pitch=0.35m, L=2.0m each -> exact 8.0 m!)
    pipe_segs = []
    for k in range(4):
        x0 = k * 0.35
        pipe_segs.append(LineString([(x0, 0.0), (x0, 2.0)]))
        pipe_segs.append(LineString([(x0 + 0.10, 0.0), (x0 + 0.10, 2.0)]))
    pw_pipes = compute_paired_wall_centerlines(pipe_segs, min_thickness_raw=0.05, max_thickness_raw=0.30)
    assert abs(pw_pipes.paired_segments_length - 8.0) < 0.05, f"4 parallel pipes should total 8.0 m exact, got {pw_pipes.paired_segments_length}"


def test_cycle3_pure_geom_compat_parity_and_zero_em_dash_hygiene() -> None:
    """P0-1 pure-Python _geom_compat parity (convex_hull, interpolate, booleans, unary_union) & P0-3 zero em-dash scan."""
    from openqto._geom_compat import LineString, Polygon, unary_union

    # 1. LineString.interpolate (absolute & normalized)
    ls = LineString([(0.0, 0.0), (10.0, 0.0), (10.0, 10.0)])
    p_mid = ls.interpolate(0.5, normalized=True)
    p_abs = ls.interpolate(5.0)
    assert abs(p_mid.x - 10.0) < 1e-6 and abs(p_mid.y - 0.0) < 1e-6
    assert abs(p_abs.x - 5.0) < 1e-6 and abs(p_abs.y - 0.0) < 1e-6

    # 2. Polygon convex_hull, partial-overlap difference/union/symmetric_difference, and unary_union
    l_shape = Polygon([(0, 0), (4, 0), (4, 1), (1, 1), (1, 4), (0, 4)])
    assert abs(l_shape.area - 7.0) < 1e-6
    assert abs(l_shape.convex_hull.area - 11.5) < 1e-6  # triangle (1,4)-(4,1)-(4,4) has area 4.5 -> 16 - 4.5 = 11.5

    sq_a = Polygon([(0, 0), (4, 0), (4, 4), (0, 4)])
    sq_b = Polygon([(2, 0), (6, 0), (6, 4), (2, 4)])
    assert abs(sq_a.intersection(sq_b).area - 8.0) < 1e-5
    assert abs(sq_a.difference(sq_b).area - 8.0) < 1e-5
    assert abs(sq_a.union(sq_b).area - 24.0) < 1e-5
    assert abs(sq_a.symmetric_difference(sq_b).area - 16.0) < 1e-5
    assert abs(unary_union([sq_a, sq_b]).area - 24.0) < 1e-5

    # Full containment hole preservation
    hole = Polygon([(1, 1), (3, 1), (3, 3), (1, 3)])
    diff_hole = sq_a.difference(hole)
    assert abs(diff_hole.area - 12.0) < 1e-5

    # 3. P0-3 Zero U+2014 em-dash hygiene across openqto/, scripts/, skills/ & root docs + doc parity + SKILL.md <= 200 chars
    repo_root = Path(__file__).resolve().parents[1]
    scan_paths: list[Path] = []
    scan_paths.extend(sorted((repo_root / "openqto").rglob("*.py")))
    scan_paths.extend(sorted((repo_root / "scripts").rglob("*.py")))
    scan_paths.extend(sorted((repo_root / "skills").rglob("*.md")))
    for fname in ("AGENTS.md", "CLAUDE.md", "GEMINI.md", "README.md", "README.ar.md", "llms.txt"):
        fp = repo_root / fname
        if fp.exists():
            scan_paths.append(fp)
    offenders: list[str] = []
    for fp in scan_paths:
        txt = fp.read_text(encoding="utf-8", errors="replace")
        if "\u2014" in txt:
            offenders.append(str(fp.relative_to(repo_root)))
    assert not offenders, f"Disallowed U+2014 em-dash found in: {offenders}"
    assert (repo_root / "AGENTS.md").read_bytes() == (repo_root / "CLAUDE.md").read_bytes()
    assert (repo_root / "AGENTS.md").read_bytes() == (repo_root / "GEMINI.md").read_bytes()
    sk_desc = next(
        ln.split(":", 1)[1].strip()
        for ln in (repo_root / "skills/openqto/SKILL.md").read_text(encoding="utf-8").splitlines()
        if ln.startswith("description:")
    )
    assert len(sk_desc) <= 200, f"SKILL.md description too long: {len(sk_desc)}"


def test_cycle3_multiview_lock_vs_audit_only_and_gapped_wall_opening_guard(tmp_path: Path) -> None:
    """P0-2 multi-view lock preserved unless explicit audit_only=True; P1-1 gapped walls skip double-deduction."""
    # Build a 2-page PDF: Page 1 has a GAPPED double-line wall (broken across a 1.0m doorway with D1 tag in the gap)
    # and an UNBROKEN continuous double-line wall (with D2 tag sitting directly on top of the continuous wall).
    # Scale 1:100 (0.100 m/mm): 100mm = 10.0m, 2mm = 0.2m wall thickness, 10mm = 1.0m door gap.
    p1_stream = (
        "q 0 0 0 RG 0.5 w\n"
        "/OC /L1 BDC\n"
        # Gapped wall along y=100..102: left segment x=20..60 (4m), 10mm gap x=60..70 (1m door), right segment x=70..110 (4m) -> gross = 8.0m
        + _line_cmd(20.0, 100.0, 60.0, 100.0)
        + _line_cmd(20.0, 102.0, 60.0, 102.0)
        + _line_cmd(70.0, 100.0, 110.0, 100.0)
        + _line_cmd(70.0, 102.0, 110.0, 102.0)
        + "EMC\n/OC /L2 BDC\n"
        # Unbroken continuous wall along y=60..62: x=20..120 (10m) -> gross = 10.0m, D2 bridges continuously!
        + _line_cmd(20.0, 60.0, 120.0, 60.0)
        + _line_cmd(20.0, 62.0, 120.0, 62.0)
        + "EMC\n/OC /L3 BDC\n"
        + _text_cmd(63.5, 100.5, "D1", 3.5)  # inside the 60..70 physical doorway gap
        + _text_cmd(68.0, 60.5, "D2", 3.5)   # directly on top of continuous unbroken wall
        + _text_cmd(20.0, 20.0, "FLOOR PLAN SCALE 1:100", 6.0)
        + "EMC\nQ\n"
    )
    p2_stream = (
        "q 0 0 0 RG 0.5 w\n"
        "/OC /L1 BDC\n"
        + _rect_cmd(30.0, 40.0, 80.0, 50.0, "S")
        + "EMC\n/OC /L3 BDC\n"
        + _text_cmd(20.0, 20.0, "ROOF PLAN SCALE 1:100", 6.0)
        + "EMC\nQ\n"
    )
    pdf_path = _build_raw_pdf(
        tmp_path / "gapped_vs_continuous.pdf",
        [
            {"w_mm": 210.0, "h_mm": 160.0, "ocgs": {"L1": "WALL_GAPPED", "L2": "WALL_CONT", "L3": "A-TEXT"}, "stream": p1_stream},
            {"w_mm": 210.0, "h_mm": 160.0, "ocgs": {"L1": "WALL_GAPPED", "L3": "A-TEXT"}, "stream": p2_stream},
        ],
    )
    ad = create_adapter([pdf_path])
    insp = ad.inspect().to_dict()
    insp["inspection_sha256"] = compute_inspection_hash(insp)

    # P0-2: 2 views, all layers EXCLUDED, NO active_view_ids and NO audit_only -> MUST BLOCK!
    all_excl = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
    base_map = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "unit_scale_to_m": 0.100,
        "mom_standard": "POMI",
        "approval": {"status": "APPROVED", "mode": "STRICT_EITL", "authorized_by": "QS", "confirmation_statement": "OK"},
        "dispositions": all_excl,
    }
    with pytest.raises(EITLGateError) as exc_mv:
        validate_mapping_contract(insp, base_map, [pdf_path])
    assert any("views/frames" in str(v) for v in exc_mv.value.violations)

    # Explicit audit_only=True with 0 mapped layers unlocks cleanly
    audit_map = dict(base_map, audit_only=True)
    validate_mapping_contract(insp, audit_map, [pdf_path])

    # P1-1: Calculate Page 1 with opening_schedule {D1: 1.0m, D2: 1.0m}
    p1_view_id = next(v["view_id"] for v in insp["views"] if v.get("page_index") == 1)
    disps = {lp["name"]: {"status": "EXCLUDED"} for lp in insp["layers_or_classes"]}
    disps["WALL_GAPPED"] = {
        "status": "MAPPED",
        "code": "04 22 01",
        "title": "Gapped Wall",
        "measurement_mode": "paired_centerline_length",
        "opening_snap_radius_m": 1.0,
    }
    disps["WALL_CONT"] = {
        "status": "MAPPED",
        "code": "04 22 02",
        "title": "Continuous Wall",
        "measurement_mode": "paired_centerline_length",
        "opening_snap_radius_m": 1.0,
    }
    qto_map = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "unit_scale_to_m": 0.100,
        "mom_standard": "POMI",
        "active_view_ids": [p1_view_id],
        "opening_schedule": {
            "D1": {"width_m": 1.0, "height_m": 2.1},
            "D2": {"width_m": 1.0, "height_m": 2.1},
        },
        "approval": {"status": "APPROVED", "mode": "STRICT_EITL", "authorized_by": "QS", "confirmation_statement": "OK"},
        "dispositions": disps,
    }
    res = run_calculation([pdf_path], insp, qto_map, proofs_dir=None)
    rows_by_code = {r.code: r for r in res.ledger_rows}
    # Gapped wall MUST NOT double-deduct D1 (deduction == 0.0, net == 8.0m)
    r_gap = rows_by_code["04 22 01"]
    assert abs(r_gap.gross_qty - 8.0) < 0.05
    assert abs(r_gap.deduction_qty - 0.0) < 1e-6, f"Gapped wall double-deducted: {r_gap}"
    assert "wall already gapped" in r_gap.notes
    # Continuous unbroken wall MUST deduct D2 (deduction == 1.0m, net == 9.0m)
    r_cont = rows_by_code["04 22 02"]
    assert abs(r_cont.gross_qty - 10.0) < 0.05
    assert abs(r_cont.deduction_qty - 1.0) < 1e-6, f"Continuous wall failed to deduct D2: {r_cont}"
    assert abs(r_cont.net_qty - 9.0) < 0.05


def test_cycle3_dashed_beam_bridging_and_doorway_preservation() -> None:
    """P1-2: Periodic collinear dashed overhead beams bridge to continuous length; genuine 1.0m doorways stay unbridged."""
    from openqto._geom_compat import LineString
    from openqto.geometry_ops import ExtractedGeomItem, compute_paired_wall_centerlines_from_items

    # Two parallel dashed beam faces 0.25m apart: 8 dashes of 0.30m with 0.15m gaps -> span = 8*0.30 + 7*0.15 = 3.45m
    dashed_items: list[ExtractedGeomItem] = []
    for face_idx, y in enumerate((0.0, 0.25)):
        for k in range(8):
            x0 = k * 0.45
            ls = LineString([(x0, y), (x0 + 0.30, y)])
            dashed_items.append(
                ExtractedGeomItem(f"D{face_idx}_{k}", f"D{face_idx}_{k}", "Capital", "PDF_LINE", "curve_or_line", ls, ls.length, 0.0, False)
            )
    pw_dash, _ov, _used = compute_paired_wall_centerlines_from_items(dashed_items, min_thickness_raw=0.05, max_thickness_raw=0.80)
    assert pw_dash.bridged_dash_segments == 16
    assert abs(pw_dash.paired_segments_length - 3.45) < 0.05, f"Expected 3.45m bridged beam, got {pw_dash.paired_segments_length}"

    # Two solid wall piers (4m + 4m) separated by a 1.0m doorway gap -> MUST NOT bridge (stays 8.0m, NOT 9.0m!)
    pier_items = [
        ExtractedGeomItem("P1", "P1", "A-WALL", "PDF_LINE", "curve_or_line", LineString([(0, 0), (4, 0)]), 4.0, 0.0, False),
        ExtractedGeomItem("P2", "P2", "A-WALL", "PDF_LINE", "curve_or_line", LineString([(0, 0.2), (4, 0.2)]), 4.0, 0.0, False),
        ExtractedGeomItem("P3", "P3", "A-WALL", "PDF_LINE", "curve_or_line", LineString([(5, 0), (9, 0)]), 4.0, 0.0, False),
        ExtractedGeomItem("P4", "P4", "A-WALL", "PDF_LINE", "curve_or_line", LineString([(5, 0.2), (9, 0.2)]), 4.0, 0.0, False),
    ]
    pw_pier, _, _ = compute_paired_wall_centerlines_from_items(pier_items, min_thickness_raw=0.05, max_thickness_raw=0.60)
    assert pw_pier.bridged_dash_segments == 0
    assert abs(pw_pier.paired_segments_length - 8.0) < 0.05


def test_cycle3_single_anchor_sibling_viewport_guard_and_arrowhead_gap_snap(tmp_path: Path) -> None:
    """P1-3: Stray single-anchor sub-viewport demoted when sibling viewports agree at HIGH; P1-5 arrowhead gap snaps outward."""
    from openqto._geom_compat import LineString
    from openqto.geometry_ops import ExtractedGeomItem
    from openqto.pdf_scale import match_dimension_anchors
    from openqto.pdf_text import PDFTextSpan

    # 1. P1-3: Multi-viewport page with 3 PDF clip viewports: VP1 (1:100, 4 anchors), VP2 (1:100, 4 anchors),
    # and VP3 (ONLY 1 stray anchor claiming 3.00 m on a 100mm line = 0.030 m/mm != 0.100!)
    def _clip_vp(x0: float, y0: float, w: float, h: float, inner: str) -> str:
        x0_pt, y0_pt, w_pt, h_pt = x0 * MM_TO_PT, y0 * MM_TO_PT, w * MM_TO_PT, h * MM_TO_PT
        return f"q {x0_pt:.2f} {y0_pt:.2f} {w_pt:.2f} {h_pt:.2f} re W n\n{inner}Q\n"

    vp1_inner = (
        _rect_cmd(25.0, 45.0, 90.0, 70.0, "S")
        + _line_cmd(25.0, 122.0, 115.0, 122.0)
        + _line_cmd(25.0, 128.0, 115.0, 128.0)
        + _line_cmd(18.0, 45.0, 18.0, 115.0)
        + _line_cmd(12.0, 45.0, 12.0, 115.0)
        + _text_cmd(65.0, 123.0, "9.00 m", 4.0)
        + _text_cmd(65.0, 129.0, "9.00 m", 4.0)
        + _text_cmd(15.0, 78.0, "7.00 m", 4.0)
        + _text_cmd(9.0, 78.0, "7.00 m", 4.0)
    )
    vp2_inner = (
        _rect_cmd(165.0, 45.0, 90.0, 70.0, "S")
        + _line_cmd(165.0, 122.0, 255.0, 122.0)
        + _line_cmd(165.0, 128.0, 255.0, 128.0)
        + _line_cmd(158.0, 45.0, 158.0, 115.0)
        + _line_cmd(152.0, 45.0, 152.0, 115.0)
        + _text_cmd(205.0, 123.0, "9.00 m", 4.0)
        + _text_cmd(205.0, 129.0, "9.00 m", 4.0)
        + _text_cmd(155.0, 78.0, "7.00 m", 4.0)
        + _text_cmd(149.0, 78.0, "7.00 m", 4.0)
    )
    vp3_inner = (
        _rect_cmd(305.0, 45.0, 90.0, 70.0, "S")
        + _line_cmd(305.0, 122.0, 395.0, 122.0)
        + _text_cmd(345.0, 123.0, "3.00 m", 4.0)
    )
    stream = (
        "q 0 0 0 RG 0.5 w\n/OC /L1 BDC\n"
        + _clip_vp(5.0, 30.0, 125.0, 115.0, vp1_inner)
        + _clip_vp(145.0, 30.0, 125.0, 115.0, vp2_inner)
        + _clip_vp(285.0, 30.0, 125.0, 115.0, vp3_inner)
        + "EMC\nQ\n"
    )
    pdf_mv = _build_raw_pdf(tmp_path / "sibling_vp_guard.pdf", [{"w_mm": 420.0, "h_mm": 297.0, "ocgs": {"L1": "S-PLAN"}, "stream": stream}])
    insp_mv = create_adapter([pdf_mv]).inspect().to_dict()
    views = insp_mv["views"]
    assert len(views) >= 3, f"Expected >=3 split viewports, got {len(views)}"
    # Find the rightmost viewport (Cluster 3, x0 >= 290)
    vp3 = max(views, key=lambda v: v["bbox"][0])
    assert vp3.get("verified_scale_to_m") is None, f"Stray single-anchor VP3 should be UNVERIFIED, got {vp3}"
    assert any(d["code"] == "PDF_UNVERIFIED_SCALE" and vp3["view_id"] in d["message"] for d in insp_mv["defects"])

    # 2. P1-5 filled-arrowhead symmetric gap snap: shaft [100.75 .. 117.35] (16.60mm) flanked by crossing extension
    # lines at x=100.00 and x=118.10 (18.10mm true span for 3000mm -> 0.1657 m/mm), plus an unrelated vertical line
    # 8mm below at x=100.75 that must NOT block the outward snap!
    dim_items = [
        ExtractedGeomItem("H1", "H1", "DIM", "PDF_LINE", "curve_or_line", LineString([(100.75, 250.0), (117.35, 250.0)]), 16.60, 0.0, False),
        ExtractedGeomItem("VL", "VL", "GRID", "PDF_LINE", "curve_or_line", LineString([(100.00, 248.0), (100.00, 252.0)]), 4.0, 0.0, False),
        ExtractedGeomItem("VR", "VR", "GRID", "PDF_LINE", "curve_or_line", LineString([(118.10, 248.0), (118.10, 252.0)]), 4.0, 0.0, False),
        ExtractedGeomItem("DISTANT", "DISTANT", "BEAM", "PDF_LINE", "curve_or_line", LineString([(100.75, 240.0), (100.75, 242.0)]), 2.0, 0.0, False),
    ]
    dim_spans = [PDFTextSpan("3000", "3000", 107.0, 250.8, 111.0, 253.0, 2.2, 1, True, False, "ocr", "rapidocr")]
    anchors = match_dimension_anchors(dim_items, dim_spans)
    assert len(anchors) == 1
    assert abs(anchors[0].paper_length_mm - 18.10) < 0.05, f"Arrowhead gap did not snap to 18.10mm: {anchors[0]}"


def test_cycle3_disambiguate_page_crop_without_backdrop_and_partial_empty_batch(tmp_path: Path) -> None:
    """P1-4: disambiguate --page N crops strictly to page N even without raster backdrop, and skips empty layers cleanly."""
    from openqto.cli import main as cli_main

    p1 = "q 0 0 0 RG 0.5 w\n/OC /L1 BDC\n" + _rect_cmd(20.0, 20.0, 60.0, 40.0, "S") + "EMC\nQ\n"
    p2 = "q 0 0 0 RG 0.5 w\n/OC /L2 BDC\n" + _rect_cmd(30.0, 30.0, 80.0, 50.0, "S") + "EMC\nQ\n"
    pdf_p = _build_raw_pdf(
        tmp_path / "two_page_dis.pdf",
        [
            {"w_mm": 210.0, "h_mm": 150.0, "ocgs": {"L1": "P1_ONLY"}, "stream": p1},
            {"w_mm": 210.0, "h_mm": 150.0, "ocgs": {"L2": "P2_ONLY"}, "stream": p2},
        ],
    )
    out_dir = tmp_path / "dis_out"
    # Pass BOTH P2_ONLY (valid on page 2) and P1_ONLY (empty on page 2!) -> exit 0, P2_ONLY cropped to page 2 (x >= 400)!
    rc = cli_main(["disambiguate", str(pdf_p), "--layers", "P2_ONLY", "P1_ONLY", "--page", "2", "--out-dir", str(out_dir)])
    assert rc == 0
    assert (out_dir / "P2_ONLY_overview.png").exists()
    assert (out_dir / "P2_ONLY_zoom_context.png").exists()
    assert not (out_dir / "P1_ONLY_overview.png").exists()

    # Also verify render_layer_disambiguation with empty preloaded_backdrops still locks scope_box to page 2!
    from openqto.visualizer import render_layer_disambiguation

    ad = create_adapter([pdf_p])
    res = render_layer_disambiguation(ad, "P2_ONLY", out_dir / "no_bg", page_index=2, preloaded_backdrops=[])
    assert res["zoom_bbox"][0] >= 390.0, f"Page 2 disambiguation fell back to Page 1 bounds: {res['zoom_bbox']}"


def test_cycle3_dual_rapidocr_backend_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    """P1-5: _run_ocr_raw cleanly parses BOTH rapidocr v3 objects AND rapidocr_onnxruntime v1 (list, elapse) tuples."""
    from types import SimpleNamespace

    import numpy as np

    import openqto.pdf_raster as pdf_raster

    dummy_img = np.zeros((20, 60, 3), dtype=np.uint8)

    # Mock rapidocr v3 object response (.boxes, .txts, .scores)
    class _MockRapidV3:
        def __call__(self, _img):
            return SimpleNamespace(
                boxes=[[[0.0, 0.0], [20.0, 0.0], [20.0, 10.0], [0.0, 10.0]]],
                txts=["3000"],
                scores=[0.98],
            )

    # Mock rapidocr_onnxruntime v1 tuple response ([[quad, txt, score], ...], elapse)
    class _MockRapidOnnxV1:
        def __call__(self, _img):
            return (
                [[[[10.0, 5.0], [50.0, 5.0], [50.0, 15.0], [10.0, 15.0]], "15000", "0.95"]],
                [0.01, 0.02, 0.03],
            )

    monkeypatch.setattr(pdf_raster, "_get_rapidocr", lambda: _MockRapidV3())
    out_v3, eng_v3 = pdf_raster._run_ocr_raw(dummy_img)
    assert eng_v3 == "rapidocr" and len(out_v3) == 1 and out_v3[0][1] == "3000" and abs(out_v3[0][2] - 0.98) < 1e-6

    monkeypatch.setattr(pdf_raster, "_get_rapidocr", lambda: _MockRapidOnnxV1())
    out_v1, eng_v1 = pdf_raster._run_ocr_raw(dummy_img)
    assert eng_v1 == "rapidocr" and len(out_v1) == 1 and out_v1[0][1] == "15000" and abs(out_v1[0][2] - 0.95) < 1e-6


def test_anisotropic_drift_blocks_delegated_and_unconfirmed_eitl(tmp_path: Path) -> None:
    """Severe X-vs-Y scale drift (>5%) downgrades scale to UNVERIFIED and blocks Check 8 until calibrated or confirmed."""
    # 1. Build a sheet with +8% X-vs-Y distortion (anisotropic_drift_pct ~7.7% > 5.0% safety limit)
    stream_w = (
        "q 0 0 0 RG 0.5 w\n"
        "/OC /L1 BDC\n"
        + _line_cmd(40.0, 140.0, 148.0, 140.0)
        + _line_cmd(40.0, 148.0, 148.0, 148.0)
        + _line_cmd(30.0, 40.0, 30.0, 120.0)
        + _line_cmd(22.0, 40.0, 22.0, 120.0)
        + _text_cmd(88.0, 142.0, "10.00 m", 5.0)
        + _text_cmd(88.0, 150.0, "10.00 m", 5.0)
        + _text_cmd(25.0, 78.0, "8.00 m", 5.0)
        + _text_cmd(15.0, 78.0, "8.00 m", 5.0)
        + _text_cmd(40.0, 15.0, "FLOOR PLAN SCALE 1:100", 7.0)
        + "EMC\n"
        + "/OC /L2 BDC\n"
        + _rect_cmd(50.0, 50.0, 40.0, 30.0, "S")
        + "EMC\nQ\n"
    )
    pdf_w = _build_raw_pdf(
        tmp_path / "aniso_gate.pdf",
        [{"w_mm": 220.0, "h_mm": 180.0, "ocgs": {"L1": "A-DIMS", "L2": "A-SLAB"}, "stream": stream_w}],
    )
    insp = create_adapter([pdf_w]).inspect().to_dict()
    cal = insp["intelligence"]["pdf_calibration"]["pages"][0]["calibration"]
    assert cal["anisotropic_drift_pct"] > 5.0
    assert cal["verification_method"] == "UNVERIFIED"
    assert cal["calibration_confidence"] == "UNVERIFIED"
    assert cal["verified_scale_to_m"] is None
    aniso_defs = [d for d in insp["defects"] if d["code"] == "PDF_ANISOTROPIC_SCALE_DRIFT"]
    assert len(aniso_defs) == 1 and aniso_defs[0]["metrics"]["blocked_auto_calibration"] is True

    def _mk_mapping(mode: str, **extra: object) -> dict:
        disps = {
            lp["name"]: (
                {
                    "status": "MAPPED",
                    "code": "03 30 00",
                    "title": "Floor Slab",
                    "discipline": "Structural",
                    "measurement_mode": "closed_polygon_area",
                }
                if lp["name"] == "A-SLAB"
                else {"status": "EXCLUDED"}
            )
            for lp in insp["layers_or_classes"]
        }
        m: dict = {
            "inspection_id": insp["inspection_id"],
            "source_sha256": insp["source_sha256"],
            "unit_scale_to_m": 0.1,
            "mom_standard": "POMI",
            "approval": {
                "status": "APPROVED",
                "mode": mode,
                "authorized_by": "Lead QS",
                "confirmation_statement": "APPROVED",
            },
            "dispositions": disps,
        }
        m.update(extra)
        return m

    # (a) DELEGATED_BEST_PRACTICES without calibration_anchors MUST block (even with acknowledge_scale_mismatch=True)
    with pytest.raises(EITLGateError) as exc_del:
        validate_mapping_contract(insp, _mk_mapping("DELEGATED_BEST_PRACTICES", acknowledge_scale_mismatch=True), [pdf_w])
    assert exc_del.value.code == "E_PDF_UNVERIFIED_SCALE"
    assert any("PDF_ANISOTROPIC_SCALE_DRIFT" in v for v in exc_del.value.violations)

    # (b) DELEGATED_BEST_PRACTICES WITH two-point calibration_anchors matching unit_scale_to_m MUST pass
    anc_ok = [{"p1_mm": [30.0, 40.0], "p2_mm": [30.0, 120.0], "real_length_m": 8.0, "label": "Y-axis verified 8.00 m"}]
    validate_mapping_contract(insp, _mk_mapping("DELEGATED_BEST_PRACTICES", calibration_anchors=anc_ok), [pdf_w])

    # (c) STRICT_EITL without confirmation or anchors MUST block
    with pytest.raises(EITLGateError) as exc_eitl:
        validate_mapping_contract(insp, _mk_mapping("STRICT_EITL"), [pdf_w])
    assert exc_eitl.value.code == "E_PDF_UNVERIFIED_SCALE"
    assert any("PDF_ANISOTROPIC_SCALE_DRIFT" in v for v in exc_eitl.value.violations)

    # (d) STRICT_EITL with explicit engineer confirmation MUST pass
    validate_mapping_contract(insp, _mk_mapping("STRICT_EITL", acknowledge_scale_mismatch=True), [pdf_w])

    # 2. Moderate drift (3.0%, between 2.0% warning and 5.0% safety limit) warns but remains DIM_PAIR_VERIFIED
    stream_ok = (
        "q 0 0 0 RG 0.5 w\n"
        "/OC /L1 BDC\n"
        + _line_cmd(40.0, 140.0, 143.0, 140.0)
        + _line_cmd(40.0, 148.0, 143.0, 148.0)
        + _line_cmd(30.0, 40.0, 30.0, 120.0)
        + _line_cmd(22.0, 40.0, 22.0, 120.0)
        + _text_cmd(88.0, 142.0, "10.00 m", 5.0)
        + _text_cmd(88.0, 150.0, "10.00 m", 5.0)
        + _text_cmd(25.0, 78.0, "8.00 m", 5.0)
        + _text_cmd(15.0, 78.0, "8.00 m", 5.0)
        + _text_cmd(40.0, 15.0, "FLOOR PLAN SCALE 1:100", 7.0)
        + "EMC\n"
        + "/OC /L2 BDC\n"
        + _rect_cmd(50.0, 50.0, 40.0, 30.0, "S")
        + "EMC\nQ\n"
    )
    pdf_ok = _build_raw_pdf(
        tmp_path / "aniso_warn_only.pdf",
        [{"w_mm": 220.0, "h_mm": 180.0, "ocgs": {"L1": "A-DIMS", "L2": "A-SLAB"}, "stream": stream_ok}],
    )
    insp_ok = create_adapter([pdf_ok]).inspect().to_dict()
    cal_ok = insp_ok["intelligence"]["pdf_calibration"]["pages"][0]["calibration"]
    assert 2.0 < cal_ok["anisotropic_drift_pct"] <= 5.0
    assert cal_ok["verification_method"] == "DIM_PAIR_VERIFIED"
    assert cal_ok["verified_scale_to_m"] is not None
    warn_defs = [d for d in insp_ok["defects"] if d["code"] == "PDF_ANISOTROPIC_SCALE_DRIFT"]
    assert len(warn_defs) == 1 and warn_defs[0]["metrics"]["blocked_auto_calibration"] is False


def test_cycle4_anisotropic_multiview_isolation_calculate_clip_and_anchor_guards(tmp_path: Path) -> None:
    """Cycle-4: multi-viewport anisotropic isolation, SCALE_BAR+drift block, region_bbox pure-Python clipping & malformed anchors."""
    from openqto._geom_compat import Polygon, box
    from openqto.pdf_scale import calibrate_pdf_page_scale, resolve_manual_calibration_anchors

    # 1. Pure-Python _geom_compat Polygon.contains(Polygon) MUST reject partially straddling polygons for region_bbox clipping!
    crop_b = box(0.0, 0.0, 10.0, 10.0)
    inside_p = box(2.0, 2.0, 8.0, 8.0)
    straddle_p = box(3.0, 3.0, 12.0, 8.0)  # centroid (7.5, 5.5) is inside crop_b, yet right edge escapes!
    assert crop_b.contains(inside_p) is True
    assert crop_b.contains(straddle_p) is False
    assert abs(straddle_p.intersection(crop_b).area - 35.0) < 1e-5

    # 2. Malformed calibration_anchors (None, NaN, bool, string) MUST produce clean errors without crashing
    ms_bad, ancs_bad, errs_bad = resolve_manual_calibration_anchors(
        [
            {"p1_mm": [None, 10.0], "p2_mm": [50.0, 10.0], "real_length_m": 5.0},
            {"p1_mm": [0.0, 0.0], "p2_mm": [float("nan"), 10.0], "real_length_m": 5.0},
            {"p1_mm": [0.0, 0.0], "p2_mm": [50.0, 0.0], "real_length_m": float("inf")},
        ]
    )
    assert ms_bad is None and not ancs_bad and len(errs_bad) == 3

    # 3. Multi-viewport anisotropic sheet:
    #    VP1 (left): clean 1:100 (0.100 m/mm, 4 anchors, 0% drift) + slab straddling a sub-crop box
    #    VP2 (middle): warped +12% X-vs-Y drift (must emit viewport-scoped PDF_ANISOTROPIC_SCALE_DRIFT and stay UNVERIFIED!)
    #    VP3 (right): 0 local anchors (unverified child on mixed-scale parent -> must NOT inherit parent scale!)
    def _clip_vp(x0: float, y0: float, w: float, h: float, inner: str) -> str:
        return f"q {x0 * MM_TO_PT:.2f} {y0 * MM_TO_PT:.2f} {w * MM_TO_PT:.2f} {h * MM_TO_PT:.2f} re W n\n{inner}Q\n"

    vp1_in = (
        _rect_cmd(25.0, 50.0, 80.0, 60.0, "S")
        + _line_cmd(25.0, 118.0, 105.0, 118.0)
        + _line_cmd(25.0, 124.0, 105.0, 124.0)
        + _line_cmd(18.0, 50.0, 18.0, 110.0)
        + _line_cmd(12.0, 50.0, 12.0, 110.0)
        + _text_cmd(60.0, 119.0, "8.00 m", 4.0)
        + _text_cmd(60.0, 125.0, "8.00 m", 4.0)
        + _text_cmd(15.0, 78.0, "6.00 m", 4.0)
        + _text_cmd(9.0, 78.0, "6.00 m", 4.0)
    )
    vp2_in = (
        # Warped viewport: X is 90mm for 8.00 m (0.0889), Y is 60mm for 6.00 m (0.1000) -> ~11.8% drift!
        _rect_cmd(170.0, 50.0, 90.0, 60.0, "S")
        + _line_cmd(170.0, 118.0, 260.0, 118.0)
        + _line_cmd(170.0, 124.0, 260.0, 124.0)
        + _line_cmd(162.0, 50.0, 162.0, 110.0)
        + _line_cmd(152.0, 50.0, 152.0, 110.0)
        + _text_cmd(208.0, 119.0, "8.00 m", 4.0)
        + _text_cmd(208.0, 125.0, "8.00 m", 4.0)
        + _text_cmd(159.0, 78.0, "6.00 m", 3.5)
        + _text_cmd(148.0, 78.0, "6.00 m", 3.5)
    )
    vp3_in = _rect_cmd(305.0, 50.0, 70.0, 50.0, "S")

    stream = (
        "q 0 0 0 RG 0.5 w\n/OC /L1 BDC\n"
        + _clip_vp(5.0, 35.0, 120.0, 105.0, vp1_in)
        + _clip_vp(142.0, 35.0, 130.0, 105.0, vp2_in)
        + _clip_vp(290.0, 35.0, 110.0, 105.0, vp3_in)
        + "EMC\nQ\n"
    )
    pdf_mv = _build_raw_pdf(tmp_path / "mv_aniso_iso.pdf", [{"w_mm": 420.0, "h_mm": 220.0, "ocgs": {"L1": "S-SLAB"}, "stream": stream}])
    insp_mv = create_adapter([pdf_mv]).inspect().to_dict()
    views = sorted(insp_mv["views"], key=lambda v: v["bbox"][0])
    assert len(views) == 3
    v1, v2, v3 = views[0], views[1], views[2]
    # VP1 is cleanly verified at 0.100; VP2 is downgraded to UNVERIFIED with viewport-scoped defect; VP3 stays UNVERIFIED
    assert v1.get("verified_scale_to_m") is not None and abs(v1["verified_scale_to_m"] - 0.100) < 0.002
    assert v2.get("verified_scale_to_m") is None and v2["calibration_evidence"]["anisotropic_drift_pct"] > 5.0
    assert v3.get("verified_scale_to_m") is None
    assert any(
        d["code"] == "PDF_ANISOTROPIC_SCALE_DRIFT"
        and d["metrics"].get("view_id") == v2["view_id"]
        and d["metrics"].get("blocked_auto_calibration") is True
        for d in insp_mv["defects"]
    )

    def _mv_map(plan_entry: dict) -> dict:
        return {
            "inspection_id": insp_mv["inspection_id"],
            "source_sha256": insp_mv["source_sha256"],
            "unit_scale_to_m": 0.100,
            "mom_standard": "POMI",
            "approval": {"status": "APPROVED", "mode": "DELEGATED_BEST_PRACTICES", "authorized_by": "QS", "confirmation_statement": "OK"},
            "dispositions": {lp["name"]: {"status": "EXCLUDED"} for lp in insp_mv["layers_or_classes"]},
            "plans": [plan_entry],
        }

    slab_disp = {"S-SLAB": {"status": "MAPPED", "code": "03 30 00", "title": "Slab", "measurement_mode": "closed_polygon_area"}}

    # (a) Clean VP1 succeeds in DELEGATED_BEST_PRACTICES!
    validate_mapping_contract(insp_mv, _mv_map({"plan_id": "P1", "view_id": v1["view_id"], "unit_scale_to_m": 0.100, "dispositions": slab_disp}), [pdf_mv])

    # (b) Warped VP2 blocks without calibration_anchors
    with pytest.raises(EITLGateError) as exc_v2:
        validate_mapping_contract(insp_mv, _mv_map({"plan_id": "P2", "view_id": v2["view_id"], "unit_scale_to_m": 0.100, "dispositions": slab_disp}), [pdf_mv])
    assert exc_v2.value.code == "E_PDF_UNVERIFIED_SCALE"
    assert any("PDF_ANISOTROPIC_SCALE_DRIFT" in v for v in exc_v2.value.violations)

    # (c) Uncalibrated VP3 blocks under DELEGATED_BEST_PRACTICES
    with pytest.raises(EITLGateError) as exc_v3:
        validate_mapping_contract(insp_mv, _mv_map({"plan_id": "P3", "view_id": v3["view_id"], "unit_scale_to_m": 0.100, "dispositions": slab_disp}), [pdf_mv])
    assert exc_v3.value.code == "E_PDF_UNVERIFIED_SCALE"

    # (d) Full calculate() on warped VP2 with region_bbox clipping half of the 90x60 slab (50x60mm = 30.0 m2 at 0.100) + calibration_anchors!
    vp2_plan = {
        "plan_id": "P2_Cropped",
        "view_id": v2["view_id"],
        "region_bbox": [170.0, 50.0, 220.0, 110.0],  # strictly clips 90x60 slab to 50x60mm -> 30.0 m2!
        "unit_scale_to_m": 0.100,
        "calibration_anchors": [{"p1_mm": [162.0, 50.0], "p2_mm": [162.0, 110.0], "real_length_m": 6.0, "label": "Y-Axis 6.00 m"}],
        "dispositions": slab_disp,
    }
    res_calc = run_calculation([pdf_mv], insp_mv, _mv_map(vp2_plan), proofs_dir=None)
    assert len(res_calc.ledger_rows) == 1
    assert abs(res_calc.ledger_rows[0].net_qty - 30.0) < 0.05, f"Expected clipped 30.0 m2, got {res_calc.ledger_rows[0].net_qty}"
    # PDF_ANISOTROPIC_SCALE_DRIFT MUST be carried into quarantined_defects for Excel audit notes!
    assert any(d.code == "PDF_ANISOTROPIC_SCALE_DRIFT" for d in res_calc.quarantined_defects)

    # 4. SCALE_BAR combined with >5% orthogonal dimension drift MUST still downgrade to UNVERIFIED
    from openqto.pdf_scale import ScaleAnchorEvidence

    sb_anc = ScaleAnchorEvidence("SCALE_BAR", "X", "0-10m", 10.0, 100.0, 0.100, [10.0, 10.0], [110.0, 10.0])
    x1 = ScaleAnchorEvidence("DIM_PAIR_H", "X", "10.00 m", 10.0, 110.0, 10.0 / 110.0, [20.0, 80.0], [130.0, 80.0])
    x2 = ScaleAnchorEvidence("DIM_PAIR_H", "X", "10.00 m", 10.0, 110.0, 10.0 / 110.0, [20.0, 90.0], [130.0, 90.0])
    y1 = ScaleAnchorEvidence("DIM_PAIR_V", "Y", "8.00 m", 8.0, 80.0, 0.100, [15.0, 20.0], [15.0, 100.0])
    y2 = ScaleAnchorEvidence("DIM_PAIR_V", "Y", "8.00 m", 8.0, 80.0, 0.100, [10.0, 20.0], [10.0, 100.0])
    cal_sb = calibrate_pdf_page_scale(1, [], [], extra_anchors=[sb_anc, x1, x2, y1, y2])
    assert cal_sb.anisotropic_drift_pct > 5.0
    assert cal_sb.verification_method == "UNVERIFIED" and cal_sb.verified_scale_to_m is None

    # Sanity check unused Polygon import stays exercised
    assert Polygon([(0, 0), (1, 0), (1, 1), (0, 1)]).area == 1.0








