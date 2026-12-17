"""Lightweight stdio MCP server exposing the deterministic QTO Engine tools to AI agents."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .adapters import DXFAdapter, create_adapter
from .calculator import compute_inspection_hash, run_calculation, validate_mapping_contract
from .excel_renderer import render_single_sheet_qto_excel
from .models import EITLGateError
from .visualizer import render_layer_disambiguation


def build_mcp_server() -> Any:
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("openqto")

    @mcp.tool()
    def qto_inspect(files: list[str], out_inspection_json: str) -> dict[str, Any]:
        """Inspect DWG/DXF or IFC file(s) deterministically and write canonical inspection JSON."""
        adapter = create_adapter(files)
        insp = adapter.inspect()
        payload = insp.to_dict()
        payload["inspection_sha256"] = compute_inspection_hash(payload)
        out_p = Path(out_inspection_json).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return {
            "status": "OK",
            "inspection_id": insp.inspection_id,
            "source_sha256": insp.source_sha256,
            "total_entities": insp.total_entities,
            "layers_or_classes": len(insp.layers_or_classes),
            "defects": [d.code for d in insp.defects],
            "inspection_json": str(out_p),
        }

    @mcp.tool()
    def qto_disambiguate_layers(file_path: str, layers: list[str], out_dir: str) -> dict[str, Any]:
        """Render overview + zoomed context PNGs and extract nearby text/block proximity for cryptic CAD layers."""
        adapter = create_adapter([file_path])
        if not isinstance(adapter, DXFAdapter):
            return {"status": "ERROR", "message": "Visual layer disambiguation is only applicable to DWG/DXF files."}
        renders = [render_layer_disambiguation(adapter, lyr, Path(out_dir).resolve()) for lyr in layers]
        return {"status": "OK", "renders": renders}

    @mcp.tool()
    def qto_validate_mapping(inspection_json: str, mapping_json: str, files: list[str] | None = None) -> dict[str, Any]:
        """Verify mapping.json against the Hard Engine Lock Gate before calculation."""
        insp = json.loads(Path(inspection_json).read_text(encoding="utf-8"))
        mapping = json.loads(Path(mapping_json).read_text(encoding="utf-8"))
        try:
            return validate_mapping_contract(insp, mapping, [Path(f) for f in files] if files else None)
        except EITLGateError as err:
            return err.to_dict()

    @mcp.tool()
    def qto_calculate(
        files: list[str],
        inspection_json: str,
        mapping_json: str,
        out_dir: str,
        sheet_spec_json: str | None = None,
        excel_filename: str = "QTO_Takeoff.xlsx",
    ) -> dict[str, Any]:
        """Execute locked 100% deterministic QTO math, generate visual proofs, and build the single-sheet Excel."""
        insp = json.loads(Path(inspection_json).read_text(encoding="utf-8"))
        mapping = json.loads(Path(mapping_json).read_text(encoding="utf-8"))
        out_p = Path(out_dir).resolve()
        out_p.mkdir(parents=True, exist_ok=True)
        proofs_p = out_p / "proofs"
        try:
            res = run_calculation(files, insp, mapping, proofs_dir=proofs_p)
        except EITLGateError as err:
            return err.to_dict()

        res_json = out_p / "qto_result.json"
        res_json.write_text(json.dumps(res.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        spec = json.loads(Path(sheet_spec_json).read_text(encoding="utf-8")) if sheet_spec_json else mapping.get("sheet_spec")
        xl_info = render_single_sheet_qto_excel(res, out_p / excel_filename, sheet_spec=spec, proofs_dir=proofs_p)
        return {
            "status": "OK",
            "calculation_id": res.calculation_id,
            "groups_count": len(res.groups),
            "ledger_rows_count": len(res.ledger_rows),
            "qto_result_json": str(res_json),
            "excel": xl_info,
        }

    return mcp


def main() -> None:
    server = build_mcp_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
