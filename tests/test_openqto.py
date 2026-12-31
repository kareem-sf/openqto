from __future__ import annotations

import copy
import zipfile
from pathlib import Path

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
    visible_tabs = [ws_i.title for ws_i in wb.worksheets if ws_i.sheet_state == "visible"]
    assert len(visible_tabs) == 1
    assert wb["_OpenQTO_Audit"].sheet_state == "veryHidden"
    ws = wb.active

    # Approved #02 Warm Charcoal & Precision Cobalt Executive Aesthetic Verification:
    # Default gridlines OFF, Warm Charcoal #11100E banner + #F3EFEA header + #FAF8F5 zebra fills, zero vertical/double borders, Approved #02 ink/stone/cobalt/banner fonts, zero em-dashes or pipes
    assert ws.views.sheetView[0].showGridLines is False
    allowed_fills = ("11100E", "F3EFEA", "FAF8F5")
    allowed_fonts = ("11100E", "F3EFEA", "57534E", "1D4ED8")
    for r_idx in range(1, ws.max_row + 1):
        for c_idx in range(1, ws.max_column + 1):
            cell = ws.cell(row=r_idx, column=c_idx)
            f_type = cell.fill.fill_type
            if f_type is not None:
                assert f_type == "solid"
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

    # Verify OOXML theme hyperlinks are patched to Approved #02 Precision Cobalt #1D4ED8
    with zipfile.ZipFile(str(xlsx_path), "r") as zf:
        theme_xml = zf.read("xl/theme/theme1.xml").decode("utf-8")
        assert '<a:hlink><a:srgbClr val="1D4ED8"/></a:hlink>' in theme_xml


def test_visual_layer_disambiguation(tmp_path: Path) -> None:
    adapter = create_adapter([CALIBRATED_DXF])
    assert isinstance(adapter, DXFAdapter)
    out = render_layer_disambiguation(adapter, "Layer1", tmp_path / "disambig")
    assert Path(out["overview_image"]).exists()
    assert Path(out["zoom_context_image"]).exists()


def test_portable_relative_proof_links_and_package_zip(calibrated_inspection: dict, tmp_path: Path) -> None:
    from openqto.excel_renderer import package_qto_deliverable_zip

    mapping = _valid_mapping(calibrated_inspection)
    proofs_dir = tmp_path / "proofs"
    res = run_calculation([CALIBRATED_DXF], copy.deepcopy(calibrated_inspection), mapping, proofs_dir=proofs_dir)

    xlsx_path = tmp_path / "QTO_Takeoff.xlsx"
    render_single_sheet_qto_excel(res, xlsx_path, proofs_dir=proofs_dir)

    wb = openpyxl.load_workbook(str(xlsx_path), data_only=False)
    ws = wb.active
    found_links: list[str] = []
    for row in ws.iter_rows(values_only=True):
        for val in row:
            if isinstance(val, str) and val.startswith("=HYPERLINK("):
                found_links.append(val)
    assert found_links, "Expected at least one proof hyperlink in Excel"
    for link in found_links:
        assert '"proofs/' in link, f"Hyperlink must be relative under proofs/, got: {link}"
        assert not any(bad in link for bad in (":\\", '"/', '"C:', '"D:')), f"Absolute path leaked into hyperlink: {link}"

    pkg_zip = package_qto_deliverable_zip(xlsx_path, proofs_dir, tmp_path / "QTO_Package.zip")
    assert pkg_zip.exists()
    with zipfile.ZipFile(str(pkg_zip), "r") as zf:
        names = set(zf.namelist())
        assert "QTO_Takeoff.xlsx" in names
        assert any(n.startswith("proofs/") and n.endswith(".png") for n in names)


def test_pure_python_ifc_step_fallback(tmp_path: Path) -> None:
    from openqto.adapters._ifc_step_fallback import parse_ifc_step_file

    sample_ifc = tmp_path / "mini_villa.ifc"
    sample_ifc.write_text(
        """ISO-10303-21;
HEADER;
FILE_SCHEMA(('IFC4'));
ENDSEC;
DATA;
#10=IFCSIUNIT(*,.LENGTHUNIT.,$,.METRE.);
#20=IFCBUILDINGSTOREY('1STOREY',$,'Ground Floor',$,$,$,$,$,.ELEMENT.,0.0);
#30=IFCWALLTYPE('1WTYPE',$,'200mm CMU Wall',$,$,$,$,$,$,.STANDARD.);
#40=IFCWALL('1WALL01',$,'Exterior Wall 01',$,$,$,$,$,.STANDARD.);
#41=IFCDOOR('1DOOR01',$,'D1 Entry Door',$,'Single Door 900x2100',$,$,$,2.1,0.9);
#42=IFCCOLUMN('1COL01',$,'C1 Column',$,'RC Column 300x300',$,$,$,.COLUMN.);
#50=IFCRELCONTAINEDINSPATIALSTRUCTURE('1REL1',$,$,$,(#40,#41,#42),#20);
#51=IFCRELDEFINESBYTYPE('1REL2',$,$,$,(#40),#30);
#60=IFCQUANTITYLENGTH('Length',$,$,10.0,$);
#61=IFCQUANTITYLENGTH('Width',$,$,0.2,$);
#62=IFCQUANTITYLENGTH('Height',$,$,3.4,$);
#63=IFCQUANTITYAREA('NetSideArea',$,$,32.11,$);
#64=IFCQUANTITYVOLUME('NetVolume',$,$,6.422,$);
#70=IFCELEMENTQUANTITY('1QSET1',$,'Qto_WallBaseQuantities',$,$,(#60,#61,#62,#63,#64));
#71=IFCRELDEFINESBYPROPERTIES('1REL3',$,$,$,(#40),#70);
ENDSEC;
END-ISO-10303-21;
""",
        encoding="utf-8",
    )

    schema, storeys, raw_els = parse_ifc_step_file(sample_ifc)
    assert schema == "IFC4"
    assert "Ground Floor" in storeys and storeys["Ground Floor"] == 0.0
    by_gid = {e["global_id"]: e for e in raw_els}
    assert set(by_gid.keys()) == {"1WALL01", "1DOOR01", "1COL01"}

    wall = by_gid["1WALL01"]
    assert wall["type_name"] == "200mm CMU Wall"
    assert wall["storey"] == "Ground Floor"
    assert abs(wall["net_volume_m3"] - 6.422) < 1e-4
    assert abs(wall["net_area_m2"] - 32.11) < 1e-3
    assert wall["has_qto_pset"] is True

    door = by_gid["1DOOR01"]
    assert abs(door["height_m"] - 2.1) < 1e-4
    assert abs(door["width_or_thk_m"] - 0.9) < 1e-4
    assert abs(door["net_area_m2"] - 1.89) < 1e-4

    col = by_gid["1COL01"]
    assert col["has_qto_pset"] is False


