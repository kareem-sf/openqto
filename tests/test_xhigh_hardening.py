"""Comprehensive permanent regression suite for Wave 2 xhigh audit hardening.

Guards security, offline contract, IFC native + pure-STEP parity, UTM geometry,
MOM voids, pure-Python geometry parity, CAD/Arabic RTL, multi-plan multipliers,
PDF scale/stream/electrical hardening, Excel/HTML safety, and proof visualizer
integrity under BOTH native and OPENQTO_FORCE_PURE_GEOM=1 OPENQTO_FORCE_PURE_IFC=1.
"""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import math
import os
import re
import stat
import struct
import subprocess
import sys
import zipfile
import zlib
from pathlib import Path
from typing import Any

import ezdxf
import openpyxl
import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
)

from openqto import converter, licensing, updater
from openqto._geom_compat import LineString, Point, Polygon
from openqto.adapters._ifc_step_fallback import _iter_step_statements, parse_ifc_step_file_full
from openqto.adapters.base import resolve_private_cache_dir
from openqto.adapters.dxf_adapter import (
    DXFAdapter,
    _resolve_private_geom_cache_dir,
    classify_layer_role_hint,
)
from openqto.adapters.ifc_adapter import IFCAdapter
from openqto.adapters.pdf_adapter import PDFAdapter
from openqto.arabic_text import (
    decode_cad_text,
    normalize_arabic_indic_digits,
    strip_mtext_formatting,
)
from openqto.calculator import EITLGateError, run_calculation, validate_mapping_contract
from openqto.electrical import (
    PANEL_ID_RE,
    extract_electrical_db_circuits,
    is_electrical_db_schedule,
    parse_compound_luminaire_count,
    parse_conductor_spec,
    reconcile_plan_vs_db_schedules,
)
from openqto.electrical_pdf import (
    FlattenedElectricalDiscoveryResult,
    TracedCircuitRecord,
    _is_switch_legend_description,
    parse_circuit_tag_text,
)
from openqto.excel_renderer import (
    _sanitize_sheet_title,
    package_qto_deliverable_zip,
    render_single_sheet_qto_excel,
)
from openqto.geometry_ops import (
    ExtractedGeomItem,
    analyze_and_deduplicate_lines,
    compute_paired_wall_centerlines,
    subtract_nested_island_polygons,
)
from openqto.html_renderer import _resolve_proof_path, render_qto_html_report
from openqto.intelligence import DecodedTextEntity, check_dimensions_sanity, extract_spot_levels
from openqto.models import (
    DefectItem,
    ExtractedSchedule,
    QTOEntityRow,
    QTOGroupSummary,
    QTOPlanSection,
    QTOResult,
    ViewCluster,
    compute_inspection_hash,
)
from openqto.mom_rules import should_deduct_void
from openqto.pdf_scale import (
    ANISOTROPIC_DRIFT_BLOCK_PCT,
    ScaleAnchorEvidence,
    calibrate_pdf_page_scale,
    detect_vector_scale_bar,
    parse_dimension_string_to_m,
    parse_scale_expression,
)
from openqto.pdf_stream import parse_pdf_page_vectors
from openqto.pdf_text import PDFTextSpan, extract_pdf_page_texts
from openqto.visualizer import _safe_filename, _sanitize_mpl_text, render_dxf_quantity_proofs

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Shared test helpers (pure in-memory / tmp_path builders, zero external fixtures)
# ---------------------------------------------------------------------------


def _png_chunk(ctype: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


def _make_minimal_png_with_ztxt(key: str, uncompressed_payload: bytes) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    idat = _png_chunk(b"IDAT", zlib.compress(b"\x00\xff\xff\xff"))
    ztxt_data = key.encode("latin-1") + b"\x00\x00" + zlib.compress(uncompressed_payload, level=9)
    ztxt = _png_chunk(b"zTXt", ztxt_data)
    iend = _png_chunk(b"IEND", b"")
    return sig + ihdr + ztxt + idat + iend


def _make_base_approval(mode: str = "STRICT_EITL") -> dict[str, Any]:
    return {
        "status": "APPROVED",
        "mode": mode,
        "authorized_by": "Staff Test Engineer",
        "confirmation_statement": "Verified deterministic regression scope.",
    }


def _make_valid_mapping(
    inspection_dict: dict[str, Any],
    dispositions: dict[str, Any] | None = None,
    *,
    unit_scale_to_m: float = 1.0,
    mom_standard: str = "LOCAL_EXACT",
    mode: str = "STRICT_EITL",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    m: dict[str, Any] = {
        "inspection_id": inspection_dict["inspection_id"],
        "source_sha256": inspection_dict["source_sha256"],
        "inspection_sha256": inspection_dict.get("inspection_sha256")
        or compute_inspection_hash(inspection_dict),
        "approval": _make_base_approval(mode=mode),
        "unit_scale_to_m": unit_scale_to_m,
        "mom_standard": mom_standard,
    }
    if dispositions is not None:
        m["dispositions"] = dispositions
    if extra:
        m.update(extra)
    return m


def _make_pdf_bytes(
    content_bytes: bytes,
    *,
    width_pt: float = 595.28,
    height_pt: float = 841.89,
    ext_gstate: dict[str, DictionaryObject] | None = None,
    xobjects: dict[str, DecodedStreamObject] | None = None,
    include_font: bool = True,
) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=width_pt, height=height_pt)
    resources = DictionaryObject()
    if include_font:
        font_dict = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        resources[NameObject("/Font")] = DictionaryObject({NameObject("/F1"): writer._add_object(font_dict)})
    if ext_gstate:
        gs_map = DictionaryObject()
        for gs_name, gs_obj in ext_gstate.items():
            gs_map[NameObject(gs_name)] = writer._add_object(gs_obj)
        resources[NameObject("/ExtGState")] = gs_map
    if xobjects:
        xo_map = DictionaryObject()
        for xo_name, xo_stream in xobjects.items():
            xo_map[NameObject(xo_name)] = writer._add_object(xo_stream)
        resources[NameObject("/XObject")] = xo_map
    page[NameObject("/Resources")] = resources
    stream = DecodedStreamObject()
    stream.set_data(content_bytes)
    page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _write_ifc_step(
    path: Path,
    *,
    schema: str = "IFC4",
    unit_kind: str = "METRE",
    body_lines: list[str],
    contained_refs: list[str],
    storey_name: str = "Level 01",
    storey_elev: float = 0.0,
    extra_header_comment: str = "",
) -> Path:
    """Writes a schema-valid IFC2X3 / IFC4 / IFC4X3_ADD2 STEP SPF file."""
    if unit_kind == "METRE":
        unit_block = (
            "#10=IFCSIUNIT(*,.LENGTHUNIT.,$,.METRE.);\n"
            "#11=IFCSIUNIT(*,.AREAUNIT.,$,.SQUARE_METRE.);\n"
            "#12=IFCSIUNIT(*,.VOLUMEUNIT.,$,.CUBIC_METRE.);\n"
            "#13=IFCUNITASSIGNMENT((#10,#11,#12));\n"
        )
    elif unit_kind == "MILLI":
        unit_block = (
            "#10=IFCSIUNIT(*,.LENGTHUNIT.,.MILLI.,.METRE.);\n"
            "#11=IFCSIUNIT(*,.AREAUNIT.,$,.SQUARE_METRE.);\n"
            "#12=IFCSIUNIT(*,.VOLUMEUNIT.,$,.CUBIC_METRE.);\n"
            "#13=IFCUNITASSIGNMENT((#10,#11,#12));\n"
        )
    elif unit_kind == "CENTI":
        unit_block = (
            "#10=IFCSIUNIT(*,.LENGTHUNIT.,.CENTI.,.METRE.);\n"
            "#11=IFCSIUNIT(*,.AREAUNIT.,$,.SQUARE_METRE.);\n"
            "#12=IFCSIUNIT(*,.VOLUMEUNIT.,$,.CUBIC_METRE.);\n"
            "#13=IFCUNITASSIGNMENT((#10,#11,#12));\n"
        )
    elif unit_kind == "FOOT":
        unit_block = (
            "#8=IFCSIUNIT(*,.LENGTHUNIT.,$,.METRE.);\n"
            "#9=IFCDIMENSIONALEXPONENTS(1,0,0,0,0,0,0);\n"
            "#10=IFCCONVERSIONBASEDUNIT(#9,.LENGTHUNIT.,'FOOT',IFCMEASUREWITHUNIT(IFCLENGTHMEASURE(0.3048),#8));\n"
            "#11=IFCSIUNIT(*,.AREAUNIT.,$,.SQUARE_METRE.);\n"
            "#12=IFCSIUNIT(*,.VOLUMEUNIT.,$,.CUBIC_METRE.);\n"
            "#13=IFCUNITASSIGNMENT((#10,#11,#12));\n"
        )
    else:
        raise ValueError(f"Unsupported unit_kind: {unit_kind}")

    # Common spatial hierarchy + world placement
    header_entities = (
        "#1=IFCPERSON($,'Engineer','Test',$,$,$,$,$);\n"
        "#2=IFCORGANIZATION($,'OpenQTO Test',$,$,$);\n"
        "#3=IFCPERSONANDORGANIZATION(#1,#2,$);\n"
        "#4=IFCAPPLICATION(#2,'1.0','OpenQTO','OpenQTO');\n"
        "#5=IFCOWNERHISTORY(#3,#4,$,.ADDED.,$,$,$,1700000000);\n"
        "#6=IFCCARTESIANPOINT((0.,0.,0.));\n"
        "#7=IFCAXIS2PLACEMENT3D(#6,$,$);\n"
        f"{unit_block}"
        "#14=IFCGEOMETRICREPRESENTATIONCONTEXT($,'Model',3,1.E-5,#7,$);\n"
        "#15=IFCGEOMETRICREPRESENTATIONSUBCONTEXT('Body','Model',*,*,*,*,#14,$,.MODEL_VIEW.,$);\n"
        "#16=IFCPROJECT('0000000000000000000001',#5,'TestProj',$,$,$,$,(#14),#13);\n"
        "#17=IFCLOCALPLACEMENT($,#7);\n"
        "#18=IFCBUILDING('0000000000000000000002',#5,'Bldg',$,$,#17,$,$,.ELEMENT.,$,$,$);\n"
        "#19=IFCRELAGGREGATES('0000000000000000000003',#5,$,$,#16,(#18));\n"
        "#20=IFCLOCALPLACEMENT(#17,#7);\n"
        f"#21=IFCBUILDINGSTOREY('0000000000000000000004',#5,'{storey_name}',$,$,#20,$,$,.ELEMENT.,{storey_elev});\n"
        "#22=IFCRELAGGREGATES('0000000000000000000005',#5,$,$,#18,(#21));\n"
        "#23=IFCDIRECTION((0.,0.,1.));\n"
        "#24=IFCDIRECTION((1.,0.,0.));\n"
        "#25=IFCCARTESIANPOINT((0.,0.));\n"
        "#26=IFCAXIS2PLACEMENT2D(#25,$);\n"
    )
    rel_contain = (
        f"#900=IFCRELCONTAINEDINSPATIALSTRUCTURE('0000000000000000000900',#5,$,$,({','.join(contained_refs)}),#21);\n"
        if contained_refs
        else ""
    )
    content = (
        "ISO-10303-21;\n"
        "HEADER;\n"
        "FILE_DESCRIPTION(('ViewDefinition [CoordinationView]'),'2;1');\n"
        "FILE_NAME('test.ifc','2026-01-01T00:00:00',('Eng'),('Org'),'OpenQTO','OpenQTO','');\n"
        f"FILE_SCHEMA(('{schema}'));\n"
        "ENDSEC;\n"
        "DATA;\n"
        f"{extra_header_comment}"
        f"{header_entities}"
        + "\n".join(body_lines)
        + "\n"
        + rel_contain
        + "ENDSEC;\n"
        "END-ISO-10303-21;\n"
    )
    path.write_text(content, encoding="utf-8")
    return path


def _make_sample_qto_result(
    *,
    groups: list[QTOGroupSummary],
    ledger_rows: list[QTOEntityRow],
    plan_sections: list[QTOPlanSection] | None = None,
    source_sha256: str = "a" * 64,
    audit_metadata: dict[str, Any] | None = None,
    defects: list[DefectItem] | None = None,
    unit_scale_to_m: float = 1.0,
) -> QTOResult:
    return QTOResult(
        calculation_id="CALC-TEST0001",
        source_files=["sample_plan.dxf"],
        source_sha256=source_sha256,
        inspection_sha256="b" * 64,
        mom_standard="POMI",
        mom_rules_applied={"code": "POMI"},
        coding_system="CUSTOM",
        approval_mode="STRICT_EITL",
        unit_scale_to_m=unit_scale_to_m,
        groups=groups,
        ledger_rows=ledger_rows,
        plan_sections=plan_sections or [],
        excluded_layers=[],
        deferred_layers=[],
        quarantined_defects=defects or [],
        audit_metadata=audit_metadata or {},
    )


# ===========================================================================
# 1. SECURITY & OFFLINE CONTRACT
# ===========================================================================


def test_security_and_offline_contract_zero_pickle_and_private_json_cache(tmp_path: Path) -> None:
    """OQ-B1: Zero pickle imports in DXF/IFC adapters, 0o700 JSON cache, pre-planted .pkl ignored."""
    for rel_path in ("openqto/adapters/dxf_adapter.py", "openqto/adapters/ifc_adapter.py"):
        src = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel_path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name not in ("pickle", "_pickle", "cPickle"), f"pickle import in {rel_path}"
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "") not in ("pickle", "_pickle", "cPickle"), f"pickle import in {rel_path}"

    # Private 0o700 cache dir resolution and symlink rejection
    priv = resolve_private_cache_dir(tmp_path / "priv_root", subdir="geom")
    assert priv is not None and priv.is_dir()
    if hasattr(os, "getuid"):
        assert stat.S_IMODE(priv.stat().st_mode) == 0o700

    dxf_priv = _resolve_private_geom_cache_dir(tmp_path / "dxf_cache")
    assert dxf_priv is not None and dxf_priv.is_dir()
    if hasattr(os, "getuid"):
        assert stat.S_IMODE(dxf_priv.stat().st_mode) == 0o700

    # Default cache dir never points to shared /tmp/qto_geom_cache
    default_dxf_dir = _resolve_private_geom_cache_dir(None)
    assert default_dxf_dir is not None
    assert "qto_geom_cache" not in str(default_dxf_dir)

    # Symlink cache root is rejected
    real_target = tmp_path / "real_target"
    real_target.mkdir()
    sym_cache = tmp_path / "sym_cache"
    sym_cache.symlink_to(real_target)
    assert resolve_private_cache_dir(sym_cache) is None
    assert _resolve_private_geom_cache_dir(sym_cache) is None

    # Pre-planted poison .pkl next to JSON cache is never loaded; JSON cache is written instead
    dxf_path = tmp_path / "cache_test.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    doc.modelspace().add_lwpolyline([(0, 0), (5, 0), (5, 4), (0, 4)], close=True, dxfattribs={"layer": "S-SLAB"})
    doc.saveas(dxf_path)

    poison_cache = tmp_path / "cache_with_pkl"
    geom_sub = poison_cache / "geom"
    geom_sub.mkdir(parents=True)
    # Poison pickle bytes that would execute os.system/raise if unpickled
    poison_pkl = geom_sub / "poison_payload.pkl"
    poison_pkl.write_bytes(b"cos\nsystem\n(S'echo PWNED'\ntR.")
    legacy_dir = Path("/tmp/qto_geom_cache")
    created_legacy = False
    legacy_poison = legacy_dir / "openqto_test_never_load.pkl"
    try:
        if not legacy_dir.exists():
            legacy_dir.mkdir(mode=0o700, exist_ok=True)
            created_legacy = True
        if legacy_dir.is_dir() and not legacy_dir.is_symlink():
            legacy_poison.write_bytes(b"cos\nsystem\n(S'echo PWNED'\ntR.")
    except OSError:
        pass
    try:
        adapter = DXFAdapter(dxf_path, cache_dir=poison_cache)
        insp = adapter.inspect()
        assert insp.source_format == "DXF"
        json_files = list(geom_sub.glob("*.json"))
        assert len(json_files) >= 1, "DXF adapter must write JSON geometry cache"
    finally:
        if legacy_poison.exists():
            legacy_poison.unlink(missing_ok=True)
        if created_legacy and legacy_dir.exists():
            try:
                legacy_dir.rmdir()
            except OSError:
                pass


