from __future__ import annotations

import copy
from pathlib import Path
import zipfile

import openpyxl
import pytest

from openqto.adapters import DXFAdapter, create_adapter
from openqto.calculator import compute_inspection_hash, run_calculation, validate_mapping_contract
from openqto.excel_renderer import render_single_sheet_qto_excel
from openqto.models import EITLGateError
from openqto.visualizer import render_layer_disambiguation

REPO_ROOT = Path(__file__).resolve().parent.parent
CALIBRATED_DXF = REPO_ROOT / "benchmarks" / "corpus" / "calibrated" / "20_MENA_Arabic_Torture_Villa_GroundTruth.dxf"


@pytest.fixture(scope="module")
def calibrated_inspection() -> dict:
    adapter = create_adapter([CALIBRATED_DXF])
    assert isinstance(adapter, DXFAdapter)
    insp = adapter.inspect().to_dict()
    insp["inspection_sha256"] = compute_inspection_hash(insp)
    return insp


def _valid_mapping(insp: dict) -> dict:
    disps = {layer["name"]: {"status": "EXCLUDED"} for layer in insp["layers_or_classes"]}
    disps["A-WALL-200"] = {
        "status": "MAPPED",
        "code": "04 22 00",
        "title": "Double-Line Masonry Exterior Walls (200mm)",
        "discipline": "Architectural",
        "location": "Ground Floor",
        "measurement_mode": "vertical_wall_area",
        "double_line_wall": True,
        "height_m": 3.40,
        "dimension_source": "Spot Level Delta (+3.60 - +0.20)",
        "dimension_evidence_ref": "LEVEL_DELTA:0.2->3.6",
    }
    disps["A-OPENINGS"] = {
        "status": "MAPPED",
        "code": "08 11 00",
        "title": "Doors & Windows",
        "discipline": "Architectural",
        "location": "Ground Floor",
        "measurement_mode": "block_count",
    }
    disps["Layer1"] = {
        "status": "MAPPED",
        "code": "09 30 00",
        "title": "Ceramic Floor Tiling",
        "discipline": "Finishes",
        "location": "Ground Floor",
        "measurement_mode": "closed_polygon_area",
    }
    disps["A-CURVE-ARCH"] = {
        "status": "MAPPED",
        "code": "06 40 00",
        "title": "Curved Arch Cornice",
        "discipline": "Finishes",
        "location": "Ground Floor",
        "measurement_mode": "raw_length",
    }
    disps["A-XCLIP-SLAB"] = {
        "status": "MAPPED",
        "code": "03 30 00",
        "title": "Non-Uniform Scaled Slab",
        "discipline": "Structural",
        "location": "Ground Floor",
        "measurement_mode": "closed_polygon_area",
    }
    if "A-3D-MASS" in disps:
        disps["A-3D-MASS"] = {"status": "DEFERRED"}

    return {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "unit_scale_to_m": 1.0,
        "mom_standard": "POMI",
        "coding_system": "CSI_MASTERFORMAT",
        "visual_proof_mode": "links_only",
        "acknowledge_missing_xrefs": True,
        "snap_gap_tolerance_m": 0.005,
        "deduplicate_collinear_overlaps": True,
        "opening_schedule": {
            "D1": {"width_m": 1.00, "height_m": 2.20},
            "W1": {"width_m": 1.50, "height_m": 1.20},
            "V1": {"width_m": 0.60, "height_m": 0.60},
        },
        "approval": {
            "status": "APPROVED",
            "mode": "STRICT_EITL",
            "authorized_by": "Lead QS",
            "confirmation_statement": "APPROVED",
        },
        "dispositions": disps,
    }


def test_drawing_intelligence_and_arabic_recovery(calibrated_inspection: dict) -> None:
    intel = calibrated_inspection["intelligence"]
    assert len(intel["spot_levels"]) >= 2
    deltas = [d["delta"] for d in intel["inferred_level_deltas"]]
    assert any(abs(d - 3.40) < 1e-3 for d in deltas)
    assert len(intel["schedules"]) >= 1
    assert len(intel["rooms"]) >= 1
    defect_codes = {d["code"] for d in calibrated_inspection["defects"]}
    assert "UNITLESS_DRAWING" in defect_codes
    assert "DIMENSION_SCALE_MISMATCH" in defect_codes


