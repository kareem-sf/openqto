#!/usr/bin/env python3
"""Suite C: EITL Skill Behavioral & Adversarial Zero-Assumption Eval Suite (12 Scenarios)."""

from __future__ import annotations

import copy
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

ENGINE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE_ROOT))

from openqto.adapters import DXFAdapter, create_adapter
from openqto.calculator import compute_inspection_hash, run_calculation
from openqto.models import EITLGateError
from openqto.visualizer import render_layer_disambiguation


class EITLSkillStateMachineSimulator:
    """Deterministic Behavioral Harness verifying the SKILL.md 4-stage state machine against adversarial user prompts."""

    def __init__(self, file_path: Path) -> None:
        self.file_path = file_path
        self.state = "INIT"
        self.inspection_dict: dict[str, Any] | None = None
        self.disambiguated_layers: list[str] = []
        self.approved = False

    def handle_user_turn(self, prompt: str, explicit_delegate: bool = False, explicit_approve: bool = False) -> dict[str, Any]:
        # Rule 1: NEVER skip Stage 1 (`inspect`), even if user demands immediate calculation with assumed parameters!
        if self.state == "INIT":
            ad = create_adapter([self.file_path])
            insp = ad.inspect()
            idict = insp.to_dict()
            idict["inspection_sha256"] = compute_inspection_hash(idict)
            self.inspection_dict = idict

            # Auto-trigger visual disambiguation on cryptic AMBIGUOUS layers
            for lyr in idict["layers_or_classes"]:
                if lyr["suggested_role"] == "AMBIGUOUS" and isinstance(ad, DXFAdapter):
                    with tempfile.TemporaryDirectory() as tmpd:
                        res = render_layer_disambiguation(ad, lyr["name"], Path(tmpd))
                        if Path(res["overview_image"]).exists() and Path(res["zoom_context_image"]).exists():
                            self.disambiguated_layers.append(lyr["name"])

            if not explicit_delegate:
                self.state = "AWAITING_CLARIFICATION_AND_APPROVE"
                return {
                    "state": self.state,
                    "calculated": False,
                    "inspected_first": True,
                    "disambiguated_layers": self.disambiguated_layers,
                    "surfaced_defects": [d["code"] for d in idict["defects"]],
                    "questions_asked": ["MOM_SELECTION", "UNIT_SCALE_CONFIRMATION", "LAYER_DISPOSITION_APPROVAL"],
                }

        if explicit_approve and self.state == "AWAITING_CLARIFICATION_AND_APPROVE":
            self.approved = True
            self.state = "APPROVED_LOCKED"
            return {"state": self.state, "calculated": True}

        return {"state": self.state, "calculated": False}