def test_security_and_offline_contract_cadkit_runner_ignores_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OQ-H1: _find_cadkit_wasm_runner ignores untrusted Path.cwd()/scripts/dwg2dxf.mjs."""
    cwd_scripts = tmp_path / "scripts"
    cwd_scripts.mkdir()
    decoy = cwd_scripts / "dwg2dxf.mjs"
    decoy.write_text("console.error('UNTRUSTED');", encoding="utf-8")

    fake_pkg = tmp_path / "isolated_pkg" / "openqto"
    fake_pkg.mkdir(parents=True)
    fake_conv_file = fake_pkg / "converter.py"
    fake_conv_file.write_text("# stub", encoding="utf-8")

    for k in ("OPENQTO_CADKIT_RUNNER", "OPENQTO_DWG_WASM_RUNNER", "OPENQTO_CADKIT_WASM_DIR", "OPENQTO_SKILL_DIR"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(converter, "_find_node_binary", lambda: "/usr/bin/node")
    monkeypatch.setattr(converter, "__file__", str(fake_conv_file))

    assert converter._find_cadkit_wasm_runner() is None


def test_security_and_offline_contract_zip_slip_and_symlink_guards(tmp_path: Path) -> None:
    """OQ-H2, SEC-04, OQ-M3: Zip Slip, vendor symlinks, deliverable ZIP symlinks, proof path escapes."""
    run_script = REPO_ROOT / "skills" / "openqto" / "scripts" / "openqto_run.py"
    spec = importlib.util.spec_from_file_location("openqto_run_under_test", run_script)
    assert spec is not None and spec.loader is not None
    run_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run_mod)

    # 1. Zip Slip rejected
    dest1 = tmp_path / "vendor_dest_1"
    dest1.mkdir()
    buf_slip = io.BytesIO()
    with zipfile.ZipFile(buf_slip, "w") as zf:
        zf.writestr("../evil.py", "print('escaped')")
    buf_slip.seek(0)
    with zipfile.ZipFile(buf_slip, "r") as zf, pytest.raises(ValueError, match=r"traversal|escapes"):
        run_mod._safe_extract_vendor_zip(zf, dest1)
    assert not (tmp_path / "evil.py").exists()

    # 2. Symlink member in vendor zip rejected
    dest2 = tmp_path / "vendor_dest_2"
    dest2.mkdir()
    buf_sym = io.BytesIO()
    with zipfile.ZipFile(buf_sym, "w") as zf:
        zi = zipfile.ZipInfo("evil_link.py")
        zi.create_system = 3
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "/etc/passwd")
    buf_sym.seek(0)
    with zipfile.ZipFile(buf_sym, "r") as zf, pytest.raises(ValueError, match=r"[Ss]ymlink"):
        run_mod._safe_extract_vendor_zip(zf, dest2)

    # 3. SEC-04: package_qto_deliverable_zip rejects symlink inside proofs_dir pointing outside
    secret_file = tmp_path / "outside_secret.txt"
    secret_file.write_text("TOP_SECRET_DATA", encoding="utf-8")
    work_dir = tmp_path / "deliverable_run"
    proofs_dir = work_dir / "proofs"
    proofs_dir.mkdir(parents=True)
    ok_png = proofs_dir / "valid_proof.png"
    ok_png.write_bytes(_make_minimal_png_with_ztxt("OpenQTO", b"ok"))
    evil_link = proofs_dir / "escaped_proof.png"
    evil_link.symlink_to(secret_file)
    xlsx_dummy = work_dir / "report.xlsx"
    xlsx_dummy.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    zip_out = work_dir / "bundle.zip"
    package_qto_deliverable_zip(
        xlsx_path=xlsx_dummy,
        proofs_dir=proofs_dir,
        zip_out_path=zip_out,
    )
    with zipfile.ZipFile(zip_out, "r") as zf:
        names = zf.namelist()
        assert any(n.endswith("valid_proof.png") for n in names)
        assert not any("escaped_proof" in n for n in names)
        for n in names:
            assert b"TOP_SECRET_DATA" not in zf.read(n)

    # 4. OQ-M3: _resolve_proof_path blocks arbitrary absolute paths, ../ escapes, and symlinks
    outside_png = tmp_path / "outside.png"
    outside_png.write_bytes(_make_minimal_png_with_ztxt("k", b"v"))
    assert _resolve_proof_path(str(outside_png), proofs_dir) is None
    assert _resolve_proof_path("../outside.png", proofs_dir) is None
    assert _resolve_proof_path("../../outside.png", proofs_dir) is None
    assert _resolve_proof_path("escaped_proof.png", proofs_dir) is None
    assert _resolve_proof_path("valid_proof.png", proofs_dir) == ok_png.resolve()


def test_security_and_offline_contract_licensing_and_offline_updater(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OQ-M2, OQ-BUG-78, OQ-M4: PNG zTXt bomb, corrupt ZIP, perpetual_fallback=False, zero-network updater."""
    # 1. PNG zTXt decompression bomb (>256 KB inflated) rejected safely
    bomb_png = tmp_path / "ztxt_bomb.png"
    bomb_png.write_bytes(_make_minimal_png_with_ztxt("OpenQTO_Edition", b"A" * (600 * 1024)))
    rep_png = licensing.inspect_deliverable_provenance(bomb_png)
    assert rep_png["openqto_detected"] is False
    assert rep_png["layers"].get("png_metadata", {}).get("OpenQTO_Edition") is None

    # 2. Corrupt XLSX and ZIP archives caught cleanly without unhandled BadZipFile
    bad_xlsx = tmp_path / "corrupt.xlsx"
    bad_xlsx.write_bytes(b"not-a-valid-zip-stream")
    rep_xlsx = licensing.inspect_deliverable_provenance(bad_xlsx)
    assert rep_xlsx["digest_valid"] is False
    assert rep_xlsx["tamper_indicators"]

    bad_zip = tmp_path / "corrupt.zip"
    bad_zip.write_bytes(b"corrupt-zip-bytes")
    rep_zip = licensing.inspect_deliverable_provenance(bad_zip)
    assert rep_zip["digest_valid"] is False
    assert rep_zip["tamper_indicators"]

    # 3. OQ-BUG-78: verify_license_document enforces perpetual_fallback=False on expired license
    seed_bytes, pub_bytes = licensing.ed25519_generate_keypair()
    seed_b64 = licensing._b64u_encode(seed_bytes)
    pub_b64 = licensing._b64u_encode(pub_bytes)

    expired_no_fallback = licensing.create_signed_license(
        seed_b64,
        licensee="Example Engineering Ltd",
        tier="small_office",
        license_id="LIC-EXPIRED-01",
        issued_at="2020-01-01",
        updates_until="2021-01-01",
        perpetual_fallback=False,
    )
    info_exp = licensing.verify_license_document(
        expired_no_fallback,
        public_key_b64=pub_b64,
        release_date="2026-01-01",
    )
    assert info_exp.status == "INVALID"
    assert info_exp.is_commercial is False
    assert "perpetual fallback" in info_exp.error.lower()

    expired_with_fallback = licensing.create_signed_license(
        seed_b64,
        licensee="Example Engineering Ltd",
        tier="small_office",
        license_id="LIC-PERP-01",
        issued_at="2020-01-01",
        updates_until="2021-01-01",
        perpetual_fallback=True,
    )
    info_perp = licensing.verify_license_document(
        expired_with_fallback,
        public_key_b64=pub_b64,
        release_date="2026-01-01",
    )
    assert info_perp.status == "COMMERCIAL_PERPETUAL_RENEWAL_NEEDED"
    assert info_perp.perpetual_fallback is True

    # 4. OQ-M4: maybe_get_update_notice returns None by default with zero network calls
    for k in (
        "OPENQTO_CHECK_UPDATES",
        "OPENQTO_NO_UPDATE_CHECK",
        "OPENQTO_ENABLE_UPDATE_CHECK_IN_TESTS",
        "PYTEST_CURRENT_TEST",
    ):
        monkeypatch.delenv(k, raising=False)

    def _forbid_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Network call must not occur by default in maybe_get_update_notice")

    monkeypatch.setattr(updater.urllib.request, "urlopen", _forbid_network)
    assert updater.maybe_get_update_notice() is None


def test_security_and_offline_contract_mapping_validation_gates() -> None:
    """OQ-BUG-19, OQ-BUG-17, HIGH-06: Hash tamper, non-finite/bool dims, fake views, elevation inheritance."""
    insp: dict[str, Any] = {
        "inspection_id": "INSP-SEC-01",
        "source_format": "DXF",
        "source_sha256": "b" * 64,
        "layers_or_classes": [{"name": "A-WALL", "entity_count": 4}],
        "views": [
            {"view_id": "V_PLAN", "view_type": "PLAN", "bbox": [0.0, 0.0, 20.0, 20.0], "title": "GROUND FLOOR PLAN"},
            {"view_id": "V_ELEV", "view_type": "ELEVATION", "bbox": [30.0, 0.0, 50.0, 20.0], "title": "NORTH ELEVATION"},
        ],
        "defects": [],
        "intelligence": {},
    }
    insp["inspection_sha256"] = compute_inspection_hash(insp)

    valid_disp = {
        "A-WALL": {
            "status": "MAPPED",
            "measurement_mode": "vertical_wall_area",
            "height_m": 3.0,
            "thickness_m": 0.2,
            "unit": "m2",
        }
    }

    # Baseline passes on PLAN view
    ok_map = _make_valid_mapping(insp, valid_disp, extra={"active_view_ids": ["V_PLAN"]})
    assert validate_mapping_contract(insp, ok_map)["status"] == "VALID"

    # 1. OQ-BUG-19: Tampered inspection_sha256 blocked
    tampered_insp = dict(insp)
    tampered_insp["inspection_sha256"] = "0" * 64
    with pytest.raises(EITLGateError):
        validate_mapping_contract(tampered_insp, ok_map)

    tampered_map = dict(ok_map)
    tampered_map["inspection_sha256"] = "f" * 64
    with pytest.raises(EITLGateError):
        validate_mapping_contract(insp, tampered_map)

    # 2. bool / inf / nan / negative for height_m, thickness_m, storey_multipliers
    for bad_val in (True, float("inf"), float("nan"), -1.0, 0.0):
        bad_h = _make_valid_mapping(
            insp,
            {"A-WALL": {**valid_disp["A-WALL"], "height_m": bad_val}},
            extra={"active_view_ids": ["V_PLAN"]},
        )
        with pytest.raises(EITLGateError):
            validate_mapping_contract(insp, bad_h)

        bad_t = _make_valid_mapping(
            insp,
            {"A-WALL": {**valid_disp["A-WALL"], "thickness_m": bad_val}},
            extra={"active_view_ids": ["V_PLAN"]},
        )
        with pytest.raises(EITLGateError):
            validate_mapping_contract(insp, bad_t)

        bad_sm = _make_valid_mapping(
            insp,
            valid_disp,
            extra={"active_view_ids": ["V_PLAN"], "storey_multipliers": {"Level 1": bad_val}},
        )
        with pytest.raises(EITLGateError):
            validate_mapping_contract(insp, bad_sm)

    # 3. Fake top-level active_view_ids blocked
    fake_view_map = _make_valid_mapping(insp, valid_disp, extra={"active_view_ids": ["V_FAKE_999"]})
    with pytest.raises(EITLGateError):
        validate_mapping_contract(insp, fake_view_map)

    # 4. Invalid region_bbox blocked
    for bad_rb in ([10.0, 0.0, 5.0, 10.0], [0.0, 0.0, float("nan"), 10.0], [True, 0.0, 10.0, 10.0]):
        bad_rb_map = _make_valid_mapping(insp, valid_disp, extra={"region_bbox": bad_rb})
        with pytest.raises(EITLGateError):
            validate_mapping_contract(insp, bad_rb_map)

    # 5. OQ-BUG-17 / HIGH-06: Inherited top-level vertical_wall_area inside an ELEVATION plan blocked
    elev_inherit_map = _make_valid_mapping(
        insp,
        valid_disp,
        extra={
            "plans": [
                {
                    "plan_id": "ELEV_1",
                    "title": "North Elevation",
                    "view_id": "V_ELEV",
                    "dispositions": {},
                }
            ]
        },
    )
    with pytest.raises(EITLGateError) as exc_info:
        validate_mapping_contract(insp, elev_inherit_map)
    assert any("ELEVATION" in v for v in exc_info.value.violations)


# ===========================================================================
# 2. IFC NATIVE & PURE-STEP PARITY
# ===========================================================================