def test_skill_md_frontmatter_limits_and_no_mcp() -> None:
    skill_md = (REPO_ROOT / "skills" / "openqto" / "SKILL.md").read_text(encoding="utf-8")
    desc_lines = [ln for ln in skill_md.splitlines() if ln.startswith("description:")]
    assert len(desc_lines) == 1
    desc = desc_lines[0].split(":", 1)[1].strip()
    assert len(desc) <= 200, f"SKILL.md description ({len(desc)} chars) exceeds 200-char Claude limit"
    assert "auto_setup" not in skill_md
    assert "openqto-mcp" not in skill_md
    assert not (REPO_ROOT / "openqto" / "mcp_server.py").exists()
    assert not (REPO_ROOT / "openqto" / "auto_setup.py").exists()


def test_dwg_conversion_entity_loss_detection_and_defect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ezdxf

    import openqto.converter as conv_mod

    # Simulate a 68-entity DWG converted into a 57-entity DXF (matching LibreDWG example_2018.dwg -> cadkit DXF)
    fake_dwg = tmp_path / "example_2018_sim.dwg"
    fake_dwg.write_bytes(b"AC1032_SIMULATED_DWG_PAYLOAD_" + b"X" * 256)

    pre_msp = {
        "LINE": 57,
        "REGION": 2,
        "WIPEOUT": 2,
        "3DSOLID": 1,
        "ARC_DIMENSION": 1,
        "TOLERANCE": 1,
        "ACAD_TABLE": 1,
        "MULTILEADER": 1,
        "MLINE": 1,
        "LIGHT": 1,
    }

    def _fake_pycadkit(src: Path, target_dxf: Path) -> tuple[bool, list[str], dict[str, int], dict[str, int]]:
        doc = ezdxf.new("R2018")
        doc.header["$INSUNITS"] = 4  # mm
        msp = doc.modelspace()
        for i in range(57):
            msp.add_line((float(i * 100), 0.0), (float(i * 100 + 80), 0.0), dxfattribs={"layer": "A-WALL"})
        doc.saveas(str(target_dxf))
        return True, [], dict(pre_msp), {}

    monkeypatch.setattr(conv_mod, "_find_oda_converter", lambda: None)
    monkeypatch.setattr(conv_mod, "_convert_via_pycadkit", _fake_pycadkit)

    cache_dir = tmp_path / "dwg_cache"
    adapter = create_adapter([fake_dwg], cache_dir=cache_dir)
    insp = adapter.inspect().to_dict()
    insp["inspection_sha256"] = compute_inspection_hash(insp)

    cinfo = insp["conversion_info"]
    assert cinfo["pre_conversion_entities"] == 68
    assert cinfo["post_conversion_entities"] == 57
    assert len(cinfo["warnings"]) >= 1
    expected_dropped = {
        "REGION": 2,
        "WIPEOUT": 2,
        "3DSOLID": 1,
        "ACAD_TABLE": 1,
        "ARC_DIMENSION": 1,
        "LIGHT": 1,
        "MLINE": 1,
        "MULTILEADER": 1,
        "TOLERANCE": 1,
    }
    assert cinfo["dropped_entity_types"] == expected_dropped
    for et, cnt in expected_dropped.items():
        assert f"{et} x{cnt}" in cinfo["warnings"][0]

    loss_defects = [d for d in insp["defects"] if d["code"] == "DWG_CONVERSION_ENTITY_LOSS"]
    assert len(loss_defects) == 1
    assert loss_defects[0]["metrics"]["dropped_count"] == 11
    assert loss_defects[0]["metrics"]["dropped_types"] == expected_dropped

    # Verify cached re-inspection retains warnings and DWG_CONVERSION_ENTITY_LOSS via sidecar .meta.json
    adapter_cached = create_adapter([fake_dwg], cache_dir=cache_dir)
    insp_cached = adapter_cached.inspect().to_dict()
    assert insp_cached["conversion_info"]["warnings"]
    assert any(d["code"] == "DWG_CONVERSION_ENTITY_LOSS" for d in insp_cached["defects"])

    # Verify calculation propagates DWG_CONVERSION_ENTITY_LOSS into quarantined_defects & Excel Audit Notes
    mapping = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "unit_scale_to_m": 0.001,
        "mom_standard": "POMI",
        "approval": {
            "status": "APPROVED",
            "mode": "STRICT_EITL",
            "authorized_by": "QS",
            "confirmation_statement": "APPROVED",
        },
        "dispositions": {
            "A-WALL": {"status": "MAPPED", "measurement_mode": "raw_length", "title": "Walls"},
        },
    }
    res = run_calculation([fake_dwg], insp, mapping, cache_dir=cache_dir)
    assert any(qd.code == "DWG_CONVERSION_ENTITY_LOSS" for qd in res.quarantined_defects)