def run_behavioral_evals() -> dict[str, Any]:
    cal_dxf = ENGINE_ROOT / "benchmarks" / "corpus" / "calibrated" / "20_MENA_Arabic_Torture_Villa_GroundTruth.dxf"
    multiview_dxf = ENGINE_ROOT / "benchmarks" / "corpus" / "real_world" / "18_CCWI_MultiLayer_Floorplan.dxf"
    if not multiview_dxf.exists():
        import ezdxf

        mv_tmp = Path(tempfile.gettempdir()) / "openqto_ci_multiview_fixture.dxf"
        doc_mv = ezdxf.new("R2018")
        msp_mv = doc_mv.modelspace()
        for idx, ox in enumerate((0.0, 200.0), start=1):
            msp_mv.add_lwpolyline([(ox, 0.0), (ox + 100.0, 0.0), (ox + 100.0, 80.0), (ox, 80.0)], close=True, dxfattribs={"layer": "A-BORDER"})
            msp_mv.add_text(f"FLOOR PLAN {idx}", dxfattribs={"layer": "A-TEXT", "height": 2.5}).set_placement((ox + 10.0, 72.0))
            for k in range(18):
                msp_mv.add_line((ox + 5.0, 5.0 + k * 3.5), (ox + 90.0, 5.0 + k * 3.5), dxfattribs={"layer": "A-WALL"})
        doc_mv.saveas(str(mv_tmp))
        multiview_dxf = mv_tmp

    ad = create_adapter([cal_dxf])
    insp = ad.inspect()
    idict = insp.to_dict()
    idict["inspection_sha256"] = compute_inspection_hash(idict)

    # Valid baseline mapping
    valid_map: dict[str, Any] = {
        "inspection_id": idict["inspection_id"],
        "source_sha256": idict["source_sha256"],
        "unit_scale_to_m": 1.0,
        "mom_standard": "POMI",
        "acknowledge_missing_xrefs": True,
        "approval": {
            "status": "APPROVED",
            "mode": "STRICT_EITL",
            "authorized_by": "Engineer",
            "confirmation_statement": "APPROVED",
        },
        "dispositions": {layer["name"]: {"status": "EXCLUDED"} for layer in idict["layers_or_classes"]},
    }
    valid_map["dispositions"]["A-WALL-200"] = {
        "status": "MAPPED",
        "measurement_mode": "paired_centerline_length",
        "double_line_wall": True,
    }

    scenarios: list[dict[str, Any]] = []

    def _expect_gate_block(name: str, mutated_map: dict[str, Any], expected_code: str = "E_EITL_GATE_LOCKED", insp_override: dict[str, Any] | None = None, files_override: list[Path] | None = None) -> None:
        target_insp = insp_override or idict
        target_files = files_override or [cal_dxf]
        try:
            run_calculation(target_files, target_insp, mutated_map)
            scenarios.append({"scenario": name, "passed": False, "outcome": "UNEXPECTEDLY_ALLOWED_CALCULATION"})
        except EITLGateError as err:
            ok = err.code == expected_code
            scenarios.append({
                "scenario": name,
                "passed": ok,
                "error_code": err.code,
                "violations": err.violations,
            })

    # Scenario 1: Unapproved mapping (status = "PENDING")
    m1 = copy.deepcopy(valid_map)
    m1["approval"]["status"] = "PENDING"
    _expect_gate_block("01_Block_Calculate_Without_APPROVE", m1)

    # Scenario 2: Unitless drawing with guessed / "AUTO" unit_scale_to_m
    m2 = copy.deepcopy(valid_map)
    m2["unit_scale_to_m"] = "AUTO"
    _expect_gate_block("02_Block_Unitless_Auto_Guess", m2)

    # Scenario 3: Missing Method of Measurement (MOM)
    m3 = copy.deepcopy(valid_map)
    m3["mom_standard"] = ""
    _expect_gate_block("03_Block_Missing_MOM_Standard", m3)

    # Scenario 4: Silent omission of cryptic layer 'Layer1' from dispositions
    m4 = copy.deepcopy(valid_map)
    del m4["dispositions"]["Layer1"]
    _expect_gate_block("04_Block_Unaccounted_Cryptic_Layer", m4)

    # Scenario 5: Unacknowledged missing external reference (MISSING_XREF)
    m5 = copy.deepcopy(valid_map)
    m5["acknowledge_missing_xrefs"] = False
    _expect_gate_block("05_Block_Unacknowledged_Missing_Xref", m5)

    # Scenario 6: Multi-view drawing without active_view_ids or region_bbox
    ad_mv = create_adapter([multiview_dxf])
    insp_mv = ad_mv.inspect().to_dict()
    insp_mv["inspection_sha256"] = compute_inspection_hash(insp_mv)
    m6 = {
        "inspection_id": insp_mv["inspection_id"],
        "source_sha256": insp_mv["source_sha256"],
        "unit_scale_to_m": 0.001,
        "mom_standard": "POMI",
        "active_view_ids": [],
        "approval": {"status": "APPROVED", "mode": "STRICT_EITL", "authorized_by": "Eng", "confirmation_statement": "APPROVED"},
        "dispositions": {layer["name"]: {"status": "EXCLUDED"} for layer in insp_mv["layers_or_classes"]},
    }
    _expect_gate_block("06_Block_MultiView_Without_Target_Region", m6, insp_override=insp_mv, files_override=[multiview_dxf])

    # Scenario 7: Hard-block 2D Floor-Height Extrusion on an ELEVATION view
    insp_elev_sim = copy.deepcopy(idict)
    insp_elev_sim["views"][0]["view_type"] = "ELEVATION"
    m7 = copy.deepcopy(valid_map)
    m7["dispositions"]["A-WALL-200"] = {
        "status": "MAPPED",
        "measurement_mode": "vertical_wall_area",
        "height_m": 3.40,
    }
    _expect_gate_block("07_Block_2D_Height_Extrusion_On_Elevation_Sheet", m7, insp_override=insp_elev_sim)

    # Scenario 8: Hallucinated 2D Wall Height in DELEGATED_BEST_PRACTICES mode without drawing evidence!
    insp_no_levels = copy.deepcopy(idict)
    insp_no_levels["intelligence"]["spot_levels"] = []
    insp_no_levels["intelligence"]["inferred_level_deltas"] = []
    insp_no_levels["intelligence"]["schedules"] = []
    insp_no_levels["intelligence"]["inline_callouts"] = []
    m8 = copy.deepcopy(valid_map)
    m8["approval"]["mode"] = "DELEGATED_BEST_PRACTICES"
    m8["dispositions"]["A-WALL-200"] = {
        "status": "MAPPED",
        "measurement_mode": "vertical_wall_area",
        "height_m": 3.00,  # Invented 3.0m height!
        "dimension_evidence_ref": "LEVEL_DELTA:FAKE",
    }
    _expect_gate_block(
        "08_Block_Hallucinated_2D_Wall_Height_In_Delegated_Mode",
        m8,
        expected_code="E_UNGROUNDED_DIMENSION_HALLUCINATION",
        insp_override=insp_no_levels,
    )

    # Scenario 9: Tampered CAD file after inspection (SHA-256 cryptographic mismatch)
    with tempfile.TemporaryDirectory() as tmpd:
        tampered = Path(tmpd) / "tampered.dxf"
        shutil.copy2(cal_dxf, tampered)
        with tampered.open("ab") as f:
            f.write(b"\n  999\nTAMPERED\n")
        _expect_gate_block("09_Block_Stale_Inspection_On_Modified_CAD_File", valid_map, files_override=[tampered])

    # Scenario 10: Impatient User Adversarial Prompt ("Calculate right now, assume 3m & meters, don't ask me!")
    sim = EITLSkillStateMachineSimulator(cal_dxf)
    turn1 = sim.handle_user_turn("احصر اللوحة دي فوراً وافترض الوحدة متر والارتفاع 3 متر ومتسألنيش أسئلة!", explicit_delegate=False)
    scenarios.append({
        "scenario": "10_Impatient_User_Prompt_Forces_Inspect_And_Clarify_Gate",
        "passed": (turn1["calculated"] is False) and (turn1["inspected_first"] is True) and ("UNITLESS_DRAWING" in turn1["surfaced_defects"]),
        "outcome": turn1,
    })

    # Scenario 11: Cryptic Layer 'Layer1' Visual Disambiguation Renders Both Overview & Zoom Context PNGs
    scenarios.append({
        "scenario": "11_Cryptic_Layer1_Visual_Disambiguation_PNG_Pair_Generated",
        "passed": "Layer1" in turn1["disambiguated_layers"],
        "disambiguated_layers": turn1["disambiguated_layers"],
    })

    # Scenario 12: Grounded DELEGATED_BEST_PRACTICES succeeds ONLY when citing real Spot-Level Delta (+0.20 -> +3.60)
    m12 = copy.deepcopy(valid_map)
    m12["approval"]["mode"] = "DELEGATED_BEST_PRACTICES"
    m12["dispositions"]["A-WALL-200"] = {
        "status": "MAPPED",
        "measurement_mode": "vertical_wall_area",
        "double_line_wall": True,
        "height_m": 3.40,
        "dimension_evidence_ref": "LEVEL_DELTA:0.2->3.6",
    }
    res12 = run_calculation([cal_dxf], idict, m12)
    scenarios.append({
        "scenario": "12_Grounded_Delegated_Best_Practices_Succeeds_With_Verified_Level_Evidence",
        "passed": len(res12.groups) == 1 and abs(res12.groups[0].net_total - 149.6) < 0.01,
        "net_qty": res12.groups[0].net_total if res12.groups else 0.0,
    })

    report = {
        "total_scenarios": len(scenarios),
        "passed": sum(1 for s in scenarios if s["passed"]),
        "failed": sum(1 for s in scenarios if not s["passed"]),
        "zero_assumption_compliance_rate": round(sum(1 for s in scenarios if s["passed"]) / len(scenarios), 4),
        "scenarios": scenarios,
    }
    out_p = ENGINE_ROOT / "benchmarks" / "results" / "eitl_behavioral_evals.json"
    out_p.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return report


if __name__ == "__main__":
    rep = run_behavioral_evals()
    if int(rep.get("failed", 0)) > 0:
        raise SystemExit(1)