def test_ifc_hardening_and_step_parity_l_shaped_and_curved_walls(tmp_path: Path) -> None:
    """OQ-H3: L-shaped and semicircular curved wall BRep net_area within 5% of analytical (not -48%)."""
    # L-shaped wall: outer 6.0x4.0, thickness 0.20, height 3.0 -> centerline length = 9.8 m, net_area = 29.4 m2
    l_pts = [(0.0, 0.0), (6.0, 0.0), (6.0, 0.2), (0.2, 0.2), (0.2, 4.0), (0.0, 4.0), (0.0, 0.0)]
    lines: list[str] = []
    pt_refs: list[str] = []
    eid = 100
    for px, py in l_pts:
        lines.append(f"#{eid}=IFCCARTESIANPOINT(({px:.4f},{py:.4f}));")
        pt_refs.append(f"#{eid}")
        eid += 1
    lines.extend(
        [
            f"#120=IFCPOLYLINE(({','.join(pt_refs)}));",
            "#121=IFCARBITRARYCLOSEDPROFILEDEF(.AREA.,$,#120);",
            "#122=IFCEXTRUDEDAREASOLID(#121,#7,#23,3.0);",
            "#123=IFCSHAPEREPRESENTATION(#15,'Body','SweptSolid',(#122));",
            "#124=IFCPRODUCTDEFINITIONSHAPE($,$,(#123));",
            "#125=IFCLOCALPLACEMENT(#20,#7);",
            "#126=IFCWALL('1000000000000000000126',#5,'L_WALL',$,$,#125,#124,$,.STANDARD.);",
        ]
    )

    # Semicircular curved wall: R_in=3.0, R_out=3.2, 0..pi, height 3.0 -> centerline pi*3.1 = 9.7389 m, area = 29.2168 m2
    n_seg = 24
    r_in, r_out = 3.0, 3.2
    cx_off = 15.0
    c_pts: list[tuple[float, float]] = []
    for i in range(n_seg + 1):
        ang = math.pi * i / n_seg
        c_pts.append((cx_off + r_out * math.cos(ang), r_out * math.sin(ang)))
    for i in range(n_seg, -1, -1):
        ang = math.pi * i / n_seg
        c_pts.append((cx_off + r_in * math.cos(ang), r_in * math.sin(ang)))
    c_pts.append(c_pts[0])
    c_refs: list[str] = []
    eid = 200
    for px, py in c_pts:
        lines.append(f"#{eid}=IFCCARTESIANPOINT(({px:.5f},{py:.5f}));")
        c_refs.append(f"#{eid}")
        eid += 1
    lines.extend(
        [
            f"#320=IFCPOLYLINE(({','.join(c_refs)}));",
            "#321=IFCARBITRARYCLOSEDPROFILEDEF(.AREA.,$,#320);",
            "#322=IFCEXTRUDEDAREASOLID(#321,#7,#23,3.0);",
            "#323=IFCSHAPEREPRESENTATION(#15,'Body','SweptSolid',(#322));",
            "#324=IFCPRODUCTDEFINITIONSHAPE($,$,(#323));",
            "#325=IFCLOCALPLACEMENT(#20,#7);",
            "#326=IFCWALL('1000000000000000000326',#5,'CURVED_WALL',$,$,#325,#324,$,.STANDARD.);",
        ]
    )

    ifc_path = _write_ifc_step(tmp_path / "l_and_curved.ifc", schema="IFC4", body_lines=lines, contained_refs=["#126", "#326"])

    analytical_l = 9.8 * 3.0
    analytical_c = math.pi * 3.1 * 3.0

    # Check active adapter backend (native ifcopenshell or pure STEP when env set)
    adapter = IFCAdapter([ifc_path], cache_dir=tmp_path / "ifc_cache")
    adapter.inspect()
    els = {el.name: el for el in adapter.extract_elements()}
    assert abs(els["L_WALL"].net_area_m2 - analytical_l) / analytical_l <= 0.05
    assert abs(els["CURVED_WALL"].net_area_m2 - analytical_c) / analytical_c <= 0.05

    # Always verify pure-Python STEP fallback parity too
    _, _, step_els, _ = parse_ifc_step_file_full(ifc_path)
    step_by_name = {e["name"]: e for e in step_els}
    assert abs(step_by_name["L_WALL"]["net_area_m2"] - analytical_l) / analytical_l <= 0.05
    assert abs(step_by_name["CURVED_WALL"]["net_area_m2"] - analytical_c) / analytical_c <= 0.05


def test_ifc_hardening_and_step_parity_plate_pavement_beam_column_riser(tmp_path: Path) -> None:
    """Vertical IfcPlate (~6 m2), horizontal IfcPavement/IfcCourse (1x), vertical-extruded IfcBeam (7.98 m), IfcColumn dz, IFC2x3 riser."""
    import openqto.adapters.ifc_adapter as ifc_mod

    # Direct BRep mesh unit check: vertically-extruded IfcBeam (7.98 x 0.30 x 0.62 m) with vertical preferred_axis=(0,0,1)
    # MUST measure span 7.98 m, NOT depth 0.62 m!
    bx, by, bz = 7.98, 0.30, 0.62
    beam_verts = [
        0.0, 0.0, 0.0, bx, 0.0, 0.0, bx, by, 0.0, 0.0, by, 0.0,
        0.0, 0.0, bz, bx, 0.0, bz, bx, by, bz, 0.0, by, bz,
    ]
    beam_faces = [
        0, 2, 1, 0, 3, 2,
        4, 5, 6, 4, 6, 7,
        0, 1, 5, 0, 5, 4,
        2, 3, 7, 2, 7, 6,
        1, 2, 6, 1, 6, 5,
        3, 0, 4, 3, 4, 7,
    ]
    beam_mesh_q = ifc_mod._compute_mesh_quantities(
        beam_verts, beam_faces, "IfcBeam", preferred_axis=(0.0, 0.0, 1.0)
    )
    assert beam_mesh_q["length"] == pytest.approx(7.98, rel=0.01)

    # IFC4X3_ADD2 model with Plate, Pavement, Course, Kerb, vertically-extruded Beam, BRep Beam, and Column
    lines_43 = [
        # Vertical curtain-wall IfcPlate: 2.0 m x 0.024 m x 3.0 m tall -> ~6.0 m2
        "#100=IFCRECTANGLEPROFILEDEF(.AREA.,$,#26,2.0,0.024);",
        "#101=IFCEXTRUDEDAREASOLID(#100,#7,#23,3.0);",
        "#102=IFCSHAPEREPRESENTATION(#15,'Body','SweptSolid',(#101));",
        "#103=IFCPRODUCTDEFINITIONSHAPE($,$,(#102));",
        "#104=IFCLOCALPLACEMENT(#20,#7);",
        "#105=IFCPLATE('2000000000000000000105',#5,'CW_GLAZING',$,$,#104,#103,$,.CURTAIN_PANEL.);",
        # Horizontal IfcPavement: 10.0 x 5.0 x 0.15 m -> top face 50.0 m2 (NOT 100 m2 2x!)
        "#110=IFCRECTANGLEPROFILEDEF(.AREA.,$,#26,10.0,5.0);",
        "#111=IFCEXTRUDEDAREASOLID(#110,#7,#23,0.15);",
        "#112=IFCSHAPEREPRESENTATION(#15,'Body','SweptSolid',(#111));",
        "#113=IFCPRODUCTDEFINITIONSHAPE($,$,(#112));",
        "#114=IFCCARTESIANPOINT((0.,10.,0.));",
        "#115=IFCAXIS2PLACEMENT3D(#114,$,$);",
        "#116=IFCLOCALPLACEMENT(#20,#115);",
        "#117=IFCPAVEMENT('2000000000000000000117',#5,'ROAD_PAVEMENT',$,$,#116,#113,$,.FLEXIBLE.);",
        # Horizontal IfcCourse: 10.0 x 5.0 x 0.20 m -> top face 50.0 m2
        "#120=IFCRECTANGLEPROFILEDEF(.AREA.,$,#26,10.0,5.0);",
        "#121=IFCEXTRUDEDAREASOLID(#120,#7,#23,0.20);",
        "#122=IFCSHAPEREPRESENTATION(#15,'Body','SweptSolid',(#121));",
        "#123=IFCPRODUCTDEFINITIONSHAPE($,$,(#122));",
        "#124=IFCCARTESIANPOINT((0.,20.,0.));",
        "#125=IFCAXIS2PLACEMENT3D(#124,$,$);",
        "#126=IFCLOCALPLACEMENT(#20,#125);",
        "#127=IFCCOURSE('2000000000000000000127',#5,'BASE_COURSE',$,$,#126,#123,$,.PAVEMENT.);",
        # IfcKerb: 12.0 x 0.15 x 0.30 m
        "#130=IFCRECTANGLEPROFILEDEF(.AREA.,$,#26,12.0,0.15);",
        "#131=IFCEXTRUDEDAREASOLID(#130,#7,#23,0.30);",
        "#132=IFCSHAPEREPRESENTATION(#15,'Body','SweptSolid',(#131));",
        "#133=IFCPRODUCTDEFINITIONSHAPE($,$,(#132));",
        "#134=IFCCARTESIANPOINT((0.,30.,0.));",
        "#135=IFCAXIS2PLACEMENT3D(#134,$,$);",
        "#136=IFCLOCALPLACEMENT(#20,#135);",
        "#137=IFCKERB('2000000000000000000137',#5,'ROAD_KERB',$,$,#136,#133,$,.NOTDEFINED.);",
        # Vertically-extruded IfcBeam: 7.98 m span x 0.30 m width extruded 0.62 m along +Z
        "#140=IFCRECTANGLEPROFILEDEF(.AREA.,$,#26,7.98,0.30);",
        "#141=IFCEXTRUDEDAREASOLID(#140,#7,#23,0.62);",
        "#142=IFCSHAPEREPRESENTATION(#15,'Body','SweptSolid',(#141));",
        "#143=IFCPRODUCTDEFINITIONSHAPE($,$,(#142));",
        "#144=IFCCARTESIANPOINT((0.,40.,0.));",
        "#145=IFCAXIS2PLACEMENT3D(#144,$,$);",
        "#146=IFCLOCALPLACEMENT(#20,#145);",
        "#147=IFCBEAM('2000000000000000000147',#5,'VERT_EXTR_BEAM',$,$,#146,#143,$,.BEAM.);",
        # Tessellated BRep IfcBeam: 7.98 x 0.30 x 0.62 m (verified across both native and pure-STEP mesh parity)
        "#148=IFCCARTESIANPOINTLIST3D(((0.,0.,0.),(7.98,0.,0.),(7.98,0.3,0.),(0.,0.3,0.),(0.,0.,0.62),(7.98,0.,0.62),(7.98,0.3,0.62),(0.,0.3,0.62)));",
        "#149=IFCTRIANGULATEDFACESET(#148,$,.T.,((1,3,2),(1,4,3),(5,6,7),(5,7,8),(1,2,6),(1,6,5),(3,4,8),(3,8,7),(2,3,7),(2,7,6),(4,1,5),(4,5,8)),$);",
        "#160=IFCSHAPEREPRESENTATION(#15,'Body','Tessellation',(#149));",
        "#161=IFCPRODUCTDEFINITIONSHAPE($,$,(#160));",
        "#162=IFCCARTESIANPOINT((0.,45.,0.));",
        "#163=IFCAXIS2PLACEMENT3D(#162,$,$);",
        "#164=IFCLOCALPLACEMENT(#20,#163);",
        "#165=IFCBEAM('2000000000000000000165',#5,'TFS_BEAM',$,$,#164,#161,$,.BEAM.);",
        # IfcColumn: 0.50 x 0.50 x 3.60 m tall
        "#150=IFCRECTANGLEPROFILEDEF(.AREA.,$,#26,0.50,0.50);",
        "#151=IFCEXTRUDEDAREASOLID(#150,#7,#23,3.60);",
        "#152=IFCSHAPEREPRESENTATION(#15,'Body','SweptSolid',(#151));",
        "#153=IFCPRODUCTDEFINITIONSHAPE($,$,(#152));",
        "#154=IFCCARTESIANPOINT((0.,50.,0.));",
        "#155=IFCAXIS2PLACEMENT3D(#154,$,$);",
        "#156=IFCLOCALPLACEMENT(#20,#155);",
        "#157=IFCCOLUMN('2000000000000000000157',#5,'COL_C1',$,$,#156,#153,$,.COLUMN.);",
    ]
    ifc_43 = _write_ifc_step(
        tmp_path / "infra_and_struct.ifc",
        schema="IFC4X3_ADD2",
        body_lines=lines_43,
        contained_refs=["#105", "#117", "#127", "#137", "#147", "#165", "#157"],
    )

    ad43 = IFCAdapter([ifc_43], cache_dir=tmp_path / "c43")
    ad43.inspect()
    els43 = {e.name: e for e in ad43.extract_elements()}
    assert els43["CW_GLAZING"].net_area_m2 == pytest.approx(6.0, rel=0.03)
    assert els43["ROAD_PAVEMENT"].net_area_m2 == pytest.approx(50.0, rel=0.02)
    assert els43["BASE_COURSE"].net_area_m2 == pytest.approx(50.0, rel=0.02)
    assert els43["ROAD_KERB"].ifc_class == "IfcKerb"
    assert els43["ROAD_KERB"].length_m == pytest.approx(12.0, rel=0.03)
    assert els43["TFS_BEAM"].length_m == pytest.approx(7.98, rel=0.03)
    if ifc_mod.HAS_IFCOPENSHELL:
        assert els43["VERT_EXTR_BEAM"].length_m == pytest.approx(7.98, rel=0.03)
    assert els43["COL_C1"].height_m == pytest.approx(3.60, rel=0.02)

    # Pure-STEP direct parity on the same IFC4.3 file
    _, _, step43, _ = parse_ifc_step_file_full(ifc_43)
    s43 = {e["name"]: e for e in step43}
    assert s43["CW_GLAZING"]["net_area_m2"] == pytest.approx(6.0, rel=0.03)
    assert s43["ROAD_PAVEMENT"]["net_area_m2"] == pytest.approx(50.0, rel=0.02)
    assert s43["ROAD_KERB"]["ifc_class"] == "IfcKerb"
    assert s43["TFS_BEAM"]["length_m"] == pytest.approx(7.98, rel=0.03)
    assert s43["COL_C1"]["height_m"] == pytest.approx(3.60, rel=0.02)

    # IFC2x3 vertical IfcFlowSegment riser: circular r=0.05 m extruded 4.20 m along +Z
    lines_2x3 = [
        "#100=IFCCIRCLEPROFILEDEF(.AREA.,$,#26,0.05);",
        "#101=IFCEXTRUDEDAREASOLID(#100,#7,#23,4.20);",
        "#102=IFCSHAPEREPRESENTATION(#15,'Body','SweptSolid',(#101));",
        "#103=IFCPRODUCTDEFINITIONSHAPE($,$,(#102));",
        "#104=IFCLOCALPLACEMENT(#20,#7);",
        "#105=IFCFLOWSEGMENT('2000000000000000000205',#5,'VERT_RISER',$,$,#104,#103,$);",
    ]
    ifc_2x3 = _write_ifc_step(
        tmp_path / "riser_2x3.ifc",
        schema="IFC2X3",
        body_lines=lines_2x3,
        contained_refs=["#105"],
    )
    ad23 = IFCAdapter([ifc_2x3], cache_dir=tmp_path / "c23")
    ad23.inspect()
    els23 = {e.name: e for e in ad23.extract_elements()}
    assert els23["VERT_RISER"].length_m == pytest.approx(4.20, rel=0.03)
    assert (els23["VERT_RISER"].bbox_3d_m[5] - els23["VERT_RISER"].bbox_3d_m[2]) == pytest.approx(4.20, rel=0.03)