def test_wall_and_healed_polygon_visual_proofs_render_all_segments(
    calibrated_inspection: dict,
    tmp_path: Path,
) -> None:
    import numpy as np
    from PIL import Image

    from openqto.visualizer import render_dxf_quantity_proofs

    mapping = _valid_mapping(calibrated_inspection)
    proofs_dir = tmp_path / "proofs"
    res = run_calculation([CALIBRATED_DXF], copy.deepcopy(calibrated_inspection), mapping, proofs_dir=proofs_dir)

    by_code = {g.code: g for g in res.groups}
    wall_png = Path(by_code["04 22 00"].proof_images[0])
    floor_png = Path(by_code["09 30 00"].proof_images[0])
    assert wall_png.exists() and floor_png.exists()

    # 1. Wall proof must render red (#DC2626) lines across BOTH upper and lower halves (not just 1 bottom line!)
    arr_wall = np.asarray(Image.open(wall_png).convert("RGB"))
    red_mask = (arr_wall[:, :, 0] > 180) & (arr_wall[:, :, 1] < 80) & (arr_wall[:, :, 2] < 80)
    h, w = red_mask.shape
    assert int(red_mask[: h // 2, :].sum()) > 200, "Top half of wall proof is missing highlighted wall segments"
    assert int(red_mask[h // 2 :, :].sum()) > 200, "Bottom half of wall proof is missing highlighted wall segments"
    assert int(red_mask[:, : w // 3].sum()) > 200, "Left wall segments missing from wall proof"
    assert int(red_mask[:, (2 * w) // 3 :].sum()) > 200, "Right wall segments missing from wall proof"

    # 2. Layer1 floor proof must shade BOTH closed Room 1 (left) and healed micro-gap Room 2 (right) in green
    arr_floor = np.asarray(Image.open(floor_png).convert("RGB"))
    green_tint = (arr_floor[:, :, 1].astype(int) - arr_floor[:, :, 0].astype(int)) >= 12
    assert int(green_tint[:, : w // 2].sum()) > 500, "Closed room polygon missing green area fill"
    assert int(green_tint[:, w // 2 :].sum()) > 500, "Healed micro-gap room polygon missing green area fill"

    # 3. Standalone fallback (measured_geoms_by_group=None) must also highlight all wall segments
    adapter = create_adapter([CALIBRATED_DXF])
    assert isinstance(adapter, DXFAdapter)
    items, brefs, _ = adapter.extract_entities()
    fallback_dir = tmp_path / "proofs_fallback"
    render_dxf_quantity_proofs(
        all_items=items + brefs,
        groups=[copy.deepcopy(by_code["04 22 00"])],
        ledger_rows=[copy.deepcopy(r) for r in res.ledger_rows if r.code == "04 22 00"],
        unit_scale_to_m=1.0,
        out_dir=fallback_dir,
        measured_geoms_by_group=None,
    )
    fb_png = next(fallback_dir.glob("proof_*.png"))
    arr_fb = np.asarray(Image.open(fb_png).convert("RGB"))
    red_fb = (arr_fb[:, :, 0] > 180) & (arr_fb[:, :, 1] < 80) & (arr_fb[:, :, 2] < 80)
    assert int(red_fb[: h // 2, :].sum()) > 200 and int(red_fb[h // 2 :, :].sum()) > 200


def test_release_checker_caching_offline_safety_and_cli_update(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import json
    import subprocess

    from openqto import __version__, updater
    from openqto.cli import main as cli_main

    cache_file = tmp_path / "update_check.json"
    monkeypatch.setenv("OPENQTO_UPDATE_CACHE_PATH", str(cache_file))
    monkeypatch.delenv("OPENQTO_NO_UPDATE_CHECK", raising=False)
    monkeypatch.delenv("OPENQTO_BUNDLED_SKILL", raising=False)

    assert updater.parse_version_tuple("v0.0.2") == (0, 0, 2)
    assert updater.parse_version_tuple("1.2") == (1, 2, 0)
    assert updater.parse_version_tuple("v0.1.0-rc1") is None
    assert updater.is_newer_version("v99.0.0", __version__) is True
    assert updater.is_newer_version(__version__, __version__) is False

    # 1. Newer release detected -> cached for 7 days without re-fetching
    calls = {"fetch": 0}

    def fake_fetch_newer(timeout: float) -> dict[str, object]:
        calls["fetch"] += 1
        return {
            "ok": True,
            "tag_name": "v99.1.0",
            "latest_version": "99.1.0",
            "release_url": "https://github.com/kareem-sf/openqto/releases/tag/v99.1.0",
        }

    monkeypatch.setattr(updater, "_fetch_latest_release", fake_fetch_newer)
    r1 = updater.check_for_updates(use_cache=True, now=1_000_000.0)
    assert r1["reachable"] is True and r1["cached"] is False and r1["update_available"] is True
    assert r1["notice"]["latest_version"] == "99.1.0"
    assert calls["fetch"] == 1

    r2 = updater.check_for_updates(use_cache=True, now=1_000_500.0)
    assert r2["cached"] is True and r2["update_available"] is True
    assert calls["fetch"] == 1

    # 2. inspect -o includes update_notice in stdout summary WITHOUT altering canonical inspection.json
    monkeypatch.setenv("OPENQTO_ENABLE_UPDATE_CHECK_IN_TESTS", "1")
    insp_out = tmp_path / "insp.json"
    rc = cli_main(["inspect", str(CALIBRATED_DXF), "-o", str(insp_out)])
    assert rc == 0
    stdout_summary = json.loads(capsys.readouterr().out)
    assert stdout_summary["openqto_version"] == __version__
    assert stdout_summary["update_notice"]["latest_version"] == "99.1.0"
    saved_insp = json.loads(insp_out.read_text(encoding="utf-8"))
    assert "update_notice" not in saved_insp

    # 3. Opt-out env var suppresses passive notice completely
    monkeypatch.setenv("OPENQTO_NO_UPDATE_CHECK", "1")
    assert updater.maybe_get_update_notice() is None
    monkeypatch.delenv("OPENQTO_NO_UPDATE_CHECK", raising=False)

    # 4. Offline failure caches 24h cooldown and never raises
    cache_file.unlink(missing_ok=True)

    def fake_fetch_offline(timeout: float) -> dict[str, object]:
        calls["fetch"] += 1
        raise OSError("sandboxed offline container")

    monkeypatch.setattr(updater, "_fetch_latest_release", fake_fetch_offline)
    before = calls["fetch"]
    off1 = updater.check_for_updates(use_cache=True, now=2_000_000.0)
    off2 = updater.check_for_updates(use_cache=True, now=2_000_100.0)
    assert off1["reachable"] is False and off1["update_available"] is False
    assert off2["reachable"] is False and off2["cached"] is True
    assert calls["fetch"] == before + 1

    # 5. Bundled Skill runtime returns manual openqto-skill.zip download instructions instead of pip
    monkeypatch.setenv("OPENQTO_BUNDLED_SKILL", "1")
    rc_bundled = cli_main(["update"])
    assert rc_bundled == 0
    bundled_out = json.loads(capsys.readouterr().out)
    assert bundled_out["status"] == "BUNDLED_SKILL_MANUAL_UPDATE"
    assert "openqto-skill.zip" in bundled_out["skill_zip_url"]
    monkeypatch.delenv("OPENQTO_BUNDLED_SKILL", raising=False)

    # 6. Local Agent CLI `openqto update` executes pip upgrade against the newer release tag archive
    monkeypatch.setattr(updater, "_fetch_latest_release", fake_fetch_newer)
    pip_targets: list[tuple[str, bool, bool]] = []

    def fake_pip_install(archive_url: str, *, with_bim: bool, force_reinstall_pkg: bool) -> subprocess.CompletedProcess[str]:
        pip_targets.append((archive_url, with_bim, force_reinstall_pkg))
        return subprocess.CompletedProcess(args=["pip"], returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(updater, "_pip_install_archive", fake_pip_install)
    monkeypatch.setattr(updater, "_probe_installed_version", lambda: "99.1.0")
    rc_upd = cli_main(["update"])
    assert rc_upd == 0
    upd_out = json.loads(capsys.readouterr().out)
    assert upd_out["status"] == "UPDATED"
    assert upd_out["installed_version"] == "99.1.0"
    assert pip_targets and pip_targets[0][0].endswith("/refs/tags/v99.1.0.zip")


def test_rfc8032_ed25519_vectors_and_offline_commercial_licensing(
    calibrated_inspection: dict,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    from openqto import licensing
    from openqto.cli import main as cli_main

    # 1. Verify pure-Python Ed25519 matches official RFC 8032 Test Vector 1 (empty message)
    seed_tv1 = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    pub_expected = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    sig_expected = bytes.fromhex(
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    )
    assert licensing.ed25519_public_from_seed(seed_tv1) == pub_expected
    assert licensing.ed25519_sign(seed_tv1, b"") == sig_expected
    assert licensing.ed25519_verify(pub_expected, b"", sig_expected) is True
    assert licensing.ed25519_verify(pub_expected, b"tampered", sig_expected) is False

    # 2. Generate a fresh keypair and issue a signed commercial license
    seed, pub = licensing.ed25519_generate_keypair()
    seed_b64 = licensing._b64u_encode(seed)
    pub_b64 = licensing._b64u_encode(pub)
    monkeypatch.setenv("OPENQTO_LICENSE_PUBLIC_KEY", pub_b64)
    monkeypatch.delenv("OPENQTO_LICENSE_KEY", raising=False)
    monkeypatch.delenv("OPENQTO_LICENSE_PATH", raising=False)
    monkeypatch.delenv("OPENQTO_SKILL_DIR", raising=False)

    lic_doc = licensing.create_signed_license(
        seed_b64,
        licensee="A&B Consulting Engineers",
        tier="company",
        license_id="OQTO-2026-0001",
        issued_at="2026-12-22",
        updates_until="2027-12-22",
    )
    token = licensing.encode_license_token(lic_doc)
    assert token.startswith("OPENQTO-LIC-")

    # Active license on eligible release date
    active = licensing.verify_license_document(lic_doc, release_date="2026-12-22", source="test")
    assert active.status == "COMMERCIAL_ACTIVE"
    assert active.is_commercial is True
    assert active.licensee == "A&B Consulting Engineers"

    # Perpetual Fallback: same license on a newer release after updates_until reports renewal notice without crashing
    expired_rel = licensing.verify_license_document(lic_doc, release_date="2028-02-01", source="test")
    assert expired_rel.status == "COMMERCIAL_PERPETUAL_RENEWAL_NEEDED"
    assert expired_rel.is_commercial is False

    # Tampering with any field invalidates signature
    tampered = dict(lic_doc)
    tampered["licensee"] = "Fake Corp"
    bad = licensing.verify_license_document(tampered, release_date="2026-12-22", source="test")
    assert bad.status == "INVALID"
    assert bad.is_commercial is False

    # 3. Verify layered IP protection & forensic provenance in Free, Commercial EN, and Commercial AR RTL modes
    import zipfile

    from openqto.excel_renderer import package_qto_deliverable_zip

    mapping = _valid_mapping(calibrated_inspection)
    free_lic = licensing.LicenseInfo(status="FREE_NONCOMMERCIAL_SOLO", is_commercial=False)

    free_proofs_dir = tmp_path / "proofs_free"
    res_free = run_calculation(
        [CALIBRATED_DXF],
        copy.deepcopy(calibrated_inspection),
        mapping,
        proofs_dir=free_proofs_dir,
        license_info=free_lic,
    )
    free_xlsx = tmp_path / "free.xlsx"
    free_info = render_single_sheet_qto_excel(
        res_free,
        free_xlsx,
        proofs_dir=free_proofs_dir,
        license_info=free_lic,
    )
    assert free_info["license"]["status"] == "FREE_NONCOMMERCIAL_SOLO"
    assert free_info["watermark_applied"] is True
    wb_free = openpyxl.load_workbook(str(free_xlsx), data_only=False)
    ws_free = wb_free.active
    # Bottom visible cell row MUST NOT carry the old clunky license footer text
    all_free_cells = " ".join(
        str(ws_free.cell(row=r, column=c).value or "")
        for r in range(1, ws_free.max_row + 1)
        for c in range(1, ws_free.max_column + 1)
    )
    assert "kareemsafwat.com" not in all_free_cells
    assert "Free Personal & Solo" not in all_free_cells
    assert (
        ws_free.oddFooter.center.text
        == "OpenQTO · Free Personal && Solo Edition · © 2026 Kareem Safwat (kareemsafwat.com)"
    )
    assert (
        free_lic.print_footer_text(rtl=True)
        == "OpenQTO · النسخة المجانية للاستخدام الشخصي والمستقل · © 2026 Kareem Safwat (kareemsafwat.com)"
    )
    assert wb_free["_OpenQTO_Audit"].sheet_state == "veryHidden"

    free_report = licensing.inspect_deliverable_provenance(free_xlsx)
    assert free_report["openqto_detected"] is True
    assert free_report["edition_status"] == "FREE_NONCOMMERCIAL_SOLO"
    assert free_report["is_commercial"] is False
    assert free_report["digest_valid"] is True
    assert free_report["tamper_indicators"] == []
    assert free_report["layers"]["audit_sheet_state"] == "veryHidden"
    assert free_report["layers"]["sheets_with_background_watermark"] == 1
    assert free_report["layers"]["sheets_with_print_watermark"] == 1
    assert free_report["layers"]["core_properties"]["creator"] == "Kareem Safwat (OpenQTO)"
    assert "Commercial office or company use requires a license" in free_report["layers"]["core_properties"]["description"]
    assert free_report["layers"]["app_properties"]["Company"] == "Kareem Safwat (kareemsafwat.com) - OpenQTO"
    assert free_report["layers"]["custom_properties"]["OpenQTO_Edition"] == "FREE_NONCOMMERCIAL_SOLO"
    assert free_report["layers"]["custom_properties"]["OpenQTO_Author"] == "Kareem Safwat"
    assert free_report["layers"]["custom_properties"]["OpenQTO_Copyright"] == "© 2026 Kareem Safwat (https://kareemsafwat.com)"
    assert "Commercial office or company use requires a license" in free_report["layers"]["custom_properties"]["OpenQTO_License_Notice"]
    assert free_report["layers"]["audit_sheet_properties"]["OpenQTO_Author"] == "Kareem Safwat"
    assert free_report["layers"]["audit_sheet_properties"]["OpenQTO_Copyright"] == "© 2026 Kareem Safwat (https://kareemsafwat.com)"
    assert "Commercial office or company use requires a license" in free_report["layers"]["audit_sheet_properties"]["OpenQTO_License_Notice"]

    # Proof PNG carries embedded Free provenance metadata
    free_png = next(free_proofs_dir.glob("*.png"))
    free_png_report = licensing.inspect_deliverable_provenance(free_png)
    assert free_png_report["openqto_detected"] is True
    assert free_png_report["edition_status"] == "FREE_NONCOMMERCIAL_SOLO"
    assert free_png_report["is_commercial"] is False
    assert free_png_report["layers"]["png_metadata"]["Author"] == "Kareem Safwat"
    assert "© 2026 Kareem Safwat (https://kareemsafwat.com)" in free_png_report["layers"]["png_metadata"]["Copyright"]
    assert "Commercial office use requires a license" in free_png_report["layers"]["png_metadata"]["Copyright"]

    # ZIP package carries archive comment and consistent multi-layer provenance
    free_zip = package_qto_deliverable_zip(
        free_xlsx,
        free_proofs_dir,
        tmp_path / "QTO_Package_Free.zip",
        license_info=free_lic,
        calculation_id=res_free.calculation_id,
        source_files=res_free.source_files,
    )
    free_zip_report = licensing.inspect_deliverable_provenance(free_zip)
    assert free_zip_report["edition_status"] == "FREE_NONCOMMERCIAL_SOLO"
    assert free_zip_report["digest_valid"] is True
    assert free_zip_report["tamper_indicators"] == []
    assert "FREE_NONCOMMERCIAL_SOLO" in free_zip_report["layers"]["zip_comment"]
    assert "Copyright: © 2026 Kareem Safwat (https://kareemsafwat.com)" in free_zip_report["layers"]["zip_comment"]
    assert "Commercial office or company use requires a license" in free_zip_report["layers"]["zip_comment"]

    # Stripping docProps/custom.xml is detected via the veryHidden audit sheet
    stripped_xlsx = tmp_path / "free_stripped.xlsx"
    with zipfile.ZipFile(str(free_xlsx), "r") as zin, zipfile.ZipFile(str(stripped_xlsx), "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            if item.filename == "docProps/custom.xml":
                continue
            zout.writestr(item, zin.read(item.filename))
    stripped_report = licensing.inspect_deliverable_provenance(stripped_xlsx)
    assert stripped_report["edition_status"] == "FREE_NONCOMMERCIAL_SOLO"
    assert any("custom.xml" in t for t in stripped_report["tamper_indicators"])

    # Commercial Active EN & AR: completely clean sheets & proofs (zero watermark, zero cell footer), company in print footer & hidden layers
    comm_proofs_dir = tmp_path / "proofs_comm"
    res_comm = run_calculation(
        [CALIBRATED_DXF],
        copy.deepcopy(calibrated_inspection),
        mapping,
        proofs_dir=comm_proofs_dir,
        license_info=active,
    )
    comm_xlsx = tmp_path / "commercial.xlsx"
    comm_info = render_single_sheet_qto_excel(
        res_comm,
        comm_xlsx,
        proofs_dir=comm_proofs_dir,
        license_info=active,
    )
    assert comm_info["license"]["status"] == "COMMERCIAL_ACTIVE"
    assert comm_info["watermark_applied"] is False
    wb_comm = openpyxl.load_workbook(str(comm_xlsx), data_only=False)
    ws_comm = wb_comm.active
    all_comm_cells = " ".join(
        str(ws_comm.cell(row=r, column=c).value or "")
        for r in range(1, ws_comm.max_row + 1)
        for c in range(1, ws_comm.max_column + 1)
    )
    assert "Licensed to:" not in all_comm_cells
    assert "Free Personal" not in all_comm_cells
    assert (
        ws_comm.oddFooter.center.text
        == "Licensed to: A&&B Consulting Engineers (OQTO-2026-0001) · OpenQTO · © 2026 Kareem Safwat (kareemsafwat.com)"
    )
    assert "\u2014" not in (ws_comm.oddFooter.center.text or "") and "|" not in (ws_comm.oddFooter.center.text or "")

    comm_report = licensing.inspect_deliverable_provenance(comm_xlsx)
    assert comm_report["edition_status"] == "COMMERCIAL_ACTIVE"
    assert comm_report["is_commercial"] is True
    assert comm_report["licensee"] == "A&B Consulting Engineers"
    assert comm_report["license_id"] == "OQTO-2026-0001"
    assert comm_report["digest_valid"] is True
    assert comm_report["tamper_indicators"] == []
    assert comm_report["layers"]["sheets_with_background_watermark"] == 0
    assert comm_report["layers"]["sheets_with_print_watermark"] == 0
    assert comm_report["layers"]["core_properties"]["creator"] == "Kareem Safwat (OpenQTO)"
    assert comm_report["layers"]["app_properties"]["Company"] == "A&B Consulting Engineers"
    assert comm_report["layers"]["custom_properties"]["OpenQTO_Author"] == "Kareem Safwat"
    assert comm_report["layers"]["custom_properties"]["OpenQTO_Copyright"] == "© 2026 Kareem Safwat (https://kareemsafwat.com)"

    comm_png = next(comm_proofs_dir.glob("*.png"))
    comm_png_report = licensing.inspect_deliverable_provenance(comm_png)
    assert comm_png_report["is_commercial"] is True
    assert comm_png_report["licensee"] == "A&B Consulting Engineers"
    assert comm_png_report["layers"]["png_metadata"]["Author"] == "Kareem Safwat"
    assert "© 2026 Kareem Safwat (https://kareemsafwat.com)" in comm_png_report["layers"]["png_metadata"]["Copyright"]
    assert comm_png.read_bytes() != free_png.read_bytes()

    ar_xlsx = tmp_path / "commercial_ar.xlsx"
    render_single_sheet_qto_excel(
        res_comm,
        ar_xlsx,
        sheet_spec={"sheet_title": "حصر_الكميات", "rtl": True, "columns": [{"field": "group_title", "label": "البند"}, {"field": "net_qty", "label": "الصافي"}]},
        proofs_dir=comm_proofs_dir,
        license_info=active,
    )
    ws_ar = openpyxl.load_workbook(str(ar_xlsx), data_only=False).active
    assert (
        ws_ar.oddFooter.center.text
        == "مرخّص لـ: A&&B Consulting Engineers (OQTO-2026-0001) · OpenQTO · © 2026 Kareem Safwat (kareemsafwat.com)"
    )
    assert "مرخّص لـ:" not in str(ws_ar.cell(row=ws_ar.max_row, column=1).value or "")

    # 4. Verify OPENQTO_SKILL_DIR auto-discovery (branded openqto-skill-<company>.zip workflow) & CLI commands
    skill_dir = tmp_path / "branded_skill"
    skill_dir.mkdir()
    (skill_dir / "openqto-license.json").write_text(json.dumps(lic_doc), encoding="utf-8")
    monkeypatch.setenv("OPENQTO_SKILL_DIR", str(skill_dir))
    resolved = licensing.resolve_active_license(release_date="2026-12-22")
    assert resolved.status == "COMMERCIAL_ACTIVE"
    assert resolved.source.startswith("skill_bundle:")

    assert cli_main(["license", "status"]) == 0
    cli_st = json.loads(capsys.readouterr().out)
    assert cli_st["status"] == "COMMERCIAL_ACTIVE"
    assert cli_st["licensee"] == "A&B Consulting Engineers"

    assert cli_main(["license", "verify", token]) == 0
    cli_ver = json.loads(capsys.readouterr().out)
    assert cli_ver["license_id"] == "OQTO-2026-0001"

    assert cli_main(["license", "inspect", str(free_zip)]) == 0
    cli_ins = json.loads(capsys.readouterr().out)
    assert cli_ins["edition_status"] == "FREE_NONCOMMERCIAL_SOLO"
    assert cli_ins["digest_valid"] is True

    assert cli_main(["license", "inspect", str(comm_xlsx)]) == 0
    cli_ins_comm = json.loads(capsys.readouterr().out)
    assert cli_ins_comm["is_commercial"] is True
    assert cli_ins_comm["licensee"] == "A&B Consulting Engineers"


def test_legacy_v005_provenance_digest_backward_compatibility(tmp_path: Path) -> None:
    import hashlib
    import json

    from openqto import licensing
    from openqto.excel_renderer import _finalize_ooxml_package, _populate_audit_provenance_worksheet

    free_lic = licensing.LicenseInfo(status="FREE_NONCOMMERCIAL_SOLO", is_commercial=False)
    legacy_v1_fields = (
        "OpenQTO_Version",
        "OpenQTO_Release_Date",
        "OpenQTO_Edition",
        "OpenQTO_Is_Commercial",
        "OpenQTO_Licensee",
        "OpenQTO_License_ID",
        "OpenQTO_License_Tier",
        "OpenQTO_Calculation_ID",
        "OpenQTO_Source_SHA256",
        "OpenQTO_Generated_UTC",
    )

    def _write_workbook(name: str, props: dict[str, str]) -> Path:
        out_path = tmp_path / name
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "QTO_Sheet"
        ws["A1"] = "Sample QTO"
        _populate_audit_provenance_worksheet(wb, props)
        wb.save(str(out_path))
        _finalize_ooxml_package(out_path, active_license=free_lic, provenance_props=props)
        return out_path

    def _hash_legacy_10(props: dict[str, str]) -> str:
        canonical = {k: str(props.get(k, "")) for k in legacy_v1_fields}
        raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    # 1. Current 12-field workbook passes cleanly
    new_props = free_lic.provenance_properties(
        calculation_id="calc-new-001",
        source_files=["villa.dxf"],
        source_sha256="abc123",
        mom_standard="POMI",
        unit_scale_to_m=1.0,
        generated_utc="2026-12-28T09:00:00Z",
    )
    new_xlsx = _write_workbook("new_12field.xlsx", new_props)
    new_report = licensing.inspect_deliverable_provenance(new_xlsx)
    assert new_report["digest_valid"] is True
    assert new_report["tamper_indicators"] == []

    # 2. Untouched legacy v0.0.5 10-field workbook (neither Author nor Copyright present) passes via fallback
    legacy_props = {k: v for k, v in new_props.items() if k not in ("OpenQTO_Author", "OpenQTO_Copyright")}
    legacy_props["OpenQTO_Provenance_Digest"] = _hash_legacy_10(legacy_props)
    legacy_xlsx = _write_workbook("legacy_v005_10field.xlsx", legacy_props)
    legacy_report = licensing.inspect_deliverable_provenance(legacy_xlsx)
    assert legacy_report["openqto_detected"] is True
    assert legacy_report["edition_status"] == "FREE_NONCOMMERCIAL_SOLO"
    assert legacy_report["digest_valid"] is True
    assert legacy_report["tamper_indicators"] == []
    assert "OpenQTO_Author" not in legacy_report["layers"]["custom_properties"]
    assert "OpenQTO_Copyright" not in legacy_report["layers"]["custom_properties"]

    # 3. Tampered legacy 10-field workbook (metadata altered after digest) still fails
    legacy_tampered = dict(legacy_props)
    legacy_tampered["OpenQTO_Licensee"] = "Altered Corp"
    legacy_tampered_xlsx = _write_workbook("legacy_tampered.xlsx", legacy_tampered)
    legacy_tampered_report = licensing.inspect_deliverable_provenance(legacy_tampered_xlsx)
    assert legacy_tampered_report["digest_valid"] is False
    assert any("digest mismatch" in t.lower() for t in legacy_tampered_report["tamper_indicators"])

    # 4. 12-field workbook missing ONLY OpenQTO_Author (keeping 12-field digest) flags tamper
    missing_author = {k: v for k, v in new_props.items() if k != "OpenQTO_Author"}
    missing_author_xlsx = _write_workbook("missing_author.xlsx", missing_author)
    missing_author_report = licensing.inspect_deliverable_provenance(missing_author_xlsx)
    assert missing_author_report["digest_valid"] is False
    assert any("digest mismatch" in t.lower() for t in missing_author_report["tamper_indicators"])

    # 5. Workbook missing ONLY OpenQTO_Copyright (even with a 10-field digest) MUST NOT trigger fallback
    missing_copyright = {k: v for k, v in new_props.items() if k != "OpenQTO_Copyright"}
    missing_copyright["OpenQTO_Provenance_Digest"] = _hash_legacy_10(missing_copyright)
    missing_copyright_xlsx = _write_workbook("missing_copyright.xlsx", missing_copyright)
    missing_copyright_report = licensing.inspect_deliverable_provenance(missing_copyright_xlsx)
    assert missing_copyright_report["digest_valid"] is False
    assert any("digest mismatch" in t.lower() for t in missing_copyright_report["tamper_indicators"])

    # 6. 12-field workbook stripped of BOTH Author and Copyright without re-hashing still flags tamper
    stripped_both = {k: v for k, v in new_props.items() if k not in ("OpenQTO_Author", "OpenQTO_Copyright")}
    stripped_both_xlsx = _write_workbook("stripped_both.xlsx", stripped_both)
    stripped_both_report = licensing.inspect_deliverable_provenance(stripped_both_xlsx)
    assert stripped_both_report["digest_valid"] is False
    assert any("digest mismatch" in t.lower() for t in stripped_both_report["tamper_indicators"])


def test_mislabeled_dxf_as_dwg_and_bundled_native_cadkit_loader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    from openqto import converter as conv_mod

    # 1. ASCII DXF saved with a .dwg extension should be read directly without external converters
    fake_dwg_dxf = tmp_path / "mislabeled_plan.dwg"
    fake_dwg_dxf.write_bytes(CALIBRATED_DXF.read_bytes())
    conv = conv_mod.ensure_dxf(fake_dwg_dxf, cache_dir=tmp_path / "cache")
    assert conv.converter_used == "native_dxf"
    assert conv.dxf_path == fake_dwg_dxf.resolve()
    assert any("already contains DXF content" in w for w in conv.warnings)

    # 2. Bundled _native_cadkit/<slot> loader activates cleanly when cadkit is absent from site-packages
    monkeypatch.setattr(conv_mod, "_detect_native_cadkit_slot", lambda: "linux_x86_64")
    fake_skill = tmp_path / "skill_bundle"
    fake_pkg = fake_skill / "scripts" / "_native_cadkit" / "linux_x86_64" / "cadkit"
    fake_pkg.mkdir(parents=True)
    (fake_pkg / "__init__.py").write_text("SENTINEL = 'bundled_abi3'\n", encoding="utf-8")

    import importlib

    monkeypatch.setenv("OPENQTO_SKILL_DIR", str(fake_skill))
    for mod_name in list(sys.modules):
        if mod_name == "cadkit" or mod_name.startswith("cadkit."):
            monkeypatch.delitem(sys.modules, mod_name, raising=False)
    clean_path = [p for p in sys.path if not (p and (Path(p) / "cadkit").exists())]
    monkeypatch.setattr(sys, "path", clean_path)
    importlib.invalidate_caches()

    loaded = conv_mod._load_cadkit_module()
    assert loaded is not None
    assert getattr(loaded, "SENTINEL", None) == "bundled_abi3"


def test_multi_plan_spatial_detection_adaptive_workbook_and_clean_delivery(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    import ezdxf

    from openqto.cli import main as cli_main

    # Build a synthetic multi-plan combined CAD sheet inside ONE shared title block border (like real MENA CAD sheets)
    dxf_path = tmp_path / "Combined_Building.dxf"
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 6  # Meters
    msp = doc.modelspace()

    # Shared outer sheet frame spanning the whole canvas
    msp.add_lwpolyline([(0, 0), (100, 0), (100, 60), (0, 60)], close=True, dxfattribs={"layer": "Banda"})

    # Plan 1 (Bottom-Left): Foundations (Columns + grid axes + double-line Tie Beams)
    for ix in range(4):
        gx = 8.25 + ix * 5.0
        msp.add_line((gx, 9.0), (gx, 19.5), dxfattribs={"layer": "Axis"})
    for iy in range(3):
        gy = 10.25 + iy * 4.0
        msp.add_line((7.0, gy), (24.5, gy), dxfattribs={"layer": "Axis"})
    for ix in range(4):
        for iy in range(3):
            cx, cy = 8.0 + ix * 5.0, 10.0 + iy * 4.0
            msp.add_lwpolyline(
                [(cx, cy), (cx + 0.5, cy), (cx + 0.5, cy + 0.5), (cx, cy + 0.5)],
                close=True,
                dxfattribs={"layer": "Column"},
            )
    # Paired double-line tie beam (length 15m, thickness 0.25m)
    msp.add_line((8.0, 10.125), (23.0, 10.125), dxfattribs={"layer": "Smells"})
    msp.add_line((8.0, 10.375), (23.0, 10.375), dxfattribs={"layer": "Smells"})
    msp.add_text("الاساسات", dxfattribs={"layer": "Text", "height": 0.6}).set_placement((14.0, 7.5))

    # Plan 2 (Top-Left): Ground Floor Architectural Plan (Columns + grid axes + double-line Walls)
    for ix in range(4):
        gx = 8.2 + ix * 5.0
        msp.add_line((gx, 35.0), (gx, 45.5), dxfattribs={"layer": "Axis"})
    for iy in range(3):
        gy = 36.2 + iy * 4.0
        msp.add_line((7.0, gy), (24.5, gy), dxfattribs={"layer": "Axis"})
    for ix in range(4):
        for iy in range(3):
            cx, cy = 8.0 + ix * 5.0, 36.0 + iy * 4.0
            msp.add_lwpolyline(
                [(cx, cy), (cx + 0.4, cy), (cx + 0.4, cy + 0.4), (cx, cy + 0.4)],
                close=True,
                dxfattribs={"layer": "Colom"},
            )
    msp.add_line((8.0, 36.0), (23.0, 36.0), dxfattribs={"layer": "Wall"})
    msp.add_line((8.0, 36.2), (23.0, 36.2), dxfattribs={"layer": "Wall"})
    msp.add_text("المسقط الافقي للدور الارضي", dxfattribs={"layer": "Text", "height": 0.6}).set_placement((12.0, 33.5))

    # Plan 3 (Top-Right): Typical Floor Architectural Plan (Columns + grid axes + double-line Walls)
    for ix in range(4):
        gx = 55.2 + ix * 5.0
        msp.add_line((gx, 35.0), (gx, 45.5), dxfattribs={"layer": "Axis"})
    for iy in range(3):
        gy = 36.2 + iy * 4.0
        msp.add_line((54.0, gy), (71.5, gy), dxfattribs={"layer": "Axis"})
    for ix in range(4):
        for iy in range(3):
            cx, cy = 55.0 + ix * 5.0, 36.0 + iy * 4.0
            msp.add_lwpolyline(
                [(cx, cy), (cx + 0.4, cy), (cx + 0.4, cy + 0.4), (cx, cy + 0.4)],
                close=True,
                dxfattribs={"layer": "Colom"},
            )
    msp.add_line((55.0, 36.0), (70.0, 36.0), dxfattribs={"layer": "Wall"})
    msp.add_line((55.0, 36.2), (70.0, 36.2), dxfattribs={"layer": "Wall"})
    msp.add_text("المسقط الافقي للدور المتكرر", dxfattribs={"layer": "Text", "height": 0.6}).set_placement((58.0, 33.5))

    # Section (Bottom-Right): Typical Footing Section (must NOT misclassify Plans 1-3 as SECTION!)
    for k in range(25):
        msp.add_line((55.0 + k * 0.5, 10.0), (55.0 + k * 0.5, 18.0), dxfattribs={"layer": "Text"})
    msp.add_text("قطاع نمطي في القواعد", dxfattribs={"layer": "Text", "height": 0.6}).set_placement((58.0, 7.5))

    doc.saveas(str(dxf_path))

    out_dir = tmp_path / "QTO_Combined_Building"
    work_dir = out_dir / ".openqto_work"
    work_dir.mkdir(parents=True)
    insp_path = work_dir / "inspection.json"

    assert cli_main(["inspect", str(dxf_path), "-o", str(insp_path)]) == 0
    _ = capsys.readouterr()
    insp = json.loads(insp_path.read_text(encoding="utf-8"))

    # Spatial clustering must discover all 4 distinct regions and classify plans as PLAN, section as SECTION
    views_by_title = {v["title"]: v for v in insp["views"]}
    assert len(insp["views"]) == 4
    assert views_by_title["الاساسات"]["view_type"] == "PLAN"
    assert views_by_title["المسقط الافقي للدور الارضي"]["view_type"] == "PLAN"
    assert views_by_title["المسقط الافقي للدور المتكرر"]["view_type"] == "PLAN"
    assert views_by_title["قطاع نمطي في القواعد"]["view_type"] == "SECTION"

    # Build ONE unified multi-plan mapping.json (bottom-up order + Typical Floor Multiplier = 3)
    mapping = {
        "inspection_id": insp["inspection_id"],
        "source_sha256": insp["source_sha256"],
        "unit_scale_to_m": 1.0,
        "mom_standard": "POMI",
        "coding_system": "CSI_MASTERFORMAT",
        "approval": {
            "status": "APPROVED",
            "mode": "DELEGATED_BEST_PRACTICES",
            "authorized_by": "Lead QS",
            "confirmation_statement": "APPROVED",
        },
        "dispositions": {
            "Axis": {"status": "EXCLUDED"},
            "Banda": {"status": "EXCLUDED"},
            "Text": {"status": "EXCLUDED"},
            "Column": {"status": "EXCLUDED"},
            "Colom": {"status": "EXCLUDED"},
            "Smells": {"status": "EXCLUDED"},
            "Wall": {"status": "EXCLUDED"},
        },
        "plans": [
            {
                "plan_id": "01_Foundations",
                "title": "الأساسات",
                "tab_name": "01_الأساسات",
                "view_id": views_by_title["الاساسات"]["view_id"],
                "floor_multiplier": 1,
                "dispositions": {
                    "Column": {"status": "MAPPED", "code": "03 30 01", "title": "رقاب الأعمدة", "discipline": "إنشائي", "measurement_mode": "closed_polygon_area"},
                    "Smells": {"status": "MAPPED", "code": "03 30 02", "title": "السملات", "discipline": "إنشائي", "measurement_mode": "paired_centerline_length", "double_line_wall": True},
                },
            },
            {
                "plan_id": "02_Ground_Floor",
                "title": "الدور الأرضي",
                "tab_name": "02_الدور_الأرضي",
                "view_id": views_by_title["المسقط الافقي للدور الارضي"]["view_id"],
                "floor_multiplier": 1,
                "dispositions": {
                    "Wall": {"status": "MAPPED", "code": "04 22 01", "title": "حوائط الدور الأرضي", "discipline": "معماري", "measurement_mode": "paired_centerline_length", "double_line_wall": True},
                    "Colom": {"status": "MAPPED", "code": "03 30 11", "title": "أعمدة الدور الأرضي", "discipline": "إنشائي", "measurement_mode": "closed_polygon_area"},
                },
            },
            {
                "plan_id": "03_Typical_Floor",
                "title": "الدور المتكرر",
                "tab_name": "03_الدور_المتكرر",
                "view_id": views_by_title["المسقط الافقي للدور المتكرر"]["view_id"],
                "floor_multiplier": 3,
                "dispositions": {
                    "Wall": {"status": "MAPPED", "code": "04 22 02", "title": "حوائط الدور المتكرر", "discipline": "معماري", "measurement_mode": "paired_centerline_length", "double_line_wall": True},
                    "Colom": {"status": "MAPPED", "code": "03 30 12", "title": "أعمدة الدور المتكرر", "discipline": "إنشائي", "measurement_mode": "closed_polygon_area"},
                },
            },
        ],
        "sheet_spec": {
            "rtl": True,
            "columns": [
                {"field": "code", "label": "كود البند"},
                {"field": "discipline", "label": "التخصص"},
                {"field": "group_title", "label": "بيان العنصر"},
                {"field": "count", "label": "العدد"},
                {"field": "length_m", "label": "الطول (م)"},
                {"field": "net_qty", "label": "الكمية الصافية"},
                {"field": "unit", "label": "الوحدة"},
                {"field": "proof_link", "label": "إثبات بصري"},
            ],
        },
    }
    map_path = work_dir / "mapping.json"
    map_path.write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")

    assert cli_main(["validate", "--inspection", str(insp_path), "--mapping", str(map_path), "--files", str(dxf_path)]) == 0
    val_out = json.loads(capsys.readouterr().out)
    assert val_out["status"] == "VALID"
    assert val_out["plans_count"] == 3

    assert cli_main(["calculate", str(dxf_path), "--inspection", str(insp_path), "--mapping", str(map_path), "--out-dir", str(out_dir)]) == 0
    calc_out = json.loads(capsys.readouterr().out)
    assert calc_out["status"] == "OK"
    assert calc_out["plans_count"] == 3
    assert calc_out["excel"]["workbook_mode"] == "multi_tab_summary"
    assert calc_out["excel"]["sheets"] == ["ملخص_الحصر", "01_الأساسات", "02_الدور_الأرضي", "03_الدور_المتكرر"]
    assert calc_out["excel"]["formula_fallbacks"] == 0

    # Clean delivery folder check: root contains ONLY QTO_Takeoff.xlsx, QTO_Report.html, QTO_Package.zip, proofs/, and hidden .openqto_work/
    visible_entries = sorted(p.name for p in out_dir.iterdir() if not p.name.startswith("."))
    assert visible_entries == ["QTO_Package.zip", "QTO_Report.html", "QTO_Takeoff.xlsx", "proofs"]
    assert (out_dir / ".openqto_work" / "qto_result.json").exists()
    assert calc_out["html_report"]["html_path"] == str((out_dir / "QTO_Report.html").resolve())

    # Ordered per-plan proofs subfolders must exist and match bottom-up tab order
    proof_subdirs = sorted(p.name for p in (out_dir / "proofs").iterdir() if p.is_dir())
    assert proof_subdirs == ["01_Foundations", "02_Ground_Floor", "03_Typical_Floor"]

    # Inspect generated multi-tab Excel workbook: live cross-sheet links, Floor Multiplier, =SUMIFS, Discipline order, Basic Monochrome
    wb = openpyxl.load_workbook(str(out_dir / "QTO_Takeoff.xlsx"), data_only=False)
    visible_tabs = [ws_i.title for ws_i in wb.worksheets if ws_i.sheet_state == "visible"]
    assert visible_tabs == ["ملخص_الحصر", "01_الأساسات", "02_الدور_الأرضي", "03_الدور_المتكرر"]
    assert wb["_OpenQTO_Audit"].sheet_state == "veryHidden"

    ws_sum = wb["ملخص_الحصر"]
    assert ws_sum.sheet_view.rightToLeft is True
    assert ws_sum.views.sheetView[0].showGridLines is False
    # Row 1: clean title ONLY, Row 2: blank spacer, Row 3: header, Rows 4..9: data
    assert ws_sum.cell(2, 1).value is None
    sum_formulas = [ws_sum.cell(r, 6).value for r in range(4, 10)]
    assert all(isinstance(f, str) and f.startswith("='") and "!" in f for f in sum_formulas)
    mult_vals = [ws_sum.cell(r, 7).value for r in range(4, 10)]
    assert mult_vals == [1, 1, 1, 1, 3, 3]
    # Floor multipliers must use clean integer format (#,##0, never #,##0.##) and blue input font (#1D4ED8)
    for r in range(4, 10):
        m_cell = ws_sum.cell(r, 7)
        assert m_cell.number_format == "#,##0"
        assert m_cell.font.color.rgb.endswith("1D4ED8")
    assert any(
        isinstance(ws_sum.cell(r, 8).value, str) and "SUMIFS(" in ws_sum.cell(r, 8).value
        for r in range(10, ws_sum.max_row + 1)
    )

    # Inside Ground Floor tab, Structural (إنشائي) must precede Architectural (معماري) even though Wall was listed first in mapping
    ws_gf = wb["02_الدور_الأرضي"]
    assert ws_gf.cell(4, 2).value == "إنشائي"

    # Every visible tab must obey Approved #02 Executive Boardroom design: no vertical/double borders, zero em-dashes or pipes
    allowed_fills = ("11100E", "F3EFEA", "FAF8F5")
    allowed_fonts = ("11100E", "F3EFEA", "57534E", "1D4ED8")
    for sname in visible_tabs:
        ws = wb[sname]
        assert ws.views.sheetView[0].showGridLines is False
        for r_idx in range(1, ws.max_row + 1):
            for c_idx in range(1, ws.max_column + 1):
                cell = ws.cell(row=r_idx, column=c_idx)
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

    # Verify QTO_Package.zip bundles QTO_Takeoff.xlsx + QTO_Report.html + ordered proofs subfolders + provenance archive comment cleanly
    with zipfile.ZipFile(str(out_dir / "QTO_Package.zip"), "r") as zf:
        znames = set(zf.namelist())
        assert "QTO_Takeoff.xlsx" in znames
        assert "QTO_Report.html" in znames
        assert any(n.startswith("proofs/01_Foundations/") and n.endswith(".png") for n in znames)
        assert any(n.startswith("proofs/02_Ground_Floor/") and n.endswith(".png") for n in znames)
        assert any(n.startswith("proofs/03_Typical_Floor/") and n.endswith(".png") for n in znames)
        assert "OpenQTO" in zf.comment.decode("utf-8")