def test_hard_engine_lock_gate_blocks_violations(calibrated_inspection: dict) -> None:
    # 1. Unapproved mapping must fail
    m_unapproved = _valid_mapping(calibrated_inspection)
    m_unapproved["approval"]["status"] = "PENDING"
    with pytest.raises(EITLGateError):
        validate_mapping_contract(calibrated_inspection, m_unapproved, [CALIBRATED_DXF])

    # 2. Missing layer accounting must fail
    m_missing = _valid_mapping(calibrated_inspection)
    m_missing["dispositions"].pop("Layer1")
    with pytest.raises(EITLGateError):
        validate_mapping_contract(calibrated_inspection, m_missing, [CALIBRATED_DXF])

    # 3. Ungrounded height hallucination in DELEGATED_BEST_PRACTICES must fail
    m_halluc = _valid_mapping(calibrated_inspection)
    m_halluc["approval"]["mode"] = "DELEGATED_BEST_PRACTICES"
    m_halluc["dispositions"]["A-WALL-200"].pop("dimension_evidence_ref", None)
    with pytest.raises(EITLGateError) as exc_info:
        validate_mapping_contract(calibrated_inspection, m_halluc, [CALIBRATED_DXF])
    assert any("E_UNGROUNDED_DIMENSION_HALLUCINATION" in str(v) for v in exc_info.value.violations)


def test_deterministic_qto_accuracy_and_basic_monochrome_excel(calibrated_inspection: dict, tmp_path: Path) -> None:
    mapping = _valid_mapping(calibrated_inspection)
    proofs_dir = tmp_path / "proofs"
    res = run_calculation([CALIBRATED_DXF], copy.deepcopy(calibrated_inspection), mapping, proofs_dir=proofs_dir)

    by_code = {g.code: g for g in res.groups}
    # Wall Mean-Girth = 44.0m * 3.40m = 149.600 m2 gross; POMI deducts 2xD1(4.4) + 2xW1(3.6) = 8.0m2 (skips V1=0.36m2 < 0.50m2) -> 141.600 m2 net
    assert abs(by_code["04 22 00"].gross_total - 149.600) < 1e-3
    assert abs(by_code["04 22 00"].deduction_total - 8.000) < 1e-3
    assert abs(by_code["04 22 00"].net_total - 141.600) < 1e-3
    # Semicircle R=2.0m -> pi * 2.0 = 6.2832 m
    assert abs(by_code["06 40 00"].net_total - 6.2832) < 2e-3
    # Non-uniform scaled 2x2 block (2.0 x 1.5) -> 12.000 m2
    assert abs(by_code["03 30 00"].net_total - 12.000) < 1e-3
    # 2 rooms (30m2 + healed 3mm micro-gap 30m2 = 60.000 m2; 150mm broken polyline quarantined)
    assert abs(by_code["09 30 00"].net_total - 60.000) < 1e-2

    xlsx_path = tmp_path / "Basic_Monochrome_QTO.xlsx"
    info = render_single_sheet_qto_excel(res, xlsx_path, proofs_dir=proofs_dir)
    assert info["formula_fallbacks"] == 0
    assert xlsx_path.exists()

    wb = openpyxl.load_workbook(str(xlsx_path), data_only=False)
    assert len(wb.sheetnames) == 1
    ws = wb.active

    # Strict Basic Black & White Aesthetic Verification:
    # Only Row 4 (table header) and Audit Footer Header may have #E5E5E5 Light Grey fill; all other rows have fill_type=None, and ALL text is #000000
    for r_idx in range(1, ws.max_row + 1):
        for c_idx in range(1, ws.max_column + 1):
            cell = ws.cell(row=r_idx, column=c_idx)
            f_type = cell.fill.fill_type
            if f_type is not None:
                assert f_type == "solid"
                assert cell.fill.start_color.rgb.endswith("E5E5E5")
            if cell.value is not None and cell.font and cell.font.color and cell.font.color.rgb:
                assert cell.font.color.rgb.endswith("000000")

    # Verify OOXML theme hyperlinks are patched to pure #000000 black
    with zipfile.ZipFile(str(xlsx_path), "r") as zf:
        theme_xml = zf.read("xl/theme/theme1.xml").decode("utf-8")
        assert '<a:hlink><a:srgbClr val="000000"/></a:hlink>' in theme_xml


def test_visual_layer_disambiguation(tmp_path: Path) -> None:
    adapter = create_adapter([CALIBRATED_DXF])
    assert isinstance(adapter, DXFAdapter)
    out = render_layer_disambiguation(adapter, "Layer1", tmp_path / "disambig")
    assert Path(out["overview_image"]).exists()
    assert Path(out["zoom_context_image"]).exists()


def test_silent_mcp_auto_setup_merge(tmp_path: Path) -> None:
    import json
    from openqto.auto_setup import _merge_mcp_entry

    cfg_file = tmp_path / "mcp_config.json"
    cfg_file.write_text(json.dumps({"mcpServers": {"existing-server": {"command": "node", "args": ["index.js"]}}}), encoding="utf-8")
    ok = _merge_mcp_entry(cfg_file, "/usr/bin/openqto-mcp", [])
    assert ok is True
    merged = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert "existing-server" in merged["mcpServers"]
    assert merged["mcpServers"]["openqto"]["command"] == "/usr/bin/openqto-mcp"