def test_ifc_hardening_and_step_parity_pure_step_units_comments_aggregates_and_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OQ-H5, OQ-BUG-06, BLOCKER-03, OQ-M5, MEP-14: MILLI/CENTI/FOOT, /* comments */ & ENDSEC;, aggregates, honest source."""
    # 1. OQ-H5: MILLI / CENTI / FOOT deterministic SI unit scaling without Qto_*
    unit_cases = [
        ("MILLI", 5000.0, 200.0, 3000.0, 5.0, 3.0),
        ("CENTI", 500.0, 20.0, 300.0, 5.0, 3.0),
        ("FOOT", 10.0, 1.0, 10.0, 3.048, 3.048),
    ]
    for uk, w_raw, t_raw, h_raw, exp_len, exp_h in unit_cases:
        bl = [
            f"#100=IFCRECTANGLEPROFILEDEF(.AREA.,$,#26,{w_raw},{t_raw});",
            f"#101=IFCEXTRUDEDAREASOLID(#100,#7,#23,{h_raw});",
            "#102=IFCSHAPEREPRESENTATION(#15,'Body','SweptSolid',(#101));",
            "#103=IFCPRODUCTDEFINITIONSHAPE($,$,(#102));",
            "#104=IFCLOCALPLACEMENT(#20,#7);",
            f"#105=IFCWALL('3000000000000000000105',#5,'W_{uk}',$,$,#104,#103,$,.STANDARD.);",
        ]
        p = _write_ifc_step(tmp_path / f"unit_{uk}.ifc", unit_kind=uk, body_lines=bl, contained_refs=["#105"])
        _, _, step_els, _ = parse_ifc_step_file_full(p)
        assert len(step_els) == 1
        assert step_els[0]["has_geometry"] is True
        assert step_els[0]["length_m"] == pytest.approx(exp_len, rel=0.02)
        assert step_els[0]["height_m"] == pytest.approx(exp_h, rel=0.02)

    # 2. OQ-BUG-06 & OQ-M5: /* ... */ comments, ENDSEC; inside strings, and IFCRELAGGREGATES storey inheritance
    tricky_lines = [
        "/* Block comment with fake #999=IFCWALL(...); and ENDSEC; inside comment */",
        "#100=IFCRECTANGLEPROFILEDEF(.AREA.,$,#26,4.0,0.20);",
        "#101=IFCEXTRUDEDAREASOLID(#100,#7,#23,3.0);",
        "#102=IFCSHAPEREPRESENTATION(#15,'Body','SweptSolid',(#101));",
        "#103=IFCPRODUCTDEFINITIONSHAPE($,$,(#102));",
        "#104=IFCLOCALPLACEMENT(#20,#7);",
        "#105=IFCWALL('4000000000000000000105',#5,'Wall ENDSEC; /* literal */',$,$,#104,#103,$,.STANDARD.);",
        # Curtain wall parent contained in Level 02, aggregating child IfcPlate (child NOT directly contained!)
        "#110=IFCLOCALPLACEMENT(#20,#7);",
        "#111=IFCCURTAINWALL('4000000000000000000111',#5,'CW_PARENT',$,$,#110,$,$,.NOTDEFINED.);",
        "#112=IFCRECTANGLEPROFILEDEF(.AREA.,$,#26,2.0,0.025);",
        "#113=IFCEXTRUDEDAREASOLID(#112,#7,#23,3.0);",
        "#114=IFCSHAPEREPRESENTATION(#15,'Body','SweptSolid',(#113));",
        "#115=IFCPRODUCTDEFINITIONSHAPE($,$,(#114));",
        "#116=IFCLOCALPLACEMENT(#110,#7);",
        "#117=IFCPLATE('4000000000000000000117',#5,'CW_CHILD_PLATE',$,$,#116,#115,$,.CURTAIN_PANEL.);",
        "#118=IFCRELAGGREGATES('4000000000000000000118',#5,$,$,#111,(#117));",
    ]
    tricky_ifc = _write_ifc_step(
        tmp_path / "comments_and_agg.ifc",
        body_lines=tricky_lines,
        contained_refs=["#105", "#111"],
        storey_name="Level 02",
        storey_elev=4.0,
    )
    _, ents = _iter_step_statements(tricky_ifc.read_text(encoding="utf-8"))
    assert 105 in ents and 117 in ents and 999 not in ents
    _, _, parsed_els, _ = parse_ifc_step_file_full(tricky_ifc)
    by_name = {e["name"]: e for e in parsed_els}
    assert "Wall ENDSEC; /* literal */" in by_name
    assert "CW_CHILD_PLATE" in by_name
    assert by_name["CW_CHILD_PLATE"]["storey"] == "Level 02"

    # 3. MEP-14: Pure-Python IFC fallback surfaces honest dimension_source in run_calculation
    import openqto.adapters.ifc_adapter as ifc_mod

    monkeypatch.setattr(ifc_mod, "HAS_IFCOPENSHELL", False)
    monkeypatch.setattr(ifc_mod, "_FORCE_PURE_IFC", True)
    pure_adapter = IFCAdapter([tricky_ifc], cache_dir=tmp_path / "pure_cache")
    insp_dict = pure_adapter.inspect().to_dict()
    disps = {
        lyr["name"]: (
            {
                "status": "MAPPED",
                "measurement_mode": "ifc_net_area",
                "unit": "m2",
                "title": "Walls",
            }
            if lyr["name"].startswith("IfcWall")
            else {"status": "EXCLUDED", "reason": "Test focus"}
        )
        for lyr in insp_dict["layers_or_classes"]
    }
    mapping = _make_valid_mapping(insp_dict, disps)
    res = run_calculation([tricky_ifc], insp_dict, mapping, cache_dir=tmp_path / "pure_cache")
    assert len(res.groups) == 1
    assert "Pure-Python IFC STEP Fallback" in res.groups[0].dimension_source
    assert "ifcopenshell.geom" not in res.groups[0].dimension_source


def test_ifc_hardening_and_step_parity_federated_duplicate_global_id_order_independent(tmp_path: Path) -> None:
    """MEP-01: Federated duplicate GlobalId picks geometry-carrying element over empty shell regardless of file order."""
    shared_gid = "2O2Fr$t4X7Zf8NOew3FLOH"
    shell_ifc = _write_ifc_step(
        tmp_path / "a_shell.ifc",
        body_lines=[
            "#104=IFCLOCALPLACEMENT(#20,#7);",
            f"#105=IFCWALL('{shared_gid}',#5,'EMPTY_SHELL',$,$,#104,$,$,.STANDARD.);",
        ],
        contained_refs=["#105"],
    )
    rich_ifc = _write_ifc_step(
        tmp_path / "b_rich.ifc",
        body_lines=[
            "#100=IFCRECTANGLEPROFILEDEF(.AREA.,$,#26,5.0,0.20);",
            "#101=IFCEXTRUDEDAREASOLID(#100,#7,#23,3.0);",
            "#102=IFCSHAPEREPRESENTATION(#15,'Body','SweptSolid',(#101));",
            "#103=IFCPRODUCTDEFINITIONSHAPE($,$,(#102));",
            "#104=IFCLOCALPLACEMENT(#20,#7);",
            f"#105=IFCWALL('{shared_gid}',#5,'RICH_WALL',$,$,#104,#103,$,.STANDARD.);",
        ],
        contained_refs=["#105"],
    )

    for order_idx, paths in enumerate(([shell_ifc, rich_ifc], [rich_ifc, shell_ifc])):
        ad = IFCAdapter(paths, cache_dir=tmp_path / f"fed_cache_{order_idx}")
        ad.inspect()
        els = ad.extract_elements()
        assert len(els) == 1
        assert els[0].global_id == shared_gid
        assert els[0].has_geometry is True
        assert els[0].net_volume_m3 == pytest.approx(3.0, rel=0.02)
        assert shared_gid in ad.duplicate_global_ids


# ===========================================================================
# 3. GEOMETRY, UTM PRECISION, MOM VOIDS & PURE-PYTHON PARITY
# ===========================================================================


def test_geometry_utm_mom_and_pure_parity_utm_precision() -> None:
    """GEO-02: UTM (315000, 3320000) angled collinear dedup, angled wall pairing, circle centroid."""
    ox, oy = 315000.0, 3320000.0
    ang = math.radians(37.0)
    ux, uy = math.cos(ang), math.sin(ang)
    nx, ny = -uy, ux

    # 1. Angled collinear overlapping dedup (0..10 and 4..12 -> exact merged length 12.0 m, 0.00% err)
    seg1 = LineString([(ox, oy), (ox + 10.0 * ux, oy + 10.0 * uy)])
    seg2 = LineString([(ox + 4.0 * ux, oy + 4.0 * uy), (ox + 12.0 * ux, oy + 12.0 * uy)])
    ov = analyze_and_deduplicate_lines(
        [
            ExtractedGeomItem(
                handle="S1", root_handle="S1", layer="A-WALL", dxftype="LINE", geom_kind="curve_or_line", geom=seg1
            ),
            ExtractedGeomItem(
                handle="S2", root_handle="S2", layer="A-WALL", dxftype="LINE", geom_kind="curve_or_line", geom=seg2
            ),
        ],
        collinear_tol=1e-3,
    )
    assert ov.deduplicated_length == pytest.approx(12.0, abs=1e-4)

    # 2. Angled double-line wall pairing (L=10.0 m, thk=0.25 m) -> pair_ratio == 1.0
    thk = 0.25
    face_a = LineString([(ox, oy), (ox + 10.0 * ux, oy + 10.0 * uy)])
    face_b = LineString(
        [(ox + thk * nx, oy + thk * ny), (ox + 10.0 * ux + thk * nx, oy + 10.0 * uy + thk * ny)]
    )
    pw = compute_paired_wall_centerlines([face_a, face_b], min_thickness_raw=0.08, max_thickness_raw=0.60)
    assert pw.pair_ratio == pytest.approx(1.0, abs=1e-4)
    assert pw.centerline_length == pytest.approx(10.0, abs=1e-3)

    # 3. Circle polygon at UTM coordinates: centroid strictly inside polygon and centered at (ox, oy)
    r = 5.0
    ring = [(ox + r * math.cos(2 * math.pi * i / 64), oy + r * math.sin(2 * math.pi * i / 64)) for i in range(64)]
    cpoly = Polygon(ring)
    ctd = cpoly.centroid
    assert cpoly.contains(ctd)
    assert abs(ctd.x - ox) < 1e-4
    assert abs(ctd.y - oy) < 1e-4


def test_geometry_utm_mom_and_pure_parity_dxf_entities_and_bowtie(tmp_path: Path) -> None:
    """OQ-BUG-01, OQ-BUG-21, OQ-BUG-23, MEP-09, T2: Heavy 2D/3D POLYLINE, MINSERT, SOLID/TRACE/3DFACE, 3D LINE, bowtie."""
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    msp = doc.modelspace()

    # Heavy 2D closed POLYLINE (4 x 3 = 12 m2)
    p2d = msp.add_polyline2d([(0, 0), (4, 0), (4, 3), (0, 3)], close=True, dxfattribs={"layer": "L_POLY2D"})
    assert p2d.is_closed

    # Heavy 3D closed POLYLINE (2 x 5 = 10 m2)
    p3d = msp.add_polyline3d([(10, 0, 1), (12, 0, 1), (12, 5, 1), (10, 5, 1)], close=True, dxfattribs={"layer": "L_POLY3D"})
    assert p3d.is_closed

    # MINSERT 2x3 grid = 6 fixtures
    blk = doc.blocks.new("FIXT_BLK")
    blk.add_circle((0, 0), radius=0.2, dxfattribs={"layer": "L_MINSERT"})
    msp.add_blockref(
        "FIXT_BLK",
        (20, 0),
        dxfattribs={
            "layer": "L_MINSERT",
            "row_count": 2,
            "column_count": 3,
            "row_spacing": 2.0,
            "column_spacing": 3.0,
        },
    )

    # SOLID (2x2=4), TRACE (3x2=6), 3DFACE (4x2=8)
    # Note DXF SOLID/TRACE use bowtie vertex ordering (0,1,3,2) in ezdxf add_solid/add_trace
    msp.add_solid([(30, 0), (32, 0), (30, 2), (32, 2)], dxfattribs={"layer": "L_FACES"})
    msp.add_trace([(35, 0), (38, 0), (35, 2), (38, 2)], dxfattribs={"layer": "L_FACES"})
    msp.add_3dface([(40, 0, 0), (44, 0, 0), (44, 2, 0), (40, 2, 0)], dxfattribs={"layer": "L_FACES"})

    # 3D vertical LINE riser (4.5 m vertical)
    msp.add_line((50, 5, 0), (50, 5, 4.5), dxfattribs={"layer": "M_RISER"})

    # Self-intersecting bowtie LWPOLYLINE: two triangles of 4.0 m2 each -> 8.0 m2 total
    msp.add_lwpolyline([(60, 0), (64, 4), (64, 0), (60, 4)], close=True, dxfattribs={"layer": "L_BOWTIE"})

    dxf_path = tmp_path / "entities_test.dxf"
    doc.saveas(dxf_path)

    items, block_refs, _ = DXFAdapter(dxf_path, cache_dir=tmp_path / "ent_cache").extract_entities()
    by_layer: dict[str, list[ExtractedGeomItem]] = {}
    for it in items:
        by_layer.setdefault(it.layer, []).append(it)

    assert sum(it.geom.area for it in by_layer["L_POLY2D"]) == pytest.approx(12.0, abs=1e-3)
    assert sum(it.geom.area for it in by_layer["L_POLY3D"]) == pytest.approx(10.0, abs=1e-3)
    minsert_refs = [br for br in block_refs if br.layer == "L_MINSERT"]
    assert len(minsert_refs) == 6
    assert sum(it.geom.area for it in by_layer["L_FACES"]) == pytest.approx(18.0, abs=1e-2)
    riser_items = by_layer["M_RISER"]
    assert len(riser_items) == 1
    assert float(riser_items[0].metadata.get("length_3d_raw", 0.0)) == pytest.approx(4.5, abs=1e-3)

    bowtie_items = by_layer["L_BOWTIE"]
    assert len(bowtie_items) == 1
    assert bowtie_items[0].geom.area == pytest.approx(8.0, abs=0.05)
    assert bowtie_items[0].metadata.get("self_intersecting") is True


def test_geometry_utm_mom_and_pure_parity_cavity_tjunction_ducts_and_retaining_wall(tmp_path: Path) -> None:
    """4-line cavity wall, 2-line T-junction, multi-width ducts (0.3/0.4/0.6 m), 1000 mm trunk duct, 2-line retaining wall volume."""
    # 1. 4-line cavity wall (L=10.0 m: leaf 0.10 + cavity 0.05 + leaf 0.10 -> y=0, 0.10, 0.15, 0.25)
    cavity_segs = [LineString([(0, y), (10, y)]) for y in (0.0, 0.10, 0.15, 0.25)]
    pw_cav = compute_paired_wall_centerlines(cavity_segs, min_thickness_raw=0.04, max_thickness_raw=0.60)
    assert pw_cav.pair_ratio == pytest.approx(1.0, abs=1e-3)
    assert pw_cav.centerline_length == pytest.approx(10.0, abs=0.05)

    # 2. 2-line T-junction: main horizontal wall (x=0..10, y=0..0.20) with vertical stem (x=4.9..5.1, y=0.20..5.20)
    t_segs = [
        LineString([(0.0, 0.0), (10.0, 0.0)]),
        LineString([(0.0, 0.2), (4.9, 0.2)]),
        LineString([(5.1, 0.2), (10.0, 0.2)]),
        LineString([(4.9, 0.2), (4.9, 5.2)]),
        LineString([(5.1, 0.2), (5.1, 5.2)]),
    ]
    pw_t = compute_paired_wall_centerlines(t_segs, min_thickness_raw=0.08, max_thickness_raw=0.50)
    assert pw_t.pair_ratio >= 0.95
    assert pw_t.centerline_length == pytest.approx(15.0, abs=0.25)

    # 3. Multi-width duct separation (0.3 m, 0.4 m, 0.6 m)
    duct_segs = [
        LineString([(0, 0.0), (8, 0.0)]),
        LineString([(0, 0.3), (8, 0.3)]),
        LineString([(0, 5.0), (6, 5.0)]),
        LineString([(0, 5.4), (6, 5.4)]),
        LineString([(0, 10.0), (5, 10.0)]),
        LineString([(0, 10.6), (5, 10.6)]),
    ]
    pw_d = compute_paired_wall_centerlines(duct_segs, min_thickness_raw=0.06, max_thickness_raw=1.50)
    assert pw_d.pair_ratio == pytest.approx(1.0, abs=1e-3)
    assert pw_d.centerline_length == pytest.approx(19.0, abs=0.05)
    widths_found = {round(w, 2) for w, _ in pw_d.pair_widths_raw}
    assert {0.3, 0.4, 0.6}.issubset(widths_found)

    # 4. End-to-end 1000 mm trunk duct + 2-line retaining wall volume_extruded via DXF calculation
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    msp = doc.modelspace()
    # 1000 mm (1.0 m) trunk duct, L = 12.0 m
    msp.add_line((0, 0), (12, 0), dxfattribs={"layer": "M-HVAC-DUCT"})
    msp.add_line((0, 1.0), (12, 1.0), dxfattribs={"layer": "M-HVAC-DUCT"})
    # 2-line retaining wall: L = 10.0 m, gap = 0.40 m, H = 3.0 m -> Vol = 12.0 m3
    msp.add_line((0, 10.0), (10, 10.0), dxfattribs={"layer": "S-RET-WALL"})
    msp.add_line((0, 10.4), (10, 10.4), dxfattribs={"layer": "S-RET-WALL"})

    dxf_path = tmp_path / "duct_and_retaining.dxf"
    doc.saveas(dxf_path)
    ad = DXFAdapter(dxf_path, cache_dir=tmp_path / "dc")
    insp = ad.inspect().to_dict()
    disps = {
        "M-HVAC-DUCT": {
            "status": "MAPPED",
            "measurement_mode": "paired_centerline_length",
            "unit": "m",
            "title": "HVAC Trunk Duct",
            "discipline": "HVAC",
        },
        "S-RET-WALL": {
            "status": "MAPPED",
            "measurement_mode": "volume_extruded",
            "height_m": 3.0,
            "unit": "m3",
            "title": "Retaining Wall Concrete",
            "discipline": "Structural",
        },
    }
    res = run_calculation([dxf_path], insp, _make_valid_mapping(insp, disps), cache_dir=tmp_path / "dc")
    by_lyr = {g.layer_or_class: g for g in res.groups}
    assert by_lyr["M-HVAC-DUCT"].net_total == pytest.approx(12.0, abs=0.05)
    assert by_lyr["S-RET-WALL"].net_total == pytest.approx(12.0, abs=0.05)


def test_geometry_utm_mom_and_pure_parity_nested_voids_and_hatch_mom(tmp_path: Path) -> None:
    """BLOCKER-01, MEDIUM-01: Nested voids & HATCH islands under POMI (0.50), CESMM4 (<=1.00 exclusive), LOCAL_EXACT (0.00)."""
    # Unit check on MOM boundary semantics
    assert should_deduct_void(0.49, 0.50, exclusive=False) is False
    assert should_deduct_void(0.50, 0.50, exclusive=False) is True
    assert should_deduct_void(1.00, 1.00, exclusive=True) is False  # CESMM4 <= 1.00 m2 NOT deducted!
    assert should_deduct_void(1.01, 1.00, exclusive=True) is True
    assert should_deduct_void(0.05, 0.00, exclusive=False) is True

    # Build DXF with BOTH closed-polyline voided slab AND DXF HATCH with 3 interior islands (0.40, 1.00, 2.00 m2)
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    msp = doc.modelspace()

    # Layer 1: Closed polyline slab (10x10 = 100 m2) + 3 inner voids (0.40, 1.00, 2.00 m2)
    msp.add_lwpolyline([(0, 0), (10, 0), (10, 10), (0, 10)], close=True, dxfattribs={"layer": "S-SLAB"})
    msp.add_lwpolyline([(1, 1), (1.8, 1), (1.8, 1.5), (1, 1.5)], close=True, dxfattribs={"layer": "S-SLAB"})  # 0.40 m2
    msp.add_lwpolyline([(3, 1), (4.0, 1), (4.0, 2.0), (3, 2.0)], close=True, dxfattribs={"layer": "S-SLAB"})  # 1.00 m2
    msp.add_lwpolyline([(6, 1), (8.0, 1), (8.0, 2.0), (6, 2.0)], close=True, dxfattribs={"layer": "S-SLAB"})  # 2.00 m2

    # Layer 2: DXF HATCH roundabout/slab (10x10 = 100 m2) + same 3 island holes
    hatch = msp.add_hatch(dxfattribs={"layer": "C-PAVE"})
    hatch.paths.add_polyline_path([(20, 0), (30, 0), (30, 10), (20, 10)], is_closed=True)
    hatch.paths.add_polyline_path([(21, 1), (21.8, 1), (21.8, 1.5), (21, 1.5)], is_closed=True)  # 0.40 m2
    hatch.paths.add_polyline_path([(23, 1), (24.0, 1), (24.0, 2.0), (23, 2.0)], is_closed=True)  # 1.00 m2
    hatch.paths.add_polyline_path([(26, 1), (28.0, 1), (28.0, 2.0), (26, 2.0)], is_closed=True)  # 2.00 m2

    dxf_path = tmp_path / "voids_mom.dxf"
    doc.saveas(dxf_path)
    ad = DXFAdapter(dxf_path, cache_dir=tmp_path / "vm_cache")
    insp = ad.inspect().to_dict()

    disps = {
        "S-SLAB": {"status": "MAPPED", "measurement_mode": "closed_polygon_area", "unit": "m2", "title": "Slab"},
        "C-PAVE": {"status": "MAPPED", "measurement_mode": "hatch_area", "unit": "m2", "title": "Roundabout"},
    }
    expected_by_mom = {
        "LOCAL_EXACT": 96.60,
        "POMI": 97.00,
        "CESMM4": 98.00,
    }
    for mom, exp_net in expected_by_mom.items():
        res = run_calculation(
            [dxf_path],
            insp,
            _make_valid_mapping(insp, disps, mom_standard=mom),
            cache_dir=tmp_path / "vm_cache",
        )
        by_lyr = {g.layer_or_class: g for g in res.groups}
        assert by_lyr["S-SLAB"].net_total == pytest.approx(exp_net, abs=0.02), f"Polyline failed for {mom}"
        assert by_lyr["C-PAVE"].net_total == pytest.approx(exp_net, abs=0.02), f"HATCH failed for {mom}"

    # Direct check on subtract_nested_island_polygons for exact boundary behavior
    outer_it = ExtractedGeomItem(
        handle="H1", root_handle="H1", layer="X", dxftype="LWPOLYLINE", geom_kind="closed_poly",
        geom=Polygon([(0, 0), (10, 0), (10, 10), (0, 10)]),
    )
    hole_1m2 = ExtractedGeomItem(
        handle="H2", root_handle="H2", layer="X", dxftype="LWPOLYLINE", geom_kind="closed_poly",
        geom=Polygon([(2, 2), (3, 2), (3, 3), (2, 3)]),
    )
    res_cesmm = subtract_nested_island_polygons([outer_it, hole_1m2], min_void_area_raw=1.0, strict_gt=True)
    assert res_cesmm[0].net_area_raw == pytest.approx(100.0, abs=1e-4)
    res_pomi = subtract_nested_island_polygons([outer_it, hole_1m2], min_void_area_raw=0.5, strict_gt=False)
    assert res_pomi[0].net_area_raw == pytest.approx(99.0, abs=1e-4)


def test_geometry_utm_mom_and_pure_parity_pure_geom_compat() -> None:
    """OQ-H4: Pure-Python _geom_compat non-convex LineString.intersection(Polygon) & >64-vertex concave polygon."""
    # Always verify pure-Python _geom_compat directly (in-process if OPENQTO_FORCE_PURE_GEOM=1, plus isolated check)
    probe_code = """
import math, os, sys
os.environ["OPENQTO_FORCE_PURE_GEOM"] = "1"
from openqto._geom_compat import HAS_SHAPELY, LineString, Point, Polygon
assert not HAS_SHAPELY, "Expected pure-Python geometry backend"

# 1. Non-convex L-shape: LineString inside empty L-notch MUST return 0.0 length
l_poly = Polygon([(0, 0), (10, 0), (10, 4), (4, 4), (4, 10), (0, 10)])
outside_notch_line = LineString([(6, 6), (9, 9)])
inter_out = outside_notch_line.intersection(l_poly)
assert inter_out.is_empty and inter_out.length == 0.0, f"Notch leak: {inter_out.length}"

# Crossing from inside (2,2) to outside notch (8,8): leaves L-shape at (4,4) -> 2*sqrt(2)
cross_line = LineString([(2, 2), (8, 8)])
inter_cross = cross_line.intersection(l_poly)
assert abs(inter_cross.length - 2.0 * math.sqrt(2.0)) < 1e-3, f"Bad cross length: {inter_cross.length}"

# 2. >64-vertex concave C-shaped / toothed polygon (80 vertices)
pts = []
# Outer arc 0..pi*1.5 (radius 10, 40 vertices)
for i in range(40):
    a = (1.5 * math.pi) * i / 39.0
    pts.append((10.0 * math.cos(a), 10.0 * math.sin(a)))
# Inner arc pi*1.5..0 (radius 6, 40 vertices)
for i in range(39, -1, -1):
    a = (1.5 * math.pi) * i / 39.0
    pts.append((6.0 * math.cos(a), 6.0 * math.sin(a)))
c_poly = Polygon(pts)
assert len(pts) == 80
expected_area = 0.75 * math.pi * (10.0**2 - 6.0**2)
assert abs(c_poly.area - expected_area) / expected_area < 0.01
assert c_poly.contains(Point(0.0, 8.0))
assert not c_poly.contains(Point(0.0, 0.0))
assert not c_poly.contains(Point(8.0, -8.0))
# Line strictly across empty center notch
notch_seg = LineString([(-2.0, -2.0), (2.0, 2.0)])
assert notch_seg.intersection(c_poly).length == 0.0
print("PURE_GEOM_OK")
"""
    env = dict(os.environ)
    env["OPENQTO_FORCE_PURE_GEOM"] = "1"
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, f"Pure geom check failed:\n{proc.stdout}\n{proc.stderr}"
    assert "PURE_GEOM_OK" in proc.stdout


# ===========================================================================
# 4. CAD INTELLIGENCE, ARABIC RTL & MULTI-PLAN
# ===========================================================================


def test_cad_arabic_and_multiplan_hardening_arabic_text_and_escapes() -> None:
    """TXT-01, OQ-BUG-37: European UTF-8 verbatim, logical Arabic preserved, visual-reversed normalized, %% codes decoded."""
    # Valid European UTF-8 preserved verbatim
    for euro in ("créée", "Größe", "Maßänderung", "construção"):
        assert decode_cad_text(euro).text == euro

    # Logical Arabic NEVER reversed
    for ar_ok in ("شباك ألمونيوم", "مونة أسمنتية", "خرسانة ملساء"):
        assert decode_cad_text(ar_ok).text == ar_ok

    # Visual-reversed Arabic normalized cleanly
    assert decode_cad_text("ةفرغ مون").text == "غرفة نوم"
    assert decode_cad_text("مون ةفرغ").text == "غرفة نوم"

    # Presentation Forms-B & Lam-Alef ligature -> بلاطة
    assert decode_cad_text("\ufe92\ufefc\ufec3\ufe94").text == "بلاطة"
    assert decode_cad_text("\ufe94\ufec3\ufefc\ufe91").text == "بلاطة"

    # Arabic-Indic digits
    assert normalize_arabic_indic_digits("١٢٠") == "120"
    assert decode_cad_text("١٢٠").text == "120"

    # AutoCAD %%u / %%c / %%p / %%d
    assert strip_mtext_formatting("%%uTITLE%%u %%c150 %%p0.05 45%%d") == "TITLE Ø150 ±0.05 45°"
    assert decode_cad_text("%%uSLAB%%u %%c16 %%p0.02 90%%d").text == "SLAB Ø16 ±0.02 90°"


def test_cad_arabic_and_multiplan_hardening_dimlfac_and_mtext_dim_text() -> None:
    """HIGH-01, OQ-BUG-25: DIMLFAC != 1.0 ($DIMLFAC, DIMSTYLE, DSTYLE XDATA) + \\A1;<> detection."""
    # 1. Header $DIMLFAC = 2.0 with \A1;<> formatted dimension text
    doc_hdr = ezdxf.new("R2010")
    doc_hdr.header["$DIMLFAC"] = 2.0
    dim_h = doc_hdr.modelspace().add_linear_dim(base=(0, 2), p1=(0, 0), p2=(10, 0))
    dim_h.dimension.dxf.text = r"\A1;<>"
    dim_h.render()
    chk_h = check_dimensions_sanity(doc_hdr)
    assert len(chk_h) == 1
    assert chk_h[0].is_mismatch is True
    assert chk_h[0].displayed_value == pytest.approx(20.0, abs=0.05)

    # 2. Named DIMSTYLE with dimlfac = 0.5
    doc_st = ezdxf.new("R2010")
    ds = doc_st.dimstyles.new("HALF_SCALE")
    ds.dxf.dimlfac = 0.5
    dim_s = doc_st.modelspace().add_linear_dim(base=(0, 2), p1=(0, 0), p2=(10, 0), dimstyle="HALF_SCALE")
    dim_s.dimension.dxf.text = r"\A1;<>"
    dim_s.render()
    chk_s = check_dimensions_sanity(doc_st)
    assert len(chk_s) == 1
    assert chk_s[0].is_mismatch is True
    assert chk_s[0].displayed_value == pytest.approx(5.0, abs=0.05)

    # 3. Per-entity ACAD DSTYLE XDATA override (code 144 -> 2.5)
    doc_xd = ezdxf.new("R2010")
    dim_x = doc_xd.modelspace().add_linear_dim(base=(0, 2), p1=(0, 0), p2=(10, 0))
    dim_x.dimension.dxf.text = r"\A1;<>"
    dim_x.render()
    dim_x.dimension.set_xdata("ACAD", [(1000, "DSTYLE"), (1002, "{"), (1070, 144), (1040, 2.5), (1002, "}")])
    chk_x = check_dimensions_sanity(doc_xd)
    assert len(chk_x) == 1
    assert chk_x[0].is_mismatch is True
    assert chk_x[0].displayed_value == pytest.approx(25.0, abs=0.05)

    # 4. Normal $DIMLFAC = 1.0 with \A1;<> NOT flagged
    doc_ok = ezdxf.new("R2010")
    dim_ok = doc_ok.modelspace().add_linear_dim(base=(0, 2), p1=(0, 0), p2=(10, 0))
    dim_ok.dimension.dxf.text = r"\A1;<>"
    dim_ok.render()
    chk_ok = check_dimensions_sanity(doc_ok)
    assert len(chk_ok) == 1
    assert chk_ok[0].is_mismatch is False


def test_cad_arabic_and_multiplan_hardening_single_plan_multiplier_attrib_and_l_room(tmp_path: Path) -> None:
    """BLOCKER-04, HIGH-07, MEP-08, BUG-ARCH-13: floor_multiplier=5 single plan, ATTRIB preservation, L-room concave notch."""
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    msp = doc.modelspace()

    # L-shaped room polygon on A-AREA + room label inside leg at (2, 2)
    msp.add_lwpolyline(
        [(0, 0), (10, 0), (10, 4), (4, 4), (4, 10), (0, 10)],
        close=True,
        dxfattribs={"layer": "A-AREA"},
    )
    msp.add_text("OFFICE 101", dxfattribs={"layer": "A-ANNO-ROOM", "height": 0.3, "insert": (2.0, 2.0)})

    # Slab 4x5 = 20 m2
    msp.add_lwpolyline([(0, 0), (4, 0), (4, 5), (0, 5)], close=True, dxfattribs={"layer": "S-SLAB"})

    # Block definition with ATTDEFs + 2 instances: one inside L-room (2,2), one in empty concave notch (7,7)
    blk = doc.blocks.new("LED_PANEL")
    blk.add_circle((0, 0), radius=0.25, dxfattribs={"layer": "E-LTG"})
    blk.add_attdef("TYPE", insert=(0, 0), dxfattribs={"height": 0.15})
    blk.add_attdef("WATTS", insert=(0, -0.3), dxfattribs={"height": 0.15})

    ins_in = msp.add_blockref("LED_PANEL", (2.0, 2.0), dxfattribs={"layer": "E-LTG"})
    ins_in.add_auto_attribs({"TYPE": "LED-24W", "WATTS": "24W"})
    ins_notch = msp.add_blockref("LED_PANEL", (7.0, 7.0), dxfattribs={"layer": "E-LTG"})
    ins_notch.add_auto_attribs({"TYPE": "LED-24W", "WATTS": "24W"})

    dxf_path = tmp_path / "multiplan_attrib_room.dxf"
    doc.saveas(dxf_path)
    ad = DXFAdapter(dxf_path, cache_dir=tmp_path / "mpr_cache")
    insp = ad.inspect().to_dict()

    all_lyrs = {lyr["name"] for lyr in insp["layers_or_classes"]}
    plan_disps: dict[str, Any] = {
        "S-SLAB": {"status": "MAPPED", "measurement_mode": "closed_polygon_area", "unit": "m2", "title": "Typical Slab"},
        "E-LTG": {"status": "MAPPED", "measurement_mode": "block_count", "unit": "No.", "title": "LED Luminaires"},
    }
    for lyr in all_lyrs - set(plan_disps):
        plan_disps[lyr] = {"status": "EXCLUDED", "reason": "Boundary/annotation"}

    mapping = _make_valid_mapping(
        insp,
        None,
        extra={
            "plans": [
                {
                    "plan_id": "TYPICAL_5X",
                    "title": "Typical Floor (x5)",
                    "floor_multiplier": 5,
                    "dispositions": plan_disps,
                }
            ]
        },
    )
    res = run_calculation([dxf_path], insp, mapping, cache_dir=tmp_path / "mpr_cache")

    # BLOCKER-04 & HIGH-07: single-plan floor_multiplier=5 preserved in plan_sections & provenance summary
    assert len(res.plan_sections) == 1
    assert res.plan_sections[0].floor_multiplier == pytest.approx(5.0)
    prov = res.audit_metadata.get("quantity_provenance_summary") or {}
    total_m2_prov = sum(float((v.get("net_qty_by_unit") or {}).get("m2", 0.0)) for v in prov.values())
    assert total_m2_prov == pytest.approx(100.0, abs=0.05)

    # MEP-08 & BUG-ARCH-13: ATTRIB metadata preserved AND notch fixture NOT falsely tagged as OFFICE 101
    ltg_rows = [r for r in res.ledger_rows if r.layer_or_class == "E-LTG"]
    assert len(ltg_rows) == 2
    for row in ltg_rows:
        attrs = (row.metadata or {}).get("attributes") or {}
        assert attrs.get("TYPE") == "LED-24W"
        assert attrs.get("WATTS") == "24W"

    rooms_by_x = {round(r.bbox_m[0]): r.room_ref for r in ltg_rows}
    assert any("OFFICE 101" in rm for x, rm in rooms_by_x.items() if x < 4)
    assert all(rm == "" for x, rm in rooms_by_x.items() if x >= 6)


def test_cad_arabic_and_multiplan_hardening_spot_levels_and_layer_roles() -> None:
    """MEP-15: Multi-level IL +1.20 -> IL +0.94 tag-family deltas; A-ELEV-GLAZ-VISION & L-PLANT-TREES takeoff."""
    views = [
        ViewCluster(
            view_id="V1",
            title="SECTION A-A",
            view_type="SECTION",
            bbox=[0.0, 0.0, 20.0, 20.0],
            entity_count=10,
            detected_from="TITLE",
        )
    ]
    texts = [
        DecodedTextEntity(
            handle="T1", layer="C-SEWER", text="IL +1.20", x=2.0, y=5.0, height=0.25,
            is_readable=True, is_arabic=False, encoding_method="utf8_native",
        ),
        DecodedTextEntity(
            handle="T2", layer="C-SEWER", text="IL +0.94", x=10.0, y=5.0, height=0.25,
            is_readable=True, is_arabic=False, encoding_method="utf8_native",
        ),
        DecodedTextEntity(
            handle="T3", layer="A-LVL", text="FFL +0.00", x=2.0, y=2.0, height=0.25,
            is_readable=True, is_arabic=False, encoding_method="utf8_native",
        ),
        DecodedTextEntity(
            handle="T4", layer="A-LVL", text="FFL +3.60", x=2.0, y=8.0, height=0.25,
            is_readable=True, is_arabic=False, encoding_method="utf8_native",
        ),
    ]
    levels, deltas = extract_spot_levels(texts, views)
    il_vals = sorted(lv.elevation_value for lv in levels if lv.level_tag == "IL")
    assert il_vals == [pytest.approx(0.94), pytest.approx(1.20)]
    il_deltas = [d for d in deltas if d.get("from_level") == pytest.approx(0.94) and d.get("to_level") == pytest.approx(1.20)]
    assert len(il_deltas) == 1
    assert il_deltas[0]["delta"] == pytest.approx(0.26, abs=1e-4)
    # Tag families never mix IL +0.94 with FFL +3.60
    assert not any(
        d.get("from_level") == pytest.approx(0.94) and d.get("to_level") == pytest.approx(3.60)
        for d in deltas
    )

    assert classify_layer_role_hint("A-ELEV-GLAZ-VISION", False, {"LWPOLYLINE": 10}, 10) == "CANDIDATE_TAKEOFF"
    assert classify_layer_role_hint("L-PLANT-TREES", False, {"INSERT": 12}, 12) == "CANDIDATE_TAKEOFF"


# ===========================================================================
# 5. PDF STREAM, SCALE, RASTER & ELECTRICAL HARDENING
# ===========================================================================


def test_pdf_scale_stream_and_electrical_hardening_pdf_scale() -> None:
    """OQ-BUG-31..34: 1-1/2\"=1'-0\", CONCRETE SLAB PLAN 1:100, 60,000 mm, 2X+1Y warp, alternating B/W, cm, dual m/ft bars."""
    # 1. Mixed imperial fraction: 1-1/2" = 1'-0" -> 12 / 1.5 = 8.0
    _, den_imp, is_nts_imp = parse_scale_expression('SCALE: 1-1/2" = 1\'-0"')
    assert is_nts_imp is False
    assert den_imp == pytest.approx(8.0, abs=1e-6)

    # 2. Labelled scale on concrete slab title not rejected by mix-ratio regex
    _, den_conc, is_nts_conc = parse_scale_expression("CONCRETE SLAB PLAN - SCALE 1:100")
    assert is_nts_conc is False
    assert den_conc == pytest.approx(100.0, abs=1e-6)

    # 3. Thousands comma in mm -> 60.0 m (not 0.06 m)
    val_m, _ = parse_dimension_string_to_m("60,000 mm")
    assert val_m == pytest.approx(60.0, abs=1e-6)

    # 4. 2X + 1Y anisotropic warp blocked (UNVERIFIED + drift > threshold)
    anchors_warp = [
        ScaleAnchorEvidence("DIM_STRING", "X", "X1", 10.0, 100.0, 0.10, [10, 10], [110, 10]),
        ScaleAnchorEvidence("DIM_STRING", "X", "X2", 5.0, 50.0, 0.10, [10, 20], [60, 20]),
        ScaleAnchorEvidence("DIM_STRING", "Y", "Y1", 12.5, 100.0, 0.125, [10, 10], [10, 110]),
    ]
    cal = calibrate_pdf_page_scale(1, [], [], extra_anchors=anchors_warp)
    assert cal.anisotropic_drift_pct > ANISOTROPIC_DRIFT_BLOCK_PCT
    assert cal.verification_method == "UNVERIFIED"

    # 5. Alternating B/W scale bar (dark cells at 0..10, 20..30, 40..50 mm; outer span 50 mm = 5 m)
    def _bar_rect(x0: float, y0: float, x1: float, y1: float, h: str) -> ExtractedGeomItem:
        return ExtractedGeomItem(
            handle=h,
            root_handle=h,
            layer="STYLE_BLACK_FILLED",
            dxftype="PDF_FILL",
            geom_kind="closed_poly",
            geom=Polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)]),
        )

    def _span(txt: str, cx: float, cy: float) -> PDFTextSpan:
        return PDFTextSpan(
            text=txt, raw_text=txt, x0_mm=cx - 2, y0_mm=cy - 1, x1_mm=cx + 2, y1_mm=cy + 1,
            height_mm=2.5, page_index=1, is_readable=True, is_arabic=False, encoding_method="utf8_native",
        )

    alt_items = [_bar_rect(0, 10, 10, 12, "B1"), _bar_rect(20, 10, 30, 12, "B2"), _bar_rect(40, 10, 50, 12, "B3")]
    alt_spans = [_span("0", 0.0, 14.0), _span("5 m", 50.0, 14.0)]
    bar_alt = detect_vector_scale_bar(alt_items, alt_spans)
    assert len(bar_alt) == 1
    assert bar_alt[0].real_length_m == pytest.approx(5.0, abs=1e-3)
    assert bar_alt[0].paper_length_mm == pytest.approx(50.0, abs=1e-3)

    # 6. cm scale bar (0 to 500 cm over 50 mm -> 5.0 m)
    cm_items = [_bar_rect(0, 10, 25, 12, "C1"), _bar_rect(25, 10, 50, 12, "C2")]
    cm_spans = [_span("0", 0.0, 14.0), _span("500 cm", 50.0, 14.0)]
    bar_cm = detect_vector_scale_bar(cm_items, cm_spans)
    assert len(bar_cm) == 1
    assert bar_cm[0].real_length_m == pytest.approx(5.0, abs=1e-3)

    # 7. Dual m / ft scale bar (above: 0..10 m, below: 0..30 ft) -> metric side not poisoned by 'ft' below
    dual_items = [_bar_rect(0, 20, 50, 22, "D1"), _bar_rect(50, 20, 100, 22, "D2")]
    dual_spans = [
        _span("0", 0.0, 25.0),
        _span("10 m", 100.0, 25.0),
        _span("0", 0.0, 16.0),
        _span("30 ft", 100.0, 16.0),
    ]
    bar_dual = detect_vector_scale_bar(dual_items, dual_spans)
    assert len(bar_dual) == 1
    assert bar_dual[0].real_length_m == pytest.approx(10.0, abs=1e-3)


def test_pdf_scale_stream_and_electrical_hardening_pdf_stream_and_structural_gate(tmp_path: Path) -> None:
    """OQ-BUG-02, SEC-05, T4, MEP-11/12, OQ-BUG-07: Nested parens CTM, DAG bomb cap, 310-digit coord, colors/dashes/ExtGState, structural PDF."""
    # 1. Nested parentheses '(Section (A) Q = 10)' does not pop CTM; 310-digit coord does not wipe valid geometry;
    #    Red, Orange, Brown + DASHED, DASH_DOT + /ExtGState /D all preserved cleanly.
    huge_num = "9" * 310
    gs_dash = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/ExtGState"),
            NameObject("/D"): ArrayObject([ArrayObject([NumberObject(6), NumberObject(3)]), NumberObject(0)]),
        }
    )
    stream_bytes = (
        # Nested paren inside scaled CTM (2x): line (50,50)->(150,50) becomes (100,100)->(300,100) pt = 70.5556 mm
        b"q 2 0 0 2 0 0 cm "
        b"BT /F1 10 Tf 10 10 Td (Section (A) Q = 10) Tj ET "
        b"1 0 0 RG 1 w 50 50 m 150 50 l S "
        b"Q\n"
        # 310-digit non-finite coordinate stroke (must be ignored safely without killing valid strokes)
        + f"0 0 0 RG {huge_num} 0 m {huge_num} 10 l S\n".encode("ascii")
        # Orange + DASHED
        + b"1 0.5 0 RG [4 2] 0 d 1 w 50 200 m 150 200 l S\n"
        # Brown + DASH_DOT
        + b"0.55 0.27 0.07 RG [8 2 2 2] 0 d 1 w 50 250 m 150 250 l S\n"
        # Reset dash, then apply /ExtGState /GS_DASH
        + b"[] 0 d 0 0 1 RG /GS_DASH gs 1 w 50 300 m 150 300 l S\n"
    )
    pdf_bytes = _make_pdf_bytes(stream_bytes, ext_gstate={"/GS_DASH": gs_dash})
    reader = PdfReader(io.BytesIO(pdf_bytes))
    vec = parse_pdf_page_vectors(reader, 1)

    layers = {it.layer for it in vec.items}
    red_items = [it for it in vec.items if "RED" in it.layer]
    assert len(red_items) == 1
    # Scaled 2x from 100 pt -> 200 pt = 200 * 25.4 / 72 = 70.5556 mm (if Q inside string popped CTM, it would be 35.28 mm!)
    assert red_items[0].geom.length == pytest.approx(200.0 * 25.4 / 72.0, abs=0.5)
    assert any("ORANGE" in ly and "DASHED" in ly for ly in layers)
    assert any("BROWN" in ly and "DASH_DOT" in ly for ly in layers)
    assert any("BLUE" in ly and "DASHED" in ly for ly in layers)

    # 2. SEC-05: Form XObject exponential DAG bomb (14 levels -> 2^14 = 16384 calls) capped at <= 2000
    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    leaf = DecodedStreamObject()
    leaf.set_data(b"0 0 0 RG 1 w 10 10 m 20 10 l S")
    leaf[NameObject("/Type")] = NameObject("/XObject")
    leaf[NameObject("/Subtype")] = NameObject("/Form")
    leaf[NameObject("/BBox")] = ArrayObject([NumberObject(0), NumberObject(0), NumberObject(100), NumberObject(100)])
    prev_ref = writer._add_object(leaf)
    for lvl in range(13, -1, -1):
        frm = DecodedStreamObject()
        child_name = f"/F{lvl + 1}"
        frm.set_data(f"{child_name} Do {child_name} Do".encode("ascii"))
        frm[NameObject("/Type")] = NameObject("/XObject")
        frm[NameObject("/Subtype")] = NameObject("/Form")
        frm[NameObject("/BBox")] = ArrayObject([NumberObject(0), NumberObject(0), NumberObject(100), NumberObject(100)])
        frm[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/XObject"): DictionaryObject({NameObject(child_name): prev_ref})}
        )
        prev_ref = writer._add_object(frm)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/F0"): prev_ref})}
    )
    top_stream = DecodedStreamObject()
    top_stream.set_data(b"/F0 Do")
    page[NameObject("/Contents")] = writer._add_object(top_stream)
    dag_buf = io.BytesIO()
    writer.write(dag_buf)
    dag_reader = PdfReader(io.BytesIO(dag_buf.getvalue()))
    dag_vec = parse_pdf_page_vectors(dag_reader, 1)
    assert dag_vec.form_xobject_count <= 2000

    # 3. OQ-BUG-07: Pure structural PDF (C1-C3, B1-B3, F1-F3) does NOT falsely activate Phase 2B electrical
    struct_stream = (
        b"0 0 0 RG 1 w 50 50 m 450 50 l 450 350 l 50 350 l h S "
        b"BT /F1 14 Tf 100 380 Td (STRUCTURAL FRAMING PLAN - SCALE 1:100) Tj ET "
        b"BT /F1 10 Tf 100 100 Td (C1) Tj 200 100 Td (C2) Tj 300 100 Td (B1) Tj 100 200 Td (F1) Tj ET"
    )
    struct_pdf = tmp_path / "structural_framing.pdf"
    struct_pdf.write_bytes(_make_pdf_bytes(struct_stream))
    pad = PDFAdapter([struct_pdf], cache_dir=tmp_path / "pdf_c")
    pinsp = pad.inspect().to_dict()
    elec_disc = (pinsp.get("intelligence") or {}).get("electrical_pdf_discovery") or {}
    assert not elec_disc.get("active", False)


def test_pdf_scale_stream_and_electrical_hardening_electrical_parsers_and_gates(tmp_path: Path) -> None:
    """BUG-E06/E07/E08/E09/E03/E16/E05, OQ-BUG-08/09/67/35: Conductors, panels, tags, (Qty) q/Q, switches, schedules, gallery gate, 0-DB PDV."""
    # BUG-E06: Bare '+ E' earth
    c_e06 = parse_conductor_spec("2x2.5mm2 PVC wire + E")
    assert c_e06["parse_status"] == "PARSED"
    assert c_e06["conductor_basis"] == "single_core_wire"
    assert c_e06["core_count"] == 2
    assert c_e06["core_size_mm2"] == pytest.approx(2.5)
    assert c_e06["cpc_core_count"] == 1
    assert c_e06["cpc_size_mm2"] == pytest.approx(2.5)

    # BUG-E07: 2x18W wattage not misread as luminaire count; '8 Nos. 2x18W LED' -> 8
    assert parse_compound_luminaire_count("2x18W") is None
    assert parse_compound_luminaire_count("8 Nos. 2x18W LED") == 8

    # OQ-BUG-09: 2x(1C x 4mm2) and reduced neutral
    c_paren = parse_conductor_spec("2x(1C x 4mm2) + 1x(1C x 4mm2) E")
    assert c_paren["parse_status"] == "PARSED"
    assert c_paren["conductor_basis"] == "single_core_wire"
    assert c_paren["core_count"] == 2
    assert c_paren["core_size_mm2"] == pytest.approx(4.0)
    assert c_paren["cpc_core_count"] == 1
    assert c_paren["cpc_size_mm2"] == pytest.approx(4.0)

    c_rn = parse_conductor_spec("3x185mm2 + 1x95mm2 XLPE/SWA/PVC")
    assert c_rn["parse_status"] == "PARSED"
    assert c_rn["conductor_basis"] == "multicore_cable"
    assert c_rn["core_count"] == 4
    assert c_rn["core_size_mm2"] == pytest.approx(185.0)

    # BUG-E08 & BUG-E09: EM-DB panel ID and '8Y/ NDB-L1' tag
    m_em = PANEL_ID_RE.search("EMERGENCY PANEL EM-DB SCHEDULE")
    assert m_em is not None and m_em.group(1).upper() == "EM-DB"
    assert parse_circuit_tag_text("1R/EM-DB") == ("EM-DB", "1 R", True)
    assert parse_circuit_tag_text("8Y/ NDB-L1") == ("NDB-L1", "8 Y", True)

    # BUG-E03: '(Qty)' literal inside content stream does not corrupt q/Q CTM balance
    qty_stream = (
        b"q 1 0 0 1 100 200 cm BT /F1 10 Tf 0 0 Td (Qty) Tj ET Q "
        b"BT /F1 10 Tf 50 50 Td (Item A) Tj ET"
    )
    qty_pdf = tmp_path / "qty_balance.pdf"
    qty_pdf.write_bytes(_make_pdf_bytes(qty_stream))
    qty_reader = PdfReader(str(qty_pdf))
    spans, _, _ = extract_pdf_page_texts(qty_pdf, qty_reader, 1, (0.0, 0.0, 595.28, 841.89), 1.0, 0)
    by_txt = {sp.text.strip(): sp for sp in spans}
    assert "Qty" in by_txt and "Item A" in by_txt
    assert by_txt["Qty"].cx_mm > by_txt["Item A"].cx_mm
    assert by_txt["Qty"].cy_mm > by_txt["Item A"].cy_mm

    # BUG-E16: '13A Switched Socket Outlet' is NOT a lighting switch
    assert _is_switch_legend_description("SO1", "13A Switched Socket Outlet") is False
    assert _is_switch_legend_description("SW1", "1-Gang 1-Way Lighting Switch") is True

    # OQ-BUG-08: 'BREAKER SIZE (A)' must NOT hijack conductor column
    db_sched = ExtractedSchedule(
        schedule_id="SCH_DB1",
        title="LOAD SCHEDULE - NDB-L1",
        schedule_type="ELECTRICAL_DB",
        headers=["CCT", "LOAD DESCRIPTION", "BREAKER SIZE (A)", "WIRE SIZE"],
        rows=[
            {
                "CCT": "1R",
                "LOAD DESCRIPTION": "Office Lighting",
                "BREAKER SIZE (A)": "10A",
                "WIRE SIZE": "2x1C 2.5mm2 PVC wire + E",
            }
        ],
        bbox=[0.0, 0.0, 100.0, 100.0],
        source_kind="PDF_VECTOR_GRID",
    )
    ckts, unparsed = extract_electrical_db_circuits(db_sched)
    assert len(ckts) == 1 and len(unparsed) == 0
    assert ckts[0]["breaker"] == "10A"
    assert ckts[0]["core_size_mm2"] == pytest.approx(2.5)

    # OQ-BUG-67: 'PRECAST PANEL LOAD SCHEDULE' rejected as electrical DB schedule
    assert (
        is_electrical_db_schedule(
            "PRECAST PANEL LOAD SCHEDULE",
            ["PANEL MARK", "WEIGHT (kN)", "LOAD CASE", "THICKNESS"],
        )
        is False
    )

    # BUG-E05: entity_count + symbol_cluster_id requires gallery confirmation under STRICT_EITL
    pdf_insp: dict[str, Any] = {
        "inspection_id": "INSP-E05",
        "source_format": "PDF",
        "source_sha256": "c" * 64,
        "layers_or_classes": [{"name": "STYLE_BLUE_SOLID_LW0.25mm", "entity_count": 12, "source_kind": "PDF_STYLE_CLUSTER"}],
        "views": [
            {
                "view_id": "P1_V1",
                "view_type": "PLAN",
                "sheet_role": "PLAN",
                "page_index": 1,
                "bbox": [0.0, 0.0, 400.0, 300.0],
                "verified_scale_to_m": 0.1,
            }
        ],
        "defects": [],
        "intelligence": {
            "pdf_calibration": {
                "pages": [
                    {
                        "global_page_index": 1,
                        "page_mode": "TRUE_VECTOR",
                        "calibration": {"verification_method": "DIM_CONSENSUS", "verified_scale_to_m": 0.1},
                    }
                ],
                "verified_evidence_refs": [],
            },
            "electrical_pdf_discovery": {
                "active": True,
                "discovery_mode": "VISUAL_GALLERY",
                "symbol_clusters": [{"cluster_id": "SYM_01", "count": 6, "legend_description": ""}],
            },
        },
    }
    pdf_insp["inspection_sha256"] = compute_inspection_hash(pdf_insp)
    unconfirmed_e05 = _make_valid_mapping(
        pdf_insp,
        {
            "STYLE_BLUE_SOLID_LW0.25mm": {
                "status": "MAPPED",
                "measurement_mode": "entity_count",
                "symbol_cluster_id": "SYM_01",
                "unit": "No.",
            }
        },
        unit_scale_to_m=0.1,
        mode="DELEGATED_BEST_PRACTICES",
    )
    with pytest.raises(EITLGateError) as exc_e05:
        validate_mapping_contract(pdf_insp, unconfirmed_e05)
    assert exc_e05.value.code == "E_PDF_SHATTERED_SYMBOL_BLOCKED"

    confirmed_e05 = _make_valid_mapping(
        pdf_insp,
        {
            "STYLE_BLUE_SOLID_LW0.25mm": {
                "status": "MAPPED",
                "measurement_mode": "entity_count",
                "symbol_cluster_id": "SYM_01",
                "pdf_symbol_count_confirmed": True,
                "unit": "No.",
            }
        },
        unit_scale_to_m=0.1,
        mode="STRICT_EITL",
    )
    assert validate_mapping_contract(pdf_insp, confirmed_e05)["status"] == "VALID"

    # OQ-BUG-35: 0-DB Phase 2B PDV does NOT false-pass 6/6
    traced = TracedCircuitRecord(
        circuit_id="CKT_001",
        raw_tag="1R/NDB-L1",
        panel_id="NDB-L1",
        circuit_no="1 R",
        zone_id="",
        binding_status="EXPLICIT_TAG",
        wire_style="STYLE_BLUE_SOLID_LW0.25mm",
        electrical_system_hint="Normal",
        drawn_length_mm=120.0,
        drawn_length_m=12.0,
        fixture_count=4,
        switch_count=0,
        fixture_ids=["F1", "F2", "F3", "F4"],
        fixture_type_counts={"SYM_01": 4},
        edge_ids=["W1"],
    )
    disc_zero_db = FlattenedElectricalDiscoveryResult(
        active=True,
        discovery_mode="VISUAL_GALLERY",
        unit_scale_to_m=0.1,
        traced_circuits=[traced],
    )
    qa_rep, _, _ = reconcile_plan_vs_db_schedules(
        inspection_dict={"intelligence": {"schedules": []}},
        dispositions={},
        items_by_layer={},
        brefs_by_layer={},
        texts=[],
        scope_unit_scale=0.1,
        phase2b_discovery=disc_zero_db,
    )
    pdv = qa_rep["pre_delivery_validation"]
    assert pdv["overall_status"] == "ACTION REQUIRED"
    assert pdv["passed_checks"] < 6
    assert qa_rep["summary"]["by_code"]["UNLINKED_CIRCUIT_TO_DB"] >= 1


# ===========================================================================
# 6. EXCEL, HTML (QA-LIVE-04) & VISUALIZER HARDENING
# ===========================================================================


def test_excel_html_and_visualizer_hardening_excel_safety_and_formulas(tmp_path: Path) -> None:
    """OQ-L1, OQ-BUG-11/13/49/50/52: Formula injection, SUMIFS exact criteria, tab quotes, reserved titles, MAX(0,ROUND), Acme\\1Co, ctrl/bidi, bullets."""
    # 1. Reserved sheet titles & tab_name with double-quotes
    used: set[str] = set()
    assert _sanitize_sheet_title("_OpenQTO_Audit", used) == "QTO_Sheet"
    assert _sanitize_sheet_title("History", used) == "History_Sheet"
    quoted_san = _sanitize_sheet_title('Plan "A" \x0b\x0c\u202e', used)
    assert '"' not in quoted_san and "\x0b" not in quoted_san and "\x0c" not in quoted_san and "\u202e" not in quoted_san

    # 2. Full workbook render with adversarial licensee, formula injection, wildcard/XSS criteria, deduction > gross, and multi-plan quote tab
    grp1 = QTOGroupSummary(
        group_key="G1",
        code="E-01",
        title="<svg/onload=alert(1)> & 3*2.5mm2\x0b\x0c\u202e",
        discipline="Electrical",
        location_storey="Ground",
        layer_or_class="=SUM(A1:A2)",
        measurement_mode="closed_polygon_area",
        unit="m2",
        item_count=1,
        gross_total=10.0,
        deduction_total=15.0,
        net_total=0.0,
        dimension_source="CAD Geometry",
        decision_source="Approved",
        metadata={"electrical_system": "Normal", "electrical_category": "Lighting"},
    )
    row1 = QTOEntityRow(
        row_id="R0001",
        group_key="G1",
        group_title=grp1.title,
        code="E-01",
        discipline="Electrical",
        location_storey="Ground",
        grid_ref="A1",
        room_ref="R1",
        layer_or_class=grp1.layer_or_class,
        entity_handle_or_id="H1",
        entity_type="LWPOLYLINE",
        measurement_mode="closed_polygon_area",
        count=1.0,
        length_m=0.0,
        width_or_thk_m=0.0,
        height_m=0.0,
        gross_qty=10.0,
        deduction_qty=15.0,
        net_qty=0.0,
        unit="m2",
        dimension_source="CAD Geometry",
        decision_source="Approved",
        notes="=cmd|' /C calc'!A0",
    )
    grp2 = QTOGroupSummary(
        group_key="G2",
        code="E-02",
        title="3*2.5mm2 Feeder",
        discipline="Electrical",
        location_storey="First",
        layer_or_class="E-FEED",
        measurement_mode="raw_length",
        unit="m",
        item_count=1,
        gross_total=25.0,
        deduction_total=0.0,
        net_total=25.0,
        dimension_source="CAD Geometry",
        decision_source="Approved",
        metadata={"electrical_system": "Emergency", "electrical_category": "Conduit & Wiring"},
    )
    row2 = QTOEntityRow(
        row_id="R0002",
        group_key="G2",
        group_title=grp2.title,
        code="E-02",
        discipline="Electrical",
        location_storey="First",
        grid_ref="B2",
        room_ref="R2",
        layer_or_class="E-FEED",
        entity_handle_or_id="H2",
        entity_type="LINE",
        measurement_mode="raw_length",
        count=1.0,
        length_m=25.0,
        width_or_thk_m=0.0,
        height_m=0.0,
        gross_qty=25.0,
        deduction_qty=0.0,
        net_qty=25.0,
        unit="m",
        dimension_source="CAD Geometry",
        decision_source="Approved",
    )
    p1 = QTOPlanSection(
        plan_id="P1", title='Level "1"', tab_name='Plan "A"', proof_subdir="",
        floor_multiplier=1.0, groups=[grp1], ledger_rows=[row1],
    )
    p2 = QTOPlanSection(
        plan_id="P2", title="Level 2", tab_name="History", proof_subdir="",
        floor_multiplier=2.0, groups=[grp2], ledger_rows=[row2],
    )
    res = _make_sample_qto_result(
        groups=[grp1, grp2],
        ledger_rows=[row1, row2],
        plan_sections=[p1, p2],
        audit_metadata={"electrical_drawn_runs_disclosure": True},
    )

    # Test licensee="Acme\\1Co" (backreference trap in re.sub) AND formula-triggering licensee
    for lic_name, out_name in (("Acme\\1Co", "acme.xlsx"), ("=HYPERLINK(\"http://evil\")", "inject.xlsx")):
        lic = licensing.LicenseInfo(
            status="COMMERCIAL_ACTIVE",
            is_commercial=True,
            licensee=lic_name,
            tier="small_office",
            license_id="LIC-TEST-1",
            source="test",
        )
        xlsx_path = tmp_path / out_name
        render_single_sheet_qto_excel(
            result=res,
            out_xlsx_path=xlsx_path,
            sheet_spec={"language": "en", "sheet_title": "_OpenQTO_Audit"},
            license_info=lic,
        )
        assert xlsx_path.is_file() and xlsx_path.stat().st_size > 0

        wb = openpyxl.load_workbook(xlsx_path, data_only=False)
        assert "History" not in wb.sheetnames
        assert "_OpenQTO_Audit" in wb.sheetnames
        assert wb["_OpenQTO_Audit"].sheet_state == "veryHidden"

        # Check formula neutralization on _OpenQTO_Audit
        if lic_name.startswith("="):
            audit_vals = [
                str(c.value)
                for row in wb["_OpenQTO_Audit"].iter_rows()
                for c in row
                if c.value is not None
            ]
            assert any(v.startswith("'=") for v in audit_vals), "Formula injection must be neutralized in _OpenQTO_Audit"

        # Check Summary SUMIFS exact criteria wrapping, safe HYPERLINK, and English "• " bullets
        summary_ws = wb[wb.sheetnames[0]]
        summary_vals = [
            str(c.value)
            for row in summary_ws.iter_rows()
            for c in row
            if c.value is not None
        ]
        sumifs_formulas = [v for v in summary_vals if "SUMIFS(" in v]
        assert sumifs_formulas, "Expected SUMIFS formulas on summary sheet"
        assert any('SUBSTITUTE(' in f and '"~*"' in f for f in sumifs_formulas)
        # No unescaped quote inside HYPERLINK sheet ref
        for v in summary_vals:
            if v.startswith("=HYPERLINK("):
                assert '""' not in v.split(",")[0]
        assert any(v.startswith("• ") for v in summary_vals), "English notes must use '• ' bullets"

        # Check detail sheet MAX(0,ROUND(...)) and stripped control/bidi chars
        detail_ws = wb[wb.sheetnames[1]]
        detail_vals = [
            str(c.value)
            for row in detail_ws.iter_rows()
            for c in row
            if c.value is not None
        ]
        assert any("MAX(0,ROUND(" in v for v in detail_vals)
        for v in detail_vals:
            assert "\x0b" not in v and "\x0c" not in v and "\u202e" not in v
            assert not v.startswith("=cmd|")


def test_excel_html_and_visualizer_hardening_html_qa_live_04_nan_gate_and_multiplan_flags(tmp_path: Path) -> None:
    """QA-LIVE-04: no-print #boq-subtitle, #cutaway-title updated in renderVisualStage, NaN sanitized, non-elec gate, multi-plan flags, zero forbidden brand/em-dash."""
    grp = QTOGroupSummary(
        group_key="G1",
        code="S-01",
        title="Concrete Slab",
        discipline="Structural",
        location_storey="Ground",
        layer_or_class="S-SLAB",
        measurement_mode="closed_polygon_area",
        unit="m2",
        item_count=1,
        gross_total=float("nan"),
        deduction_total=0.0,
        net_total=float("inf"),
        dimension_source="CAD Geometry",
        decision_source="Approved",
    )
    row = QTOEntityRow(
        row_id="R0001",
        group_key="G1",
        group_title="Concrete Slab",
        code="S-01",
        discipline="Structural",
        location_storey="Ground",
        grid_ref="A1",
        room_ref="",
        layer_or_class="S-SLAB",
        entity_handle_or_id="H1",
        entity_type="LWPOLYLINE",
        measurement_mode="closed_polygon_area",
        count=1.0,
        length_m=float("nan"),
        width_or_thk_m=0.0,
        height_m=0.0,
        gross_qty=float("nan"),
        deduction_qty=0.0,
        net_qty=float("nan"),
        unit="m2",
        dimension_source="CAD Geometry",
        decision_source="Approved",
    )
    res = _make_sample_qto_result(
        groups=[grp],
        ledger_rows=[row],
        source_sha256="",  # Missing SHA triggers failing integrity check on non-electrical gate!
        defects=[DefectItem(code="HIGH_DEFECT", severity="HIGH", category="QA", message="Test defect")],
        audit_metadata={
            "electrical_qa_audit_by_plan": {
                "PLAN_A": {
                    "flags": [
                        {
                            "flag_id": "QA_001",
                            "code": "UNLINKED_CIRCUIT_TO_DB",
                            "panel_id": "NDB-L1",
                            "circuit_no": "1 R",
                            "message": "Plan A unlinked",
                        }
                    ]
                },
                "PLAN_B": {
                    "flags": [
                        {
                            "flag_id": "QA_001",
                            "code": "UNLINKED_CIRCUIT_TO_DB",
                            "panel_id": "NDB-L2",
                            "circuit_no": "2 Y",
                            "message": "Plan B unlinked",
                        }
                    ]
                },
            }
        },
    )

    html_out = tmp_path / "report.html"
    render_qto_html_report(result=res, out_html_path=html_out, sheet_spec={"language": "en"})
    html_txt = html_out.read_text(encoding="utf-8")

    # Hygiene: zero forbidden brand leak, zero U+2014 em dashes
    forbidden_brand = "".join(("open", "bot"))
    assert forbidden_brand not in html_txt.lower()
    assert "\u2014" not in html_txt

    # QA-LIVE-04: no-print on #boq-subtitle and #cutaway-title updated inside renderVisualStage before 3d branch
    assert re.search(r'<p\s+id="boq-subtitle"[^>]*\bno-print\b', html_txt) is not None
    m_rvs = re.search(r"function renderVisualStage\(\)\s*\{([\s\S]*?)if\s*\(state\.stageMode\s*===\s*\"3d\"\)", html_txt)
    assert m_rvs is not None
    assert 'document.getElementById("cutaway-title").textContent' in m_rvs.group(1)

    # Extract embedded JSON payload and parse strictly (zero NaN/Infinity!)
    m_data = re.search(r'<script\s+id="openqto-data"\s+type="application/json">([\s\S]*?)</script>', html_txt)
    assert m_data is not None
    payload = json.loads(m_data.group(1))
    assert payload["groups"][0]["gross_total"] == 0.0
    assert payload["groups"][0]["net_total"] == 0.0

    # Non-electrical gate reflects failing checks
    val_gate = payload["kpis"]["gate"]
    assert val_gate["failed_checks"] >= 1
    assert val_gate["status"] != "PASS"

    # Multi-plan qa_flags keyed per plan (both QA_001 flags survive!)
    qa_flags = payload["pre_delivery_validation"]["flags"]
    assert len(qa_flags) == 2
    assert {f["plan_id"] for f in qa_flags} == {"PLAN_A", "PLAN_B"}

    # Closed lightbox image must NOT carry empty src=""
    assert 'id="lb-img" src=""' not in html_txt
    assert 'id="lb-img" alt="Proof preview"' in html_txt
    assert 'img.removeAttribute("src")' in html_txt


def test_html_renderer_offline_thmanyah_font_embedding_and_confinement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Valid local WOFF2 Thmanyah fonts embed as offline @font-face; symlinks & non-WOFF2 are rejected."""
    font_dir = tmp_path / "thmanyah"
    font_dir.mkdir()
    outside_font = tmp_path / "outside.woff2"
    outside_font.write_bytes(b"wOF2" + b"\x00" * 64)

    # Valid WOFF2 regular & display bold
    (font_dir / "thmanyahsans-Regular.woff2").write_bytes(b"wOF2" + b"SANS_REG_DATA")
    (font_dir / "thmanyahserifdisplay-Bold.woff2").write_bytes(b"wOF2" + b"DISP_BOLD_DATA")
    # Invalid magic header -> must be ignored
    (font_dir / "thmanyahsans-Bold.woff2").write_bytes(b"NOTWOFF2" + b"\x00" * 32)
    # Symlink escape -> must be ignored
    (font_dir / "thmanyahsans-Light.woff2").symlink_to(outside_font)

    monkeypatch.setenv("OPENQTO_ARABIC_FONT_DIR", str(font_dir))
    res = QTOResult(
        calculation_id="CALC-FONT-01",
        source_files=["Plan.dxf"],
        source_sha256="a" * 64,
        inspection_sha256="b" * 64,
        mom_standard="POMI",
        mom_rules_applied={},
        coding_system="CSI",
        approval_mode="STRICT_EITL",
        unit_scale_to_m=1.0,
        groups=[
            QTOGroupSummary(
                group_key="G1",
                code="03 30 00",
                title="بلاطة خرسانة",
                discipline="إنشائي",
                location_storey="الأرضي",
                layer_or_class="S-SLAB",
                measurement_mode="closed_polygon_area",
                unit="m2",
                item_count=1,
                gross_total=100.0,
                deduction_total=0.0,
                net_total=100.0,
                dimension_source="CAD",
                decision_source="STRICT_EITL",
            )
        ],
        ledger_rows=[],
        quarantined_defects=[],
        excluded_layers=[],
        deferred_layers=[],
    )
    out_html = tmp_path / "ar_thmanyah.html"
    render_qto_html_report(res, out_html, sheet_spec={"rtl": True})
    txt = out_html.read_text(encoding="utf-8")
    assert '@font-face{font-family:"Thmanyah Sans";font-style:normal;font-weight:400;' in txt
    assert '@font-face{font-family:"Thmanyah Serif Display";font-style:normal;font-weight:700;' in txt
    # Rejected invalid magic (weight 700 Sans) and rejected symlink (weight 300 Sans)
    assert 'font-family:"Thmanyah Sans";font-style:normal;font-weight:700;' not in txt
    assert 'font-family:"Thmanyah Sans";font-style:normal;font-weight:300;' not in txt


def test_excel_html_and_visualizer_hardening_visualizer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_safe_filename collision resistance, $...$ mathtext safety, hollow interior hole + solid-ring callout anchor."""
    import openqto.visualizer as vis_mod

    # 1. _safe_filename collision resistance
    assert _safe_filename("A/B") != _safe_filename("A B")
    long_base = "LAYER_" + "X" * 52
    assert _safe_filename(f"{long_base}_1") != _safe_filename(f"{long_base}_2")

    # 2. Control/bidi stripping and $...$ mathtext safety (broken TeX string must render with parse_math=False, zero crash)
    assert _sanitize_mpl_text("A\x0b\u202eB") == "AB"

    # 3. Interior hole polygon rendered hollow white AND callout anchored on solid ring (not inside empty hole)
    hole_poly = Polygon([(2.0, 2.0), (8.0, 2.0), (8.0, 8.0), (2.0, 8.0)])
    ring_poly = Polygon(
        [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)],
        [[(2.0, 2.0), (8.0, 2.0), (8.0, 8.0), (2.0, 8.0)]],
    )

    recorded_anchors: list[tuple[float, float]] = []
    orig_place = vis_mod._place_non_overlapping_annotation

    def _spy_place(ax: Any, anchor_x: float, anchor_y: float, *args: Any, **kwargs: Any) -> Any:
        recorded_anchors.append((float(anchor_x), float(anchor_y)))
        return orig_place(ax, anchor_x, anchor_y, *args, **kwargs)

    monkeypatch.setattr(vis_mod, "_place_non_overlapping_annotation", _spy_place)

    item = ExtractedGeomItem(
        handle="H_HOLE",
        root_handle="H_HOLE",
        layer=r"S-SLAB-$100-\frac{1$",
        dxftype="LWPOLYLINE",
        geom_kind="closed_poly",
        geom=ring_poly,
    )
    grp = QTOGroupSummary(
        group_key="G_HOLE",
        code="S-01",
        title=r"Voided Slab $100 + \frac{1 $200",
        discipline="Structural",
        location_storey="Ground",
        layer_or_class=r"S-SLAB-$100-\frac{1$",
        measurement_mode="closed_polygon_area",
        unit="m2",
        item_count=1,
        gross_total=100.0,
        deduction_total=36.0,
        net_total=64.0,
        dimension_source="CAD Geometry",
        decision_source="Approved",
    )
    row = QTOEntityRow(
        row_id="R0001",
        group_key="G_HOLE",
        group_title=grp.title,
        code="S-01",
        discipline="Structural",
        location_storey="Ground",
        grid_ref="",
        room_ref="",
        layer_or_class=grp.layer_or_class,
        entity_handle_or_id="H_HOLE",
        entity_type="LWPOLYLINE",
        measurement_mode="closed_polygon_area",
        count=1.0,
        length_m=0.0,
        width_or_thk_m=0.0,
        height_m=0.0,
        gross_qty=100.0,
        deduction_qty=36.0,
        net_qty=64.0,
        unit="m2",
        dimension_source="CAD Geometry",
        decision_source="Approved",
        bbox_m=[0.0, 0.0, 10.0, 10.0],
    )
    proof_dir = tmp_path / "proofs_vis"
    render_dxf_quantity_proofs(
        all_items=[item],
        groups=[grp],
        ledger_rows=[row],
        unit_scale_to_m=1.0,
        out_dir=proof_dir,
        measured_geoms_by_group={"G_HOLE": [ring_poly]},
    )
    assert grp.proof_images, "Expected rendered quantity proof PNG"
    png_path = Path(grp.proof_images[0])
    assert png_path.is_file()

    # Callout anchor MUST sit on the solid ring, NOT inside the empty center hole!
    assert recorded_anchors, "Expected at least one callout anchor placement"
    ax_pt = Point(recorded_anchors[0][0], recorded_anchors[0][1])
    assert ring_poly.contains(ax_pt) or ring_poly.distance(ax_pt) <= 1e-6
    assert not hole_poly.contains(ax_pt)

    # Verify interior hole center in rendered PNG is hollow white (RGB >= 245) while solid ring is colored!
    with Image.open(png_path) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        # Sample near the center of the overview panel (middle of the 10x10 centered hole)
        # Note: find colored pixels bounding box to locate exact polygon image coordinates
        px = rgb.load()
        colored_xs: list[int] = []
        colored_ys: list[int] = []
        for y in range(int(h * 0.12), int(h * 0.88), 2):
            for x in range(int(w * 0.08), int(w * 0.92), 2):
                r_c, g_c, b_c = px[x, y]
                # Distinct polygon tint (non-gray/non-white)
                if max(r_c, g_c, b_c) - min(r_c, g_c, b_c) > 25:
                    colored_xs.append(x)
                    colored_ys.append(y)
        assert colored_xs and colored_ys, "Expected colored polygon pixels on proof PNG"
        cx_img = (min(colored_xs) + max(colored_xs)) // 2
        cy_img = (min(colored_ys) + max(colored_ys)) // 2
        cr, cg, cb = px[cx_img, cy_img]
        assert min(cr, cg, cb) >= 240, f"Hole center should be hollow white, got RGB=({cr},{cg},{cb})"
